# -*- coding: utf-8 -*-
"""
Copies every document from the live index into the rebuild index, which gets
schema.py's settings before the first document so it is built once, already
trimmed. Resumable: progress is saved after every batch, and documents are
upserted by id, so re-sending a batch after an interruption is harmless.

Started by ops/rebuild/copy.sh; reads only from the live engine.
"""
import sys
import time

import common as c

BATCH = 10000
# Batches waiting in the rebuild engine before the copy pauses. Enough to keep
# it busy, few enough that a failure is noticed early.
MAX_QUEUED = 4


def log(message):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, flush=True)


def ensure_rebuild_index():
    try:
        c.call(c.REBUILD, "GET", "/indexes/" + c.INDEX)
    except RuntimeError:
        c.call(c.REBUILD, "POST", "/indexes", {"uid": c.INDEX, "primaryKey": "id"})
        c.wait_idle(c.REBUILD, poll=1)
    diff = c.schema.settings_diff(
        c.call(c.REBUILD, "GET", "/indexes/%s/settings" % c.INDEX), c.schema.index_settings())
    if diff and c.count(c.REBUILD) > 0:
        raise SystemExit("The rebuild index has documents but different settings (%s). "
                         "Start over with an empty disk." % ", ".join(sorted(diff)))
    if diff:
        c.call(c.REBUILD, "PATCH", "/indexes/%s/settings" % c.INDEX, c.schema.index_settings())
        c.wait_idle(c.REBUILD, poll=1)
        log("applied schema.py settings to the empty rebuild index")


def main():
    # Whatever the live engine still has queued must land before counting.
    c.wait_idle(c.LIVE, poll=30, say=lambda n: log("waiting for the live engine: %d tasks" % n))
    state = c.load("copy.json")
    live_total = c.count(c.LIVE)
    if state is None:
        state = {"offset": 0, "total": live_total, "started": time.time(),
                 "first_task_uid": None, "done": False}
    if state.get("done"):
        log("copy already complete: %d documents" % state["total"])
        return 0
    if live_total != state["total"]:
        # Something wrote to the live index mid-copy; offsets no longer line up.
        raise SystemExit("The live index changed during the copy (%d -> %d documents). "
                         "Is the harvester stopped? Delete /work/copy.json and the rebuild "
                         "index to start over." % (state["total"], live_total))

    ensure_rebuild_index()
    log("copying %d documents from offset %d" % (state["total"], state["offset"]))
    session_start, session_offset = time.time(), state["offset"]

    batches = 0
    while state["offset"] < state["total"]:
        while c.busy_tasks(c.REBUILD) > MAX_QUEUED:
            time.sleep(2)
        page = c.call(c.LIVE, "GET", "/indexes/%s/documents?offset=%d&limit=%d"
                      % (c.INDEX, state["offset"], BATCH))["results"]
        if not page:
            break
        task = c.call(c.REBUILD, "POST", "/indexes/%s/documents" % c.INDEX,
                      [c.strip(doc) for doc in page])
        if state["first_task_uid"] is None:
            state["first_task_uid"] = task["taskUid"]
        state["offset"] += len(page)

        elapsed = time.time() - session_start
        rate = (state["offset"] - session_offset) / elapsed if elapsed > 0 else 0
        state["rate_per_second"] = round(rate, 1)
        state["eta_seconds"] = int((state["total"] - state["offset"]) / rate) if rate else None
        state["updated"] = time.time()
        c.save("copy.json", state)

        batches += 1
        if batches % 10 == 0:
            failed = c.failed_tasks(c.REBUILD, state["first_task_uid"] or 0)
            if failed:
                raise SystemExit("The rebuild engine rejected a batch: %s" % failed[0].get("error"))
            log("%d / %d sent (%.1f%%), %.0f docs/s, about %s left" % (
                state["offset"], state["total"], 100.0 * state["offset"] / state["total"],
                rate, c.duration(state["eta_seconds"])))

    log("all documents sent; waiting for the rebuild engine to index them")
    c.wait_idle(c.REBUILD, poll=30, say=lambda n: log("%d batches still indexing" % n))
    failed = c.failed_tasks(c.REBUILD, state["first_task_uid"] or 0)
    if failed:
        raise SystemExit("The rebuild engine rejected a batch: %s" % failed[0].get("error"))
    state["done"] = True
    state["finished"] = time.time()
    c.save("copy.json", state)
    log("copy complete: %d documents in the rebuild index. Next: verify.sh" % c.count(c.REBUILD))
    return 0


if __name__ == "__main__":
    sys.exit(main())
