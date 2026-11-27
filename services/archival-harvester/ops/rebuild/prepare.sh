#!/usr/bin/env bash
# Step 1 on the host: format and mount the temporary disk, stop the harvester,
# and start a second Meilisearch on the temporary disk.
#
#   bash /opt/archival-harvester/ops/rebuild/prepare.sh
#
# Safe to run again (after a reboot, say): an already prepared disk is mounted
# and reused, never formatted twice.
source "$(dirname "$0")/common.sh"

# --- the disk ----------------------------------------------------------------
[ -e "$DEVICE" ] || die "$DEVICE does not exist. Attach the volume in the OCI console with that device path (runbook step 2)."
REAL=$(readlink -f "$DEVICE")
ROOT_DISK=/dev/$(lsblk -no PKNAME "$(findmnt -no SOURCE /)")
[ "$REAL" != "$ROOT_DISK" ] || die "$DEVICE is the main disk ($ROOT_DISK). Refusing."
[ -z "$(lsblk -no MOUNTPOINT "$REAL" | tr -d '[:space:]')" ] || mounted \
  || die "$REAL is mounted somewhere else. Refusing."

FSTYPE=$(sudo blkid -o value -s TYPE "$REAL" || true)
FSLABEL=$(sudo blkid -o value -s LABEL "$REAL" || true)
if [ -z "$FSTYPE" ]; then
  [ -z "$(lsblk -no NAME "$REAL" | tail -n +2)" ] || die "$REAL has partitions. Is this the right volume?"
  say "Formatting $REAL ($(lsblk -dno SIZE "$REAL")) as ext4, label $LABEL"
  sudo mkfs.ext4 -q -m 0 -L "$LABEL" "$REAL"
elif [ "$FSLABEL" != "$LABEL" ]; then
  die "$REAL already holds a $FSTYPE filesystem labelled '$FSLABEL'. Refusing to touch it."
fi

if ! mounted; then
  sudo mkdir -p "$MOUNT"
  # Not in /etc/fstab on purpose: a boot must never wait for a disk that is
  # about to be deleted.
  sudo mount "$REAL" "$MOUNT"
fi
sudo mkdir -p "$DATA" "$WORK"
if ! sudo test -f "$WORK/attached.json"; then
  # In Oracle's GB (2^30 bytes): the size it shows, and the one it bills.
  SIZE_GB=$(( $(lsblk -dbno SIZE "$REAL") / 1073741824 ))
  echo "{\"attached_at\": $(date +%s), \"size_gb\": $SIZE_GB}" | sudo tee "$WORK/attached.json" > /dev/null
fi
say "Mounted at $MOUNT: $(df -h "$MOUNT" | tail -1 | awk '{print $2" total, "$4" free"}')"

# --- the admin panel ------------------------------------------------------------
# Reports the rebuild's progress for as long as the disk is attached; a second
# one started here ends at once.
sudo nohup setsid python3 "$HERE/ops/rebuild/report.py" > /dev/null 2>&1 < /dev/null &

# --- the harvester -------------------------------------------------------------
# Nothing may write to the live index while it is copied. An archive the
# harvester stopped for lack of disk space is fine: it stays queued.
if container_exists harvester && [ "$(sudo docker inspect -f '{{.State.Running}}' harvester)" = true ]; then
  queue_py "
s = q.read(); w = q.worker_status()
held = (w.get('held') or {}).get('reason')
sys.exit(0 if not s['current'] or held == 'low_disk' else 1)" \
    || die "The harvester is in the middle of an archive. Wait for it, or remove queued archives in the admin panel."
  say "Stopping the harvester for the duration (its queue is kept)"
  sudo docker stop -t 30 harvester > /dev/null
fi

# --- the rebuild engine ---------------------------------------------------------
if ! container_exists meili-rebuild; then
  say "Starting the rebuild engine ($MEILI_IMAGE) on port $PORT"
  KEY_FILE=$(key_file)
  run_meili meili-rebuild "$MEILI_IMAGE" "$KEY_FILE" "$DATA" "$PORT" unless-stopped \
    -e MEILI_NO_ANALYTICS=true > /dev/null
else
  sudo docker start meili-rebuild > /dev/null
fi
wait_healthy "$PORT" || die "The rebuild engine did not start. sudo docker logs meili-rebuild"

say "Prepared. Next: bash $HERE/ops/rebuild/copy.sh"
