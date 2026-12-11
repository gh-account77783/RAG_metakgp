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
| `nvidia` | NVIDIA's hosted models | A file holding only an NVIDIA API key. Passages are sent to NVIDIA. Its free keys allow 30 requests a minute and are meant for trials: check the terms before real use. |
| `ollama` | A model on this machine | `models_dir` with an `ollama` folder holding `bge-m3` and the answer model (`qwen3:4b` by default). Plan for 16 GB of memory. |
| `diagnostic` | No model; quotes passages | Nothing. Checks an installation without keys or cost. |

With `ollama`, `"local_reranker": true` adds a more careful ranking step. It
needs a verified `reranker` folder in `models_dir` and a much larger image, and
on a laptop processor it took minutes per answer.

## Install

On this computer only, [`setup.sh`](../../setup.sh) asks a few questions and does
everything. The same by hand:

```sh
python3 tools/docker_configuration.py --models nvidia --key-file ~/model.key ~/graphmind
~/graphmind/gm up -d --build
```

For a server, or to change anything else, copy `profile.example.json` to a
private place, edit it, and use `--profile ~/profile.json` instead.

`gm` is Docker Compose for this installation: `gm ps`, `gm logs reader`,
`gm down`. `gm admin ...` runs a host command. It is used below without its path.

The configuration command generates every password. It refuses to replace an
existing folder, prints paths only, and starts nothing. Keep that folder private,
on a Linux file system (not `/mnt/c` under WSL), and together with the data it
belongs to. The first build downloads pinned images and packages; every Python
package is checked against a recorded hash.

Optional profile fields: `project_name`, `secret_gid`, `models_dir`, `imports_dir`, `answer_model`,
`embedding_model`, `reranker_model`, `bedrock_region`, `google_file`,
`smtp_file`, `monitoring`, `facts`, and `signup`. Public registration is off unless `signup` is true,
which also needs `smtp_file`.

## Apps and people

```sh
gm admin apps create invoices > invoices.json          # its sign-in details, shown once
gm admin accounts create me@example.com --admin        # prints a one-time password
gm admin apps disable invoices                         # ends its access at once
```

An app sees only its own documents. A person sees only the shared documents, and
an administrator sees everything. After signing in on the web, administrators add
and delete documents on the **Documents** page. An MCP client has the rights of
whoever signed in. See [authentication and MCP](../../documentation/AUTH_AND_MCP.md).

See the [API guide](../../documentation/API.md) and the
[Python client](../../clients/python/README.md) for what an app can do.

The operator can also add shared documents from `imports_dir`:

```sh
gm admin import /imports/handbook.pdf
gm admin status
```

Access to Docker is full administration of the installation.

## Connected facts

A model can read facts in your files so that a question can follow them from one
file to another. Name it in the profile:

```json
"facts": {"base_url": "https://models.example.com/v1", "model": "model-name",
          "key_file": "/srv/graphmind-private/facts-key", "requests_per_minute": 60}
```

It may be any OpenAI-compatible service. **Every passage you upload is sent to
it**, about one request for each, so check its price first. A file can be searched
at once; its facts follow in the background. They are deleted with their file.

```sh
gm admin facts        # also read files uploaded earlier, and passages that failed
```

`graph_search = false` in `reader.toml`, then `gm restart reader worker`, turns
all of it off.

## Charts

Set up with `--monitoring` (or `"monitoring": true` in a profile) to add
Prometheus and Grafana. Charts of questions, answer times, sentence checks and
failures are at <http://localhost:3000>, on this computer only, also in public
mode. Sign in as `admin` with the password in the configuration folder's
`grafana-password` file. For a server, open a tunnel first:
`ssh -L 3000:127.0.0.1:3000 your-server`.

The figures hold counts and times, never names, questions or document text.

## Repeated questions and request limits

Redis keeps answers in memory for an hour. Asking exactly the same question again
returns the same answer at once, unless a document, a setting or what the caller
may see has changed. Any change to a document clears these answers, including the
text they quote. Redis writes nothing to disk and is reachable only by this
installation's containers.

Each app and person may make 300 requests a minute; beyond that, calls get
status 429. Change either in `reader.toml`, then run `gm restart reader worker`:
`answer_cache_seconds` (0 turns it off) and `caller_requests_per_minute` (0 means
no limit). Without Redis, questions are answered anew and the limits still hold.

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
are host reboot or the public DNS, certificate and email path.

## Checked so far

10 December 2026, one laptop, Ubuntu under WSL, local mode: fresh start; two
apps, a person and an administrator signed in; neither app could reach the
other's documents through the API, MCP or web pages; disabling an app ended its
live token at once; and deleted text was gone from every data volume.

Later the same day, same laptop, with no model: `setup.sh` from start to finish;
signing in on the web and changing the one-time password; uploading, asking and
deleting there, with uploading and deleting refused to an ordinary person; remembered
answers and their clearing; request limits; answering with Redis stopped; and
charts and figures unreachable without a password or from outside.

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
