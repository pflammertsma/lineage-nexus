#!/usr/bin/env bash
# Step 2: copy every document into the rebuild engine. Runs in the background
# (a container named rebuild-copy) and picks up where it left off if it is
# interrupted or run again. Follow it with status.sh.
#
#   bash /opt/archival-harvester/ops/rebuild/copy.sh
source "$(dirname "$0")/common.sh"

mounted || die "$MOUNT is not mounted. Run prepare.sh first."
container_exists meili-rebuild || die "The rebuild engine is not running. Run prepare.sh first."
if container_exists harvester && [ "$(sudo docker inspect -f '{{.State.Running}}' harvester)" = true ]; then
  die "The harvester is running; it must stay stopped during the copy. Run prepare.sh."
fi
if container_exists rebuild-copy && [ "$(sudo docker inspect -f '{{.State.Running}}' rebuild-copy)" = true ]; then
  say "The copy is already running. Progress: bash $HERE/ops/rebuild/status.sh"
  exit 0
fi
sudo docker rm rebuild-copy > /dev/null 2>&1 || true

sudo docker run -d --name rebuild-copy \
  --restart on-failure:5 \
  --log-opt max-size=20m --log-opt max-file=3 \
  --net=host --env-file "$(key_file)" \
  -v "$WORK":/work \
  "$TOOL_IMAGE" python ops/rebuild/copy_documents.py > /dev/null

sleep 5
sudo docker logs rebuild-copy 2>&1 | tail -3
say "Copy running. Progress: bash $HERE/ops/rebuild/status.sh   Log: sudo docker logs -f rebuild-copy"
say "When it is complete: bash $HERE/ops/rebuild/compact.sh"
