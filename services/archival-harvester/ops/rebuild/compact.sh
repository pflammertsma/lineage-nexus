#!/usr/bin/env bash
# Step 5a, after the copy is complete: compact the rebuilt index, about a tenth
# smaller. Skips itself if the temporary disk has no room for it. Run verify.sh
# afterwards (again, if it already passed).
#
#   bash /opt/archival-harvester/ops/rebuild/compact.sh
source "$(dirname "$0")/common.sh"

mounted || die "$MOUNT is not mounted."
container_exists meili-rebuild || die "The rebuild engine is not running. Run prepare.sh first."
tool compact.py
