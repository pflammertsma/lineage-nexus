#!/usr/bin/env bash
# Shared by the index rebuild scripts. See docs/runbooks/index-rebuild.md.
set -euo pipefail

MOUNT=${REBUILD_MOUNT:-/mnt/rebuild}
# The device path chosen when attaching the volume in the OCI console.
DEVICE=${REBUILD_DEVICE:-/dev/oracleoci/oraclevdb}
LABEL=lineage-rebuild
DATA=$MOUNT/meili_data          # the rebuild engine's data
WORK=$MOUNT/work                # progress, verification and timing records
PORT=7701
LIVE_DATA=/opt/meili_data
LOGS=/opt/ingest-logs
SECRETS=/run/lineage-rebuild     # tmpfs, root only
MEILI_IMAGE=getmeili/meilisearch:v1.12
TOOL_IMAGE=archival-harvester:latest
HERE=/opt/archival-harvester

say() { echo "▸ $*"; }
die() { echo "✗ $*" >&2; exit 1; }

# The master key, copied from the production engine's container into a
# root-only tmpfs file. It is passed to containers with --env-file and never
# appears on a command line.
key_file() {
  sudo mkdir -p "$SECRETS"
  sudo chmod 700 "$SECRETS"
  if ! sudo test -s "$SECRETS/meili.env"; then
    sudo docker inspect meilisearch --format '{{range .Config.Env}}{{println .}}{{end}}' \
      | grep '^MEILI_MASTER_KEY=' | sudo tee "$SECRETS/meili.env" > /dev/null
    sudo chmod 600 "$SECRETS/meili.env"
  fi
  sudo test -s "$SECRETS/meili.env" || die "could not read the master key from the meilisearch container"
  echo "$SECRETS/meili.env"
}

# Runs one of the Python tools beside this script inside the harvester image.
tool() {
  local script="$1"; shift
  sudo docker run --rm --net=host --env-file "$(key_file)" \
    -v "$WORK":/work -v "$DATA":/rebuild-data:ro -v "$LIVE_DATA":/live-data:ro \
    "$TOOL_IMAGE" python "ops/rebuild/$script" "$@"
}

mounted() { mountpoint -q "$MOUNT"; }
container_exists() { sudo docker container inspect "$1" > /dev/null 2>&1; }

# The harvester's queue, read with the host's Python from the synced source.
queue_py() {
  sudo env INGEST_LOG_DIR="$LOGS" PYTHONDONTWRITEBYTECODE=1 \
    python3 -c "import sys; sys.path.insert(0, '$HERE'); import harvest_queue as q; $1"
}

wait_healthy() {
  local port="$1"
  for i in $(seq 1 120); do
    curl -sf "http://127.0.0.1:$port/health" > /dev/null && return 0
    sleep 5
  done
  return 1
}
