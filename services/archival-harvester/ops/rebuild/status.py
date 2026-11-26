# -*- coding: utf-8 -*-
"""How far the rebuild is, and what the temporary disk has cost so far."""
import os
import sys
import time

import common as c

# Balanced performance: storage $0.0255 + 10 VPUs $0.017 per GB-month (Oracle
# price list, November 2026). Billed per second.
USD_PER_GB_MONTH = 0.0425


def main():
    now = time.time()
    attached = c.load("attached.json") or {}
    copy_state = c.load("copy.json") or {}

    if attached:
        hours = (now - attached["attached_at"]) / 3600
        cost = attached["size_gb"] * USD_PER_GB_MONTH * hours / (30.4 * 24)
        print("Temporary disk: %d GB, in use for %s, about $%.2f so far ($%.2f per day)" % (
            attached["size_gb"], c.duration(now - attached["attached_at"]), cost,
            attached["size_gb"] * USD_PER_GB_MONTH / 30.4))

    if not copy_state:
        print("Copy: not started (clone.sh, or copy.sh to re-index every record)")
    elif copy_state.get("done"):
        compacted = c.load("compacted.json")
        print("%s: complete, %d documents. Next: %s" % (
            "Clone" if copy_state.get("method") == "clone" else "Copy",
            copy_state["total"], "verify.sh" if compacted else "compact.sh, then verify.sh"))
        if compacted and compacted.get("skipped"):
            print("Compaction: skipped, not enough room on the temporary disk")
        elif compacted:
            print("Compaction: done, %.1f GB -> %.1f GB" % (compacted["before"] / 1e9, compacted["after"] / 1e9))
    else:
        pct = 100.0 * copy_state["offset"] / max(1, copy_state["total"])
        age = now - copy_state.get("updated", now)
        print("Copy: %d / %d documents sent (%.1f%%), %.0f docs/s, about %s left%s" % (
            copy_state["offset"], copy_state["total"], pct, copy_state.get("rate_per_second") or 0,
            c.duration(copy_state.get("eta_seconds")),
            "  (no progress for %s: is copy.sh running?)" % c.duration(age) if age > 900 else ""))

    try:
        print("Rebuild engine: %d documents indexed, %d batches waiting" % (
            c.count(c.REBUILD), c.busy_tasks(c.REBUILD)))
    except Exception as exc:
        print("Rebuild engine: not reachable (%s)" % exc)

    size = 0
    for folder, _, files in os.walk(c.REBUILD_DATA_DIR):
        size += sum(os.path.getsize(os.path.join(folder, f)) for f in files)
    stat = os.statvfs(c.REBUILD_DATA_DIR)
    print("Rebuild index on disk: %.1f GB (temporary disk %.1f GB free)" % (
        size / 1e9, stat.f_bavail * stat.f_frsize / 1e9))
    stat = os.statvfs(c.LIVE_DATA_DIR)
    print("Main disk: %.1f GB free" % (stat.f_bavail * stat.f_frsize / 1e9))

    if c.load("verified.json"):
        print("Verified: yes. Next: swap.sh")
    if c.load("swapped.json"):
        print("Swapped: yes. Next: cleanup.sh, then delete the disk in the OCI console")
    return 0


if __name__ == "__main__":
    sys.exit(main())
