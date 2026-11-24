#!/usr/bin/env bash
# Replaces the harvester container: the process that runs queued archive
# harvests (harvest_worker.py), apart from the gateway so that gateway deploys
# never interrupt one.
#
# Restarting it ends the ingest in progress, and that archive starts again
# from its first file. So this refuses while anything is being harvested or
# waiting in the queue, unless run with --force.
#
#   bash deploy_harvester.sh [--force]
set -e

cd /opt/archival-harvester

FORCE=0
[ "${1:-}" = "--force" ] && FORCE=1

cleanup_env() { shred -u /opt/archival-harvester/.env 2>/dev/null || rm -f /opt/archival-harvester/.env; }
# The secrets never outlive the script, whichever way it ends.
trap cleanup_env EXIT

if [ ! -f /opt/archival-harvester/.env ]; then
  echo "✗ Mandatory environment file /opt/archival-harvester/.env is missing! Aborting deploy."
  exit 1
fi

sudo mkdir -p /opt/archival-state /opt/ingest-logs

echo "▸ Building harvester candidate image..."
sudo docker build -t archival-harvester:candidate .
sudo docker run --rm archival-harvester:candidate python -m py_compile harvest_worker.py ingest.py

# Reads the shared queue with the image's own Python; the host need not have one.
queue_python() {
  sudo docker run --rm -e INGEST_LOG_DIR=/ingest-logs -v /opt/ingest-logs:/ingest-logs \
    archival-harvester:candidate python -c "$1"
}

BUSY=$(queue_python 'import harvest_queue as q; s = q.read(); print("%s|%s" % (s["current"] or "", ",".join(s["pending"])))')
CURRENT="${BUSY%%|*}"
PENDING="${BUSY#*|}"
if [ -n "$CURRENT$PENDING" ] && [ $FORCE -eq 0 ]; then
  echo "✗ The harvester is busy (harvesting: ${CURRENT:-nothing}; queued: ${PENDING:-nothing})."
  echo "  Restarting it now would start ${CURRENT:-the next archive} again from its first file."
  echo "  Deploy when the queue is empty, or run with --force to accept that."
  exit 1
fi

if sudo docker image inspect archival-harvester:latest >/dev/null 2>&1; then
  sudo docker tag archival-harvester:latest archival-harvester:previous
  HAVE_ROLLBACK=1
else
  HAVE_ROLLBACK=0
fi

start_harvester() {
  local image="$1"
  # SIGTERM first: the harvester ends its ingest and leaves the archive queued
  # as current, so the new container picks it up rather than dropping it.
  sudo docker stop -t 30 harvester 2>/dev/null || true
  sudo docker rm harvester 2>/dev/null || true
  # Taken once the old container is gone, so its last heartbeat cannot pass
  # for the new one's.
  STARTED=$(date +%s)
  sudo docker run -d --name harvester \
    --env-file /opt/archival-harvester/.env \
    --restart always \
    --log-opt max-size=20m --log-opt max-file=3 \
    --net=host \
    -v /opt/archival-state:/state \
    -v /opt/ingest-logs:/ingest-logs \
    "$image" python harvest_worker.py
}

# A heartbeat written after the container started is the proof it runs.
heartbeat_after() {
  local since="$1"
  for i in $(seq 1 30); do
    if queue_python "import json,sys; d=json.load(open('/ingest-logs/worker.json')); sys.exit(0 if d.get('heartbeat',0) > $since else 1)" 2>/dev/null; then
      return 0
    fi
    sleep 1
  done
  return 1
}

sudo docker tag archival-harvester:candidate archival-harvester:latest
echo "▸ Replacing the harvester container..."
start_harvester archival-harvester:latest

if heartbeat_after "$STARTED"; then
  echo "✓ Harvester running."
  sudo docker logs harvester --tail 5 || true
  exit 0
fi

echo "❌ The new harvester did not report in."
sudo docker logs harvester --tail 50 || true
if [ $HAVE_ROLLBACK -eq 1 ]; then
  echo "▸ Rolling back to the previous harvester image..."
  sudo docker tag archival-harvester:previous archival-harvester:latest
  start_harvester archival-harvester:previous
  heartbeat_after "$STARTED" && echo "✓ Rolled back; the previous harvester is running." \
    || echo "⚠ The previous harvester did not report in either. Queued archives will not run."
fi
exit 1
