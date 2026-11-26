#!/usr/bin/env bash
# Step 4, the fast way: copy production's index files to the temporary disk as
# they are, and open them with the rebuild engine. An hour, not days, because
# no record is indexed again. compact.sh then removes the slack, which is what
# makes the file smaller.
#
#   bash /opt/archival-harvester/ops/rebuild/clone.sh
#
# Only for an index that already has schema.py's settings (apply them in place
# with ops/reindex_settings.sh); otherwise copy.sh builds a fresh one. Search
# stays up: the files are read, never written, and the copy is thrown away if
# production wrote anything while it was made.
source "$(dirname "$0")/common.sh"

mounted || die "$MOUNT is not mounted. Run prepare.sh first."
container_exists meili-rebuild || die "The rebuild engine is not there. Run prepare.sh first."
if container_exists harvester && [ "$(sudo docker inspect -f '{{.State.Running}}' harvester)" = true ]; then
  die "The harvester is running; it must stay stopped from here to the swap. Run prepare.sh."
fi
sudo test -f "$WORK/swap_started" && die "A swap is half done. Finish it: swap.sh --resume --yes"
sudo test -f "$WORK/swapped.json" && die "Already swapped. Next: cleanup.sh"
sudo docker start meili-rebuild > /dev/null
wait_healthy "$PORT" || die "The rebuild engine did not start. sudo docker logs meili-rebuild"

tool clone.py before || exit 1

NEED=$(sudo du -sb "$LIVE_DATA/data.ms" | cut -f1)
FREE=$(df -B1 --output=avail "$MOUNT" | tail -1)
[ "$FREE" -gt $((NEED + 5000000000)) ] \
  || die "The temporary disk has $((FREE / 1000000000)) GB free for a $((NEED / 1000000000)) GB index."

# Every file of the index but LMDB's lock files, which record who is reading
# and change with every search; an engine makes its own.
fingerprint() { sudo find "$LIVE_DATA/data.ms" -type f ! -name lock.mdb -printf '%P %s %T@\n' | sort; }

say "Stopping the rebuild engine and emptying its folder"
sudo docker stop -t 60 meili-rebuild > /dev/null
sudo rm -rf "$DATA/data.ms"

BEFORE=$(fingerprint)
say "Copying production's index ($((NEED / 1000000000)) GB) to the temporary disk. Search stays up, a little slower."
if command -v rsync > /dev/null; then
  sudo nice -n 10 rsync -a --exclude lock.mdb --info=progress2 "$LIVE_DATA/data.ms" "$DATA/"
else
  sudo nice -n 10 cp -a "$LIVE_DATA/data.ms" "$DATA/"
  sudo find "$DATA/data.ms" -name lock.mdb -delete
fi
sync
if [ "$BEFORE" != "$(fingerprint)" ]; then
  sudo rm -rf "$DATA/data.ms"
  die "Production's index changed while it was copied, so the copy was thrown away. Nothing else changed. Run clone.sh again."
fi

say "Starting the rebuild engine on the copy"
sudo docker start meili-rebuild > /dev/null
wait_healthy "$PORT" || die "The rebuild engine did not open the copy. sudo docker logs meili-rebuild"
tool clone.py after || die "The clone did not pass its checks (above). Production is untouched."

say "Cloned. Next: bash $HERE/ops/rebuild/compact.sh   then verify.sh"
