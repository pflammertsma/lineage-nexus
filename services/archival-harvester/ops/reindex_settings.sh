#!/usr/bin/env bash
# Applies schema.py's index settings to production when they include a change
# the deploys hold back (schema.REINDEXING_SETTINGS): one that makes the engine
# pass over every document, which takes hours and blocks indexing meanwhile.
#
#   bash /opt/archival-harvester/ops/reindex_settings.sh --check       changes nothing: what differs, and is now a good moment
#   bash /opt/archival-harvester/ops/reindex_settings.sh --when-idle   apply between archives; returns when it is done
#
# --when-idle asks the harvester to start no new archive (the same request a
# waiting harvester update makes), waits for the archive in progress and the
# engine to finish, stops the harvester, applies the settings, follows the
# engine's task to its end, and starts the harvester again. Search stays up
# throughout. The gateway must already run the schema.py to apply.
#
# It can wait a day or more. Run a copy from outside /opt/archival-harvester:
# a deploy rewrites the files there, and bash reads a script as it runs.
set -euo pipefail

# Overridable only so the test can run this against scratch containers.
HERE=${REINDEX_ROOT:-/opt/archival-harvester}
LOGS=${REINDEX_LOGS:-/opt/ingest-logs}
DATA=${REINDEX_DATA:-/opt/meili_data}
POLL=${REINDEX_POLL:-15}
MIN_FREE_GB=${REINDEX_MIN_FREE_GB:-25}
WAIT_HOURS=${REINDEX_WAIT_HOURS:-72}

say() { echo "$(date -Is) ▸ $*"; }
die() { echo "$(date -Is) ✗ $*" >&2; exit 1; }

MODE=${1:-}
[ "$MODE" = "--check" ] || [ "$MODE" = "--when-idle" ] || die "usage: reindex_settings.sh --check | --when-idle"

running() { [ "$(sudo docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null)" = true ]; }

# A request to the engine from inside its own container, so the master key is
# read from the container's environment and never shows on a command line.
api() {
  sudo docker exec -e REQ_PATH="$1" meilisearch sh -c '
    printf "header = \"Authorization: Bearer %s\"\n" "$MEILI_MASTER_KEY" \
      | curl -sf -m 60 -K - "http://127.0.0.1:7700$REQ_PATH"'
}
field() { python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"; }
queue_py() {
  sudo env INGEST_LOG_DIR="$LOGS" PYTHONDONTWRITEBYTECODE=1 \
    python3 -c "import sys; sys.path.insert(0, '$HERE'); import harvest_queue as q; $1"
}
engine_busy() { api "/tasks?statuses=enqueued,processing&limit=1" | field "d['total']"; }
free_gb() { echo $(( $(df -B1 --output=avail "$DATA" 2>/dev/null | tail -1 || echo 0) / 1000000000 )); }
settings_diff() { sudo docker exec gateway python apply_index_settings.py 2>&1; }

running meilisearch || die "The meilisearch container is not running."
running gateway || die "The gateway container is not running."

DIFF=$(settings_diff)
if echo "$DIFF" | grep -q "already matches schema.py"; then
  say "The index already matches schema.py. Nothing to apply."
  exit 0
fi
echo "$DIFF" | grep -v "^Nothing changed" | sed 's/^/    /'
echo "$DIFF" | grep -q "(rebuilds the index)" || die "Nothing here needs this script: a deploy applies these."

QUEUE=$(queue_py 's = q.read(); print("%s|%s" % (s["current"] or "", ",".join(s["pending"])))')
say "Harvester: ${QUEUE%%|*} in progress, queued: ${QUEUE#*|}. Engine: $(engine_busy) task(s) queued or running. Disk: $(free_gb) GB free."
if [ "$MODE" = "--check" ]; then
  say "Nothing changed. To apply between archives: bash $HERE/ops/reindex_settings.sh --when-idle"
  exit 0
fi

# --- hold the queue, wait for the moment ---------------------------------------
ID="settings-$(date +%Y%m%d%H%M%S)-$$"
HARVESTER_STOPPED=0
release() {
  queue_py "q.clear_update('$ID')" > /dev/null 2>&1 || true
  if [ $HARVESTER_STOPPED -eq 1 ]; then
    say "Starting the harvester again"
    sudo docker start harvester > /dev/null || echo "  ⚠ could not start the harvester: sudo docker start harvester"
  fi
}
trap release EXIT

# The harvester honours one such request at a time, and a newer one replaces an
# older one. A harvester update that is already waiting therefore goes first:
# asking now would cancel it (it did, once).
DEADLINE=$(( $(date +%s) + WAIT_HOURS * 3600 ))
OTHER_SAID=""
while true; do
  OTHER=$(queue_py 'u = q.pending_update(); print(u["id"] if u else "")')
  [ -z "$OTHER" ] && break
  [ "$OTHER" != "$OTHER_SAID" ] && say "waiting: harvester update $OTHER is to be applied first" && OTHER_SAID=$OTHER
  [ "$(date +%s)" -lt "$DEADLINE" ] || die "Gave up after $WAIT_HOURS hours waiting for harvester update $OTHER. Nothing was applied."
  sleep "$POLL"
done
queue_py "q.request_update('$ID', 'index-settings')"
say "Asked the harvester to start no new archive (request $ID). Waiting for it and the engine to finish."
LAST=""
while true; do
  queue_py "sys.exit(0 if q.touch_update('$ID') else 1)" || die "Another update request replaced this one. Nothing was applied."
  READY=$(queue_py "print(1 if q.update_ready() else 0)")
  BUSY=$(engine_busy || echo "?")
  [ "$READY" = 1 ] && [ "$BUSY" = 0 ] && break
  NOW="harvester $([ "$READY" = 1 ] && echo "between archives" || echo "mid-archive"), engine tasks: $BUSY"
  [ "$NOW" != "$LAST" ] && say "waiting: $NOW" && LAST=$NOW
  [ "$(date +%s)" -lt "$DEADLINE" ] || die "Gave up after $WAIT_HOURS hours; the moment never came. Nothing was applied."
  sleep "$POLL"
done

FREE=$(free_gb)
[ "$FREE" -ge "$MIN_FREE_GB" ] || die "Only $FREE GB free; the index grows while this runs (want $MIN_FREE_GB). Nothing was applied."

if running harvester; then
  say "Stopping the harvester for the duration (its queue is kept)"
  sudo docker stop -t 30 harvester > /dev/null
  HARVESTER_STOPPED=1
fi
queue_py "q.clear_update('$ID')" > /dev/null

# --- apply ------------------------------------------------------------------------
DOCS=$(api /indexes/records/stats | field "d['numberOfDocuments']")
PREVIOUS=$(api "/tasks?types=settingsUpdate&limit=1" | field "(d['results'] or [{'uid': -1}])[0]['uid']")
STARTED=$(date +%s)
say "Applying to $DOCS records, $FREE GB free"
sudo docker exec gateway python apply_index_settings.py --reindex 2>&1 | tail -1 | sed 's/^/    /'

TASK=""
for i in $(seq 1 30); do
  TASK=$(api "/tasks?types=settingsUpdate&limit=1" | field "(d['results'] or [{'uid': -1}])[0]['uid']")
  [ "$TASK" -gt "$PREVIOUS" ] && break
  TASK=""; sleep 2
done
[ -n "$TASK" ] || die "No settings task appeared in the engine. Check: sudo docker exec gateway python apply_index_settings.py"
say "The engine is working on it (task $TASK). Search stays up."

LAST_LOG=0
while true; do
  STATUS=$(api "/tasks/$TASK" | field "d['status']" || echo unknown)
  case "$STATUS" in
    succeeded) break ;;
    failed|canceled)
      api "/tasks/$TASK" | field "(d.get('error') or {}).get('message', '')" || true
      die "The settings task $STATUS after $(( ($(date +%s) - STARTED) / 60 )) min. The engine keeps the index as it was." ;;
  esac
  NOW=$(date +%s)
  if [ $((NOW - LAST_LOG)) -ge 300 ]; then
    LAST_LOG=$NOW
    say "$(( (NOW - STARTED) / 60 )) min, $(free_gb) GB free: $(api "/batches?statuses=processing&limit=1" \
      | field "' > '.join('%s %s/%s' % (s['currentStep'], s['finished'], s['total']) for s in ((d.get('results') or [{}])[0].get('progress') or {}).get('steps', [])[1:]) or 'no detail'" 2>/dev/null || echo "no detail")"
  fi
  sleep "$POLL"
done

# --- after -------------------------------------------------------------------------
NEW_DOCS=$(api /indexes/records/stats | field "d['numberOfDocuments']")
AFTER=""
for i in $(seq 1 10); do AFTER=$(settings_diff || true); echo "$AFTER" | grep -q "schema.py" && break; sleep 6; done
OK=1
echo "$AFTER" | grep -q "already matches schema.py" && echo "  OK    the index matches schema.py" || { echo "  FAIL  the index still differs:"; echo "$AFTER" | sed 's/^/        /'; OK=0; }
[ "$NEW_DOCS" = "$DOCS" ] && echo "  OK    $NEW_DOCS records, as before" || { echo "  FAIL  $NEW_DOCS records; there were $DOCS"; OK=0; }
[ $OK -eq 1 ] || die "Applied, but a check failed (above)."
say "Applied in $(( ($(date +%s) - STARTED) / 60 )) min. $(free_gb) GB free."
