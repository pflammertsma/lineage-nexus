#!/usr/bin/env bash
# The Meilisearch version and container options. Sourced by deploy_meili.sh and
# by the index rebuild scripts (ops/rebuild), so that production and the
# rebuild engine are started the same way and cannot drift apart.

# The version new indexes are built with. Production follows the index it has
# on disk (meili_image_for), so changing this line alone upgrades nothing: the
# index rebuild (docs/runbooks/index-rebuild.md) is what moves production to it.
MEILI_TARGET_IMAGE=getmeili/meilisearch:v1.58

# The image that can open the index under data directory $1.
#
# An engine refuses to start on an index written by another minor version, so
# the index decides: its data.ms/VERSION file names the version that wrote it.
# With no index yet, the target version starts a fresh one.
meili_image_for() {
  local version
  version=$(sudo cat "$1/data.ms/VERSION" 2>/dev/null | tr -d '[:space:]' || true)
  if [[ "$version" =~ ^([0-9]+)\.([0-9]+)\.[0-9]+$ ]]; then
    echo "getmeili/meilisearch:v${BASH_REMATCH[1]}.${BASH_REMATCH[2]}"
  else
    echo "$MEILI_TARGET_IMAGE"
  fi
}

# run_meili <name> <image> <env_file> <data_dir> <port> <restart> [docker args...]
#
# Host networking, not -p 127.0.0.1:7700:7700: bridge-mode port mapping relays
# every request through docker-proxy, which is what stalled the harvester for
# 40 minutes on a single large POST. MEILI_HTTP_ADDR is bound to loopback only,
# so this does not open the port to the network.
#
# MEILI_MAX_INDEXING_MEMORY is 3GiB on an 11.9 GB host. The index is far bigger
# than RAM can cache, and the phases that dominate a batch (post-processing,
# finalizing) are page-cache-driven reads and writes, so every gigabyte handed
# to the indexer's own buffers is one taken from the cache they depend on. A
# smaller buffer means more spill-and-merge passes during extraction; if that
# phase becomes the bottleneck instead, this is the number to raise.
#
# Logs: INFO, capped at 3 x 50 MB. Docker keeps container logs without limit by
# default, and this one had reached 1.8 GB.
#
# The master key comes from <env_file>, never from an argument: an argument
# shows in the host's process list.
run_meili() {
  local name="$1" image="$2" env_file="$3" data_dir="$4" port="$5" restart="$6"
  shift 6
  sudo docker run -d --name "$name" \
    --restart "$restart" \
    --log-opt max-size=50m --log-opt max-file=3 \
    --net=host \
    -v "$data_dir":/meili_data \
    --env-file "$env_file" \
    -e MEILI_ENV="production" \
    -e MEILI_LOG_LEVEL="INFO" \
    -e MEILI_MAX_INDEXING_MEMORY="3GiB" \
    -e MEILI_HTTP_ADDR="127.0.0.1:$port" \
    "$@" \
    "$image"
}
