"""Amazon Bedrock embedding and reranking over its HTTPS API with an API key."""
from __future__ import annotations

from collections.abc import Sequence
import math
from typing import Any
from urllib.parse import quote

from ...errors import (
    DependencyUnavailableError, EmbeddingDimensionError, EmbeddingModelNotFoundError,
    EmbeddingResponseError, EmbeddingUnavailableError,
)
from ...http_client import HttpClientError, HttpStatusError, JsonTransport, UrllibJsonTransport
from .contracts import AdapterStatus


class BedrockClient:
    """Address and credential shared by every Bedrock adapter. Never logs either."""

    def __init__(self, region: str, api_key: str, *, transport: JsonTransport | None = None) -> None:
        self.region = region
        self.api_key = api_key
        self.transport = transport or UrllibJsonTransport()

    def url(self, model: str, action: str) -> str:
        return f"https://bedrock-runtime.{self.region}.amazonaws.com/model/{quote(model, safe='')}/{action}"

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json",
                "Accept": "application/json"}

    def invoke(self, model: str, body: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        return self.transport.request_json("POST", self.url(model, "invoke"), headers=self.headers(),
                                           payload=body, timeout=timeout)


class HostedEmbedding:
    """Batching and checks for any embedding service called over HTTPS."""

    vendor: str
    client: Any

    def __init__(self, model: str, *, dimension: int, timeout: float, batch_size: int) -> None:
        self.model = model
        self.dimension = dimension
        self.timeout = timeout
        self.batch_size = batch_size

    def _batch(self, texts: list[str], *, question: bool) -> list[Any]:
        raise NotImplementedError

    def readiness(self) -> AdapterStatus:
        # A configured key proves nothing more; a paid call is not a health check.
        return AdapterStatus("embedding", bool(self.client.api_key),
                             "configured" if self.client.api_key else "credential missing")

    def _embed(self, texts: Sequence[str], *, question: bool = False) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            batch = list(texts[start:start + self.batch_size])
            try:
                found = [[float(value) for value in vector] for vector in self._batch(batch, question=question)]
            except HttpStatusError as exc:
                if exc.status == 404:
                    raise EmbeddingModelNotFoundError(f"{self.vendor} does not have this embedding model") from exc
                raise EmbeddingUnavailableError(
                    f"{self.vendor} refused the embedding request ({exc.status})") from exc
            except HttpClientError as exc:
                raise EmbeddingUnavailableError(f"{self.vendor} is unavailable") from exc
            except (KeyError, TypeError, ValueError) as exc:
                raise EmbeddingResponseError(f"{self.vendor} returned an invalid embedding") from exc
            if len(found) != len(batch):
                raise EmbeddingResponseError(f"{self.vendor} returned the wrong number of embeddings")
            if any(len(vector) != self.dimension for vector in found):
                raise EmbeddingDimensionError(
                    f"{self.vendor} returned a vector of {len(found[0])} numbers where embedding_dimension "
                    f"is {self.dimension}")
            if not all(math.isfinite(value) for vector in found for value in vector):
                raise EmbeddingResponseError(f"{self.vendor} returned a non-finite embedding value")
            vectors.extend(found)
        return vectors

    def embed_many(self, texts: Sequence[str]) -> list[list[float]]:
        return self._embed(texts)

    def embed(self, text: str) -> list[float]:
        return self._embed([text], question=True)[0]


class BedrockEmbedding(HostedEmbedding):
    """Cohere Embed v4 or Amazon Titan Text Embeddings V2."""

    vendor = "Bedrock"

    def __init__(self, client: BedrockClient, model: str, *, dimension: int, timeout: float = 60.0) -> None:
        super().__init__(model, dimension=dimension, timeout=timeout, batch_size=96 if "cohere." in model else 1)
        self.client = client

    @property
    def fingerprint(self) -> str:
        return f"bedrock:{self.model}:dim={self.dimension}"

    def identity(self) -> dict[str, object]:
        return {"provider": "bedrock", "region": self.client.region, "model": self.model,
                "dimension": self.dimension, "fingerprint": self.fingerprint}

    def _batch(self, texts: list[str], *, question: bool) -> list[Any]:
        if "cohere." in self.model:
            payload = self.client.invoke(self.model, {
                "texts": texts, "input_type": "search_query" if question else "search_document",
                "embedding_types": ["float"], "output_dimension": self.dimension}, timeout=self.timeout)
            return payload["embeddings"]["float"]
        payload = self.client.invoke(self.model, {
            "inputText": texts[0], "dimensions": self.dimension, "normalize": True}, timeout=self.timeout)
        return [payload["embedding"]]


class HostedReranker:
    """What any reranking service called over HTTPS has in common."""

    # Hosted rerankers give low absolute scores even to good passages, so keep
    # their order and let the answering model decide what is irrelevant.
    min_relevance = 0.0

    def score(self, question: str, passages: list[str]) -> list[float]:
        raise NotImplementedError

    def score_pairs(self, pairs: list[tuple[str, str]]) -> list[float]:
        """Score pairs whose questions may differ, with one request per question."""
        groups: dict[str, list[int]] = {}
        for index, (question, _) in enumerate(pairs):
            groups.setdefault(question, []).append(index)
        scores = [0.0] * len(pairs)
        for question, indexes in groups.items():
            found = self.score(question, [pairs[index][1] for index in indexes])
            for index, score in zip(indexes, found, strict=True):
                scores[index] = score
        return scores


class BedrockReranker(HostedReranker):
    """Cohere Rerank 3.5 or Amazon Rerank 1.0."""

    def __init__(self, client: BedrockClient, model: str, *, timeout: float = 60.0) -> None:
        self.client = client
        self.model = model
        self.timeout = timeout

    def identity(self) -> dict[str, object]:
        return {"provider": "bedrock", "region": self.client.region, "model": self.model}

    def readiness(self) -> AdapterStatus:
        return AdapterStatus("bedrock-reranker", bool(self.client.api_key),
                             "configured" if self.client.api_key else "credential missing")

    def score(self, question: str, passages: list[str]) -> list[float]:
        if not passages:
            return []
        body: dict[str, Any] = {"query": question, "documents": passages, "top_n": len(passages)}
        if "cohere." in self.model:
            body["api_version"] = 2
        try:
            results = self.client.invoke(self.model, body, timeout=self.timeout)["results"]
            scores = {int(item["index"]): float(item["relevance_score"]) for item in results}
            if set(scores) != set(range(len(passages))) or not all(map(math.isfinite, scores.values())):
                raise ValueError("Incomplete ranking")
        except HttpClientError as exc:
            raise DependencyUnavailableError("Bedrock reranking is unavailable") from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise DependencyUnavailableError("Bedrock returned an invalid ranking") from exc
        return [scores[index] for index in range(len(passages))]


class NoReranker:
    """Keep the fused keyword and vector order when no reranking model is set up."""

    min_relevance = 0.0

    def identity(self) -> dict[str, object]:
        return {"provider": "none"}

    def readiness(self) -> AdapterStatus:
        return AdapterStatus("reranker", True, "off")

    def score(self, question: str, passages: list[str]) -> list[float]:
        return [1.0 / (position + 1) for position in range(len(passages))]

    def score_pairs(self, pairs: list[tuple[str, str]]) -> list[float]:
        return [1.0 / (position + 1) for position in range(len(pairs))]
