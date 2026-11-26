# -*- coding: utf-8 -*-
"""
The checks around clone.sh, which fills the temporary disk with a copy of
production's index files instead of re-indexing every record (copy.sh).

A file copy is only a faithful copy if production wrote nothing while it was
read, and it only gives the trimmed index if production already has schema.py's
settings. So:

  clone.py before   refuses unless production is idle and has schema.py's
                    settings, and the rebuild engine holds nothing worth
                    keeping; notes production's record count and last task
  clone.py after    refuses unless the clone answers with that record count
                    and production has taken no task since; then records the
                    copy as done, for compact.py, verify.py and swap.sh

The file copy itself, and a second check that no file changed, are clone.sh's.
"""
import sys
import time

import common as c


def last_task(base):
    results = c.call(base, "GET", "/tasks?limit=1")["results"]
    return results[0]["uid"] if results else -1


def refuse(message):
    print(message)
    return 1


def before():
    if c.load("copy.json"):
        return refuse("This disk already holds a copy (copy.json). Run status.sh for the next step, "
                      "or cleanup.sh --abandon to start over.")
    busy = c.busy_tasks(c.LIVE)
    if busy:
        return refuse("Production is working on %d task(s). Its files change while it does; wait for it." % busy)
    diff = c.schema.settings_diff(c.call(c.LIVE, "GET", "/indexes/%s/settings" % c.INDEX),
                                  c.schema.index_settings())
    if diff:
        return refuse("Production's index does not have schema.py's settings (%s), and a clone carries "
                      "the settings it was made from. Apply them first (ops/reindex_settings.sh), or "
                      "use copy.sh, which re-indexes every record." % ", ".join(sorted(diff)))
    try:
        held = c.count(c.REBUILD)
    except RuntimeError:
        held = 0  # no index there yet
    if held and not c.load("clone.json"):
        return refuse("The rebuild engine already holds %d records that are not a clone. "
                      "cleanup.sh --abandon first, if they can go." % held)
    documents = c.count(c.LIVE)
    c.save("clone.json", {"started": time.time(), "documents": documents, "last_task": last_task(c.LIVE)})
    print("Production is idle with schema.py's settings: %d records." % documents)
    return 0


def after():
    state = c.load("clone.json")
    if not state:
        return refuse("No clone was started (clone.json). Run clone.sh.")
    live, rebuilt = c.count(c.LIVE), c.count(c.REBUILD)
    if not live == rebuilt == state["documents"]:
        return refuse("Record counts differ: production %d, the clone %d, and %d when the copy began. "
                      "Run clone.sh again." % (live, rebuilt, state["documents"]))
    if last_task(c.LIVE) != state["last_task"]:
        return refuse("Production took a task while its files were copied, so the copy may be torn. "
                      "Run clone.sh again.")
    if c.busy_tasks(c.REBUILD):
        return refuse("The clone has tasks waiting, which production did not. Run clone.sh again.")
    now = time.time()
    c.save("copy.json", {"done": True, "method": "clone", "total": rebuilt, "offset": rebuilt,
                         "started": state["started"], "updated": now,
                         # Production's own history of tasks came along; only later ones are the clone's.
                         "first_task_uid": last_task(c.REBUILD) + 1})
    print("Cloned %d records in %s." % (rebuilt, c.duration(now - state["started"])))
    return 0


if __name__ == "__main__":
    step = sys.argv[1] if len(sys.argv) > 1 else ""
    sys.exit(before() if step == "before" else after() if step == "after"
             else refuse("usage: clone.py before | after"))
