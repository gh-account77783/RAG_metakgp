"""REST API for programs, under /v1. Shares sign-in and reading rules with the web and MCP."""
from __future__ import annotations

import asyncio
import uuid
from typing import Any, Literal

from fastapi import Depends, FastAPI, File, Form, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException

from .access import Access, access_for
from .config import Settings
from .errors import (
    AuthorizationDeniedError, CollectionNotFoundError, GraphMindError, IdentityError,
    JobNotFoundError,
)
from .identity import IdentityAuthority, IdentityPrincipal
from .library import DocumentLibrary, job_view
from .reader import ReaderService
from .shared_state import RateLimit

API_PREFIX = "/v1"
DEFAULT_COLLECTION = "default"
PUBLIC_PATHS = {API_PREFIX + "/openapi.json"}
MAX_JSON_BYTES = 64 * 1024
UPLOAD_OVERHEAD_BYTES = 64 * 1024  # Multipart framing around the file itself.

# Anything not listed is a temporary failure of a service behind the API.
_STATUS = {
    "authorization_denied": 403,
    "document_not_found": 404, "collection_not_found": 404, "job_not_found": 404,
    "collection_conflict": 409, "document_busy": 409, "retryable_query_error": 409, "query_cancelled": 409,
    "document_too_large": 413,
    "unsupported_file": 415,
    "invalid_path": 422, "empty_document": 422, "document_encoding_error": 422, "document_parse_error": 422,
    "encrypted_document": 422, "ocr_required": 422, "parser_limit": 422, "parser_timeout": 422,
    "invalid_request": 422, "query_budget_exceeded": 422,
    "rate_limited": 429,
    "invalid_provider_response": 502, "invalid_embedding_response": 502,
    "provider_timeout": 504,
}
# Only these messages are written for callers; others may describe the installation.
_SAFE_MESSAGES = {
    "authorization_denied", "document_not_found", "collection_not_found", "job_not_found", "collection_conflict",
    "document_too_large", "unsupported_file", "invalid_path", "empty_document", "document_encoding_error",
    "encrypted_document", "ocr_required", "parser_limit", "parser_timeout", "rate_limited",
}


def error(status: int, code: str, message: str, *, wait: int = 5, **extra: Any) -> JSONResponse:
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    if status in {429, 503}:
        headers["Retry-After"] = str(wait)
    return JSONResponse({"error": {"code": code, "message": message, **extra}}, status_code=status, headers=headers)


def problem(exc: GraphMindError) -> tuple[int, str]:
    """The status and message a caller may see. Nothing about the installation."""
    status = _STATUS.get(exc.code, 503)
    return status, str(exc) if exc.code in _SAFE_MESSAGES else (
        "The request was rejected" if status < 500 else "A required service is unavailable; retry")


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Problem(BaseModel):
    code: str = Field(description="Stable name for the problem, safe to test for.")
    message: str
    fields: list[str] = Field([], description="Which inputs were wrong, for invalid_request.")


class ErrorReply(BaseModel):
    error: Problem


# Documented for every call. The boundary below is what enforces sign-in.
_ERRORS: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorReply, "description": "Not readable"},
    401: {"model": ErrorReply, "description": "No valid access token"},
    403: {"model": ErrorReply, "description": "Not allowed"},
    404: {"model": ErrorReply, "description": "Missing, or not yours"},
    409: {"model": ErrorReply, "description": "Busy or changed; try again"},
    413: {"model": ErrorReply, "description": "Too large"},
    415: {"model": ErrorReply, "description": "Unsupported file type"},
    422: {"model": ErrorReply, "description": "Not valid"},
    429: {"model": ErrorReply, "description": "Too many requests; wait and try again"},
    502: {"model": ErrorReply, "description": "A service behind the API replied badly; try again"},
    503: {"model": ErrorReply, "description": "A service behind the API is unavailable; try again"},
    504: {"model": ErrorReply, "description": "A service behind the API was too slow; try again"},
}


class NewCollection(Model):
    name: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9 ._-]*$")


class Collection(Model):
    collection_id: str
    name: str
    created_at: str


class Collections(Model):
    collections: list[Collection]


class Job(Model):
    job_id: str
    document_id: str
    operation: Literal["import", "delete"]
    status: Literal["queued", "running", "succeeded", "failed"]
    progress: int
    error_code: str | None = None


class Document(Model):
    document_id: str
    collection_id: str
    name: str
    media_type: str
    created_at: str
    status: Literal["processing", "ready", "failed"]
    version_id: str | None = Field(None, description="The version answers use now, if any.")
    error_code: str | None = None


class Documents(Model):
    documents: list[Document]


class Upload(Model):
    document: Document
    job: Job
    warnings: list[str] = []


class Question(Model):
    question: str = Field(min_length=1, max_length=2000)
    collection_ids: list[str] | None = Field(None, max_length=100, description="Search only these collections.")
    document_ids: list[str] = Field([], max_length=16, description="Search only these documents.")
    unsupported: Literal["label", "remove"] = Field(
        "label", description="Keep unsupported sentences with a label, or remove them.")
    use_graph: bool = Field(True, strict=True, description="Also search through connected facts, if any were read.")


class SearchRequest(Model):
    question: str = Field(min_length=1, max_length=2000)
    collection_ids: list[str] | None = Field(None, max_length=100, description="Search only these collections.")
    document_ids: list[str] = Field([], max_length=16, description="Search only these documents.")
    limit: int = Field(10, ge=1, le=20, strict=True, description="How many passages, best first.")
    use_graph: bool = Field(True, strict=True, description="Also search through connected facts, if any were read.")


class Passage(BaseModel):
    document_id: str
    version_id: str
    display_name: str
    locator: str
    text: str
    score: float
    connections: list["Connection"] = Field([], description="For a passage found only through connected facts.")


class Passages(BaseModel):
    passages: list[Passage]


class GivenSource(Model):
    source_id: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=8000)
    title: str = Field("", max_length=200)


class GivenSentence(Model):
    text: str = Field(min_length=1, max_length=2000)
    source_ids: list[str] = Field([], max_length=20, description="Empty means every source given.")


class VerifyRequest(Model):
    question: str = Field("", max_length=2000, description="Explains the sentences; never used as a source.")
    sentences: list[GivenSentence] = Field(min_length=1, max_length=30)
    sources: list[GivenSource] = Field(min_length=1, max_length=20)


class CheckedSentence(BaseModel):
    text: str
    source_ids: list[str]
    support: Literal["supported", "unsupported", "unchecked"]


class Verification(BaseModel):
    sentences: list[CheckedSentence]
    check: Literal["complete", "incomplete"] = Field(description="incomplete: some sentences could not be checked.")


class Sentence(Model):
    text: str
    citation_ids: list[str]
    support: Literal["supported", "unsupported", "unchecked"]


class Connection(BaseModel):
    subject: str
    relation: str
    object: str
    document_id: str
    version_id: str
    display_name: str


class Citation(BaseModel):
    citation_id: str
    document_id: str
    version_id: str
    display_name: str
    locator: str
    excerpt: str
    connections: list[Connection] = Field(
        [], description="For a source only the connections between facts found: the facts that led to it.")


class Answer(BaseModel):
    outcome: Literal["answer", "insufficient_evidence"]
    answer: str
    sentences: list[Sentence]
    citations: list[Citation]
    request_id: str
    verification: dict[str, Any]


class Caller(Model):
    kind: Literal["app", "person"]
    client_id: str
    can_upload: bool


class _TooLarge(Exception):
    pass


class ApiBoundary:
    """Runs before any route and before a request body is read, so no route can skip it.

    Every call needs a valid access token. The token is checked again when the
    response is ready, so access removed while an answer was being written
    withholds that answer. Bodies are bounded while they stream in.
    """

    def __init__(self, app: Any, authority: IdentityAuthority, settings: Settings, limit: RateLimit) -> None:
        self.app, self.authority, self.settings, self.limit = app, authority, settings, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in PUBLIC_PATHS:
            return await self.app(scope, receive, send)
        headers = {key.lower(): value.decode("latin-1") for key, value in scope["headers"]}
        scheme, _, token = headers.get(b"authorization", "").partition(" ")
        try:
            principal = await self.authority.verify_token(token) if scheme.casefold() == "bearer" else None
        except IdentityError:
            return await error(503, "identity_unavailable", "Sign-in is temporarily unavailable")(scope, receive, send)
        if principal is None:
            return await error(401, "authentication_required", "A valid access token is required")(scope, receive, send)
        wait = await asyncio.to_thread(self.limit.wait, principal.subject)
        if wait:
            return await error(429, "rate_limited", "Too many requests; try again soon", wait=wait)(scope, receive, send)
        scope.setdefault("state", {})["principal"] = principal

        uploading = scope["method"] == "POST" and scope["path"] == API_PREFIX + "/documents"
        limit = self.settings.max_file_bytes + UPLOAD_OVERHEAD_BYTES if uploading else MAX_JSON_BYTES
        too_large = error(413, "document_too_large" if uploading else "invalid_request", "The request is too large")
        declared = headers.get(b"content-length", "")
        if declared and (not declared.isdecimal() or int(declared) > limit):
            return await too_large(scope, receive, send)
        received, refused = 0, False

        async def bounded_receive():
            nonlocal received, refused
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:
                refused = True
                raise _TooLarge
            return message

        started = False
        replacement: JSONResponse | None = None

        async def checked_send(message):
            nonlocal started, replacement
            if refused:
                return  # Discard whatever the framework says about the aborted body.
            if message["type"] == "http.response.start":
                started = True
                replacement = await self._recheck(token, principal)
                if replacement is not None:
                    return await replacement(scope, receive, send)
                message["headers"] = [*message.get("headers", ()), (b"cache-control", b"no-store"),
                                      (b"x-content-type-options", b"nosniff")]
            if replacement is None:
                await send(message)

        try:
            await self.app(scope, bounded_receive, checked_send)
        except _TooLarge:
            pass
        if refused and not started:
            await too_large(scope, receive, send)

    async def _recheck(self, token: str, before: IdentityPrincipal) -> JSONResponse | None:
        try:
            now = await self.authority.verify_token(token)
        except IdentityError:
            return error(503, "identity_unavailable", "Sign-in is temporarily unavailable")
        if now is None or (now.subject, now.client_id, now.kind, now.role, set(now.scopes)) != (
                before.subject, before.client_id, before.kind, before.role, set(before.scopes)):
            return error(401, "authorization_revoked", "Access ended during this request")
        return None


def create_api(settings: Settings, library: DocumentLibrary, reader: ReaderService, authority: IdentityAuthority,
               run: Any, limit: RateLimit) -> ApiBoundary:
    """Build the API. ``run`` executes blocking work within the server's capacity."""
    metadata = library.metadata
    api = FastAPI(title="GraphMind", version="1", docs_url=None, redoc_url=None, responses=_ERRORS,
                  dependencies=[Depends(HTTPBearer(auto_error=False, description="An app's access token"))],
                  description="Upload documents and get answers with exact sources and a check on every sentence.")

    @api.exception_handler(GraphMindError)
    async def known_error(_: Request, exc: GraphMindError):
        status, message = problem(exc)
        return error(status, exc.code, message)

    @api.exception_handler(RequestValidationError)
    async def invalid_input(_: Request, exc: RequestValidationError):
        fields = [".".join(str(part) for part in item["loc"] if part != "body") for item in exc.errors()]
        return error(422, "invalid_request", "The request is not valid", fields=sorted(set(filter(None, fields))))

    @api.exception_handler(ValueError)
    async def invalid_value(_: Request, exc: ValueError):
        return error(422, "invalid_request", "The request is not valid")

    @api.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException):
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "invalid_request")
        response = error(exc.status_code, code, "The request could not be handled")
        if "Allow" in (exc.headers or {}):
            response.headers["Allow"] = exc.headers["Allow"]
        return response

    def caller(request: Request) -> tuple[IdentityPrincipal, Access]:
        principal = request.state.principal
        return principal, access_for(principal, metadata, write_scope=settings.identity_write_scope)

    def narrowed(access: Access, collection_ids: list[str] | None) -> Access:
        if collection_ids is None:
            return access
        wanted = frozenset(collection_ids)
        if any(not access.can_read(item) or not metadata.collection_exists(item) for item in wanted):
            raise CollectionNotFoundError("Collection is unavailable")
        return Access(wanted)

    def upload_target(principal: IdentityPrincipal, access: Access, collection_id: str | None) -> str:
        if collection_id:
            return library.check_target(collection_id, access)
        if principal.kind != "app" or settings.identity_write_scope not in principal.scopes:
            raise AuthorizationDeniedError("Name a collection this account can add documents to")
        return metadata.ensure_collection(principal.subject, DEFAULT_COLLECTION)

    @api.get("/me", response_model=Caller, summary="Who this token belongs to")
    async def me(request: Request):
        principal, access = caller(request)
        return Caller(kind=principal.kind, client_id=principal.client_id,
                      can_upload=principal.kind == "app" and settings.identity_write_scope in principal.scopes
                      or access.writable is None)

    @api.get("/collections", response_model=Collections, summary="List your collections")
    async def list_collections(request: Request):
        _, access = caller(request)
        return Collections(collections=[Collection(**item) for item in metadata.visible_collections(access.readable)])

    @api.post("/collections", response_model=Collection, status_code=201, summary="Create a collection")
    async def create_collection(request: Request, body: NewCollection):
        principal, _ = caller(request)
        if principal.kind != "app" or settings.identity_write_scope not in principal.scopes:
            raise AuthorizationDeniedError("Only an app can create a collection")
        collection_id = str(uuid.uuid4())
        metadata.register_collection(collection_id, principal.subject, body.name)
        return next(Collection(**item) for item in metadata.collections(principal.subject)
                    if item["collection_id"] == collection_id)

    @api.post("/documents", response_model=Upload, status_code=202, summary="Upload a document")
    async def upload(request: Request, file: UploadFile = File(), collection_id: str | None = Form(None)):
        """PDF, Word, text, Markdown or CSV. Uploading a name that exists in the collection replaces it."""
        principal, access = caller(request)
        target = upload_target(principal, access, collection_id)
        with library.upload_slot():
            return await run(library.add, await file.read(), file.filename or "", target)

    @api.get("/documents", response_model=Documents, summary="List documents")
    async def list_documents(request: Request, collection_id: str | None = None):
        _, access = caller(request)
        if collection_id is not None and not access.can_read(collection_id):
            raise CollectionNotFoundError("Collection is unavailable")
        return {"documents": library.documents(access, collection_id)}

    @api.get("/documents/{document_id}", response_model=Document, summary="Get one document")
    async def get_document(request: Request, document_id: str):
        _, access = caller(request)
        return library.view(document_id, access)

    @api.delete("/documents/{document_id}", response_model=Job, status_code=202, summary="Delete a document")
    async def delete_document(request: Request, document_id: str):
        """Hides the document at once; its text and files are erased by the returned job."""
        _, access = caller(request)
        library.check_removable(document_id, access)
        return await run(library.remove, document_id)

    @api.get("/jobs/{job_id}", response_model=Job, summary="Check an upload or deletion")
    async def get_job(request: Request, job_id: str):
        _, access = caller(request)
        job = metadata.job(job_id)
        document = metadata.document(job.document_id) if job is not None else None
        # A deleted document is gone, but its owner may still follow the deletion.
        if job is None or document is None or not access.can_read(document.collection_id):
            raise JobNotFoundError("Job is unavailable")
        return job_view(job)

    @api.post("/answer", response_model=Answer, summary="Ask a question")
    async def answer(request: Request, body: Question):
        """Answers only from your documents. Each sentence says which sources support it."""
        _, access = caller(request)
        access = narrowed(access, body.collection_ids)
        result = await run(reader.ask, body.question, request=request, access=access,
                           document_ids=tuple(body.document_ids), remove_unsupported=body.unsupported == "remove",
                           use_graph=body.use_graph)
        reader.validate_result(result, access=access)
        return result

    @api.post("/search", response_model=Passages, summary="Find passages, for your own model")
    async def search(request: Request, body: SearchRequest):
        """The passages an answer would be written from, best first. No answer is written."""
        _, access = caller(request)
        access = narrowed(access, body.collection_ids)
        found = await run(reader.search_documents, body.question, request=request, access=access, limit=body.limit,
                          document_ids=tuple(body.document_ids), use_graph=body.use_graph)
        reader.validate_result(found, access=access)
        return {"passages": [{**item, "text": item["excerpt"]} for item in found["results"]]}

    @api.post("/verify", response_model=Verification, summary="Check any answer against sources you give")
    async def verify(request: Request, body: VerifyRequest):
        """Labels each sentence supported or not by the sources named for it. Your stored documents are not read."""
        names = [item.source_id for item in body.sources]
        if len(set(names)) != len(names) or any(name not in names for item in body.sentences
                                                for name in item.source_ids):
            raise ValueError("Each source needs its own id, and sentences may name only those")
        return await run(reader.verify, body.question, [item.model_dump() for item in body.sentences],
                         [item.model_dump() for item in body.sources])

    return ApiBoundary(api, authority, settings, limit)
