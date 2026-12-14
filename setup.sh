#!/usr/bin/env bash
# Sets up and starts GraphMind on this computer.
#   ./setup.sh [--monitoring] [FOLDER]     FOLDER keeps the private settings; ~/graphmind unless given.
# Running it again only starts what is already set up.
set -euo pipefail

fail() { printf '\n%s\n' "$*" >&2; exit 1; }
say() { printf '\n%s\n' "$*"; }

monitoring=()
if [ "${1:-}" = --monitoring ]; then monitoring=(--monitoring); shift; fi
case "${1:-}" in -*) fail "Usage: ./setup.sh [--monitoring] [FOLDER]" ;; esac
folder=$(realpath -m "${1:-$HOME/graphmind}")
here=$(dirname "$(realpath "$0")")

[ "$(uname -s)" = Linux ] || fail "Run this on Linux. On Windows, open Ubuntu first; README.md explains how."
case "$folder" in /mnt/*) fail "Choose a folder inside Linux, such as ~/graphmind: $folder belongs to Windows." ;; esac
[ "$(id -u)" != 0 ] || fail "Run this as yourself, without sudo."
command -v docker >/dev/null || fail "Install Docker first: https://docs.docker.com/engine/install/ubuntu/"
docker compose version >/dev/null 2>&1 || fail "Install Docker's Compose plugin: sudo apt install docker-compose-plugin"
docker info >/dev/null 2>&1 || fail "Docker is not running, or you may not use it yet. Try:
  sudo service docker start
  sudo usermod -aG docker \$USER     (then close this window and open a new one)"
python3 -c 'import tomllib' 2>/dev/null || fail "Python 3.11 or newer is needed; Ubuntu 24.04 includes it."

new=
if [ -x "$folder/gm" ]; then
  say "GraphMind is already set up in $folder. Starting it."
else
  [ ! -e "$folder" ] || fail "$folder exists but is not a GraphMind folder. Name another: ./setup.sh ~/graphmind2"
  leftover=$(docker volume ls -q --filter label=com.docker.compose.project=graphmind)
  [ -z "$leftover" ] || fail "An earlier GraphMind's documents are still on this computer, locked with that
installation's passwords. Start it with its own settings folder:
  ./setup.sh THAT-FOLDER
Or, to start over and delete those documents for good, stop it and run:
  docker volume rm $(echo $leftover)"
  new=yes
  cat <<'MENU'

Which AI models should answer questions?
  1) NVIDIA's hosted models. Needs a trial key from https://build.nvidia.com
  2) Amazon Bedrock. Needs a Bedrock key.
  3) A model on this computer, through Ollama. Free and private, and no key. Downloads about
     12 GB, needs 16 GB of memory, and is slow without an NVIDIA graphics card.
  4) Any other service that speaks the OpenAI API. Needs its address, model names and key.
  5) None, just to look around. No key; answers are copied sentences.
With 1, 2 and 4, passages from your documents are sent to that service.
MENU
  read -rp "Choose 1 to 5: " choice
  case "$choice" in 1) models=nvidia ;; 2) models=bedrock ;; 3) models=ollama ;; 4) models=custom ;;
    5) models=diagnostic ;; *) fail "Choose a number from 1 to 5." ;; esac
  more=()
  if [ "$models" = custom ]; then
    read -rp "Address, such as https://api.openai.com/v1: " value; more+=(--base-url "$value")
    read -rp "Model that answers: " value; more+=(--answer-model "$value")
    read -rp "Embedding model, for searching (leave empty to run one on this computer): " value
    if [ -n "$value" ]; then
      more+=(--search-model "$value")
      read -rp "How many numbers its vectors hold, such as 1536: " value; more+=(--dimension "$value")
    fi
  fi
  case " $models ${more[*]} " in *" ollama "*|*" custom "*)
    if [[ " ${more[*]} " != *" --search-model "* ]] && { [ -e /usr/lib/wsl/lib/libcuda.so.1 ] \
        || docker info 2>/dev/null | grep -q '^ *Runtimes:.*nvidia'; }; then more+=(--gpu); fi ;; esac
  case "$models" in nvidia|ollama|custom)
    echo
    echo "Connecting facts helps with questions that need more than one file. For that, the model reads"
    echo "every passage you upload, in the background: about one request for each. The model that answers"
    echo "does it; another model can be named later in a profile (deploy/docker/README.md)."
    read -rp "Connect facts across files? (y/N) " value
    case "$value" in [yY]*)
      more+=(--facts)
      if [ "$models" != ollama ]; then
        echo "Your service may limit requests a minute; reading facts and answering both count."
        read -rp "Requests a minute for reading facts (empty for no limit): " value
        case "$value" in '') ;; *[!0-9]*) fail "Give a whole number, or leave it empty." ;;
          *) more+=(--facts-limit "$value") ;; esac
      fi ;; esac ;; esac
  key=()
  case "$models" in nvidia|bedrock|custom)
    read -rsp "Paste your key and press Enter (it stays hidden): " value; echo
    file=$(mktemp); trap 'rm -f "$file"' EXIT  # Readable only by you, and removed when this ends.
    printf '%s' "$value" > "$file"; unset value
    key=(--key-file "$file") ;; esac
  python3 "$here/tools/docker_configuration.py" --models "$models" "${key[@]}" "${more[@]}" "${monitoring[@]}" "$folder" >/dev/null
fi

if grep -q download-models "$folder/gm" && [ ! -e "$folder/models/ollama/.complete" ]; then
  say "Downloading the models that run on this computer."
  "$folder/gm" download-models || fail "The download did not finish. Run ./setup.sh again to carry on."
fi

say "Starting. The first time, this downloads and builds for several minutes."
"$folder/gm" up -d --build
address=$(sed -n 's/^GRAPHMIND_READER_URL="\(.*\)"$/\1/p' "$folder/compose.env")
for _ in $(seq 120); do
  if [ "$(curl -s -o /dev/null -w '%{http_code}' "$address/" || true)" = 200 ]; then ready=yes; break; fi
  sleep 5
done
[ "${ready:-}" ] || fail "GraphMind did not start within ten minutes. See why: $folder/gm logs --tail 50"

if [ "$new" ]; then
  read -rp $'\nYour email address, for signing in: ' email
  say "Your account:"
  "$folder/gm" admin accounts create "$email" --admin \
    || say "No account was made. Try again: $folder/gm admin accounts create YOUR-EMAIL --admin"
fi

if [ "$new" ] && ! checked=$("$folder/gm" admin models 2>/dev/null); then
  say "A model did not work. After correcting reader.toml or reader.env in $folder, run:
  $folder/gm restart reader worker && $folder/gm admin models"
  echo "$checked"
fi

say "GraphMind is ready: $address"
if [ -f "$folder/grafana-password" ]; then
  echo "Charts: http://localhost:3000, user admin, password in $folder/grafana-password"
fi
echo "Stop it with $folder/gm down; your documents stay. Start it again with ./setup.sh${1:+ $folder}"
