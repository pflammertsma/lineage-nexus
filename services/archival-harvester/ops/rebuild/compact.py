# -*- coding: utf-8 -*-
"""
Compacts the rebuilt index before it is verified and swapped in.

A freshly built index carries about a tenth of its size as slack (measured on a
sample: 3.10 kB per record before, 2.81 kB after; TODO.md A2j), and a clone of
production's a quarter. The engine writes a second, tight copy beside the first
(data.mdb.cpy, in the index's own folder) and then drops the first, so it needs
free space for what the index actually uses. It does not check for that itself.
The temporary disk is the one place there is room; the main disk never will be.

Optional by design: with too little room it skips itself and says so, and
verify.sh and swap.sh carry on with the index as it is.

Started by ops/rebuild/compact.sh.
"""
import os
import sys
import time

import common as c

MARGIN_BYTES = 5 * 10**9


def index_bytes():
    total = 0
    for folder, _, files in os.walk(os.path.join(c.REBUILD_DATA_DIR, "data.ms", "indexes")):
        total += sum(os.path.getsize(os.path.join(folder, name)) for name in files)
    return total


def main():
    if not (c.load("copy.json") or {}).get("done"):
        print("The copy has not finished. Run status.sh; compact after it reports complete.")
        return 1
    if c.load("swapped.json") or os.path.exists(os.path.join(c.WORK, "swap_started")):
        print("The swap has started; it is too late to compact.")
        return 1
    done = c.load("compacted.json")
    if done and not done.get("skipped"):
        print("Already compacted: %.1f GB -> %.1f GB. Next: verify.sh" % (done["before"] / 1e9, done["after"] / 1e9))
        return 0
    c.wait_idle(c.REBUILD, poll=10, say=lambda n: print("waiting for the rebuild engine: %d tasks" % n, flush=True))

    before = index_bytes()
    stat = os.statvfs(c.REBUILD_DATA_DIR)
    free = stat.f_bavail * stat.f_frsize
    # The tight copy holds what the index uses, which the engine reports; the
    # file's own size is the most it could be.
    used = c.call(c.REBUILD, "GET", "/indexes/%s/stats" % c.INDEX).get("usedIndexSize")
    need = min(before, int(used * 1.05)) if used else before
    if free < need + MARGIN_BYTES:
        print("Skipped: compacting this %.1f GB index needs %.1f GB free, and the temporary disk "
              "has %.1f GB. The index is fine as it is. Next: verify.sh"
              % (before / 1e9, (need + MARGIN_BYTES) / 1e9, free / 1e9))
        c.save("compacted.json", {"skipped": True, "before": before, "free": free, "at": time.time()})
        return 0

    started = time.time()
    task = c.call(c.REBUILD, "POST", "/indexes/%s/compact" % c.INDEX)
    print("Compacting %.1f GB (task %s). Search on production is unaffected." % (before / 1e9, task["taskUid"]), flush=True)
    last = started
    while True:
        state = c.call(c.REBUILD, "GET", "/tasks/%s" % task["taskUid"])
        if state["status"] in ("succeeded", "failed", "canceled"):
            break
        if time.time() - last >= 300:
            last = time.time()
            print("  still compacting, %s so far" % c.duration(last - started), flush=True)
        time.sleep(5)
    if state["status"] != "succeeded":
        print("Compaction %s: %s\nThe index is unchanged and still usable. Next: verify.sh"
              % (state["status"], (state.get("error") or {}).get("message", "")))
        return 1

    after = index_bytes()
    c.save("compacted.json", {"before": before, "after": after, "seconds": int(time.time() - started), "at": time.time()})
    # The files verify.sh looked at are no longer the ones that will be swapped in.
    try:
        os.remove(os.path.join(c.WORK, "verified.json"))
    except OSError:
        pass
    print("Compacted in %s: %.1f GB -> %.1f GB (%.0f%% smaller). Next: verify.sh" % (
        c.duration(time.time() - started), before / 1e9, after / 1e9, 100.0 * (before - after) / max(1, before)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
