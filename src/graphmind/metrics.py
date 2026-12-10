"""Operating figures for Prometheus. Served on this computer only, and without anyone's data."""
from __future__ import annotations

from collections import Counter as Tally
from collections.abc import Callable
import logging
from typing import Any

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest, start_http_server
from prometheus_client.core import GaugeMetricFamily

from .access import HOST_ACCESS
from .rag.components.contracts import Support

log = logging.getLogger(__name__)
STATUSES = ("ready", "processing", "failed")


class _Documents:
    """Counted when asked, so the figure is never stale."""

    def __init__(self, library: Any) -> None:
        self.library = library

    def describe(self):
        return []

    def collect(self):
        try:
            counts = Tally(item["status"] for item in self.library.documents(HOST_ACCESS))
        except Exception as exc:  # A figure must never take the others down.
            log.warning("Documents could not be counted (%s)", type(exc).__name__)
            return
        family = GaugeMetricFamily("graphmind_documents", "Documents by status", labels=["status"])
        for status in STATUSES:
            family.add_metric([status], counts[status])
        yield family


class Metrics:
    def __init__(self, library: Any = None) -> None:
        self.registry = registry = CollectorRegistry()
        self.requests = Counter("graphmind_requests", "Requests by route and result",
                                ["route", "method", "status"], registry=registry)
        self.answers = Counter("graphmind_answers", "Questions by result", ["outcome"], registry=registry)
        self.remembered = Counter("graphmind_answers_remembered", "Questions answered from memory", registry=registry)
        self.seconds = Histogram("graphmind_answer_seconds", "Time to answer a new question", registry=registry,
                                 buckets=(1, 2, 5, 10, 20, 30, 45, 60, 90, 120, 180, 300))
        self.sentences = Counter("graphmind_sentences", "Answer sentences by check result", ["support"],
                                 registry=registry)
        # Start at zero, so that a chart does not miss the first one after a restart.
        for outcome in ("answer", "insufficient_evidence", "error"):
            self.answers.labels(outcome)
        for support in Support:
            self.sentences.labels(support.value)
        if library is not None:
            registry.register(_Documents(library))

    def answered(self, result: dict[str, Any], seconds: float) -> None:
        self.answers.labels(result["outcome"]).inc()
        self.seconds.observe(seconds)
        for sentence in result["sentences"]:
            self.sentences.labels(sentence["support"]).inc()

    def remembered_answer(self, result: dict[str, Any]) -> None:
        self.answers.labels(result["outcome"]).inc()
        self.remembered.inc()

    def failed(self) -> None:
        self.answers.labels("error").inc()

    def text(self) -> str:
        return generate_latest(self.registry).decode()

    def serve(self, port: int) -> Callable[[], None]:
        """Answer Prometheus on this computer; returns a function that stops."""
        server, thread = start_http_server(port, "127.0.0.1", self.registry)

        def stop() -> None:
            server.shutdown()
            server.server_close()
            thread.join()
        return stop
