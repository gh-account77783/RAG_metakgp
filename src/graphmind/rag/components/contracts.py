"""Stable domain contracts shared by persistence and interfaces."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol


class VersionStatus(StrEnum):
    STAGED = "staged"
    INDEXING = "indexing"
    READY = "ready"
    FAILED = "failed"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class Outcome(StrEnum):
    ANSWER = "answer"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class Document:
    document_id: str
    collection_id: str
    display_name: str
    normalized_name: str
    media_type: str
    source_key: str
    created_at: str
    active_version_id: str | None = None
    deleted_at: str | None = None


@dataclass(frozen=True, slots=True)
class Version:
    version_id: str
    document_id: str
    content_hash: str
    extractor_fingerprint: str
    chunker_fingerprint: str
    embedding_fingerprint: str
    private_file_ref: str
    source_size: int
    expected_chunk_count: int
    chunk_digest: str
    status: VersionStatus
    created_at: str
    failure_code: str | None = None


@dataclass(frozen=True, slots=True)
class Chunk:
    chunk_id: str
    version_id: str
    document_id: str
    ordinal: int
    text: str
    locator: str
    start_offset: int
    end_offset: int
    reference_names: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Job:
    job_id: str
    idempotency_key: str
    operation: str
    document_id: str
    version_id: str
    status: JobStatus
    attempt_count: int
    available_at: str
    lease_owner: str | None = None
    lease_expires_at: str | None = None
    heartbeat_at: str | None = None
    progress: int = 0
    error_code: str | None = None
    payload_json: str = "{}"


@dataclass(frozen=True, slots=True)
class SearchHit:
    chunk_id: str
    score: float


@dataclass(frozen=True, slots=True)
class Evidence:
    citation_id: str
    document_id: str
    version_id: str
    display_name: str
    locator: str
    excerpt: str
    via: str
    score: float
    source_title: str = ""
    page_number: int | None = None
    image_base64: str = field(default="", repr=False, compare=False)
    # The facts that led here, for a passage only the connections between facts found.
    connections: tuple[dict[str, str], ...] = field(default=(), compare=False)

    def as_dict(self) -> dict[str, Any]:
        """Reader-safe metadata; image bytes remain inside the generation boundary."""
        return {"citation_id": self.citation_id, "document_id": self.document_id,
                "version_id": self.version_id, "display_name": self.display_name,
                "locator": self.locator, "excerpt": self.excerpt, "via": self.via, "score": self.score,
                **({"source_title": self.source_title} if self.source_title else {}),
                **({"page_number": self.page_number} if self.page_number is not None else {}),
                **({"connections": [dict(item) for item in self.connections]} if self.connections else {})}


class Support(StrEnum):
    """What the checker found about one sentence."""
    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    UNCHECKED = "unchecked"


@dataclass(frozen=True, slots=True)
class AnswerSentence:
    text: str
    citation_ids: tuple[str, ...] = ()
    support: Support = Support.UNCHECKED

    def as_dict(self) -> dict[str, Any]:
        return {"text": self.text, "citation_ids": list(self.citation_ids), "support": self.support.value}


@dataclass(frozen=True, slots=True)
class ProviderAnswer:
    outcome: Outcome
    answer: str
    citation_ids: tuple[str, ...] = ()
    sentences: tuple[AnswerSentence, ...] = ()
    searches: tuple[str, ...] = ()  # What to look for when the evidence was not enough.


@dataclass(frozen=True, slots=True)
class QueryResult:
    outcome: Outcome
    answer: str
    citations: tuple[Evidence, ...]
    request_id: str
    verification: dict[str, Any] = field(default_factory=dict)
    sentences: tuple[AnswerSentence, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "answer": self.answer,
            "sentences": [item.as_dict() for item in self.sentences],
            "citations": [item.as_dict() for item in self.citations],
            "request_id": self.request_id,
            "verification": dict(self.verification),
        }


@dataclass(frozen=True, slots=True)
class AdapterStatus:
    name: str
    available: bool
    detail: str



class EvidenceRetriever(Protocol):
    """Evidence boundary consumed by the shared answer pipeline."""

    def retrieve(self, query: str) -> list[Evidence]: ...


@dataclass(frozen=True, slots=True)
class QueryContext:
    """Reader selection only; identity and source eligibility remain shared."""
    engine_id: str = "graphmind"
    document_ids: tuple[str, ...] = ()
    # Collections the caller may read; None is the host operator only.
    collection_ids: frozenset[str] | None = None
    use_graph: bool = True  # False searches exactly as if no facts had been read.
    cancel_event: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        import re
        if not isinstance(self.engine_id, str) or self.engine_id != "graphmind":
            raise ValueError("Unknown RAG engine")
        if (not isinstance(self.document_ids, (tuple, list)) or len(self.document_ids) > 16
                or any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)
                       for value in self.document_ids)):
            raise ValueError("Invalid document selection")
        if self.collection_ids is not None and not isinstance(self.collection_ids, frozenset):
            raise ValueError("Invalid collection scope")
        object.__setattr__(self, "document_ids", tuple(dict.fromkeys(self.document_ids)))
