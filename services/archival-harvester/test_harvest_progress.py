# -*- coding: utf-8 -*-
"""
Guards the harvest progress the dashboard shows, and the queue's behaviour
across a gateway restart.

- Progress is weighted by file size, so a run that has finished its one big
  file reads as mostly done, not "1 of 7".
- A deploy's candidate container must not resume the queue (it used to start
  a second ingest of the archive in progress).
- A full harvest must come back as a full harvest after a restart.
"""
import json, os, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
LOGS = tempfile.mkdtemp()
os.environ["INGEST_LOG_DIR"] = LOGS
os.environ["HARVEST_WORKER"] = "off"

import routes.harvest as harvest

fails = []
def check(label, got, want):
    if got != want: fails.append("%s: got %r want %r" % (label, got, want))
    else: print("  OK   %s" % label)


# --- size-weighted progress -------------------------------------------------
planned = ["dar.bev", "dar.bsg", "dar.dtb_b"]
sizes = {"dar.bev": 800, "dar.bsg": 150, "dar.dtb_b": 50}

pct, eta = harvest.byte_progress(sizes, planned, set(), "dar.bev", 50.0, 1000, 1000 + 400)
check("half of the big file is 40% of the run", pct, 40.0)
check("remaining time at the average rate so far", eta, 600)

pct, _ = harvest.byte_progress(sizes, planned, {"dar.bev"}, "dar.bsg", 0.0, 1000, 2000)
check("finishing the big file is most of the run", pct, 80.0)

pct, eta = harvest.byte_progress(sizes, planned, set(), "dar.bev", 5.0, 1000, 1030)
check("no time remaining from the first seconds", eta, None)
check("but progress is still known", pct, 4.0)

pct, eta = harvest.byte_progress({"dar.bev": 800}, planned, set(), "dar.bev", 50.0, 1000, 1400)
check("a missing size gives no figures at all", (pct, eta), (None, None))

pct, _ = harvest.byte_progress(sizes, planned, {"dar.bev", "dar.bsg", "dar.dtb_b"}, None, None, 1000, 9000)
check("all files done is 100%", pct, 100.0)


# --- candidate containers leave the queue alone -----------------------------
check("worker disabled by HARVEST_WORKER=off", harvest.HARVEST_WORKER_ENABLED, False)
with open(os.path.join(LOGS, "queue_state.json"), "w", encoding="utf-8") as f:
    json.dump({"current": "dar", "pending": ["den"], "delta": False}, f)
harvest._start_worker_if_idle()
check("no worker thread started", harvest._harvest_runner_thread, None)


# --- full/delta survives a restart ------------------------------------------
harvest._harvest_queue_list.clear()
harvest._harvest_delta_mode = True
harvest._load_persistent_queue()
check("a full harvest resumes as a full harvest", harvest._harvest_delta_mode, False)
check("the interrupted archive is first again", harvest._harvest_queue_list, ["dar", "den"])
check("still no worker in a candidate", harvest._harvest_runner_thread, None)

harvest._save_persistent_queue()
with open(os.path.join(LOGS, "queue_state.json"), encoding="utf-8") as f:
    check("mode is saved with the queue", json.load(f).get("delta"), False)


if fails:
    print("\nFAILURES:")
    for f in fails:
        print("  " + f)
    sys.exit(1)
print("\nALL HARVEST PROGRESS TESTS PASSED")
