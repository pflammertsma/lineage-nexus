#!/usr/bin/env bash
# Step 4: replace the live index with the verified rebuild. Search is offline
# for the duration of the file copy, roughly 20-30 minutes.
#
#   bash /opt/archival-harvester/ops/rebuild/swap.sh --yes
#   bash /opt/archival-harvester/ops/rebuild/swap.sh --resume --yes   (after an interrupted swap)
#
# The old index is deleted to make room; that cannot be undone. Until
# cleanup.sh runs, the verified rebuild stays on the temporary disk, so an
# interrupted or failed copy can always be redone with --resume.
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
  tool verify.py > "$WORK/verify-before-swap.log" 2>&1 \
    || { cat "$WORK/verify-before-swap.log"; die "Verification no longer passes. Nothing changed."; }
  say "Verified again just now."
fi

say "Stopping the copy tool, the harvester and the rebuild engine"
sudo docker rm -f rebuild-copy > /dev/null 2>&1 || true
sudo docker stop -t 30 harvester > /dev/null 2>&1 || true
sudo docker stop -t 120 meili-rebuild > /dev/null

say "Stopping production search"
sudo docker stop -t 120 meilisearch > /dev/null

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

say "Starting production search"
sudo docker start meilisearch > /dev/null
wait_healthy 7700 || die "Meilisearch did not come back. Check: sudo docker logs meilisearch. The rebuild is intact on $DATA; to retry: swap.sh --resume --yes"

if ! tool verify.py --live-only; then
  die "Production does not look right (above). The rebuild is intact on $DATA; to retry: swap.sh --resume --yes"
fi

echo "{\"swapped_at\": $(date +%s)}" | sudo tee "$WORK/swapped.json" > /dev/null
sudo rm -f "$WORK/swap_started"
say "Starting the harvester"
sudo docker start harvester > /dev/null 2>&1 || true

say "Swapped. Production now serves the rebuilt index."
say "Now, right away: bash $HERE/ops/rebuild/cleanup.sh   then delete the disk in the OCI console."
