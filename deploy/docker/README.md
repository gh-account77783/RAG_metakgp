# Docker

Docker Compose is the default way to run GraphMind. It works on Linux x86-64,
including Ubuntu under WSL on Windows 11, with Docker Engine and Compose 2.24 or
newer. This is still a **deployment candidate**: the checks recorded below are
bounded development results, not production or release qualification.

## Choose where it runs and which models answer

| `mode` | Reached at | Use |
| --- | --- | --- |
| `local` | `http://localhost:8000`, sign-in at `http://localhost:8001` | One computer only. No domain, email or certificate. |
| `public` | Two HTTPS names on ports 80/443 | A server. Needs two DNS names and an ACME contact email. |

| `models` | Answers come from | Needs |
| --- | --- | --- |
| `bedrock` | Amazon Bedrock | A file holding only a Bedrock API key. Passages from your documents are sent to AWS. |
| `ollama` | A model on this machine | `models_dir` with an `ollama` folder holding `bge-m3` and the answer model (`qwen3:4b` by default). Plan for 16 GB of memory. |
| `diagnostic` | No model; quotes passages | Nothing. Checks an installation without keys or cost. |

With `ollama`, `"local_reranker": true` adds a more careful ranking step. It
needs a verified `reranker` folder in `models_dir` and a much larger image, and
on a laptop processor it took minutes per answer.

## Install

```sh
mkdir -p ~/graphmind-private && cp deploy/docker/profile.example.json ~/graphmind-private/profile.json
# Edit profile.json: mode, models, key file, and secret_gid (the output of `id -g`).
python3 tools/docker_configuration.py ~/graphmind-private/profile.json ~/graphmind-private/runtime
alias gm='docker compose --env-file ~/graphmind-private/runtime/compose.env -f deploy/docker/compose.yaml'
gm up -d --build
```

The configuration command generates every password. It refuses to replace an
existing folder, prints paths only, and starts nothing. Keep that folder private,
on a Linux file system (not `/mnt/c` under WSL), and together with the data it
belongs to. The first build downloads pinned images and packages; every Python
package is checked against a recorded hash.

Optional profile fields: `models_dir`, `imports_dir`, `answer_model`,
`embedding_model`, `reranker_model`, `bedrock_region`, `google_file`,
`smtp_file`, and `signup`. Public registration is off unless `signup` is true,
which also needs `smtp_file`.

## Apps and people

```sh
gm run --rm --no-deps admin apps create invoices          # prints the app's id and secret once
gm run --rm --no-deps admin accounts create me@example.com --admin   # prints a one-time password
gm run --rm --no-deps admin apps disable invoices         # ends its access at once
```

An app sees only its own documents. A person sees only documents added by the
operator, and an administrator sees everything. An MCP client has the rights of
whoever signed in. See [authentication and MCP](../../documentation/AUTH_AND_MCP.md).

An app exchanges its id and secret for a short-lived token, then uses the API:

```sh
curl -d grant_type=client_credentials -d client_id=app-invoices -d client_secret="$SECRET" \
  http://localhost:8001/realms/graphmind/protocol/openid-connect/token
curl -H "Authorization: Bearer $TOKEN" -F file=@contract.pdf http://localhost:8000/v1/documents
curl -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"question": "When does the contract end?"}' http://localhost:8000/v1/answer
```

The API describes itself at `http://localhost:8000/v1/openapi.json`.

The operator can also add shared documents from `imports_dir`:

```sh
gm run --rm --no-deps admin import /imports/handbook.pdf
gm run --rm --no-deps admin status
```

Access to Docker is full administration of the installation.

## How it fits together

One `gateway` container owns the network and publishes only the two ports above.
Every other container joins it and listens on loopback, so no database, model or
management port is reachable. The public proxy starts only after the sign-in
rules are applied. Keycloak's admin pages are blocked from outside.

Reader and worker hold no administration secret. Neo4j's password comes from a
private `env_file`, which a Docker administrator can inspect; avoid printing the
expanded Compose configuration. Access logs stay off and proxy errors are not
logged, because sign-in URLs can contain one-time codes.

`gm down` keeps all data. `gm down --volumes` **deletes** it. Volumes are not
backups: backup, restore, update and rollback are not yet qualified, and neither
are host reboot, rate limiting or the public DNS, certificate and email path.

## Checked so far

10 December 2026, one laptop, Ubuntu under WSL, local mode: fresh start; two
apps, a person and an administrator signed in; neither app could reach the
other's documents through the API, MCP or web pages; disabling an app ended its
live token at once; and deleted text was gone from every data volume.

## Earlier bounded smoke - 26 October 2026

The first bounded runtime smoke passed on Ubuntu 24.04.4 x86-64 (4 vCPU,
about 16 GiB RAM) using source revision `329794fbd3b32b7077708d4d8e01bf8990385416`.
The Linux wheelhouse was reused offline, both custom images built, and the
declared dependency images pulled. An isolated private HTTPS stack passed its
health checks and canonical identity-policy read-back. One owned PDF was ready
in all three engines. A verified synthetic reader passed PKCE and MCP discovery,
catalogue, search, fetch and original-page retrieval. One grounded answer and
current page citation passed per engine. A container down/up preserved the same
source hash, three index heads and successful first-attempt job; authenticated
MCP reads passed after restart. All answer calls used retained local models.

This result covers one one-page PDF and one question per engine. Those three
answers took about 95 seconds for GraphMind, 142 seconds for tree navigation,
and 162 seconds for multimodal on this host. The smoke used a host-private test
certificate and loopback port 24443; it did not test the public DNS/ACME/browser
path, frozen accuracy thresholds, host reboot, installer/update lifecycle,
backup/restore, other operating systems or production readiness. Its nine
named volumes and images were retained after stopping the isolated stack. Keep
those limits separate from full release qualification.
