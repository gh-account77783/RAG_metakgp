#!/bin/sh
# Backup, restore and upgrade for one GraphMind installation. "gm" calls this:
#   gm backup                 copy every document, index, account and setting into backups/
#   gm restore FILE [--yes]   put a backup back, replacing what is there now
#   gm upgrade                back up, build and start this source's version; go back if it fails
# GraphMind stops for about a minute while a backup is made, because Neo4j's free
# edition cannot copy itself while it runs. A backup keeps documents deleted after it
# was made until the backup itself is removed; only the newest few are kept.
set -eu

gm=$1; action=${2:-}; shift 2 || true
folder=$(cd "$(dirname "$gm")" && pwd)
set -a; . "$folder/compose.env"; set +a
project=$COMPOSE_PROJECT_NAME
tag=${GRAPHMIND_IMAGE_TAG:-local}
app="$project-app:$tag"
backups="$folder/backups"
keep=${GM_KEEP_BACKUPS:-3}
# Models are downloaded again and logs are not needed; everything else is kept.
VOLUMES="app_data chroma_data neo4j_data postgres_data keycloak_data caddy_data"

say() { printf '%s\n' "$*"; }
fail() { printf '%s\n' "$*" >&2; exit 1; }

# The installation's own image does the copying, so nothing new is downloaded.
in_volume() {
  volume=$1; place=$2; shift 2
  docker run --rm --network none --user 0:0 --entrypoint /bin/sh \
    -v "${project}_$volume:/data" -v "$place:/work" "$app" -c "$*"
}

wait_ready() {
  for _ in $(seq 120); do
    [ "$(curl -s -o /dev/null -w '%{http_code}' "$GRAPHMIND_READER_URL/" || true)" = 200 ] && return 0
    sleep 5
  done
  return 1
}

backup() {
  docker image inspect "$app" >/dev/null 2>&1 || fail "Start GraphMind once before backing it up."
  umask 077
  mkdir -p "$backups"
  name="graphmind-$(date -u +%Y%m%dT%H%M%SZ)"
  work=$(mktemp -d "$backups/.$name.XXXXXX")
  trap 'rm -rf "$work"; "$gm" start >/dev/null 2>&1 || true' EXIT
  say "Stopping GraphMind for the copy."
  "$gm" stop >/dev/null 2>&1
  for volume in $VOLUMES; do
    if docker volume inspect "${project}_$volume" >/dev/null 2>&1; then
      in_volume "$volume" "$work" "tar -C /data -cf /work/$volume.tar ."
    fi
  done
  tar -C "$folder" --exclude=./backups --exclude=./models --exclude=./imports -cf "$work/settings.tar" .
  printf 'project=%s\nimage=%s\nmade=%s\n' "$project" "$tag" "$name" > "$work/backup.txt"
  # The work folder belongs to root after the copy; the archive is written by its own container.
  in_volume app_data "$work" "chown -R $(id -u):$(id -g) /work"
  tar -C "$work" -czf "$backups/$name.tar.gz" .
  chmod 600 "$backups/$name.tar.gz"
  rm -rf "$work"; trap - EXIT
  "$gm" start >/dev/null 2>&1
  # Only the newest backups are kept: each one holds every document as it was.
  ls -1t "$backups"/graphmind-*.tar.gz 2>/dev/null | tail -n "+$((keep + 1))" | while read -r old; do rm -f "$old"; done
  say "$backups/$name.tar.gz"
}

restore() {
  file=${1:-}; answer=${2:-}
  [ -f "$file" ] || fail "Name a backup file: gm restore $backups/graphmind-....tar.gz"
  if [ "$answer" != --yes ]; then
    printf 'This replaces every document, account and setting with %s. Type yes to go on: ' "$file"
    read -r answer
    [ "$answer" = yes ] || fail "Nothing was changed."
  fi
  umask 077
  work=$(mktemp -d "${TMPDIR:-/tmp}/graphmind-restore.XXXXXX")
  trap 'rm -rf "$work"' EXIT
  tar -C "$work" -xzf "$file"
  [ -f "$work/backup.txt" ] && [ -f "$work/settings.tar" ] || fail "That is not a GraphMind backup."
  grep -qx "project=$project" "$work/backup.txt" || fail "That backup belongs to another installation."
  say "Stopping GraphMind."
  "$gm" down >/dev/null 2>&1
  for volume in $VOLUMES; do
    [ -f "$work/$volume.tar" ] || continue
    docker volume inspect "${project}_$volume" >/dev/null 2>&1 || docker volume create \
      --label "com.docker.compose.project=$project" --label "com.docker.compose.volume=$volume" \
      "${project}_$volume" >/dev/null
    in_volume "$volume" "$work" "find /data -mindepth 1 -delete && tar -C /data -xpf /work/$volume.tar"
  done
  # Settings hold the passwords that match the data; this computer's launcher stays.
  # The containers read them through the installation's private group.
  tar -C "$folder" --exclude=./gm -xpf "$work/settings.tar"
  set -a; . "$folder/compose.env"; set +a
  find "$folder" -maxdepth 1 -type f ! -name gm -exec chgrp "$GRAPHMIND_SECRET_GID" {} +
  say "Starting GraphMind."
  "$gm" up -d >/dev/null 2>&1
  wait_ready || fail "GraphMind did not start after the restore. See why: $gm logs --tail 50"
  say "Restored from $file"
}

upgrade() {
  say "Backing up first."
  saved=$(backup | tail -n 1)
  [ -f "$saved" ] || fail "The backup did not finish, so nothing was upgraded."
  for image in app keycloak; do
    docker image tag "$project-$image:$tag" "$project-$image:before-upgrade" 2>/dev/null || true
  done
  say "Building and starting the new version."
  if "$gm" build >/dev/null 2>&1 && "$gm" up -d >/dev/null 2>&1 && wait_ready; then
    say "Upgraded. The backup made before it: $saved"
    return 0
  fi
  say "The new version did not start. Going back to the previous version and data."
  "$gm" down >/dev/null 2>&1 || true
  for image in app keycloak; do
    docker image tag "$project-$image:before-upgrade" "$project-$image:$tag" 2>/dev/null || true
  done
  restore "$saved" --yes
  fail "Upgrade failed; the previous version is running with the data from $saved"
}

case "$action" in
  backup) backup ;;
  restore) restore "$@" ;;
  upgrade) upgrade ;;
  *) fail "Use: gm backup | gm restore FILE [--yes] | gm upgrade" ;;
esac
