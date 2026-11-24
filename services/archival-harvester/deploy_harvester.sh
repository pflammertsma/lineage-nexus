#!/usr/bin/env bash
# Replaces the harvester container: the process that runs queued archive
# harvests (harvest_worker.py), apart from the gateway so that gateway deploys
# never interrupt one.
#
# Restarting it mid-archive ends the ingest, and that archive starts again
# from its first file. So:
#
#   bash deploy_harvester.sh               replace now if idle; refuse if busy
#   bash deploy_harvester.sh --when-idle   replace as soon as the archive in
#                                          progress is done (or now, if idle)
#   bash deploy_harvester.sh --force       replace now, restarting that archive
#
# --when-idle builds and checks the new image immediately, then leaves a waiter
# process on the host (logging to /opt/ingest-logs/harvester_update.log). The
# harvester starts no new archive while the waiter is alive; when the current
# one has finished, the waiter swaps containers and the new harvester carries
# on with the queue. A newer --when-idle request replaces an older one.
set -e

# Overridable only so the tests can run this against a scratch directory.
ROOT=${HARVESTER_ROOT:-/opt/archival-harvester}
LOGS=${HARVESTER_LOGS:-/opt/ingest-logs}
STATE=${HARVESTER_STATE:-/opt/archival-state}
SECRETS=${HARVESTER_SECRETS:-/run/lineage-harvester}   # tmpfs: gone on reboot, as is the waiter
POLL=${HARVESTER_WAITER_POLL:-15}
ENV_FILE=$ROOT/.env
cd "$ROOT"
MODE=now
case "${1:-}" in
  "") ;;
  --force) MODE=force ;;
  --when-idle) MODE=when-idle ;;
  --apply-pending) MODE=apply; REQUEST_ID="${2:?request id}" ;;
  *) echo "usage: deploy_harvester.sh [--when-idle | --force]"; exit 2 ;;
esac

# Reads and writes the shared queue state with the host's Python, from the
# synced source (harvest_queue.py is standard library only).
queue_py() {
  sudo env INGEST_LOG_DIR="$LOGS" PYTHONDONTWRITEBYTECODE=1 \
    python3 -c "import sys; sys.path.insert(0, '$ROOT'); import harvest_queue as q; $1"
}

start_harvester() {
  local image="$1" env_file="$2"
  # SIGTERM first: the harvester ends its ingest and leaves the archive queued
  # as current, so the new container picks it up rather than dropping it.
  sudo docker stop -t 30 harvester 2>/dev/null || true
  sudo docker rm harvester 2>/dev/null || true
  # Taken once the old container is gone, so its last heartbeat cannot pass
  # for the new one's.
  STARTED=$(date +%s)
  sudo docker run -d --name harvester \
    --env-file "$env_file" \
    --restart always \
    --log-opt max-size=20m --log-opt max-file=3 \
    --net=host \
    -v "$STATE":/state \
    -v "$LOGS":/ingest-logs \
    "$image" python harvest_worker.py
}

# A heartbeat written after the container started is the proof it runs.
heartbeat_after() {
  local since="$1"
  for i in $(seq 1 30); do
    if sudo python3 -c "import json,sys; d=json.load(open('$LOGS/worker.json')); sys.exit(0 if d.get('heartbeat',0) > $since else 1)" 2>/dev/null; then
      return 0
    fi
    sleep 1
  done
  return 1
}

# Harvesters before 2026-11-24 kept the harvest manifest (which files are done)
# and the batch-to-archive map in /logs inside their own container, which is
# deleted with it. Copies them out of the old container, once it has stopped,
# merged into the shared volume. Does nothing for a harvester that already
# writes to the volume: its /logs does not exist.
carry_over_records() {
  sudo docker container inspect harvester > /dev/null 2>&1 || return 0
  local tmp
  tmp=$(sudo mktemp -d)
  for name in harvest_manifest.json task_archives.json; do
    sudo docker cp "harvester:/logs/$name" "$tmp/$name" > /dev/null 2>&1 || true
  done
  if sudo test -s "$tmp/harvest_manifest.json" || sudo test -s "$tmp/task_archives.json"; then
    sudo env PYTHONDONTWRITEBYTECODE=1 python3 - "$tmp" "$LOGS" "$ROOT" <<'PY'
import json, os, sys
tmp, logs, root = sys.argv[1:4]
sys.path.insert(0, root)
import manifest

def read(path):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

old = read(os.path.join(tmp, "harvest_manifest.json"))
if old:
    target = os.path.join(logs, "harvest_manifest.json")
    merged = manifest.merge(manifest.load(target), old)
    manifest.save(merged, target)
    print("▸ Carried over %d file record(s) from the old harvester" % len(old))
tasks = read(os.path.join(tmp, "task_archives.json"))
if tasks:
    target = os.path.join(logs, "task_archives.json")
    merged = dict(tasks, **read(target))
    with open(target + ".tmp", "w", encoding="utf-8") as handle:
        json.dump(merged, handle)
    os.replace(target + ".tmp", target)
PY
  fi
  sudo rm -rf "$tmp"
}

# Replaces the running harvester with $1, rolling back if it does not report in.
swap_to() {
  local image="$1" env_file="$2"
  sudo docker stop -t 30 harvester > /dev/null 2>&1 || true
  carry_over_records
  if sudo docker image inspect archival-harvester:latest >/dev/null 2>&1; then
    sudo docker tag archival-harvester:latest archival-harvester:previous
    local rollback=1
  else
    local rollback=0
  fi
  sudo docker tag "$image" archival-harvester:latest
  echo "▸ Replacing the harvester container..."
  start_harvester archival-harvester:latest "$env_file"
  if heartbeat_after "$STARTED"; then
    echo "✓ Harvester running."
    sudo docker logs harvester --tail 5 || true
    return 0
  fi
  echo "❌ The new harvester did not report in."
  sudo docker logs harvester --tail 50 || true
  if [ $rollback -eq 1 ]; then
    echo "▸ Rolling back to the previous harvester image..."
    sudo docker tag archival-harvester:previous archival-harvester:latest
    start_harvester archival-harvester:previous "$env_file"
    heartbeat_after "$STARTED" && echo "✓ Rolled back; the previous harvester is running." \
      || echo "⚠ The previous harvester did not report in either. Queued archives will not run."
  fi
  return 1
}

# --- the waiter: applies a pending update once the current archive is done ---
if [ "$MODE" = apply ]; then
  exec >>"$LOGS/harvester_update.log" 2>&1
  REQ_ENV="$SECRETS/$REQUEST_ID.env"
  trap 'shred -u "$REQ_ENV" 2>/dev/null || rm -f "$REQ_ENV"; rm -f "$SECRETS/waiter-$REQUEST_ID.sh"' EXIT
  echo "$(date -Is) waiting to apply harvester update $REQUEST_ID"
  # Two weeks is longer than any archive has taken; past that, give up rather
  # than hold the queue for an update nobody is watching.
  DEADLINE=$(( $(date +%s) + 14 * 86400 ))
  while true; do
    if ! queue_py "sys.exit(0 if q.touch_update('$REQUEST_ID') else 1)"; then
      echo "$(date -Is) replaced by a newer update request; exiting"
      exit 0
    fi
    if queue_py "sys.exit(0 if q.update_ready() else 1)"; then
      echo "$(date -Is) the harvester is between archives; updating"
      if swap_to archival-harvester:pending "$REQ_ENV"; then
        queue_py "q.clear_update('$REQUEST_ID')"
        echo "$(date -Is) update $REQUEST_ID applied"
        exit 0
      fi
      queue_py "q.clear_update('$REQUEST_ID')"
      echo "$(date -Is) update $REQUEST_ID failed; see above"
      exit 1
    fi
    if [ "$(date +%s)" -gt "$DEADLINE" ]; then
      queue_py "q.clear_update('$REQUEST_ID')"
      echo "$(date -Is) gave up after two weeks; the harvester was never idle"
      exit 1
    fi
    sleep "$POLL"
  done
fi

# --- a deploy from the workstation ---------------------------------------------
cleanup_env() { shred -u "$ENV_FILE" 2>/dev/null || rm -f "$ENV_FILE"; }
# The secrets never outlive the script, whichever way it ends.
trap cleanup_env EXIT

if [ ! -f "$ENV_FILE" ]; then
  echo "✗ Mandatory environment file $ENV_FILE is missing! Aborting deploy."
  exit 1
fi

sudo mkdir -p "$STATE" "$LOGS"

echo "▸ Building harvester candidate image..."
sudo docker build -t archival-harvester:candidate .
sudo docker run --rm archival-harvester:candidate python -m py_compile harvest_worker.py ingest.py

BUSY=$(queue_py 's = q.read(); print("%s|%s" % (s["current"] or "", ",".join(s["pending"])))')
CURRENT="${BUSY%%|*}"
PENDING="${BUSY#*|}"

if [ -z "$CURRENT$PENDING" ] || [ "$MODE" = force ]; then
  swap_to archival-harvester:candidate "$ENV_FILE"
  exit $?
fi

if [ "$MODE" != when-idle ]; then
  echo "✗ The harvester is busy (harvesting: ${CURRENT:-nothing}; queued: ${PENDING:-nothing})."
  echo "  Restarting it now would start ${CURRENT:-the next archive} again from its first file."
  echo "  Run with --when-idle to update as soon as it is done, or --force to accept the restart."
  exit 1
fi

# Busy, and asked to wait: hand the built image and a copy of the secrets to a
# waiter. The secrets go to tmpfs, root only. The waiter runs from its own copy
# of this script, because bash reads a script as it runs and a later deploy
# would overwrite this one under it.
REQUEST_ID="$(date +%Y%m%d%H%M%S)-$$"
sudo docker tag archival-harvester:candidate archival-harvester:pending
sudo mkdir -p "$SECRETS"
sudo chmod 700 "$SECRETS"
sudo install -m 600 "$ENV_FILE" "$SECRETS/$REQUEST_ID.env"
sudo install -m 700 "$ROOT/deploy_harvester.sh" "$SECRETS/waiter-$REQUEST_ID.sh"
queue_py "q.request_update('$REQUEST_ID', 'archival-harvester:pending')"
# setsid -f: the waiter leaves this session at once, so neither the end of
# the ssh connection nor sudo relaying its hangup can stop it.
sudo env HARVESTER_ROOT="$ROOT" HARVESTER_LOGS="$LOGS" HARVESTER_SECRETS="$SECRETS"   HARVESTER_WAITER_POLL="$POLL"   setsid -f bash "$SECRETS/waiter-$REQUEST_ID.sh" --apply-pending "$REQUEST_ID" \
  < /dev/null > /dev/null 2>&1

echo "✓ Update $REQUEST_ID is waiting for ${CURRENT:-the queue} to finish."
echo "  The harvester starts no new archive meanwhile; the update applies between archives."
echo "  Follow it in $LOGS/harvester_update.log or the admin panel."
exit 0
