# GraphMind browser, identity, and MCP contract

This is the implementation contract for the browser/MCP service. As of
2026-10-21 the owner-approved functional P5/P6 checkpoint is complete: real
SMTP verification/recovery receipt, Google account linking and Google-only
signup, two-reader browser and SDK/Claude local/hosted paths have recorded proof.
Bounded native identity-component feasibility passes on Windows 11 and Server
2025. Full native application services/reboot, factual quality, exhaustive
security and release acceptance remain separate and unqualified.

Since December 2026 GraphMind is a kit that developers run beside their own app: nobody signs up
on their own and no email is sent. The developer's app signs up its users and calls GraphMind with
app credentials; an administrator creates GraphMind accounts and resets their passwords
(`graphmind accounts create` and `graphmind accounts reset-password`). A changed password still
ends every session. The mail and sign-up history above is kept as a record.

## Identity ownership

Keycloak 26.7.5 owns email, password hashes, email verification, Google identity
links, account status, login sessions, OAuth grants, signing keys, and schema
migrations. Its production data is stored in PostgreSQL 17 on the same host for
the initial single-instance deployment. GraphMind stores no password and does
not accept a Google ID token as a resource credential.

GraphMind is a stateless OAuth resource server and OIDC relying party. It calls
Keycloak token introspection for every browser request and MCP call. An account
must be active, email-verified, scoped with `graphmind:read`, and have the exact
configured MCP resource audience. Eligibility is checked again after a long
retrieval or model call before its result is returned.

Programs sign in with the OAuth client-credentials grant, using an id and secret
the operator creates with `graphmind apps create`. Only such a client carries the
`graphmind_kind=app` claim, and it needs an explicitly active status and its own
service account; a person's checks are unchanged. Each app owns its collections
and sees nothing else. A person sees only the shared collection, an administrator
sees everything, and a document outside someone's reach looks like a missing one.
Public registration is off by default.

The browser authorization-code flow uses PKCE, state, and nonce. Its short-lived
flow state is HMAC-signed in an HttpOnly cookie. Access and refresh credentials
use Secure, HttpOnly cookies and never appear in URLs, browser storage, response
bodies, or logs. State-changing browser routes require an exact Origin and a
double-submit CSRF token. Local HTTP is permitted only for loopback development.
Secure cookies can only be disabled for an explicit loopback HTTP URL; public
HTTPS configuration cannot opt out. A returning reader with an expired access
cookie sees a no-content renewal page; that page POSTs with Origin+CSRF before
returning to chat or the exact local source link. GET never refreshes credentials.
An invalid/revoked refresh grant clears cookies; an upstream outage returns 503
and retains credentials for retry. Network/JSON/script failures leave the UI's
waiting state and service errors are never labelled successful abstention.

## Public routes

| Route | Owner | Authentication and behavior |
| --- | --- | --- |
| `GET /` | GraphMind | Shows sign-in, escaped chat, or a protected POST-based renewal page. |
| `GET /login` | GraphMind → Keycloak | Begins code+PKCE. |
| `GET /auth/callback` | GraphMind | Checks signed state and ID-token nonce, exchanges the code, and sets cookies. |
| `POST /auth/refresh`, `POST /logout` | GraphMind → Keycloak | Requires Origin+CSRF; rotates or revokes credentials. |
| `POST /api/search`, `POST /api/ask` | GraphMind | Requires a current verified active account. |
| `POST /api/documents` | GraphMind | Lists the documents this person may see. Requires Origin+CSRF, like every `/api` route. |
| `POST /api/admin` | GraphMind | Administrators only. Shows the state of the installation, its models, and who may sign in, from a list the host commands save: this server cannot ask Keycloak for accounts. |
| `POST /api/upload`, `POST /api/documents/delete` | GraphMind | Administrators only. The size limit applies while the file streams in. |
| `/v1/*` | GraphMind | App API: needs a bearer token, checked before the body is read and again before the response. |
| `GET /documents/{opaque-id}` | GraphMind | Returns active-version plain text, or renewal UI before any content when access expired. |
| `GET /health/live`, `GET /health/ready` | GraphMind | Returns coarse status without secrets or document details. |
| `POST/GET/DELETE /mcp` | MCP SDK | OAuth-protected Streamable HTTP; request bodies are bounded. |
| `GET /.well-known/oauth-protected-resource/mcp` | MCP SDK | RFC 9728 resource metadata for OAuth discovery. |
| Keycloak realm OIDC endpoints | Keycloak | Login, registration, verification, Google broker, tokens, and revocation. |

Adding and deleting documents needs `graphmind:write`. Apps hold it for their own
collections. The web sign-in carries it too, but it only has an effect for an
administrator; an ordinary person can never write. MCP sign-ins do not carry it,
so MCP routes cannot import or delete documents, whoever signs in. No route can
change configuration, manage accounts, or address a filesystem path or arbitrary
URL; those remain host-local CLI operations.

## MCP contracts

- `search_documents(query, limit=8)` returns evidence and citations so a client
  may synthesize with its own model.
- `fetch_document(document_id, version_id=None, max_chars=12000)` returns bounded
  text only from the currently active document version. IDs are opaque.
- `ask(question)` uses the server's configured answer model and returns the
  grounded result and citations. Readers never provide model credentials.
- `graphmind://documents/{document_id}` is the equivalent active-document
  resource.

`ask` and `search_documents` also accept `engine_id="graphmind"` and an optional
`document_ids` list of at most 16 opaque identifiers. Browser POST requests use
the same fields. Omitted selection retains the existing GraphMind behavior;
document selection restricts retrieval to those active, indexed sources. An
unconfigured engine fails with `engine_unavailable`; it cannot silently fall
back to GraphMind. `enabled_engines` configures `graphmind`, bounded PDF
`tree_navigation` and/or `multimodal`. Tree and visual queries require exactly
one selected ready PDF. Visual indexing requires an explicitly retained local
ColQwen2 artifact directory; image answers require a configured image-capable
local provider. Missing configuration or an unbuilt index remains unavailable.
Selection shares the existing admission, identity, source checks and provider.

The server uses MCP SDK 2.0.1, the 2026-07-28 protocol where supported, and the
2025-11-25 compatibility path. It is stateless over Streamable HTTP. SSE and the
legacy static/shared bearer key are removed from the release contract.

## Claude Code candidate setup

The initial tested client target is Claude Code CLI. Keycloak anonymous dynamic
registration remains disabled. Register the public client in the realm template,
then configure the fixed loopback callback:

```sh
claude mcp add --transport http \
  --client-id graphmind-claude-code \
  --callback-port 8765 \
  graphmind https://rag.example.com/mcp
```

Run `/mcp` in Claude Code and complete browser login, or use the official
`claude mcp login graphmind` command in an interactive terminal. The latter needs
a saved named server; `--mcp-config` supplied to a model session does not add it
to the CLI's saved configuration. Use `claude mcp get graphmind` to check that
named server, not unrelated servers. Claude Code must be version
2.1.64 or newer for the documented metadata override behavior; recorded
functional acceptance used Claude Code 2.1.292 and independent SDK 2.0.1.
Untested clients/versions are not automatically qualified. Readers install Claude
Code or another MCP client, not the GraphMind server package.

The tracked `.mcp.json` shows the same portable configuration without a secret.
It sets a bounded per-server `timeout` of 150,000 milliseconds. Recent Claude
HTTP clients otherwise have a separate 60-second first-response timer, which
can expire before a slower local `ask` returns even when OAuth is valid.
Choose a bounded client timeout that covers the configured server's total query
budget; increasing it is not a model-speed or capacity qualification. See the
[official MCP timeout documentation](https://code.claude.com/docs/en/mcp).
For native Ollama Cloud requests use a name currently advertised by
`https://ollama.com/api/tags` (the default is `gemma4:31b`); app/CLI cloud aliases
need not appear in that native API's model list. See
[Ollama Cloud](https://docs.ollama.com/cloud). Reader credentials remain on the
server, never in MCP client configuration.

Other clients must support Streamable HTTP, OAuth authorization-server discovery,
authorization code with PKCE, and a pre-registered public client or an
operator-approved registration. Untested clients are not advertised as verified.

## Host account controls

```sh
graphmind accounts list
graphmind accounts disable reader@example.com
graphmind accounts enable reader@example.com
graphmind accounts delete reader@example.com
graphmind accounts restore reader@example.com
```

`delete` keeps email, password hash, identity links, and security metadata in
Keycloak while disabling the account and revoking sessions. `enable` cannot
resurrect a deleted account; `restore` is an explicit host-only action. Keycloak's
service account receives only the three user-management roles documented in
`deploy/keycloak/README.md`.
The public reader requires browser/resource/flow secrets only; it must not be
given the account-admin secret. Host account commands require only the admin
client secret, not browser/resource/flow credentials. Account listing follows
100-row pages up to an explicit 10,000-account bound; overflow or repeated pages
fails visibly rather than silently returning an incomplete list. Offset listing
is not a transactional snapshot: avoid concurrent account creation/deletion or
retry if the authority reports duplicates.

The realm also requires the supplied `graphmind-user-profile.json`, applied and
read back by the bootstrap operator. Security attributes
are managed and administrator-only; registration does not require first/last
name. Supported host account mutations share a non-blocking OS lock, preserve
deletion across later disable operations, and verify persisted state after
session revocation. Do not concurrently edit these users through other APIs.

## Foundation safeguards

Search and server-generated answers share running/waiting admission limits.
HTTP/MCP reader work is bounded before executor submission. Cancellation of the
awaiting adapter task, or browser disconnect, signals its worker; synchronous
inference already in flight must finish or time out before releasing its slot.
Do not equate this with immediate remote MCP cancellation: a separate
`notifications/cancelled` message on the stateless transport may not signal the
running worker. The client must ignore an abandoned reply, and admission remains
occupied until the work exits. Qualify the exact client/protocol/proxy path;
immediate worker interruption is not promised. Installation-wide multi-process
budgeting remains P7 work.

Sources are checked for active-version eligibility after retrieval/fetch and
again after asynchronous authorization, before delivery. Version races return
a retryable error; historical versions are filtered before vector/graph limits.
Short filtered Chroma results use a paged eligible-vector fallback to handle
the pinned runtime's observed indexing-buffer omission. Measure that fallback
under the P7 corpus/load targets.

Ingestion has an OS-held, host-local writer lock in addition to durable leases.
Publication and version-status writes check the current job attempt and both
leases. Lost ownership stops later writes, cannot publish, and requires
reconciliation/retry. Do not remove lock files while services run or use a
network filesystem for these locks. Neo4j node/reference updates commit in one
transaction, affecting only the imported version and references to its document.

Embedding configuration is checked against runtime digest/precision, including
before and after each inference batch. Keep model tags immutable while services
run; do not retag/pull/create models concurrently with indexing or queries.
Detected changes fail closed; restart and explicitly reindex with the accepted
new identity. Ollama's tag-addressed API does not provide an atomic digest-bound
inference contract, so metadata checks do not replace this host ownership rule.

## Readiness, failures and logs

`/health/live` is process liveness. `/health/ready` uses fresh OIDC discovery and
light storage/embedding/answer-model metadata checks, with a five-second response
budget and only one in-flight probe per process. A timed-out worker retains its
probe slot until it finishes; requests cannot accumulate health threads. It
does not perform corpus-wide parity audits or generate paid answers. Hosted
readiness requires that endpoint's configured model to appear in `/api/tags`;
this does not prove generation permission/quota/quality. `graphmind doctor`
retains the host-only full manifest audit. Public status is coarse and no-store.

Provider/capacity/timeout failures return typed errors (browser 503/504, malformed
dependency response 502), not HTTP-200 abstention. MCP tool failures set isError;
an introspection outage before SDK authorization returns 503, not invalid-token
401. Actual invalid/revoked tokens still receive the standard bearer challenge.

`graphmind serve` disables Uvicorn's query-bearing protocol access log and emits
method/canonical-route/status only through `graphmind.access`. External ASGI
launchers and proxies must also disable query/header/body logging, including
callback error logs. See the [real acceptance procedure](../deploy/acceptance/README.md)
for the exact log-canary check; source tests cannot qualify a configured proxy.

## Acceptance boundary and remaining qualification

The agreed functional P5/P6 and separate bounded Windows component checkpoints
are complete. The full procedure in deploy/acceptance/README.md does not mean
every edge variant passed. Deferred broker/mail expiry/replay/abuse, browser and
client variants, claims/metadata, cancellation, dependency/security and recovery
drills remain P8; recorded failures are not silently fixed.

P7 owns full frozen local/hosted quality and manual citation-support review,
resource/co-location limits, guided setup, complete native application services,
reboot and consistent backup/restore/update. Bounded component startup is not
a full Windows installation. Requalify affected flows after changes and keep
admin interfaces private. No production/release clearance is claimed.
