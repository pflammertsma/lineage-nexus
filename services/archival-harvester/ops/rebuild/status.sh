#!/usr/bin/env bash
# Any time: progress, the next step, and what the temporary disk has cost so far.
#
#   bash /opt/archival-harvester/ops/rebuild/status.sh
source "$(dirname "$0")/common.sh"

mounted || die "$MOUNT is not mounted: no rebuild in progress (or run prepare.sh after a reboot)."
tool status.py
for c in meili-rebuild rebuild-copy harvester meilisearch meilisearch-old; do
  printf '  container %-14s %s\n' "$c" "$(sudo docker inspect -f '{{.State.Status}}' "$c" 2>/dev/null || echo absent)"
done
