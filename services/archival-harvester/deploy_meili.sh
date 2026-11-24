#!/usr/bin/env bash
set -e

# Deployment / configuration script for self-hosted Meilisearch instance on production host.
#
# The master key arrives in a file, never as an argument: an argument shows in
# the host's process list and in the deploy's own output, and so did the
# `-e MEILI_MASTER_KEY=...` this used to pass to docker run. deploy.mjs writes
# the file; it is shredded however this script ends.
ENV_FILE=/opt/archival-harvester/.meili.env
trap 'shred -u "$ENV_FILE" 2>/dev/null || rm -f "$ENV_FILE"' EXIT

# The version and the container's options (and the reasons for them).
source "$(dirname "$0")/meili_engine.sh"

if ! grep -qE '^MEILI_MASTER_KEY=.+' "$ENV_FILE" 2>/dev/null; then
  echo "✗ Error: $ENV_FILE with MEILI_MASTER_KEY is required (deploy with pnpm deploy:meili)."
  exit 1
fi

sudo mkdir -p /opt/meili_data

# The index on disk picks the version: a v1.58 engine will not open a v1.12
# index, and the other way round. So this deploy can never take search down by
# starting the wrong one, before or after the index rebuild.
IMAGE=$(meili_image_for /opt/meili_data)
echo "▸ Deploying / updating Meilisearch container: $IMAGE (3GiB indexing RAM, capped logs)..."
if [ "$IMAGE" != "$MEILI_TARGET_IMAGE" ]; then
  echo "  The index on disk was written by this version. $MEILI_TARGET_IMAGE arrives with the index rebuild."
fi

sudo docker stop meilisearch 2>/dev/null || true
sudo docker rm meilisearch 2>/dev/null || true

run_meili meilisearch "$IMAGE" "$ENV_FILE" /opt/meili_data 7700 always \
  -e MEILI_SERVER_PROVIDER="docker"

echo "✓ Meilisearch deployment complete."
