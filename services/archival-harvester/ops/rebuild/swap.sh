#!/usr/bin/env bash
# Step 6: replace the live index with the verified rebuild. Search is offline
# for the duration of the file copy, roughly 20-30 minutes.
#
#   bash /opt/archival-harvester/ops/rebuild/swap.sh --yes
#   bash /opt/archival-harvester/ops/rebuild/swap.sh --resume --yes   (after an interrupted swap)
#
# The old index is deleted to make room; that cannot be undone. Until
# cleanup.sh runs, the verified rebuild stays on the temporary disk, so an
# interrupted or failed copy can always be redone with --resume.
#
# This is also the engine upgrade: the rebuilt index was written by the target
# version, which the old production container cannot open. So production gets
# a new container, of the version its new index names (meili_image_for).
source "$(dirname "$0")/common.sh"

YES=0; RESUME=0
for arg in "$@"; do
  case "$arg" in --yes) YES=1 ;; --resume) RESUME=1 ;; *) die "usage: swap.sh [--resume] --yes" ;; esac
done

mounted || die "$MOUNT is not mounted."
sudo test -f "$WORK/verified.json" || die "Not verified. Run verify.sh first."
sudo test -f "$WORK/swapped.json" && die "Already swapped. Next: cleanup.sh"
if sudo test -f "$WORK/swap_started" && [ $RESUME -eq 0 ]; then
  die "A swap was started and did not finish. Run: swap.sh --resume --yes"
fi
if ! sudo test -f "$WORK/swap_started" && [ $RESUME -eq 1 ]; then
  die "No interrupted swap to resume. For a first swap: swap.sh --yes"
fi
[ $YES -eq 1 ] || die "This deletes the live index and copies the rebuild in its place. Re-run with --yes."

if [ $RESUME -eq 0 ]; then
  # Re-check what verify.py checked, in case anything changed since.
  # The work folder is root's: a plain redirect into it is refused.
  CHECK=$(tool verify.py 2>&1) || { echo "$CHECK"; die "Verification no longer passes. Nothing changed."; }
  echo "$CHECK" | sudo tee "$WORK/verify-before-swap.log" > /dev/null
  say "Verified again just now."
fi

# Read while a container that carries it is certain to exist.
KEY_FILE=$(key_file)

say "Stopping the copy tool, the harvester and the rebuild engine"
sudo docker rm -f rebuild-copy > /dev/null 2>&1 || true
sudo docker stop -t 30 harvester > /dev/null 2>&1 || true
sudo docker stop -t 120 meili-rebuild > /dev/null

say "Stopping production search"
sudo docker stop -t 120 meilisearch > /dev/null 2>&1 || true     # absent if a previous attempt got further

if [ $RESUME -eq 0 ]; then
  sudo touch "$WORK/swap_started"
  say "Deleting the old index ($(sudo du -sh "$LIVE_DATA/data.ms" | cut -f1))"
  sudo rm -rf "$LIVE_DATA/data.ms"
else
  say "Resuming: removing whatever a previous attempt copied"
  sudo rm -rf "$LIVE_DATA/data.ms"
fi

NEED=$(sudo du -sb "$DATA/data.ms" | cut -f1)
FREE=$(df -B1 --output=avail "$LIVE_DATA" | tail -1)
[ "$FREE" -gt "$NEED" ] || die "Only $((FREE / 1000000000)) GB free for a $((NEED / 1000000000)) GB index. Free space, then: swap.sh --resume --yes"

say "Copying the rebuilt index ($((NEED / 1000000000)) GB) into place"
if command -v rsync > /dev/null; then
  sudo rsync -a --info=progress2 "$DATA/data.ms" "$LIVE_DATA/"
else
  sudo cp -a "$DATA/data.ms" "$LIVE_DATA/"
fi
sync

IMAGE=$(meili_image_for "$LIVE_DATA")
say "Starting production search on $IMAGE"
# The old container is kept, stopped, until the new one has passed its checks.
if container_exists meilisearch-old; then
  sudo docker rm -f meilisearch > /dev/null 2>&1 || true     # a previous attempt's
elif container_exists meilisearch; then
  sudo docker rename meilisearch meilisearch-old
fi
run_meili meilisearch "$IMAGE" "$KEY_FILE" "$LIVE_DATA" 7700 always \
  -e MEILI_SERVER_PROVIDER="docker" > /dev/null
wait_healthy 7700 || die "Meilisearch did not come back. Check: sudo docker logs meilisearch. The rebuild is intact on $DATA; to retry: swap.sh --resume --yes"

if ! tool verify.py --live-only; then
  die "Production does not look right (above). The rebuild is intact on $DATA; to retry: swap.sh --resume --yes"
fi

echo "{\"swapped_at\": $(date +%s)}" | sudo tee "$WORK/swapped.json" > /dev/null
sudo rm -f "$WORK/swap_started"
sudo docker rm meilisearch-old > /dev/null 2>&1 || true
say "Starting the harvester"
sudo docker start harvester > /dev/null 2>&1 || true

say "Swapped. Production now serves the rebuilt index."
say "Now, right away: bash $HERE/ops/rebuild/cleanup.sh   then delete the disk in the OCI console."
