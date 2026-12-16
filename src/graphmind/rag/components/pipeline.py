"""Shared admission, answer generation and active-source validation."""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import replace
from itertools import chain, zip_longest
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ...errors import (
    EngineUnavailableError, GraphMindError, QueryCancelledError, QueryCapacityError, RetryableQueryError,
)
from ...locking import exclusive_file_lock
from ...metadata import MetadataStore
from ...providers import AnswerProvider
from ...sources import SourceService
from .checking import check_sentences
from .citations import citations_for_answer
from .contracts import (
    AnswerSentence, Evidence, EvidenceRetriever, Outcome, ProviderAnswer, QueryContext, QueryResult, Support,
)

NO_ANSWER = "I don't know based on the provided knowledge set."
MORE_LOOKS = 2  # How often the model may have what is missing looked for before it answers that it does not know.
MOST_NEW = 12  # Passages added by one look.


class AnswerService:
    def __init__(
        self,
        metadata: MetadataStore,
        retrieval: EvidenceRetriever,
        provider: AnswerProvider,
        *,
        max_concurrent_queries: int = 4,
        max_queued_queries: int = 8,
        queue_timeout: float = 1.0,
        sources: SourceService | None = None,
        check_answers: bool = True,
        checking: Callable[[], bool] = lambda: True,
        checker: Any = None,
        question_lock: Path | None = None,
    ) -> None:
        self.metadata = metadata
        self.check_answers = check_answers
        self.checking = checking  # An administrator's switch, read for every answer.
        self.checker = checker  # Without one, the answering model checks.
        self.question_lock = question_lock  # Held while answering, so that background reading waits.
        self.retrieval = retrieval
        self.provider = provider
        self.sources = sources or SourceService(metadata)
        self.queue_timeout = queue_timeout
        self.max_queued_queries = max_queued_queries
        self._capacity = threading.BoundedSemaphore(max_concurrent_queries)
        self._waiters = 0
        self._waiters_lock = threading.Lock()

    def checks_answers(self) -> bool:
        return self.check_answers and self.checking()

    def _judge(self, question: str):
        check = getattr(self.checker or self.provider, "check", None)
        return check and (lambda claims: check(claims, question))

    def _calls(self) -> int:
        return sum(int(getattr(model, "call_count", 0)) for model in (self.provider, self.checker))

    def _acquire_capacity(self) -> bool:
        if self._capacity.acquire(blocking=False):
            return True
        with self._waiters_lock:
            if self._waiters >= self.max_queued_queries:
                return False
            self._waiters += 1
        try:
            return self._capacity.acquire(timeout=self.queue_timeout)
        finally:
            with self._waiters_lock:
                self._waiters -= 1

    def _answer_with_evidence(
        self,
        question: str,
        evidence: Sequence[Evidence],
        request_id: str,
        started: float,
        provider_calls_before: int,
        cancel_event: threading.Event | None,
        remove_unsupported: bool = False,
        context: QueryContext | None = None,
    ) -> tuple[QueryResult, tuple[Evidence, ...]]:
        if cancel_event is not None and cancel_event.is_set():
            raise QueryCancelledError("Query was cancelled")
        if not evidence:
            return QueryResult(
                outcome=Outcome.INSUFFICIENT_EVIDENCE,
                answer=NO_ANSWER,
                citations=(),
                request_id=request_id,
                verification={
                    "citations_valid": True,
                    "evidence_count": 0,
                    "provider_calls": 0,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 3),
                },
            ), ()
        answer, evidence = self._look_until_answered(question, tuple(evidence), context, cancel_event)
        citations = citations_for_answer(answer, evidence)
        sentences = answer.sentences
        if not sentences and answer.outcome is Outcome.ANSWER:
            sentences = (AnswerSentence(answer.answer, answer.citation_ids),)
        judge = self._judge(question) if sentences and self.checks_answers() else None
        sentences, check = check_sentences(sentences, evidence, judge, question) if sentences else ((), "off")
        if cancel_event is not None and cancel_event.is_set():
            raise QueryCancelledError("Query was cancelled")
        outcome, text = answer.outcome, answer.answer
        unsupported = sum(item.support is Support.UNSUPPORTED for item in sentences)
        if remove_unsupported and unsupported:
            sentences = tuple(item for item in sentences if item.support is not Support.UNSUPPORTED)
            kept = {value for item in sentences for value in item.citation_ids}
            citations = tuple(item for item in citations if item.citation_id in kept)
            text = " ".join(item.text for item in sentences)
            if not sentences:
                outcome, text = Outcome.INSUFFICIENT_EVIDENCE, NO_ANSWER
        # All context can influence the answer, including passages not cited by
        # the provider. Recheck the complete input snapshot before delivery.
        self.sources.assert_current(item.version_id for item in evidence)
        provider_calls_after = self._calls()
        return QueryResult(
            outcome=outcome,
            answer=text,
            citations=citations,
            request_id=request_id,
            sentences=sentences,
            verification={
                "citations_valid": True,
                # "complete" means every sentence was judged; otherwise some are unchecked.
                "sentence_check": check,
                "unsupported_sentences": unsupported,
                "unsupported_removed": bool(remove_unsupported and unsupported),
                "evidence_count": len(evidence),
                "cited_count": len(citations),
                "provider_calls": max(0, provider_calls_after - provider_calls_before),
                "duration_ms": round((time.perf_counter() - started) * 1000, 3),
            },
        ), evidence

    def _look_until_answered(self, question: str, evidence: tuple[Evidence, ...], context: QueryContext | None,
                             cancel_event: threading.Event | None) -> tuple[ProviderAnswer, tuple[Evidence, ...]]:
        """Answer, and when the passages are not enough, look for what the model says is missing.

        The second step of a question is often a name that only the first passages
        give, so no search of the question itself can find it.
        """
        asked = {question}
        for look in range(MORE_LOOKS + 1):
            if cancel_event is not None and cancel_event.is_set():
                raise QueryCancelledError("Query was cancelled")
            self.sources.assert_current(item.version_id for item in evidence)
            answer = self.provider.answer(question, evidence)
            searches = [item for item in answer.searches if item not in asked]
            if answer.outcome is Outcome.ANSWER or look == MORE_LOOKS or not searches:
                break
            asked.update(searches)
            # The same search for the same reader, so nothing new becomes readable this way.
            found = [self._retrieve(item, context, cancel_event) for item in searches]
            known = {item.citation_id for item in evidence}
            new = {item.citation_id: item for item in chain(*zip_longest(*found))
                   if item is not None and item.citation_id not in known}
            if not new:
                break
            # Side by side, so that a long text cut short loses the weakest of both.
            evidence = tuple(item for item in chain(*zip_longest(evidence, list(new.values())[:MOST_NEW])) if item is not None)
        if cancel_event is not None and cancel_event.is_set():
            raise QueryCancelledError("Query was cancelled")
        return answer, evidence

    def _select(self, question: str, context: QueryContext | None,
                cancel_event: threading.Event | None = None) -> list[Evidence]:
        if context is None:
            return self.retrieval.retrieve(question)
        scoped = getattr(self.retrieval, "retrieve_scoped", None)
        if scoped is not None:
            if cancel_event is not None:
                context = replace(context, cancel_event=cancel_event)
            return scoped(question, context)
        if (context.engine_id != "graphmind" or context.document_ids
                or context.collection_ids is not None):
            raise EngineUnavailableError("This reader selection is not available")
        return self.retrieval.retrieve(question)

    def _retrieve(self, question: str, context: QueryContext | None,
                  cancel_event: threading.Event | None = None) -> list[Evidence]:
        evidence = self._select(question, context, cancel_event)
        if context is not None:
            # Engines already filter. Check again before any passage reaches a model.
            self.sources.assert_readable((item.version_id for item in evidence), context.collection_ids)
        return evidence

    def search(self, question: str, *, cancel_event: threading.Event | None = None,
               context: QueryContext | None = None) -> list[Evidence]:
        """Share answer admission limits with client-side synthesis searches."""
        if cancel_event is not None and cancel_event.is_set():
            raise QueryCancelledError("Query was cancelled")
        if not self._acquire_capacity():
            raise QueryCapacityError("Query capacity is full")
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise QueryCancelledError("Query was cancelled")
            evidence = self._retrieve(question, context, cancel_event)
            if cancel_event is not None and cancel_event.is_set():
                raise QueryCancelledError("Query was cancelled")
            self.sources.assert_current(item.version_id for item in evidence)
            return evidence
        finally:
            self._capacity.release()

    def verify(self, sentences: Sequence[AnswerSentence], evidence: Sequence[Evidence],
               question: str = "") -> tuple[tuple[AnswerSentence, ...], bool]:
        """Check sentences written anywhere against the passages given. True when every one was checked."""
        if not self._acquire_capacity():
            raise QueryCapacityError("Query capacity is full")
        try:
            # Asked for outright, so it happens even when answers are not checked.
            labelled, check = check_sentences(sentences, evidence, self._judge(question), question)
            return labelled, check == "complete"
        finally:
            self._capacity.release()

    def query_with_evidence(self, question: str, **options: Any) -> tuple[QueryResult, tuple[Evidence, ...]]:
        if self.question_lock is None:
            return self._query_with_evidence(question, **options)
        with exclusive_file_lock(self.question_lock, wait=0.2):  # Another question may hold it already.
            return self._query_with_evidence(question, **options)

    def _query_with_evidence(
        self, question: str, *, cancel_event: threading.Event | None = None,
        context: QueryContext | None = None, remove_unsupported: bool = False,
    ) -> tuple[QueryResult, tuple[Evidence, ...]]:
        request_id = str(uuid.uuid4())
        started = time.perf_counter()
        if cancel_event is not None and cancel_event.is_set():
            error = QueryCancelledError("Query was cancelled")
            return (
                QueryResult(
                    outcome=Outcome.ERROR,
                    answer="The query was cancelled.",
                    citations=(),
                    request_id=request_id,
                    verification={
                        "citations_valid": False,
                        "error_code": error.code,
                        "provider_calls": 0,
                        "duration_ms": round((time.perf_counter() - started) * 1000, 3),
                    },
                ),
                (),
            )
        acquired = self._acquire_capacity()
        if not acquired:
            error = QueryCapacityError("Query capacity is full")
            return (
                QueryResult(
                    outcome=Outcome.ERROR,
                    answer="A required service is unavailable.",
                    citations=(),
                    request_id=request_id,
                    verification={
                        "citations_valid": False,
                        "error_code": error.code,
                        "provider_calls": 0,
                        "duration_ms": round((time.perf_counter() - started) * 1000, 3),
                    },
                ),
                (),
            )
        evidence: tuple[Evidence, ...] = ()
        provider_calls_before = self._calls()
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise QueryCancelledError("Query was cancelled")
            evidence = tuple(self._retrieve(question, context, cancel_event))
            result, evidence = self._answer_with_evidence(
                question,
                evidence,
                request_id,
                started,
                provider_calls_before,
                cancel_event,
                remove_unsupported,
                context,
            )
            return result, evidence
        except RetryableQueryError:
            raise
        except GraphMindError as exc:
            provider_calls_after = self._calls()
            return (
                QueryResult(
                    outcome=Outcome.ERROR,
                    answer=(
                        "The query was cancelled."
                        if isinstance(exc, QueryCancelledError)
                        else "A required service is unavailable."
                    ),
                    citations=(),
                    request_id=request_id,
                    verification={
                        "citations_valid": False,
                        "error_code": exc.code,
                        "provider_calls": max(
                            0, provider_calls_after - provider_calls_before
                        ),
                        "duration_ms": round((time.perf_counter() - started) * 1000, 3),
                    },
                ),
                evidence,
            )
        finally:
            self._capacity.release()

    def query(
        self, question: str, *, cancel_event: threading.Event | None = None,
        context: QueryContext | None = None, remove_unsupported: bool = False,
    ) -> QueryResult:
        result, _ = self.query_with_evidence(question, cancel_event=cancel_event, context=context,
                                             remove_unsupported=remove_unsupported)
        return result


class LegacyReasonAdapter:
    """Preserve the legacy reason(query) facade while the public adapters migrate."""

    def __init__(self, answer_service: AnswerService) -> None:
        self.answer_service = answer_service

    def reason(self, query: str) -> dict[str, object]:
        result = self.answer_service.query(query)
        return {
            "answer": result.answer,
            "path": [item.display_name for item in result.citations],
            "knowledge": "\n\n".join(item.excerpt for item in result.citations),
            "verification": {
                **result.verification,
                "outcome": result.outcome.value,
                "request_id": result.request_id,
                "citations": [item.citation_id for item in result.citations],
            },
        }
