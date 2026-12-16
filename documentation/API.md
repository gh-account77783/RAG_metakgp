# API for apps

Your app uploads documents and asks questions over HTTP. The
[Python client](../clients/python/README.md) wraps everything below. The exact
schema is served at `/v1/openapi.json`.

## Sign in

The operator creates your app and gives you a private file:

```sh
~/graphmind/gm admin apps create invoices > invoices.json
```

```json
{"api_url": "...", "client_id": "app-invoices", "client_secret": "...", "token_url": "..."}
```

Exchange the id and secret for a token, which lasts a few minutes:

```sh
curl -d grant_type=client_credentials -d client_id="$ID" -d client_secret="$SECRET" "$TOKEN_URL"
```

Send it with every call: `Authorization: Bearer TOKEN`. If a call returns 401,
get a new token and try once more. Your app sees only its own documents.

## Calls

| Call | Does | Returns |
| --- | --- | --- |
| `POST /v1/documents` | Uploads a file (form field `file`, optional `collection_id`). The same name in a collection replaces the old one. | 202, a document and a job |
| `GET /v1/jobs/{id}` | Follows an upload or deletion: `queued`, `running`, `succeeded`, `failed` | 200 |
| `POST /v1/answer` | Answers a question | 200 |
| `POST /v1/search` | Finds the passages an answer would use, for your own model; writes no answer | 200 |
| `POST /v1/verify` | Checks sentences written anywhere against sources you send | 200 |
| `GET /v1/documents`, `GET /v1/documents/{id}` | Lists or checks documents: `processing`, `ready`, `failed` | 200 |
| `DELETE /v1/documents/{id}` | Hides a document at once; its job erases the text and files | 202, a job |
| `GET /v1/collections`, `POST /v1/collections` | Lists or creates collections (`{"name": "..."}`) | 200, 201 |
| `GET /v1/me` | Says who the token belongs to | 200 |

Files: PDF with text, Word, plain text, Markdown or CSV, up to 25 MB.

## Asking

```json
{"question": "When does the contract end?", "collection_ids": ["..."], "document_ids": ["..."], "unsupported": "label",
 "use_graph": true}
```

Only `question` is required. `"unsupported": "remove"` drops sentences the
sources do not support instead of labelling them. `"use_graph": false` searches
without connected facts, which is quicker and lets you compare the two on your
own documents. The reply:

```json
{
  "outcome": "answer",
  "answer": "The contract ends on 31 March 2027.",
  "sentences": [
    {"text": "The contract ends on 31 March 2027.", "citation_ids": ["c1"], "support": "supported"}
  ],
  "citations": [
    {"citation_id": "c1", "document_id": "...", "version_id": "...", "display_name": "contract.pdf",
     "locator": "page 4", "excerpt": "..."}
  ],
  "request_id": "...", "verification": {}
}
```

A citation found only through connected facts also has `connections`: the facts
that led to it, each with the document that states it.

`outcome` is `insufficient_evidence` when your documents do not answer the
question. Before saying so, the answering model may name what is missing, and
GraphMind looks for it in the same documents, at most twice. An answer then takes
up to three model calls and a little longer.

Each sentence carries one label:

| `support` | Meaning |
| --- | --- |
| `supported` | A second check found that the passages it cites state it or lead to it |
| `unsupported` | The check found that they do not, or a number or quotation differs |
| `unchecked` | The check could not run. Treat it as unsupported. |

The check is made by a model and can be wrong in either direction. It labels
sentences and never changes them. An administrator can switch it off; answers are then
quicker, every sentence a model would have judged is `unchecked`, and
`verification.sentence_check` is `off`. `POST /v1/verify` still checks.

Asking exactly the same question again within an hour may return the same answer
at once, with `"cached": true` in `verification`. A changed document is never
answered from memory.

## Searching with your own model

```json
{"question": "When does the contract end?", "limit": 10, "use_graph": true}
```

`collection_ids` and `document_ids` work as for asking. The reply lists the
passages, best first, each with `document_id`, `version_id`, `display_name`,
`locator`, `text` and `score`. Nothing is sent to an answer model.

## Checking any answer

```json
{"question": "When does the gate open?",
 "sentences": [{"text": "The gate opens at 06:30.", "source_ids": ["s1"]}],
 "sources": [{"source_id": "s1", "title": "Harbour guide", "text": "The harbour gate opens at 06:30."}]}
```

Each sentence is checked against the sources it names, or against all of them if
it names none. Up to 30 sentences and 20 sources of 8,000 characters each. The
reply labels every sentence `supported`, `unsupported` or `unchecked`, and says
whether the `check` is `complete`. Your stored documents are not read, so this
works with answers from any system.

## Errors

Every error looks like `{"error": {"code": "document_not_found", "message": "..."}}`.

| Status | Meaning |
| --- | --- |
| 401 | No valid token, or access ended |
| 403 | Not allowed |
| 404 | Missing, **or not yours**; the two look the same |
| 409 | Busy or just changed; try again |
| 413, 415, 422 | Too large, wrong type, or not valid |
| 429 | Too many requests; wait for `Retry-After`. Each app may make 300 a minute unless the operator changes it |
| 502, 503, 504 | A service behind the API failed; wait for `Retry-After` and try again |
