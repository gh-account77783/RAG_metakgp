"""Use a GraphMind server from Python: upload documents and get answers with checked sources.

    from graphmind_client import GraphMind

    rag = GraphMind.from_file("app.json")       # what `apps create` printed
    rag.upload("contract.pdf")
    answer = rag.ask("When does the contract end?")
    for sentence in answer.sentences:
        print(sentence.support, sentence.text, [source.locator for source in sentence.sources])
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import threading
import time
from typing import Any

import httpx

__all__ = ["Answer", "Citation", "Collection", "Document", "GraphMind", "GraphMindError", "Sentence"]
__version__ = "0.1.0"

_BUSY = {429, 503}


class GraphMindError(Exception):
    """A request failed. ``status`` is the HTTP status, or 0 when no reply explains it."""

    def __init__(self, message: str, *, status: int = 0, code: str = "unavailable") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class Collection:
    id: str
    name: str


@dataclass(frozen=True)
class Document:
    id: str
    name: str
    status: str  # "processing", "ready" or "failed"
    collection_id: str
    version_id: str | None = None
    error_code: str | None = None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class Citation:
    """The exact place in one version of a document that a sentence rests on."""

    id: str
    document_id: str
    version_id: str
    document: str
    locator: str  # For example "page 4"
    excerpt: str = field(repr=False)


@dataclass(frozen=True)
class Sentence:
    text: str
    support: str  # "supported", "unsupported" or "unchecked"
    sources: tuple[Citation, ...]

    @property
    def supported(self) -> bool:
        return self.support == "supported"


@dataclass(frozen=True)
class Answer:
    text: str
    found: bool  # False when the documents do not contain an answer
    sentences: tuple[Sentence, ...]
    sources: tuple[Citation, ...]
    request_id: str
    raw: dict[str, Any] = field(repr=False)

    @property
    def fully_supported(self) -> bool:
        return self.found and bool(self.sentences) and all(item.supported for item in self.sentences)


@dataclass(frozen=True)
class Passage:
    document_id: str
    version_id: str
    name: str
    locator: str
    text: str
    score: float


class GraphMind:
    """A connection for one app. Safe to share between threads."""

    def __init__(self, url: str, client_id: str, client_secret: str, token_url: str, *,
                 timeout: float = 300.0, retries: int = 3, transport: httpx.BaseTransport | None = None) -> None:
        for address in (url, token_url):
            parts = httpx.URL(address)
            if parts.scheme != "https" and parts.host not in {"localhost", "127.0.0.1", "::1"}:
                raise ValueError("Use an https address; plain http is only for this computer")
        self.url = url.rstrip("/")
        self._token_url = token_url
        self._credentials = {"client_id": client_id, "client_secret": client_secret}
        self._retries = retries
        self._token, self._expires = "", 0.0
        self._lock = threading.Lock()
        self._http = httpx.Client(timeout=timeout, transport=transport)

    @classmethod
    def from_file(cls, path: str | os.PathLike[str], **options: Any) -> GraphMind:
        """Read the private file made by ``apps create``."""
        values = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        return cls(values["api_url"], values["client_id"], values["client_secret"], values["token_url"], **options)

    @classmethod
    def from_env(cls, **options: Any) -> GraphMind:
        """Read GRAPHMIND_URL, GRAPHMIND_CLIENT_ID, GRAPHMIND_CLIENT_SECRET and GRAPHMIND_TOKEN_URL."""
        return cls(*(os.environ[f"GRAPHMIND_{name}"] for name in ("URL", "CLIENT_ID", "CLIENT_SECRET", "TOKEN_URL")),
                   **options)

    def __repr__(self) -> str:
        return f"GraphMind(url={self.url!r}, client_id={self._credentials['client_id']!r})"

    def __enter__(self) -> GraphMind:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    # Asking -----------------------------------------------------------------

    def ask(self, question: str, *, collections: Iterable[str] | None = None, documents: Iterable[str] = (),
            remove_unsupported: bool = False, use_graph: bool = True) -> Answer:
        """Answer from your documents, optionally only from some of them (by id).

        ``use_graph=False`` leaves out passages found through connected facts.
        """
        body: dict[str, Any] = {"question": question, "document_ids": list(documents),
                                "unsupported": "remove" if remove_unsupported else "label", "use_graph": use_graph}
        if collections is not None:
            body["collection_ids"] = list(collections)
        raw = self._call("POST", "/answer", json=body)
        sources = {item["citation_id"]: Citation(item["citation_id"], item["document_id"], item["version_id"],
                                                 item["display_name"], item["locator"], item["excerpt"])
                   for item in raw["citations"]}
        sentences = tuple(Sentence(item["text"], item["support"],
                                   tuple(sources[name] for name in item["citation_ids"] if name in sources))
                          for item in raw["sentences"])
        return Answer(raw["answer"], raw["outcome"] == "answer", sentences, tuple(sources.values()),
                      raw["request_id"], raw)

    def search(self, question: str, *, collections: Iterable[str] | None = None, documents: Iterable[str] = (),
               limit: int = 10, use_graph: bool = True) -> list[Passage]:
        """The passages an answer would come from, best first, for your own model to use."""
        body: dict[str, Any] = {"question": question, "document_ids": list(documents), "limit": limit,
                                "use_graph": use_graph}
        if collections is not None:
            body["collection_ids"] = list(collections)
        return [Passage(item["document_id"], item["version_id"], item["display_name"], item["locator"],
                        item["text"], item["score"]) for item in self._call("POST", "/search", json=body)["passages"]]

    def verify(self, sentences: Iterable[str | tuple[str, Iterable[str]]], sources: dict[str, str], *,
               question: str = "") -> list[tuple[str, str]]:
        """Check sentences written anywhere against sources you give (id to text).

        A sentence may name the ids of its sources as (text, ids); otherwise all are used.
        Returns (sentence, "supported" | "unsupported" | "unchecked") for each.
        """
        given = [{"text": item} if isinstance(item, str) else {"text": item[0], "source_ids": list(item[1])}
                 for item in sentences]
        reply = self._call("POST", "/verify", json={"question": question, "sentences": given, "sources": [
            {"source_id": key, "text": text} for key, text in sources.items()]})
        return [(item["text"], item["support"]) for item in reply["sentences"]]

    # Documents ----------------------------------------------------------------

    def upload(self, file: str | os.PathLike[str] | bytes, name: str | None = None, *,
               collection: str | None = None, wait: bool = True, timeout: float = 600.0) -> Document:
        """Add a PDF, Word, text, Markdown or CSV file. The same name in a collection replaces it.

        Waits until it can be searched, unless ``wait`` is false.
        """
        if isinstance(file, bytes):
            if not name:
                raise ValueError("Give a name, such as report.pdf, when uploading bytes")
            content = file
        else:
            content, name = Path(file).read_bytes(), name or Path(file).name
        reply = self._call("POST", "/documents", files={"file": (name, content)},
                           data={"collection_id": collection} if collection else None)
        document = self._document(reply["document"], reply["warnings"])
        if not wait:
            return document
        self._wait(reply["job"]["job_id"], timeout, f"{name} could not be processed")
        return self._document(self._call("GET", f"/documents/{document.id}"), reply["warnings"])

    def documents(self, *, collection: str | None = None) -> list[Document]:
        reply = self._call("GET", "/documents", params={"collection_id": collection} if collection else None)
        return [self._document(item) for item in reply["documents"]]

    def document(self, document_id: str) -> Document:
        return self._document(self._call("GET", f"/documents/{document_id}"))

    def delete(self, document_id: str, *, wait: bool = True, timeout: float = 600.0) -> None:
        """Hide a document at once and erase its text. Waits for the erasure unless ``wait`` is false."""
        job = self._call("DELETE", f"/documents/{document_id}")
        if wait:
            self._wait(job["job_id"], timeout, "The document is hidden but could not be erased")

    # Collections ----------------------------------------------------------------

    def collections(self) -> list[Collection]:
        return [Collection(item["collection_id"], item["name"])
                for item in self._call("GET", "/collections")["collections"]]

    def create_collection(self, name: str) -> Collection:
        reply = self._call("POST", "/collections", json={"name": name})
        return Collection(reply["collection_id"], reply["name"])

    # Plumbing ----------------------------------------------------------------

    @staticmethod
    def _document(item: dict[str, Any], warnings: Iterable[str] = ()) -> Document:
        return Document(item["document_id"], item["name"], item["status"], item["collection_id"],
                        item.get("version_id"), item.get("error_code"), tuple(warnings))

    def _wait(self, job_id: str, timeout: float, failure: str) -> None:
        deadline = time.monotonic() + timeout
        while True:
            job = self._call("GET", f"/jobs/{job_id}")
            if job["status"] == "succeeded":
                return
            if job["status"] == "failed":
                raise GraphMindError(f"{failure}: {job['error_code']}", code=job["error_code"] or "failed")
            if time.monotonic() >= deadline:
                raise GraphMindError(f"{failure} within {timeout:g} seconds", code="timeout")
            time.sleep(0.5)

    def _access_token(self, *, renew: bool = False) -> str:
        with self._lock:
            if renew or time.monotonic() >= self._expires:
                reply = self._send("POST", self._token_url,
                                   data={"grant_type": "client_credentials", **self._credentials})
                if reply.status_code in {400, 401}:
                    raise GraphMindError("The app's id or secret was refused; it may be disabled",
                                         status=401, code="sign_in_refused")
                if reply.status_code != 200:
                    raise GraphMindError("Sign-in is unavailable", status=reply.status_code)
                values = reply.json()
                self._token = values["access_token"]
                self._expires = time.monotonic() + max(0, int(values.get("expires_in", 60)) - 15)
            return self._token

    def _send(self, method: str, url: str, **options: Any) -> httpx.Response:
        try:
            return self._http.request(method, url, **options)
        except httpx.TimeoutException as exc:
            raise GraphMindError(f"{url} did not reply in time", code="timeout") from exc
        except httpx.HTTPError as exc:
            raise GraphMindError(f"{url} could not be reached") from exc

    def _call(self, method: str, path: str, **options: Any) -> dict[str, Any]:
        token = self._access_token()
        renewed = False
        attempt = 0
        while True:
            reply = self._send(method, f"{self.url}/v1{path}", headers={"Authorization": f"Bearer {token}"}, **options)
            if reply.status_code == 401 and not renewed:
                token, renewed = self._access_token(renew=True), True
                continue
            # Every request can be repeated: an upload replaces itself, and a new
            # collection is only refused as busy before it is made.
            if reply.status_code in _BUSY and attempt < self._retries:
                attempt += 1
                wait = reply.headers.get("Retry-After", "")
                time.sleep(min(float(wait) if wait.isdecimal() else 2.0 * attempt, 30.0))
                continue
            break
        try:
            body = reply.json()
        except ValueError:
            body = {}
        if reply.is_success and isinstance(body, dict):
            return body
        problem = body.get("error", {}) if isinstance(body, dict) else {}
        if not isinstance(problem, dict):
            problem = {}
        raise GraphMindError(problem.get("message", f"The server replied {reply.status_code}"),
                             status=reply.status_code, code=problem.get("code", "unexpected_reply"))
