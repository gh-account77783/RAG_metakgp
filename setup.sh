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
  3) None, just to look around. No key; answers are copied sentences.
With 1 and 2, passages from your documents are sent to that service.
MENU
  read -rp "Choose 1, 2 or 3: " choice
  case "$choice" in 1) models=nvidia ;; 2) models=bedrock ;; 3) models=diagnostic ;; *) fail "Choose 1, 2 or 3." ;; esac
  key=()
  if [ "$models" != diagnostic ]; then
    read -rsp "Paste your key and press Enter (it stays hidden): " value; echo
    file=$(mktemp); trap 'rm -f "$file"' EXIT  # Readable only by you, and removed when this ends.
    printf '%s' "$value" > "$file"; unset value
    key=(--key-file "$file")
  fi
  python3 "$here/tools/docker_configuration.py" --models "$models" "${key[@]}" "${monitoring[@]}" "$folder" >/dev/null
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

say "GraphMind is ready: $address"
if [ -f "$folder/grafana-password" ]; then
  echo "Charts: http://localhost:3000, user admin, password in $folder/grafana-password"
fi
echo "Stop it with $folder/gm down; your documents stay. Start it again with ./setup.sh${1:+ $folder}"
