# -*- coding: utf-8 -*-
"""
Checks the rebuild index before anything is deleted, and writes
/work/verified.json only if every check passes. swap.sh refuses without it.

  - the same number of documents as the live index, and nothing left to index
  - schema.py's settings, exactly
  - 300 documents sampled across the index, each identical to its live
    original once the dropped fields are taken out
  - 30 of them found by searching their own names, as they are in the live index
  - room on the main disk for the new index once the old one is removed

Also run by swap.sh with --live-only after the swap, to check production.
"""
import os
import random
import sys
import time

import common as c

SAMPLES = 300
SEARCHES = 30
SPACE_MARGIN_BYTES = 5 * 10**9


def mdb_bytes(root):
    total = 0
    for folder, _, files in os.walk(root):
        for name in files:
            total += os.path.getsize(os.path.join(folder, name))
    return total


def main(argv):
    failures = []

    def check(label, ok, detail=""):
        print("  %s  %s%s" % ("OK  " if ok else "FAIL", label, (": " + detail) if detail else ""), flush=True)
        if not ok:
            failures.append(label)

    if "--live-only" in argv:
        # After the swap: production now serves the rebuilt files.
        verified = c.load("verified.json") or {}
        live = c.count(c.LIVE)
        check("production has the verified document count", live == verified.get("documents"),
              "%s vs %s" % (live, verified.get("documents")))
        diff = c.schema.settings_diff(c.call(c.LIVE, "GET", "/indexes/%s/settings" % c.INDEX),
                                      c.schema.index_settings())
        check("production has schema.py's settings", not diff, ", ".join(sorted(diff)))
        hits = c.call(c.LIVE, "POST", "/indexes/%s/search" % c.INDEX, {"q": "Jansen", "limit": 1})
        check("production answers a search", hits.get("estimatedTotalHits", 0) > 0)
        return 1 if failures else 0

    copy_state = c.load("copy.json") or {}
    check("the copy finished", bool(copy_state.get("done")))
    live, rebuilt = c.count(c.LIVE), c.count(c.REBUILD)
    check("document counts match", live == rebuilt, "live %d, rebuild %d" % (live, rebuilt))
    check("the rebuild engine has nothing left to index", c.busy_tasks(c.REBUILD) == 0)
    failed = c.failed_tasks(c.REBUILD, copy_state.get("first_task_uid") or 0)
    check("no batch was rejected", not failed, failed[0].get("error", {}).get("message", "") if failed else "")

    diff = c.schema.settings_diff(c.call(c.REBUILD, "GET", "/indexes/%s/settings" % c.INDEX),
                                  c.schema.index_settings())
    check("rebuild settings are schema.py's", not diff, ", ".join(sorted(diff)))

    # A clone is production's own files: its records still carry the fields a
    # re-indexing copy leaves out, so they must match exactly.
    cloned = copy_state.get("method") == "clone"
    random.seed(live)
    mismatched, missing, searched, unfound = 0, 0, 0, []
    for offset in sorted(random.sample(range(live), min(SAMPLES, live))):
        original = c.call(c.LIVE, "GET", "/indexes/%s/documents?offset=%d&limit=1" % (c.INDEX, offset))["results"][0]
        try:
            copy = c.call(c.REBUILD, "GET", "/indexes/%s/documents/%s" % (c.INDEX, original["id"]))
        except RuntimeError:
            missing += 1
            continue
        if copy != (original if cloned else c.strip(original)):
            mismatched += 1
        if searched < SEARCHES and original.get("names"):
            searched += 1
            query = {"q": original["names"], "limit": 50, "attributesToRetrieve": ["id"]}
            in_live = original["id"] in [h["id"] for h in c.call(c.LIVE, "POST", "/indexes/%s/search" % c.INDEX, query)["hits"]]
            in_rebuild = original["id"] in [h["id"] for h in c.call(c.REBUILD, "POST", "/indexes/%s/search" % c.INDEX, query)["hits"]]
            if in_live and not in_rebuild:
                unfound.append(original["id"])
    check("sampled documents all present", missing == 0, "%d of %d missing" % (missing, SAMPLES))
    check("sampled documents identical" + ("" if cloned else " apart from dropped fields"), mismatched == 0,
          "%d of %d differ" % (mismatched, SAMPLES))
    check("searching a record's own names finds it, as it does live", not unfound,
          "not found: %s" % ", ".join(unfound[:5]))

    rebuild_size = mdb_bytes(os.path.join(c.REBUILD_DATA_DIR, "data.ms"))
    live_size = mdb_bytes(os.path.join(c.LIVE_DATA_DIR, "data.ms"))
    stat = os.statvfs(c.LIVE_DATA_DIR)
    free = stat.f_bavail * stat.f_frsize
    room = free + live_size
    check("room on the main disk for the new index", room >= rebuild_size + SPACE_MARGIN_BYTES,
          "new index %.1f GB; %.1f GB free once the old %.1f GB index is removed"
          % (rebuild_size / 1e9, room / 1e9, live_size / 1e9))

    if failures:
        print("\nNOT VERIFIED: %d check(s) failed. Nothing has been changed." % len(failures))
        return 1
    c.save("verified.json", {"at": time.time(), "documents": live,
                             "rebuild_bytes": rebuild_size, "live_bytes": live_size})
    print("\nVERIFIED. The rebuilt index (%.1f GB, was %.1f GB) is ready to swap in: swap.sh"
          % (rebuild_size / 1e9, live_size / 1e9))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
