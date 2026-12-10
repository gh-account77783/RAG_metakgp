"""Embeddings from any service that speaks the OpenAI HTTP API, such as NVIDIA's."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import time
from typing import Any

from ...http_client import HttpClientError, HttpStatusError, JsonTransport, UrllibJsonTransport
from ...locking import exclusive_file_lock
from .bedrock import HostedEmbedding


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
        payload = self.client.post("/embeddings", body, timeout=self.timeout)
        return [item["embedding"] for item in sorted(payload["data"], key=lambda item: item["index"])]
