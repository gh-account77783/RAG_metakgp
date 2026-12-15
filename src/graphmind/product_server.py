"""Authenticated browser and Streamable HTTP MCP product boundary."""

from __future__ import annotations

import asyncio
import html
import hashlib
import json
import logging
import secrets
import threading
import time
from contextlib import suppress
from contextvars import ContextVar
from typing import Any
from urllib.parse import unquote, urlparse

from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver.exceptions import ResourceNotFoundError, ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

from .access import Access, access_for
from .api import API_PREFIX, create_api, error as api_error, problem
from .config import Settings
from .errors import (
    AuthorizationDeniedError, DocumentNotFoundError, DocumentTooLargeError, GraphMindError, IdentityError,
    IdentityGrantRejectedError, IdentityResponseError, QueryCapacityError, RateLimitedError, RetryableQueryError,
)
from .identity import (
    FlowCookieSigner,
    IdentityAuthority,
    IdentityPrincipal,
    KeycloakAuthority,
    new_browser_flow,
)
from .library import DocumentLibrary
from .metrics import Metrics
from .overview import overview
from .reader import ReaderService
from .shared_state import RateLimit
from .web.assets import CSS, JAVASCRIPT, NOTICES


ACCESS_COOKIE = "graphmind_access"
REFRESH_COOKIE = "graphmind_refresh"
FLOW_COOKIE = "graphmind_oauth_flow"
CSRF_COOKIE = "graphmind_csrf"
ASSET_VERSION = hashlib.sha256((CSS + JAVASCRIPT).encode("utf-8")).hexdigest()[:16]
CSS_URL = f"/assets/graphmind.css?v={ASSET_VERSION}"
JAVASCRIPT_URL = f"/assets/graphmind.js?v={ASSET_VERSION}"


class GraphMindTokenVerifier(TokenVerifier):
    def __init__(self, authority: IdentityAuthority, settings: Settings) -> None:
        self.authority = authority
        self.settings = settings
        self.cached: ContextVar[tuple[str, AccessToken | None] | None] = ContextVar("graphmind_verified_token", default=None)

    async def verify_token(self, token: str) -> AccessToken | None:
        cached = self.cached.get()
        if cached is not None and secrets.compare_digest(cached[0], token):
            return cached[1]
        principal = await self.authority.verify_token(token)
        if principal is None:
            return None
        return AccessToken(
            token=token,
            client_id=principal.client_id,
            scopes=list(principal.scopes),
            expires_at=principal.expires_at,
            resource=self.settings.identity_mcp_audience,
            subject=principal.subject,
            claims={"iss": principal.issuer, "email": principal.email},
        )


_ROUTES = {"/", "/login", "/auth/callback", "/auth/refresh", "/logout",
           "/api/ask", "/api/search", "/api/catalog", "/api/documents", "/api/documents/delete", "/api/upload",
           "/api/admin", "/api/admin/facts", "/api/admin/checks",
           "/health/live", "/health/ready", "/mcp",
           "/.well-known/oauth-protected-resource/mcp", "/assets/graphmind.js", "/assets/graphmind.css",
           "/assets/notices.txt", "/v1/me", "/v1/collections", "/v1/documents", "/v1/answer", "/v1/search",
           "/v1/verify", "/v1/openapi.json"}


def _route_name(path: str) -> str:
    """Name a route for the access log without recording identifiers or unknown paths."""
    if path in _ROUTES:
        return path
    for prefix in ("/v1/documents/", "/v1/jobs/", "/documents/"):
        if path.startswith(prefix):
            return prefix + "{id}" if prefix != "/documents/" else "/documents/{document_id}"
    return "<unmatched>"


class ProductBoundary:
    """Handle identity outages before SDK auth and emit query-free access records."""

    def __init__(self, app: Any, verifier: GraphMindTokenVerifier, metrics: Metrics) -> None:
        self.app = app
        self.verifier = verifier
        self.metrics = metrics

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        route = _route_name(scope.get("path", ""))

        async def safe_send(message):
            if message["type"] == "http.response.start":
                method = scope.get("method", "")
                method = method if method in {"GET", "POST", "DELETE", "PUT", "PATCH", "OPTIONS", "HEAD"} else "OTHER"
                logging.getLogger("graphmind.access").info("%s %s %d", method, route, message["status"])
                self.metrics.requests.labels(route, method, message["status"]).inc()
            await send(message)

        header = next((value.decode("latin-1") for key, value in scope.get("headers", [])
                       if key.lower() == b"authorization"), "")
        context = None
        if header.lower().startswith("bearer "):
            token = header[7:]
            try:
                verified = await self.verifier.verify_token(token)
            except IdentityError:
                failure = api_error if scope.get("path", "").startswith(API_PREFIX + "/") else _error
                return await failure(503, "identity_unavailable", "Identity service is unavailable")(
                    scope, receive, safe_send)
            context = self.verifier.cached.set((token, verified))
        try:
            await self.app(scope, receive, safe_send)
        finally:
            if context is not None:
                self.verifier.cached.reset(context)


def _security_headers(response: Response) -> Response:
    response.headers.setdefault("Cache-Control", "no-store")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data: blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
    )
    return response


def _error(status: int, code: str, message: str) -> JSONResponse:
    return _security_headers(JSONResponse({"error": code, "message": message}, status_code=status))


def _cookie_options(settings: Settings, *, http_only: bool = True, same_site: str = "lax") -> dict[str, Any]:
    return {
        "secure": settings.browser_cookie_secure,
        "httponly": http_only,
        "samesite": same_site,
        "path": "/",
    }


def _set_token_cookies(response: Response, settings: Settings, tokens: Any) -> None:
    response.set_cookie(
        ACCESS_COOKIE,
        tokens.access_token,
        max_age=min(int(tokens.expires_in), 900),
        **_cookie_options(settings),
    )
    if tokens.refresh_token:
        response.set_cookie(
            REFRESH_COOKIE,
            tokens.refresh_token,
            max_age=8 * 60 * 60,
            **_cookie_options(settings, same_site="strict"),
        )


def _clear_auth_cookies(response: Response, settings: Settings) -> None:
    for name in (ACCESS_COOKIE, REFRESH_COOKIE, FLOW_COOKIE, CSRF_COOKIE):
        response.delete_cookie(name, path="/", secure=settings.browser_cookie_secure)


def _login_page(settings: Settings) -> str:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>GraphMind</title>
<link rel="stylesheet" href="{CSS_URL}"></head><body><main>
<h1>GraphMind</h1><p>Sign in to search and ask questions over this installation's documents.</p>
<p><a class="button" href="/login">Sign in</a></p>
</main></body></html>"""


def _chat_page(email: str, *, admin: bool = False) -> str:
    safe_email = html.escape(email, quote=True)
    role = ' data-admin="yes"' if admin else ""  # Only decides what the page offers; the server decides what it gets.
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>GraphMind</title>
<link rel="stylesheet" href="{CSS_URL}"></head><body>
<div id="graphmind-root" data-email="{safe_email}"{role}></div><noscript>Enable JavaScript to use the GraphMind reader.</noscript>
<script src="{JAVASCRIPT_URL}" defer></script><footer><a href="/assets/notices.txt">Software notices</a></footer></body></html>"""




async def _request_json(request: Request, settings: Settings) -> dict[str, Any]:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if not 0 <= int(content_length) <= settings.browser_max_request_bytes:
                raise ValueError
        except ValueError as exc:
            raise ValueError("Request body is too large") from exc
    body = bytearray()
    async for chunk in request.stream():
        if len(chunk) > settings.browser_max_request_bytes - len(body):
            raise ValueError("Request body is too large")
        body.extend(chunk)
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Request body must be a JSON object") from exc
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object")
    return payload


async def _request_file(request: Request, limit: int) -> bytes:
    declared = request.headers.get("content-length", "")
    body = bytearray()
    if not declared.isdecimal() or int(declared) <= limit:
        async for chunk in request.stream():
            if len(chunk) > limit - len(body):
                break
            body.extend(chunk)
        else:
            return bytes(body)
    raise DocumentTooLargeError("The file exceeds the configured byte limit")


def _valid_csrf(request: Request, settings: Settings) -> bool:
    if request.headers.get("origin") != settings.public_base_url.rstrip("/"):
        return False
    cookie = request.cookies.get(CSRF_COOKIE, "")
    header = request.headers.get("x-graphmind-csrf", "")
    return bool(cookie and header and secrets.compare_digest(cookie, header))


def _resume_page(request: Request, settings: Settings) -> Response:
    # GET does not refresh credentials. A same-origin page POSTs with CSRF, then
    # navigates back to the exact local source URL without putting tokens in it.
    target = new_browser_flow(str(request.url.path) + ("?" + request.url.query if request.url.query else ""))["return_to"]
    body = f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>GraphMind session</title><link rel="stylesheet" href="{CSS_URL}"></head><body>
<main id="resume" data-return-to="{html.escape(target, quote=True)}"><h1>Renewing your session</h1>
<p id="status" role="status">Working…</p><p><a href="/login">Sign in again</a></p></main>
<script src="{JAVASCRIPT_URL}" defer></script></body></html>'''
    response = _security_headers(HTMLResponse(body))
    if not request.cookies.get(CSRF_COOKIE):
        response.set_cookie(CSRF_COOKIE, secrets.token_urlsafe(32), max_age=8 * 60 * 60,
                            **_cookie_options(settings, http_only=False, same_site="strict"))
    return response


def _query_error(exc: GraphMindError) -> Response:
    code = exc.code
    status, message = problem(exc)
    if code in {"invalid_request", "query_budget_exceeded"}:
        status, message = 400, "Request exceeds the allowed query budget"
    elif code in {"invalid_provider_response", "invalid_embedding_response"}:
        status, message = 502, "A required service returned an invalid response"
    elif code == "provider_timeout":
        status, message = 504, "Answer service timed out; retry"
    elif code in {"retryable_query_error", "query_cancelled"}:
        status, message = 409, "Query or source state changed; retry"
    return _error(status, code, message)


class BoundedReadiness:
    """One in-flight probe, no cached green status and no timed-out thread pileup."""

    def __init__(self, probe, *, timeout: float = 5.0) -> None:
        self.probe = probe
        self.timeout = timeout
        self.task: asyncio.Task | None = None

    async def available(self) -> bool:
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.probe())
        try:
            return bool(await asyncio.wait_for(asyncio.shield(self.task), timeout=self.timeout))
        except Exception:
            return False


async def _browser_principal(
    request: Request, authority: IdentityAuthority
) -> tuple[str, IdentityPrincipal] | None:
    token = request.cookies.get(ACCESS_COOKIE, "")
    if not token:
        return None
    principal = await authority.verify_token(token)
    # A program has no browser session; it must call the API with its own token.
    return (token, principal) if principal is not None and principal.kind == "person" else None


def _same_identity(original: IdentityPrincipal, current: IdentityPrincipal) -> bool:
    return (
        original.subject == current.subject
        and original.email.casefold() == current.email.casefold()
        and original.client_id == current.client_id
        and original.issuer.rstrip("/") == current.issuer.rstrip("/")
        and (original.kind, original.role) == (current.kind, current.role)
        and set(original.scopes) == set(current.scopes)
        and set(original.audience) == set(current.audience)
    )


def _expired(principal: IdentityPrincipal) -> bool:
    return principal.expires_at is not None and principal.expires_at <= int(time.time())


async def _post_work_identity(
    token: str, original: IdentityPrincipal, authority: IdentityAuthority
) -> tuple[IdentityPrincipal | None, str | None]:
    current = await authority.verify_token(token)
    if current is None:
        return None, "expired" if _expired(original) else "revoked"
    if not _same_identity(original, current):
        return None, "revoked"
    return current, None


async def _authorize_browser_result(
    request: Request,
    token: str,
    original: IdentityPrincipal,
    authority: IdentityAuthority,
    settings: Settings,
) -> tuple[Response | None, Any | None]:
    _, state = await _post_work_identity(token, original, authority)
    if state is None:
        return None, None
    if state == "revoked":
        response = _error(401, "authorization_revoked", "Account access was revoked")
        _clear_auth_cookies(response, settings)
        return response, None

    refresh_token = request.cookies.get(REFRESH_COOKIE, "")
    if not refresh_token:
        response = _error(401, "authentication_expired", "Your session expired. Sign in again.")
        _clear_auth_cookies(response, settings)
        return response, None
    try:
        tokens = await authority.refresh(refresh_token)
    except IdentityGrantRejectedError:
        response = _error(401, "authentication_expired", "Session renewal failed. Sign in again.")
        _clear_auth_cookies(response, settings)
        return response, None
    except IdentityError:
        return _error(503, "identity_unavailable", "Session renewal is temporarily unavailable"), None

    try:
        renewed = await authority.verify_token(tokens.access_token)
    except IdentityError:
        return _error(503, "identity_unavailable", "Session renewal is temporarily unavailable"), None
    if renewed is None:
        response = _error(401, "authentication_expired", "Session renewal failed. Sign in again.")
        _clear_auth_cookies(response, settings)
        return response, None
    if not _same_identity(original, renewed):
        response = _error(401, "authorization_revoked", "Account access changed during this request")
        _clear_auth_cookies(response, settings)
        return response, None
    return None, tokens


def _finish_browser_response(response: Response, settings: Settings, tokens: Any | None) -> Response:
    if tokens is not None:
        _set_token_cookies(response, settings, tokens)
    return _security_headers(response)


def _transport_security(settings: Settings) -> TransportSecuritySettings:
    parsed = urlparse(settings.public_base_url)
    host = parsed.hostname or ""
    netloc = parsed.netloc
    hosts = [netloc]
    if host and host != netloc:
        hosts.extend([host, f"{host}:*"])
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(dict.fromkeys(hosts)),
        allowed_origins=[settings.public_base_url.rstrip("/")],
    )


def create_product_server(
    settings: Settings,
    application: Any,
    *,
    authority: IdentityAuthority | None = None,
) -> tuple[MCPServer, Any]:
    """Build the product server without binding a socket."""

    settings.validate(require_identity_secrets=True)
    selected_authority = authority or KeycloakAuthority(settings)
    verifier = GraphMindTokenVerifier(selected_authority, settings)
    library = DocumentLibrary(application)
    metrics = Metrics(library)
    reader = ReaderService(application, max_fetch_chars=settings.browser_max_fetch_chars, metrics=metrics)
    limit = RateLimit(settings.caller_requests_per_minute, getattr(application, "redis", None))
    offload_slots = threading.BoundedSemaphore(settings.max_concurrent_queries + settings.max_queued_queries)

    async def reader_work(function, *args, request: Request | None = None, **kwargs):
        # Admit before submitting to the executor, whose own queue is unbounded.
        if not offload_slots.acquire(blocking=False):
            raise QueryCapacityError("Reader capacity is full")
        cancelled = threading.Event()
        watcher_finished = asyncio.Event()
        supports_cancellation = function in (reader.ask, reader.search_documents)
        if supports_cancellation:
            kwargs["cancel_event"] = cancelled

        def run():
            try:
                return function(*args, **kwargs)
            finally:
                offload_slots.release()  # Keep capacity until the actual worker exits.

        async def watch_disconnect():
            while not watcher_finished.is_set():
                if await request.is_disconnected():
                    cancelled.set()
                    return
                await asyncio.sleep(0.05)

        watcher = asyncio.create_task(watch_disconnect()) if request is not None else None
        worker = asyncio.create_task(asyncio.to_thread(run))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancelled.set()
            # A synchronous transport cannot be force-killed safely. Discard
            # its eventual result and retain its slot until its timeout/exit.
            worker.add_done_callback(lambda future: future.exception() if not future.cancelled() else None)
            raise
        finally:
            if watcher is not None:
                watcher_finished.set()
                watcher.cancel()
                with suppress(asyncio.CancelledError):
                    await watcher

    signer = FlowCookieSigner(settings.identity_flow_signing_key)
    server = MCPServer(
        "GraphMind",
        version="0.1.0",
        description="Authenticated document search and grounded answers",
        token_verifier=verifier,
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(selected_authority.issuer_url),
            resource_server_url=AnyHttpUrl(settings.identity_mcp_audience),
            required_scopes=[settings.identity_required_scope],
        ),
    )

    async def count_request(principal: IdentityPrincipal) -> None:
        if await asyncio.to_thread(limit.wait, principal.subject):
            raise RateLimitedError("Too many requests; try again soon")

    async def mcp_token() -> tuple[str, IdentityPrincipal]:
        access = get_access_token()
        if access is None:
            raise ToolError("authentication_required")
        try:
            principal = await selected_authority.verify_token(access.token)
        except IdentityError as exc:
            raise ToolError("identity_unavailable") from exc
        if principal is None:
            raise ToolError("authorization_denied")
        try:
            await count_request(principal)
        except RateLimitedError as exc:
            raise ToolError(exc.code) from exc
        return access.token, principal

    async def resource_token() -> tuple[str, IdentityPrincipal]:
        """As for a tool, but a refusal reaches the client with its reason, not as a generic failure."""
        try:
            return await mcp_token()
        except ToolError as exc:
            raise MCPError(-32000, str(exc)) from exc

    def access(principal: IdentityPrincipal) -> Access:
        return access_for(principal, application.metadata, write_scope=settings.identity_write_scope)

    async def checked_result(token: str, principal: IdentityPrincipal, function, *args, **kwargs):
        allowed = access(principal)
        result = await reader_work(function, *args, access=allowed, **kwargs)
        try:
            _, state = await _post_work_identity(token, principal, selected_authority)
        except IdentityError as exc:
            raise ToolError("identity_unavailable") from exc
        if state == "expired":
            raise ToolError("authentication_expired")
        if state == "revoked":
            raise ToolError("authorization_revoked")
        reader.validate_result(result, access=allowed)
        return result

    @server.tool(name="list_documents", structured_output=True)
    async def list_documents() -> dict[str, Any]:
        """List configured engines and active documents with their index readiness."""
        token, principal = await mcp_token()
        try:
            return await checked_result(token, principal, reader.catalog)
        except (GraphMindError, ValueError) as exc:
            raise ToolError(getattr(exc, "code", "invalid_request")) from exc

    @server.resource(
        "graphmind://documents/{document_id}/versions/{version_id}/pages/{page_number}",
        name="original-pdf-page", mime_type="image/png",
    )
    async def original_pdf_page(document_id: str, version_id: str, page_number: int) -> bytes:
        token, principal = await resource_token()
        try:
            result = await checked_result(token, principal, reader.fetch_asset, document_id,
                                          version_id=version_id, page_number=page_number)
            return result["content"]
        except (GraphMindError, ValueError) as exc:
            raise ToolError(getattr(exc, "code", "invalid_request")) from exc

    @server.tool(name="search_documents", structured_output=True)
    async def search_documents(query: str, limit: int = 8, engine_id: str = "graphmind",
                               document_ids: list[str] | None = None, use_graph: bool = True) -> dict[str, Any]:
        """Search active documents and return evidence for client-side synthesis."""
        token, principal = await mcp_token()
        try:
            return await checked_result(token, principal, reader.search_documents, query, limit=limit,
                                        engine_id=engine_id, document_ids=document_ids or (),
                                        use_graph=use_graph is not False)
        except (GraphMindError, ValueError) as exc:
            raise ToolError(getattr(exc, "code", "invalid_request")) from exc

    @server.tool(name="fetch_document", structured_output=True)
    async def fetch_document(
        document_id: str,
        version_id: str | None = None,
        max_chars: int = 12_000,
    ) -> dict[str, Any]:
        """Fetch text from one currently active document using opaque identifiers."""
        token, principal = await mcp_token()
        try:
            return await checked_result(
                token, principal,
                reader.fetch_document,
                document_id,
                version_id=version_id,
                max_chars=max_chars,
            )
        except (GraphMindError, ValueError) as exc:
            raise ToolError(getattr(exc, "code", "invalid_request")) from exc

    @server.tool(name="ask", structured_output=True)
    async def ask(question: str, engine_id: str = "graphmind",
                  document_ids: list[str] | None = None, use_graph: bool = True) -> dict[str, Any]:
        """Ask the configured server model for a grounded answer with citations."""
        token, principal = await mcp_token()
        try:
            return await checked_result(token, principal, reader.ask, question, engine_id=engine_id,
                                        document_ids=document_ids or (), use_graph=use_graph is not False)
        except (GraphMindError, ValueError) as exc:
            raise ToolError(getattr(exc, "code", "invalid_request")) from exc

    @server.resource(
        "graphmind://documents/{document_id}",
        name="active-document",
        mime_type="application/json",
    )
    async def active_document(document_id: str) -> str:
        token, principal = await resource_token()
        try:
            result = await checked_result(token, principal, reader.fetch_document, document_id)
        except DocumentNotFoundError as exc:
            raise ResourceNotFoundError("document_not_found") from exc
        return json.dumps(result, ensure_ascii=False)

    async def begin_login(request: Request) -> Response:
        flow = new_browser_flow(request.query_params.get("return_to", "/"))
        redirect_uri = settings.public_base_url.rstrip("/") + "/auth/callback"
        try:
            destination = await selected_authority.authorization_url(
                redirect_uri=redirect_uri,
                state=flow["state"],
                nonce=flow["nonce"],
                code_challenge=flow["challenge"],
            )
        except IdentityError:
            return _error(503, "identity_unavailable", "Sign-in is temporarily unavailable")
        response = RedirectResponse(destination, status_code=303)
        response.set_cookie(
            FLOW_COOKIE,
            signer.seal(flow),
            max_age=600,
            **_cookie_options(settings),
        )
        return _security_headers(response)

    @server.custom_route("/login", methods=["GET"])
    async def login(request: Request) -> Response:
        return await begin_login(request)

    @server.custom_route("/auth/callback", methods=["GET"])
    async def callback(request: Request) -> Response:
        if request.query_params.get("error"):
            return _error(401, "authentication_failed", "Identity provider rejected the sign-in")
        code = request.query_params.get("code", "")
        state = request.query_params.get("state", "")
        flow_cookie = request.cookies.get(FLOW_COOKIE, "")
        if not code or not state or not flow_cookie:
            return _error(400, "invalid_callback", "Sign-in callback is incomplete")
        try:
            flow = signer.open(flow_cookie)
        except IdentityResponseError:
            return _error(400, "invalid_callback", "Sign-in state is invalid or expired")
        try:
            if not secrets.compare_digest(str(flow.get("state", "")), state):
                return _error(400, "invalid_callback", "Sign-in state is invalid")
            tokens = await selected_authority.exchange_code(
                code=code,
                redirect_uri=settings.public_base_url.rstrip("/") + "/auth/callback",
                code_verifier=str(flow["verifier"]),
                nonce=str(flow["nonce"]),
            )
        except (IdentityGrantRejectedError, KeyError):
            return _error(401, "authentication_failed", "Sign-in could not be completed")
        except IdentityError:
            return _error(503, "identity_unavailable", "Sign-in is temporarily unavailable")
        response = RedirectResponse(str(flow.get("return_to", "/")), status_code=303)
        response.delete_cookie(FLOW_COOKIE, path="/", secure=settings.browser_cookie_secure)
        _set_token_cookies(response, settings, tokens)
        response.set_cookie(
            CSRF_COOKIE,
            secrets.token_urlsafe(32),
            max_age=8 * 60 * 60,
            **_cookie_options(settings, http_only=False, same_site="strict"),
        )
        return _security_headers(response)

    @server.custom_route("/auth/refresh", methods=["POST"])
    async def refresh(request: Request) -> Response:
        if not _valid_csrf(request, settings):
            return _error(403, "csrf_denied", "Request origin or CSRF token is invalid")
        token = request.cookies.get(REFRESH_COOKIE, "")
        if not token:
            return _error(401, "authentication_required", "Sign in again")
        try:
            tokens = await selected_authority.refresh(token)
        except IdentityGrantRejectedError:
            response = _error(401, "authentication_required", "Sign in again")
            _clear_auth_cookies(response, settings)
            return response
        except IdentityError:
            return _error(503, "identity_unavailable", "Session renewal is temporarily unavailable")
        response = _security_headers(JSONResponse({"status": "refreshed"}))
        _set_token_cookies(response, settings, tokens)
        return response

    @server.custom_route("/logout", methods=["POST"])
    async def logout(request: Request) -> Response:
        if not _valid_csrf(request, settings):
            return _error(403, "csrf_denied", "Request origin or CSRF token is invalid")
        for token in (request.cookies.get(ACCESS_COOKIE), request.cookies.get(REFRESH_COOKIE)):
            if token:
                try:
                    await selected_authority.revoke(token)
                except IdentityError:
                    return _error(503, "identity_unavailable", "Sign-out could not be confirmed; retry")
        response = _security_headers(JSONResponse({"status": "signed_out"}))
        _clear_auth_cookies(response, settings)
        return response

    @server.custom_route("/", methods=["GET"])
    async def browser_home(request: Request) -> Response:
        try:
            authenticated = await _browser_principal(request, selected_authority)
        except IdentityError:
            return _error(503, "identity_unavailable", "Identity service is unavailable")
        if authenticated is None and request.cookies.get(REFRESH_COOKIE):
            return _resume_page(request, settings)
        body = _login_page(settings) if authenticated is None else _chat_page(
            authenticated[1].email, admin=access(authenticated[1]).readable is None)
        return _security_headers(HTMLResponse(body))

    async def browser_operation(request: Request, operation, *, json_body: bool = True) -> Response:
        if not _valid_csrf(request, settings):
            return _error(403, "csrf_denied", "Request origin or CSRF token is invalid")
        renewed_tokens = None
        try:
            authenticated = await _browser_principal(request, selected_authority)
            if authenticated is None:
                return _error(401, "authentication_required", "Sign in again")
            token, principal = authenticated
            await count_request(principal)
            payload = await _request_json(request, settings) if json_body else {}
            allowed = access(principal)
            result = await operation(payload, allowed)
            failure, renewed_tokens = await _authorize_browser_result(
                request, token, principal, selected_authority, settings)
            if failure is not None:
                return failure
            reader.validate_result(result, access=allowed)
            response = JSONResponse(result)
        except AuthorizationDeniedError as exc:
            response = _query_error(exc)
        except IdentityError:
            response = _error(503, "identity_unavailable", "Identity service is unavailable")
        except DocumentNotFoundError:
            response = _error(404, "document_not_found", "Document is unavailable")
        except QueryCapacityError:
            response = _error(503, "query_capacity_exceeded", "Reader capacity is full; retry")
        except RetryableQueryError:
            response = _error(409, "retryable_query_error", "Document version changed; retry")
        except GraphMindError as exc:
            response = _query_error(exc)
        except ValueError:
            response = _error(400, "invalid_request", "Request was rejected")
        return _finish_browser_response(response, settings, renewed_tokens)

    @server.custom_route("/api/search", methods=["POST"])
    async def browser_search(request: Request) -> Response:
        async def run(payload: dict[str, Any], allowed: Access):
            query = payload.get("query")
            limit = payload.get("limit", 8)
            if not isinstance(query, str) or not isinstance(limit, int):
                raise ValueError("Invalid search request")
            return await reader_work(reader.search_documents, query, limit=limit, request=request, access=allowed,
                                     engine_id=payload.get("engine_id", "graphmind"),
                                     document_ids=payload.get("document_ids", ()),
                                     use_graph=payload.get("use_graph", True) is not False)

        return await browser_operation(request, run)

    @server.custom_route("/api/catalog", methods=["POST"])
    async def browser_catalog(request: Request) -> Response:
        async def run(payload, allowed):
            return await reader_work(reader.catalog, request=request, access=allowed)
        return await browser_operation(request, run)

    @server.custom_route("/api/ask", methods=["POST"])
    async def browser_ask(request: Request) -> Response:
        async def run(payload: dict[str, Any], allowed: Access):
            question = payload.get("question")
            if not isinstance(question, str):
                raise ValueError("Invalid question")
            return await reader_work(reader.ask, question, request=request, access=allowed,
                                     engine_id=payload.get("engine_id", "graphmind"),
                                     document_ids=payload.get("document_ids", ()),
                                     use_graph=payload.get("use_graph", True) is not False)

        return await browser_operation(request, run)

    @server.custom_route("/api/documents", methods=["POST"])
    async def browser_library(request: Request) -> Response:
        async def run(payload, allowed):
            groups = await reader_work(library.by_collection, allowed)
            return {"can_upload": allowed.writable is None, "collections": groups}
        return await browser_operation(request, run)

    @server.custom_route("/api/admin", methods=["POST"])
    async def browser_overview(request: Request) -> Response:
        async def run(payload, allowed):
            if allowed.readable is not None:
                raise AuthorizationDeniedError("Only an administrator can see this")
            return await reader_work(lambda: overview(application, library.documents(allowed)))
        return await browser_operation(request, run)

    def switched(payload, allowed) -> bool:
        if allowed.readable is not None:
            raise AuthorizationDeniedError("Only an administrator can change this")
        if not isinstance(payload.get("on"), bool):
            raise ValueError("Invalid choice")
        return payload["on"]

    @server.custom_route("/api/admin/checks", methods=["POST"])
    async def browser_checking_answers(request: Request) -> Response:
        async def run(payload, allowed):
            on = switched(payload, allowed)
            await reader_work(application.metadata.set_checking_answers, on)
            return {"on": on}
        return await browser_operation(request, run)

    @server.custom_route("/api/admin/facts", methods=["POST"])
    async def browser_reading_facts(request: Request) -> Response:
        async def run(payload, allowed):
            await reader_work(application.metadata.set_reading_facts, switched(payload, allowed))
            if payload["on"] and application.facts is not None and application.facts.model is not None:
                await reader_work(application.facts.request_missing)  # Files uploaded while it was off.
            return {"on": payload["on"]}
        return await browser_operation(request, run)

    @server.custom_route("/api/upload", methods=["POST"])
    async def browser_upload(request: Request) -> Response:
        async def run(_, allowed):
            target = library.check_target(request.query_params.get("collection_id") or settings.collection_id, allowed)
            name = unquote(request.headers.get("x-graphmind-filename", ""), errors="strict")
            content = await _request_file(request, settings.max_file_bytes)
            with library.upload_slot():
                return await reader_work(library.add, content, name, target)
        return await browser_operation(request, run, json_body=False)

    @server.custom_route("/api/documents/delete", methods=["POST"])
    async def browser_delete(request: Request) -> Response:
        async def run(payload, allowed):
            identifier = payload.get("document_id")
            if not isinstance(identifier, str):
                raise ValueError("Invalid document")
            library.check_removable(identifier, allowed)
            return await reader_work(library.remove, identifier)
        return await browser_operation(request, run)

    @server.custom_route("/documents/{document_id}", methods=["GET"])
    async def browser_document(request: Request) -> Response:
        renewed_tokens = None
        try:
            authenticated = await _browser_principal(request, selected_authority)
            if authenticated is None:
                if request.cookies.get(REFRESH_COOKIE):
                    return _resume_page(request, settings)
                return _error(401, "authentication_required", "Sign in again")
            token, principal = authenticated
            await count_request(principal)
            allowed = access(principal)
            result = await reader_work(
                reader.fetch_document,
                request.path_params["document_id"],
                access=allowed,
                version_id=request.query_params.get("version_id"),
                request=request,
            )
            failure, renewed_tokens = await _authorize_browser_result(
                request, token, principal, selected_authority, settings)
            if failure is not None:
                return failure
            reader.validate_result(result, access=allowed)
            body = f"{result['display_name']}\n\n{result['text']}"
            response = PlainTextResponse(body)
        except IdentityError:
            response = _error(503, "identity_unavailable", "Identity service is unavailable")
        except DocumentNotFoundError:
            response = _error(404, "document_not_found", "Document is unavailable")
        except QueryCapacityError:
            response = _error(503, "query_capacity_exceeded", "Reader capacity is full; retry")
        except RetryableQueryError:
            response = _error(409, "retryable_query_error", "Document version changed; retry")
        except GraphMindError as exc:
            response = _query_error(exc)
        except ValueError:
            response = _error(400, "invalid_request", "Request was rejected")
        return _finish_browser_response(response, settings, renewed_tokens)

    async def browser_asset(request: Request, *, page_number: int | None = None) -> Response:
        renewed_tokens = None
        try:
            authenticated = await _browser_principal(request, selected_authority)
            if authenticated is None:
                return _error(401, "authentication_required", "Sign in again")
            token, principal = authenticated
            await count_request(principal)
            allowed = access(principal)
            result = await reader_work(reader.fetch_asset, request.path_params["document_id"], access=allowed,
                version_id=request.query_params.get("version_id"), page_number=page_number, request=request)
            failure, renewed_tokens = await _authorize_browser_result(
                request, token, principal, selected_authority, settings)
            if failure is not None:
                return failure
            reader.validate_result(result, access=allowed)
            response = Response(result["content"], media_type=result["media_type"])
            if result["attachment"]:
                from urllib.parse import quote
                response.headers["Content-Disposition"] = (
                    "attachment; filename=document; filename*=UTF-8''" + quote(result["display_name"], safe=""))
        except IdentityError:
            response = _error(503, "identity_unavailable", "Identity service is unavailable")
        except DocumentNotFoundError:
            response = _error(404, "document_not_found", "Document is unavailable")
        except QueryCapacityError:
            response = _error(503, "query_capacity_exceeded", "Reader capacity is full; retry")
        except RetryableQueryError:
            response = _error(409, "retryable_query_error", "Document version changed; retry")
        except GraphMindError as exc:
            response = _query_error(exc)
        except ValueError:
            response = _error(400, "invalid_request", "Request was rejected")
        return _finish_browser_response(response, settings, renewed_tokens)

    @server.custom_route("/documents/{document_id}/original", methods=["GET"])
    async def browser_original(request: Request) -> Response:
        return await browser_asset(request)

    @server.custom_route("/documents/{document_id}/pages/{page_number:int}", methods=["GET"])
    async def browser_page(request: Request) -> Response:
        return await browser_asset(request, page_number=request.path_params["page_number"])

    @server.custom_route("/health/live", methods=["GET"])
    async def live(_: Request) -> Response:
        return JSONResponse({"status": "live"})

    async def probe_readiness():
        results = await asyncio.gather(
            asyncio.to_thread(application.reader_readiness), selected_authority.readiness(),
            return_exceptions=True,
        )
        if any(isinstance(result, BaseException) for result in results):
            return False
        statuses, identity_ready = results
        return identity_ready and all(item.available for item in statuses)

    readiness = BoundedReadiness(probe_readiness)

    @server.custom_route("/health/ready", methods=["GET"])
    async def ready(_: Request) -> Response:
        available = await readiness.available()
        return _security_headers(JSONResponse({"status": "ready" if available else "unavailable"},
                                              status_code=200 if available else 503))

    @server.custom_route("/assets/graphmind.css", methods=["GET"])
    async def stylesheet(_: Request) -> Response:
        return PlainTextResponse(CSS, media_type="text/css", headers={"Cache-Control": "public, max-age=3600"})

    @server.custom_route("/assets/graphmind.js", methods=["GET"])
    async def javascript(_: Request) -> Response:
        return PlainTextResponse(
            JAVASCRIPT,
            media_type="text/javascript",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @server.custom_route("/assets/notices.txt", methods=["GET"])
    async def software_notices(_: Request) -> Response:
        return PlainTextResponse(NOTICES, headers={"Cache-Control": "public, max-age=3600"})

    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        max_request_body_size=settings.browser_max_request_bytes,
        transport_security=_transport_security(settings),
    )
    app.mount(API_PREFIX, create_api(settings, library, reader, selected_authority, reader_work, limit))
    return server, ProductBoundary(app, verifier, metrics)
