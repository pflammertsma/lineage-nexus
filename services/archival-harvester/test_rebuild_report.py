# -*- coding: utf-8 -*-
"""What the admin panel is told about an index rebuild (ops/rebuild/report.py)."""
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = tempfile.mkdtemp()
os.environ.update({
    "REBUILD_MOUNT": os.path.join(ROOT, "mnt"), "REBUILD_LIVE_DATA": os.path.join(ROOT, "live"),
    "REBUILD_REPORT_DIR": os.path.join(ROOT, "logs"), "REBUILD_KEY_FILE": os.path.join(ROOT, "key"),
    "REBUILD_URL": "http://127.0.0.1:9",  # nothing listens: the engine is "stopped"
})
sys.path.insert(0, os.path.join(HERE, "ops", "rebuild"))
import report  # noqa: E402

fails = []


def check(label, got, want):
    if got != want:
        fails.append("%s: got %r want %r" % (label, got, want))
    else:
        print("  OK   %s" % label)


def put(path, size):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(b"\0" * size)


def record(name, data):
    os.makedirs(report.WORK, exist_ok=True)
    with open(os.path.join(report.WORK, name), "w", encoding="utf-8") as handle:
        json.dump(data, handle)


def states(status):
    return [s["state"] for s in status["steps"]]


MOUNTED = {"yes": True}
report.os.path.ismount = lambda path: MOUNTED["yes"]
live_index = os.path.join(report.LIVE, "indexes", "abc", "data.mdb")
copy_index = os.path.join(report.DATA, "indexes", "abc", "data.mdb")
put(live_index, 1000)
put(os.path.join(report.LIVE, "indexes", "abc", "lock.mdb"), 64)
record("attached.json", {"attached_at": 1000, "size_gb": 375})  # 350 GiB, as lsblk's bytes / 1e9

pace, memo = report.Pace(), {}
s = report.status(pace, memo, now=1000 + 24 * 3600)
check("a mounted disk and nothing else: the copy is next", (s["phase"], states(s)[:2]), ("copy", ["done", "active"]))
check("the disk is priced on Oracle's GB (2^30 bytes)", (s["disk"]["size_gb"], s["disk"]["usd_per_day"]), (350, 0.49))
check("and has cost a day's worth after a day", s["disk"]["cost_usd"], 0.49)

record("clone.json", {"started": 1, "documents": 5, "last_task": 3})
put(copy_index, 250)
s = report.status(pace, memo, now=1925)
check("copying: bytes on the disk against the live index, lock files aside",
      (s["phase"], s["progress"]["done_bytes"], s["progress"]["total_bytes"], s["progress"]["percent"]),
      ("copy", 250, 1000, 25.0))
check("one sample is no rate", s["progress"]["eta_seconds"], None)
put(copy_index, 500)
s = report.status(pace, memo, now=2050)
check("two samples two minutes apart are: 250 B in 125 s, 500 B to go", (s["progress"]["bytes_per_second"], s["progress"]["eta_seconds"]), (2, 250))

put(copy_index, 1000)
record("copy.json", {"done": True, "method": "clone", "total": 5})
s = report.status(pace, memo, now=2100)
check("copied: compaction is next", (s["phase"], states(s)[:3], s["steps"][1]["detail"]),
      ("compact", ["done", "done", "active"], "0.0 GB"))

memo["used_bytes"] = 600
put(copy_index + ".cpy", 150)
s = report.status(pace, memo, now=2200)
check("compacting: the tight copy against what the index uses",
      (s["headline"], s["progress"]["done_bytes"], s["progress"]["total_bytes"], s["progress"]["percent"]),
      ("Compacting the copy", 150, 600, 25.0))
check("a new step starts a new rate", s["progress"]["bytes_per_second"], None)

os.remove(copy_index + ".cpy")
put(copy_index, 600)
record("compacted.json", {"before": 1000, "after": 600})
s = report.status(pace, memo, now=2300)
check("compacted: checking is next", (s["phase"], states(s)[:4]), ("verify", ["done", "done", "done", "active"]))

record("verified.json", {"documents": 5})
s = report.status(pace, memo, now=2400)
check("verified: waiting for the go-ahead", (s["phase"], s["waiting_for"], states(s)[3:5]), ("swap", "go_ahead", ["done", "active"]))

put(os.path.join(report.WORK, "swap_started"), 0)
os.remove(live_index)
put(live_index, 300)
s = report.status(pace, memo, now=2500)
check("swapping: the new index arriving on the main disk", (s["waiting_for"], s["progress"]["done_bytes"], s["progress"]["total_bytes"]), (None, 300, 600))

os.remove(os.path.join(report.WORK, "swap_started"))
record("swapped.json", {"swapped_at": 2600})
s = report.status(pace, memo, now=2600)
check("swapped: releasing the disk", (s["phase"], states(s)[4:]), ("release", ["done", "active"]))

MOUNTED["yes"] = False
s = report.status(pace, memo, now=2700)
check("unmounted: only deleting the disk is left", (s["phase"], s["waiting_for"], states(s)[4:]), ("release", "delete_disk", ["done", "active"]))

os.makedirs(os.path.dirname(report.OUT))
report.write(s)
check("the status is written where the gateway reads it", json.load(open(report.OUT))["waiting_for"], "delete_disk")

shutil.rmtree(ROOT, ignore_errors=True)
if fails:
    print("\nFAILURES:")
    for f in fails:
        print("  " + f)
    sys.exit(1)
print("\nALL REBUILD REPORT TESTS PASSED")
