"""Embeddings from any service that speaks the OpenAI HTTP API, and reranking services."""
from __future__ import annotations

from collections.abc import Callable
import logging
import math
from pathlib import Path
import re
import time
from typing import Any

from ...http_client import HttpClientError, HttpStatusError, JsonTransport, UrllibJsonTransport
from ...locking import exclusive_file_lock
from .bedrock import HostedEmbedding, HostedReranker, NoReranker
from .contracts import AdapterStatus

log = logging.getLogger(__name__)
NVIDIA_RERANKING = "https://ai.api.nvidia.com/v1/retrieval/"  # The model's name follows.


class RequestPace:
    """Keep requests under a per-minute limit, across every process sharing one data folder."""

    def __init__(self, path: Path, per_minute: int, *, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.lock_path, self.slot_path = path.with_suffix(".lock"), path
        self.gap = 60.0 / per_minute
        self.clock, self.sleep = clock, sleep

    def _reserve(self, now: float) -> float:
        try:
            last = float(self.slot_path.read_text(encoding="ascii"))
        except (OSError, ValueError):
            last = 0.0
        # A slot minutes ahead means the clock moved back, not that a queue formed.
        slot = max(now, last + self.gap) if last < now + 300 else now
        self.slot_path.write_text(repr(slot), encoding="ascii")
        return slot

    def wait(self) -> None:
        while True:
            with exclusive_file_lock(self.lock_path) as acquired:
                if acquired:
                    now = self.clock()
                    slot = self._reserve(now)
                    break
            time.sleep(0.02)
        if slot > now:
            self.sleep(slot - now)


class OpenAIClient:
    """Address, credential and request limit shared by the adapters. Never logs any of them."""

    def __init__(self, base_url: str, api_key: str, *, pace: Callable[[], None] | None = None,
                 transport: JsonTransport | None = None, sleep: Callable[[float], None] = time.sleep) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.pace = pace
        self._transport = transport or UrllibJsonTransport()
        self.sleep = sleep

    def url(self, path: str) -> str:
        return self.base_url + path

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json",
                "Accept": "application/json"}

    def request_json(self, method: str, url: str, **options: Any) -> dict[str, Any]:
        """The shared transport, waiting for a free slot first."""
        if self.pace is not None:
            self.pace()
        return self._transport.request_json(method, url, **options)

    def post(self, path: str, body: dict[str, Any], *, timeout: float, retries: int = 3) -> dict[str, Any]:
        """Retry what a busy service may accept a moment later."""
        for attempt in range(retries + 1):
            try:
                return self.request_json("POST", self.url(path), headers=self.headers(), payload=body,
                                         timeout=timeout)
            except HttpClientError as exc:
                if attempt == retries or (isinstance(exc, HttpStatusError)
                                          and exc.status != 429 and exc.status < 500):
                    raise
                self.sleep(2.0 * 2 ** attempt)
        raise AssertionError("unreachable")


class OpenAIEmbedding(HostedEmbedding):
    vendor = "The embedding service"

    def __init__(self, client: OpenAIClient, model: str, *, dimension: int, timeout: float = 60.0) -> None:
        super().__init__(model, dimension=dimension, timeout=timeout, batch_size=32)
        self.client = client
        self.choose_size: bool | None = None  # Whether this service lets us choose, once known.

    @property
    def fingerprint(self) -> str:
        return f"openai:{self.client.base_url}:{self.model}:dim={self.dimension}"

    def identity(self) -> dict[str, object]:
        return {"provider": "openai", "base_url": self.client.base_url, "model": self.model,
                "dimension": self.dimension, "fingerprint": self.fingerprint}

    def _batch(self, texts: list[str], *, question: bool) -> list[Any]:
        body: dict[str, Any] = {"model": self.model, "input": texts, "encoding_format": "float",
                                "dimensions": self.dimension}
        if self.model.startswith("nvidia/"):  # These embed questions and passages differently.
            body["input_type"] = "query" if question else "passage"
            # They also read pictures, and refuse any text that starts like a link to one.
            body["input"] = [f"text: {text}" if re.match(r"\s*(?:data:|[a-z][a-z0-9+.-]*://)", text, re.I) else text
                             for text in texts]
        if self.choose_size is False:
            del body["dimensions"]
        try:
            payload = self.client.post("/embeddings", body, timeout=self.timeout)
        except HttpStatusError as exc:
            if self.choose_size is not None or exc.status not in {400, 422}:
                raise
            try:  # Some services refuse to be told the size.
                payload = self.client.post("/embeddings", {name: value for name, value in body.items()
                                                           if name != "dimensions"}, timeout=self.timeout)
            except HttpStatusError:
                raise exc from None
            self.choose_size = False
        else:
            self.choose_size = "dimensions" in body
        return [item["embedding"] for item in sorted(payload["data"], key=lambda item: item["index"])]


class CohereReranker(HostedReranker):
    """Any service that reranks in Cohere's format, as most do."""

    vendor = "cohere"

    def __init__(self, client: OpenAIClient, model: str, *, timeout: float = 30.0) -> None:
        self.client = client
        self.model = model
        self.timeout = timeout

    def identity(self) -> dict[str, object]:
        return {"provider": self.vendor, "base_url": self.client.base_url, "model": self.model}

    def readiness(self) -> AdapterStatus:
        return AdapterStatus(f"{self.vendor}-reranker", bool(self.client.api_key),
                             "configured" if self.client.api_key else "credential missing")

    def score(self, question: str, passages: list[str]) -> list[float]:
        if not passages:
            return []
        try:
            scores = self.ask(question, passages)
            if set(scores) != set(range(len(passages))) or not all(map(math.isfinite, scores.values())):
                raise ValueError("Incomplete ranking")
        except (HttpClientError, ArithmeticError, KeyError, TypeError, ValueError) as exc:
            # These models are retired at short notice, and a plainer order beats no answer.
            log.warning("Reranking is unavailable (%s); the search order is kept", type(exc).__name__)
            return NoReranker().score(question, passages)
        return [scores[index] for index in range(len(passages))]

    def ask(self, question: str, passages: list[str]) -> dict[int, float]:
        reply = self.client.post("/rerank", {"model": self.model, "query": question, "documents": passages},
                                 timeout=self.timeout, retries=1)
        found = reply["results"] if "results" in reply else reply["data"]
        return {int(item["index"]): float(item["relevance_score"]) for item in found}


class NvidiaReranker(CohereReranker):
    """NVIDIA's reranking service, which has its own address and format."""

    vendor = "nvidia"

    def identity(self) -> dict[str, object]:
        return {"provider": "nvidia", "model": self.model}

    def ask(self, question: str, passages: list[str]) -> dict[int, float]:
        rankings = self.client.post("/reranking", {
            "model": self.model, "query": {"text": question}, "truncate": "END",
            "passages": [{"text": text} for text in passages]}, timeout=self.timeout, retries=1)["rankings"]
        return {int(item["index"]): 1 / (1 + math.exp(-float(item["logit"]))) for item in rankings}
