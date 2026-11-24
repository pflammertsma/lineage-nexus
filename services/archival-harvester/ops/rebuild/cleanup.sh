#!/usr/bin/env bash
# Step 5: release the temporary disk so it can be deleted. Run it as soon as
# swap.sh has finished: the disk costs money for every hour it exists.
#
#   bash /opt/archival-harvester/ops/rebuild/cleanup.sh             after a successful swap
#   bash /opt/archival-harvester/ops/rebuild/cleanup.sh --abandon   give up before swapping;
#                                                                  production is untouched
source "$(dirname "$0")/common.sh"

ABANDON=0
[ "${1:-}" = "--abandon" ] && ABANDON=1

if mounted; then
  if sudo test -f "$WORK/swap_started"; then
    die "A swap is half done, and the temporary disk holds the only good index. Finish it first: swap.sh --resume --yes"
  fi
  if [ $ABANDON -eq 0 ] && ! sudo test -f "$WORK/swapped.json"; then
    die "Not swapped yet. To give up instead and leave production as it is: cleanup.sh --abandon"
  fi
  # Read before the disk goes away.
  ATTACHED=$(sudo cat "$WORK/attached.json" 2>/dev/null || echo '{}')
fi

say "Removing the rebuild containers"
sudo docker rm -f rebuild-copy meili-rebuild > /dev/null 2>&1 || true
if [ $ABANDON -eq 1 ]; then
  say "Starting the harvester again"
  sudo docker start harvester > /dev/null 2>&1 || true
fi

if mounted; then
  sync
  sudo umount "$MOUNT"
fi
sudo rmdir "$MOUNT" 2>/dev/null || true
sudo shred -u "$SECRETS/meili.env" 2>/dev/null || sudo rm -f "$SECRETS/meili.env"
sudo rmdir "$SECRETS" 2>/dev/null || true

if [ -n "${ATTACHED:-}" ] && [ "$ATTACHED" != '{}' ]; then
  python3 -c "
import json, time
a = json.loads('''$ATTACHED''')
hours = (time.time() - a['attached_at']) / 3600
print('▸ The temporary disk (%d GB) has been in use for %.0f hours: about \$%.2f so far.'
      % (a['size_gb'], hours, a['size_gb'] * 0.0425 * hours / (30.4 * 24)))"
fi

cat <<'EOF'
✓ The disk is unmounted and nothing on this server uses it. It is still billed
  until you delete it. Now, in the OCI console:

  1. Compute → Instances → your instance → Attached block volumes
     (Storage tab in the newer console) → lineage-rebuild-temp → ⋮ → Detach.
     Wait until it no longer appears in the list.
  2. Storage → Block Storage → Block Volumes → lineage-rebuild-temp → Terminate.
     If asked, do not keep any backups of it.
  3. Check the list: the volume shows as Terminated, or is gone.
EOF
