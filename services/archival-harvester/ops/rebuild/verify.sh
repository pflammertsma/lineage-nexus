#!/usr/bin/env bash
# Step 3: check the rebuilt index thoroughly. Changes nothing; swap.sh will
# not run until this has passed.
#
#   bash /opt/archival-harvester/ops/rebuild/verify.sh
source "$(dirname "$0")/common.sh"

mounted || die "$MOUNT is not mounted."
tool verify.py
