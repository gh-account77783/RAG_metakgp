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
| `ollama` | A model on this machine | About 12 GB of downloads and 16 GB of memory. See [models on this computer](#models-on-this-computer). |
| `custom` | Any other service that speaks the OpenAI API | Its address, model names and key. See [any other service](#any-other-service). Passages are sent to it. |
| `diagnostic` | No model; quotes passages | Nothing. Checks an installation without keys or cost. |

After starting, check that every model works. This sends each one a small question:

```sh
gm admin models
```

### Models on this computer

```sh
python3 tools/docker_configuration.py --models ollama --gpu ~/graphmind
~/graphmind/gm download-models
~/graphmind/gm up -d --build
```

Nothing is sent to anyone. `--gpu` uses an NVIDIA graphics card. Under Windows it
needs only Windows' own driver; on a Linux machine, where it has not been tried
yet, it needs NVIDIA's Container Toolkit. Without a card, leave it out and expect
minutes for each answer. `--answer-model` picks another [Ollama model](https://ollama.com/library)
than `qwen3:4b`. One model runs at a time, and questions go before background work.

To use models already downloaded, name a folder holding an `ollama` folder with
`--models-dir`.

With `ollama`, `"local_reranker": true` in a profile adds a more careful ranking step. It
needs a verified `reranker` folder in `models_dir` and a much larger image, and
on a laptop processor it took minutes per answer.

### Any other service

```sh
python3 tools/docker_configuration.py --models custom --key-file ~/model.key \
  --base-url https://api.example.com/v1 --answer-model chat-model \
  --search-model embedding-model --dimension 1536 ~/graphmind
```

`--dimension` is how many numbers the embedding model's vectors hold; the
service's documentation says. Leave out `--search-model` and `--dimension` for a
service that has no embedding model, and searching runs on this computer.

A profile can use a different service for each job:

```json
"models": "custom",
"answers": {"base_url": "https://api.example.com/v1", "model": "chat-model",
            "key_file": "/srv/graphmind-private/key", "requests_per_minute": 60},
"search": {"base_url": "https://search.example.com/v1", "model": "embedding-model", "dimension": 1024,
           "key_file": "/srv/graphmind-private/search-key"},
"ranking": {"base_url": "https://rank.example.com/v1", "model": "rerank-model",
            "key_file": "/srv/graphmind-private/ranking-key"}
```

`ranking` is optional and takes any service with Cohere's `/rerank` format.
Changing the embedding model later means uploading every document again.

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
`monitoring`, `facts`, `checks` and `gpu`. Nobody can sign up on their own, and GraphMind sends no email:
your app signs up its own users and calls GraphMind with its app credentials, and an
administrator creates and resets GraphMind accounts (below).

## Apps and people

```sh
gm admin apps create invoices > invoices.json          # its sign-in details, shown once
gm admin accounts create me@example.com --admin        # prints a one-time password
gm admin accounts reset-password me@example.com        # a new one-time password; signs them out
gm admin apps disable invoices                         # ends its access at once
```

An app sees only its own documents. A person sees only the shared documents, and
an administrator sees everything. After signing in on the web, administrators add
and delete documents on the **Documents** page; the **Admin** page shows whether
everything works, which models are in use, and who may sign in. An MCP client has the rights of
whoever signed in. See [authentication and MCP](../../documentation/AUTH_AND_MCP.md).

See the [API guide](../../documentation/API.md) and the
[Python client](../../clients/python/README.md) for what an app can do.

The operator can also add shared documents from `imports_dir`:

```sh
gm admin import /imports/handbook.pdf
gm admin status
```

Access to Docker is full administration of the installation.

## Backups and upgrades

```sh
gm backup                          # copies everything into backups/ in the settings folder
gm restore backups/graphmind-....tar.gz
gm upgrade                         # after updating this source folder
```

A backup holds every document, index, account, app and setting. GraphMind
stops for about a minute while it is made. GraphMind never deletes a backup:
keeping, copying and removing them is up to you. Downloaded models are left
out; they are fetched again. **A backup keeps documents deleted after it was made** until the
backup itself is removed, so delete old backups when you delete sensitive files.
Copy backups to another machine yourself; they are only as safe as where they are.

`gm restore` asks first, then replaces everything with the backup. `gm upgrade`
backs up, builds and starts the new version, and if it does not start, puts the
previous version and its data back by itself. A newer GraphMind upgrades its
data on first start; an older one refuses data it does not know.

## Connected facts

A model can read facts in your files so that a question can follow them from one
file to another. A link written as `[[Name]]` counts too: it leads to what other files say
about that name. Name the model in the profile:

```json
"facts": {"base_url": "https://models.example.com/v1", "model": "model-name",
          "key_file": "/srv/graphmind-private/facts-key", "requests_per_minute": 60}
```

It may be any OpenAI-compatible service, including the one that answers: give the same
address, model and key again. Its `requests_per_minute` is counted on its own, so if both use
one key, keep the two limits within that key's limit. With models on this computer, write
`"facts": "ollama"`: the answering model reads facts, and questions go first. `--facts` in
the setup does this for you with the answering model. **Every passage you upload is sent to
it**, about one request for each, so check its price first. A file can be searched
at once; its facts follow in the background. They are deleted with their file.

```sh
gm admin facts        # also read files uploaded earlier, and passages that failed
```

An administrator can stop reading new uploads on the **Admin** page, or with
`gm admin facts off` (`gm admin facts on` starts again and reads what was uploaded
meanwhile). Each question can also leave the graph out: `use_graph` in the API.
`graph_search = false` in `reader.toml`, then `gm restart reader worker`, turns
all of it off.

## Checked answers

After an answer is written, a second model call labels each sentence as supported by its
passages or not. It never changes the answer. The answering model does this unless the
profile names another one, on any OpenAI-compatible service:

```json
"checks": {"base_url": "https://models.example.com/v1", "model": "model-name",
           "key_file": "/srv/graphmind-private/check-key", "requests_per_minute": 60}
```

That service then receives the question, the answer and the passages it cites. In an
installation you already have, set `check_base_url` and `check_model` in `reader.toml` and
`GRAPHMIND_CHECK_API_KEY` in `reader.env`, then `gm restart reader worker`.

Switch checking off and on again on the **Admin** page, or with:

```sh
gm admin checks off    # quicker answers, with unchecked sentences
gm admin checks on
```

`"checks": false` in the profile leaves it out altogether.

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

11 December 2026, the same laptop, with `qwen3:4b` on its 6 GB graphics card: a
fresh install; an app in its own container uploading every file type, asking,
replacing and deleting, while a second app was kept out; facts read by the same
model, with questions going first; and the Admin page. The `custom` choice was
tried only with Ollama's own OpenAI-style address.

## Earlier bounded smoke - 26 October 2026

The first bounded runtime smoke passed on Ubuntu 24.04.4 x86-64 (4 vCPU,
about 16 GiB RAM) using source revision `329794fbd3b32b7077708d4d8e01bf8990385416`.
The Linux wheelhouse was reused offline, both custom images built, and the
declared dependency images pulled. An isolated private HTTPS stack passed its
health checks and canonical identity-policy read-back. One owned PDF was ready
in GraphMind. A verified synthetic reader passed PKCE and MCP discovery,
catalogue, search, fetch and original-page retrieval. One grounded answer and
current page citation passed. A container down/up preserved the same
source hash, index heads and successful first-attempt job; authenticated
MCP reads passed after restart. All answer calls used retained local models.

This result covers one one-page PDF and one question. The answer took about 95
seconds on this host. The smoke used a host-private test
certificate and loopback port 24443; it did not test the public DNS/ACME/browser
path, frozen accuracy thresholds, host reboot, installer/update lifecycle,
backup/restore, other operating systems or production readiness. Its nine
named volumes and images were retained after stopping the isolated stack. Keep
those limits separate from full release qualification.
