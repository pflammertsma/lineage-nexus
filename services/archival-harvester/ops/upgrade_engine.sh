#!/usr/bin/env bash
# One-off: upgrade production's search index in place to the Meilisearch version
# meili_engine.sh names, without rebuilding it.
#
#   bash /opt/archival-harvester/ops/upgrade_engine.sh --check   changes nothing in production:
#                                                                reports readiness, downloads the image
#   bash /opt/archival-harvester/ops/upgrade_engine.sh --yes     upgrades
#
# The new engine converts the index where it lies (--upgrade-db). That cannot be
# undone and there is no copy: the server has no room for one. If the conversion
# itself fails, the index is rebuilt by harvesting every archive again.
#
# What can go wrong before the conversion starts is covered: if the new engine
# does not start and the index is untouched, the old container is put back.
set -euo pipefail

# Overridable only so the test can run this against scratch containers.
HERE=${UPGRADE_ROOT:-/opt/archival-harvester}
DATA=${UPGRADE_DATA:-/opt/meili_data}
LOGS=${UPGRADE_LOGS:-/opt/ingest-logs}
SECRETS=${UPGRADE_SECRETS:-/run/lineage-upgrade}     # tmpfs, root only
DB_FLAG=${UPGRADE_DB_ENV:-MEILI_UPGRADE_DB}          # the test breaks this to make the new engine refuse
MIN_FREE_GB=${UPGRADE_MIN_FREE_GB:-20}
RECORD=$LOGS/engine_upgrade

source "$HERE/meili_engine.sh"
TARGET=$MEILI_TARGET_IMAGE

say() { echo "▸ $*"; }
die() { echo "✗ $*" >&2; exit 1; }

MODE=${1:-}
[ "$MODE" = "--check" ] || [ "$MODE" = "--yes" ] || die "usage: upgrade_engine.sh --check | --yes"

container_exists() { sudo docker container inspect "$1" > /dev/null 2>&1; }
running() { [ "$(sudo docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null)" = true ]; }

# GET or POST against the engine in container $1, from inside it, so the master
# key is read from the container's own environment and never shows on a command
# line here or there (curl takes the header from standard input).
api() {
  local container="$1" path="$2" body="${3:-}"
  sudo docker exec -e REQ_PATH="$path" -e REQ_BODY="$body" "$container" sh -c '
    if [ -n "$REQ_BODY" ]; then set -- -X POST -H "Content-Type: application/json" --data "$REQ_BODY"; else set --; fi
    printf "header = \"Authorization: Bearer %s\"\n" "$MEILI_MASTER_KEY" \
      | curl -sf -m 60 -K - "$@" "http://127.0.0.1:7700$REQ_PATH"'
}
field() { python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"; }

index_version() {
  sudo docker run --rm --entrypoint cat -v "$DATA":/d:ro "$TARGET" /d/data.ms/VERSION 2>/dev/null | tr -d '[:space:]'
}
minor() { echo "$1" | sed -E 's/^v?([0-9]+\.[0-9]+).*/\1/'; }

queue_py() {
  sudo env INGEST_LOG_DIR="$LOGS" PYTHONDONTWRITEBYTECODE=1 \
    python3 -c "import sys; sys.path.insert(0, '$HERE'); import harvest_queue as q; $1"
}

# Five searches whose answers must be the same afterwards.
PROBES='Jansen|Jan de Vries|Maria|Lammertsma|Cornelia Pieters'
probe() {
  local container="$1" q out=""
  local IFS='|'
  for q in $PROBES; do
    out+="$q: $(api "$container" /indexes/records/search "{\"q\": \"$q\", \"limit\": 20, \"attributesToRetrieve\": [\"id\"]}" \
      | field "' '.join(h['id'] for h in d['hits'])")"$'\n'
  done
  printf '%s' "$out"
}

# --- readiness -----------------------------------------------------------------
container_exists meilisearch && running meilisearch || die "The meilisearch container is not running."
RUNNING=$(api meilisearch /version | field "d['pkgVersion']")
TARGET_MINOR=$(minor "${TARGET##*:}")
say "Production runs Meilisearch $RUNNING; the target is $TARGET"
[ "$(minor "$RUNNING")" != "$TARGET_MINOR" ] || die "Already on $TARGET_MINOR. Nothing to do."

if ! sudo docker image inspect "$TARGET" > /dev/null 2>&1; then
  say "Downloading $TARGET (production is not touched)"
  sudo docker pull -q "$TARGET" > /dev/null
fi

ON_DISK=$(index_version)
[ "$(minor "$ON_DISK")" = "$(minor "$RUNNING")" ] || die "The index on disk says version '$ON_DISK', the engine $RUNNING. Not touching it."
DOCS=$(api meilisearch /indexes/records/stats | field "d['numberOfDocuments']")
BUSY=$(api meilisearch "/tasks?statuses=enqueued,processing&limit=1" | field "d['total']")
FREE_GB=$(( $(df -B1 --output=avail "$DATA" 2>/dev/null | tail -1 || echo 0) / 1000000000 ))
QUEUE=$(queue_py 's = q.read(); u = q.pending_update(); print("%s|%s|%s" % (s["current"] or "", ",".join(s["pending"]), "update" if u else ""))')
CURRENT=${QUEUE%%|*}; REST=${QUEUE#*|}; PENDING=${REST%%|*}; UPDATE=${REST#*|}

READY=1
note() { echo "  $1  $2"; [ "$1" = "OK  " ] || READY=0; }
note "OK  " "index on disk: version $ON_DISK, $DOCS records"
[ "$BUSY" = 0 ] && note "OK  " "the engine has nothing queued or indexing" \
  || note "WAIT" "the engine is still indexing ($BUSY task(s) queued or running)"
[ -z "$CURRENT" ] && note "OK  " "the harvester is between archives (queued: ${PENDING:-none})" \
  || note "WAIT" "the harvester is in the middle of $CURRENT"
[ -z "$UPDATE" ] && note "OK  " "no harvester update is waiting to be applied" \
  || note "WAIT" "a harvester update is waiting to be applied; let it finish first"
[ "$FREE_GB" -ge "$MIN_FREE_GB" ] && note "OK  " "$FREE_GB GB free on the index's disk" \
  || note "STOP" "only $FREE_GB GB free on the index's disk (want $MIN_FREE_GB)"
! container_exists meilisearch-old && note "OK  " "no leftover meilisearch-old container" \
  || note "STOP" "a meilisearch-old container exists from an earlier attempt; look at it first"

if [ "$MODE" = "--check" ]; then
  [ $READY -eq 1 ] && say "Ready. To upgrade: bash $HERE/ops/upgrade_engine.sh --yes" || say "Not ready yet."
  exit 0
fi
[ $READY -eq 1 ] || die "Not ready (above). Nothing was changed."

# --- before ------------------------------------------------------------------------
sudo mkdir -p "$RECORD" "$SECRETS"
sudo chmod 700 "$SECRETS"
probe meilisearch | sudo tee "$RECORD/before.txt" > /dev/null
echo "$DOCS" | sudo tee "$RECORD/before.count" > /dev/null
sudo docker inspect meilisearch --format '{{range .Config.Env}}{{println .}}{{end}}' \
  | grep '^MEILI_MASTER_KEY=' | sudo tee "$SECRETS/meili.env" > /dev/null
sudo chmod 600 "$SECRETS/meili.env"
sudo test -s "$SECRETS/meili.env" || die "Could not read the master key from the meilisearch container. Nothing was changed."
trap 'sudo shred -u "$SECRETS/meili.env" 2>/dev/null || sudo rm -f "$SECRETS/meili.env"; sudo rmdir "$SECRETS" 2>/dev/null || true' EXIT

HARVESTER_WAS_RUNNING=0
if container_exists harvester && running harvester; then
  HARVESTER_WAS_RUNNING=1
  say "Stopping the harvester for the duration (its queue is kept)"
  sudo docker stop -t 30 harvester > /dev/null
fi
start_harvester_again() {
  if [ $HARVESTER_WAS_RUNNING -eq 1 ]; then
    say "Starting the harvester again"
    sudo docker start harvester > /dev/null || echo "  ⚠ could not start the harvester: sudo docker start harvester"
  fi
}

# --- the upgrade ---------------------------------------------------------------------
STARTED=$(date +%s)
say "Stopping production search ($RUNNING)"
sudo docker stop -t 120 meilisearch > /dev/null
sudo docker rename meilisearch meilisearch-old

say "Starting $TARGET on the same index, told to upgrade it"
run_meili meilisearch "$TARGET" "$SECRETS/meili.env" "$DATA" 7700 always \
  -e MEILI_SERVER_PROVIDER="docker" -e "$DB_FLAG=true" > /dev/null

put_old_back() {
  sudo docker rm -f meilisearch > /dev/null 2>&1 || true
  sudo docker rename meilisearch-old meilisearch
  sudo docker start meilisearch > /dev/null
}

# Until it answers. While the index still carries the old version nothing has
# been converted, so a new engine that will not come up is simply replaced by
# the old one. Once the version on disk has changed there is no going back, and
# this waits however long the conversion takes.
WAITED=0
until api meilisearch /health > /dev/null 2>&1; do
  sleep 5; WAITED=$((WAITED + 5))
  NOW_ON_DISK=$(index_version || true)
  if [ "$NOW_ON_DISK" = "$ON_DISK" ] && { [ $WAITED -ge 180 ] || [ "$(sudo docker inspect -f '{{.RestartCount}}' meilisearch 2>/dev/null || echo 0)" -ge 2 ]; }; then
    echo "--- the new engine's log:"; sudo docker logs --tail 15 meilisearch 2>&1 | cut -c1-300 || true
    say "The new engine did not start and the index is untouched (still $ON_DISK). Putting $RUNNING back."
    put_old_back
    start_harvester_again
    die "Not upgraded. Production is back on $RUNNING, unchanged."
  fi
  [ $((WAITED % 60)) -eq 0 ] && say "waiting for the new engine, ${WAITED}s (index on disk: ${NOW_ON_DISK:-unreadable})"
done
say "The new engine answers after ${WAITED}s. Search is back; the conversion runs as a task."

LAST=0
while true; do
  TASK=$(api meilisearch "/tasks?types=upgradeDatabase&limit=1" || echo '{}')
  STATUS=$(echo "$TASK" | field "(d.get('results') or [{}])[0].get('status', 'none')")
  case "$STATUS" in
    succeeded) break ;;
    failed|canceled)
      echo "$TASK" | field "(d['results'][0].get('error') or {}).get('message', '')"
      die "The conversion $STATUS. The index may be partly converted; the old engine cannot open it. See: sudo docker logs meilisearch" ;;
    none) [ "$(api meilisearch /version | field "d['pkgVersion']" | cut -d. -f1,2)" = "$TARGET_MINOR" ] && [ "$(minor "$(index_version)")" = "$TARGET_MINOR" ] && break ;;
  esac
  NOW=$(date +%s)
  if [ $((NOW - LAST)) -ge 60 ]; then
    LAST=$NOW
    say "converting ($STATUS), $(( (NOW - STARTED) / 60 )) min so far: $(api meilisearch "/batches?statuses=processing&limit=1" \
      | field "'; '.join('%s %s/%s' % (s['currentStep'], s['finished'], s['total']) for s in ((d.get('results') or [{}])[0].get('progress') or {}).get('steps', [])) or 'no detail'" 2>/dev/null || echo "no detail")"
  fi
  sleep 5
done

# --- after ---------------------------------------------------------------------------
# The upgrade flag has done its work; production runs as deploy_meili.sh starts it.
say "Converted. Restarting once without the upgrade flag"
sudo docker stop -t 120 meilisearch > /dev/null
sudo docker rm meilisearch > /dev/null
run_meili meilisearch "$TARGET" "$SECRETS/meili.env" "$DATA" 7700 always \
  -e MEILI_SERVER_PROVIDER="docker" > /dev/null
for i in $(seq 1 120); do api meilisearch /health > /dev/null 2>&1 && break; sleep 5; done
api meilisearch /health > /dev/null || die "The upgraded engine did not come back after the restart. See: sudo docker logs meilisearch"

FAILED=0
check() { echo "  $1  $2"; [ "$1" = "OK  " ] || FAILED=1; }
NEW=$(api meilisearch /version | field "d['pkgVersion']")
NEW_DOCS=$(api meilisearch /indexes/records/stats | field "d['numberOfDocuments']")
probe meilisearch | sudo tee "$RECORD/after.txt" > /dev/null
[ "$(minor "$NEW")" = "$TARGET_MINOR" ] && check "OK  " "engine version $NEW" || check "FAIL" "engine version is $NEW"
[ "$(minor "$(index_version)")" = "$TARGET_MINOR" ] && check "OK  " "index on disk: version $(index_version)" || check "FAIL" "index on disk says $(index_version)"
[ "$NEW_DOCS" = "$DOCS" ] && check "OK  " "$NEW_DOCS records, as before" || check "FAIL" "$NEW_DOCS records; there were $DOCS"
sudo cmp -s "$RECORD/before.txt" "$RECORD/after.txt" && check "OK  " "the five probe searches return the same records in the same order" \
  || check "FAIL" "probe searches differ: sudo diff $RECORD/before.txt $RECORD/after.txt"

if [ $FAILED -eq 0 ]; then
  sudo docker rm meilisearch-old > /dev/null 2>&1 || true
  start_harvester_again
  say "Upgraded $RUNNING -> $NEW in $(( ($(date +%s) - STARTED) / 60 )) min."
else
  die "Upgraded to $NEW, but a check failed (above). The harvester is left stopped and meilisearch-old kept, for a look."
fi
