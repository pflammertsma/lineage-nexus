# -*- coding: utf-8 -*-
"""
Guards the harvest progress the dashboard shows, and the harvest queue's
behaviour across restarts of either container.

- Progress is weighted by file size, so a run that has finished its one big
  file reads as mostly done, not "1 of 7".
- The gateway only edits the queue; the harvester container runs it. Two
  processes write the queue file, so concurrent edits must not be lost.
- A harvester stopped mid-run resumes the same archive at the stage it
  reached, and a full harvest comes back as a full harvest.
"""
import json, os, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
LOGS = tempfile.mkdtemp()
os.environ["INGEST_LOG_DIR"] = LOGS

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


# --- the queue the gateway and the harvester share --------------------------
import harvest_queue, harvest_worker, threading, time

def reset(state=None):
  for name in ("queue_state.json", "worker.json"):
    path = os.path.join(LOGS, name)
    if os.path.exists(path):
      os.remove(path)
  if state is not None:
    with open(os.path.join(LOGS, "queue_state.json"), "w", encoding="utf-8") as f:
      json.dump(state, f)

reset()
check("an absent queue is empty", harvest_queue.read(),
      {"current": None, "pending": [], "delta": True, "stage": None})
r = harvest_queue.enqueue(["dar", "den.csv.gz", "dar", ""], delta=False)
check("enqueue drops duplicates and the file suffix", r["added"], ["dar", "den"])
check("mode is saved with the queue", harvest_queue.read()["delta"], False)
check("remove", harvest_queue.remove("den")["pending"], ["dar"])
harvest_queue.enqueue(["den", "sha"], delta=False)
check("claim takes the first entry", harvest_queue.claim_next(),
      {"code": "dar", "delta": False, "stage": "ingesting"})
check("a claimed entry is not queued twice", harvest_queue.enqueue(["dar"], False)["added"], [])
check("claim again returns the same unfinished entry", harvest_queue.claim_next()["code"], "dar")
harvest_queue.finish("dar")
check("finish frees current", harvest_queue.read()["current"], None)
check("clear counts what it dropped", harvest_queue.clear(), 2)

reset({"current": "dar", "pending": ["den"]})
check("a queue saved by the in-gateway worker resumes its archive as an ingest",
      harvest_queue.claim_next(), {"code": "dar", "delta": True, "stage": "ingesting"})

check("no heartbeat: no harvester", harvest_queue.worker_status()["alive"], False)
harvest_queue.write_heartbeat(time.time(), "dar")
check("fresh heartbeat: running", harvest_queue.worker_status()["alive"], True)
check("old heartbeat: not running",
      harvest_queue.worker_status(time.time() + harvest_queue.WORKER_STALE_SECONDS + 1)["alive"], False)

# Two writers at once must not lose each other's entries.
reset()
threads = [threading.Thread(target=harvest_queue.enqueue, args=(["a%d" % i], True)) for i in range(20)]
for t in threads: t.start()
for t in threads: t.join()
check("concurrent enqueues all land", len(harvest_queue.read()["pending"]), 20)


# --- the harvester ----------------------------------------------------------
class Recorder(harvest_worker.Harvester):
  def __init__(self, idle=True, free=100.0):
    super().__init__(engine_idle=lambda: idle, sleep=lambda s: None, disk_free=lambda: free)
    self.ingested = []
  def ingest(self, code, delta):
    self.ingested.append((code, delta))
    return 0

reset({"current": None, "pending": ["dar", "den"], "delta": False})
h = Recorder()
check("runs an entry", h.run_once(), True)
check("in the queued mode", h.ingested, [("dar", False)])
check("and finishes it", harvest_queue.read(), {"current": None, "pending": ["den"], "delta": False, "stage": None})
h.run_once()
check("empty queue: nothing to run", h.run_once(), False)

reset({"current": "dar", "pending": ["den"], "stage": "indexing"})
h = Recorder()
h.run_once()
check("stopped while the engine indexed: resumes without re-harvesting", h.ingested, [])
check("then finishes that archive", harvest_queue.read()["pending"], ["den"])

class StopsDuringIndexing(Recorder):
  def wait_for_engine(self):
    self.stop()
reset({"current": None, "pending": ["dar"]})
h = StopsDuringIndexing()
h.run_once()
check("stopped while indexing: stays current, at the indexing stage",
      (harvest_queue.read()["current"], harvest_queue.read()["stage"]), ("dar", "indexing"))

# A real child process, stopped part-way, as docker stop does.
fake = tempfile.mkdtemp()
with open(os.path.join(fake, "ingest.py"), "w") as f:
  f.write("import time" + chr(10) + "print('streaming dar.bev', flush=True)" + chr(10) + "time.sleep(60)" + chr(10))
harvest_worker.HERE = fake
reset({"current": None, "pending": ["dar", "den"]})
h = harvest_worker.Harvester(engine_idle=lambda: True, sleep=lambda s: None, disk_free=lambda: 100.0)
t = threading.Thread(target=h.run_once)
began = time.time()
t.start()
while h.process is None and time.time() - began < 10:
  time.sleep(0.05)
time.sleep(0.5)
h.stop()
t.join(15)
check("stop ends the ingest promptly", t.is_alive() or time.time() - began > 15, False)
check("the interrupted archive stays current, to be ingested again",
      (harvest_queue.read()["current"], harvest_queue.read()["stage"]), ("dar", "ingesting"))
check("the rest of the queue is untouched", harvest_queue.read()["pending"], ["den"])
with open(os.path.join(LOGS, "ingest.log"), encoding="utf-8") as f:
  check("the ingest wrote to the shared log", "streaming dar.bev" in f.read(), True)


# --- a nearly full disk pauses harvesting ----------------------------------
reset({"current": None, "pending": ["dar", "den"]})
h = Recorder(free=15.0)
check("below the minimum, nothing new starts", h.run_once(), False)
check("nothing was ingested", h.ingested, [])
check("the queue is untouched", harvest_queue.read()["pending"], ["dar", "den"])
check("and the reason is reported", (h.held or {}).get("reason"), "low_disk")
harvest_queue.write_heartbeat(time.time(), None, h.held)
check("the heartbeat carries it to the gateway",
      harvest.queue_snapshot()["worker"]["held"]["free_gb"], 15.0)
h._free_gb = lambda: 60.0
check("with room again it runs", h.run_once(), True)
check("and the hold clears", h.held, None)

reset({"current": "dar", "pending": [], "stage": "indexing"})
h = Recorder(free=1.0)
check("waiting on the engine is not held", h.run_once(), True)

# A running ingest is stopped below the floor and stays queued.
harvest_worker.DISK_POLL_SECONDS = 0.2
reset({"current": None, "pending": ["dar", "den"]})
space = {"gb": 30.0}
h = harvest_worker.Harvester(engine_idle=lambda: True, sleep=lambda s: None, disk_free=lambda: space["gb"])
t = threading.Thread(target=h.run_once)
t.start()
began = time.time()
while h.process is None and time.time() - began < 10:
  time.sleep(0.05)
time.sleep(0.5)
space["gb"] = 5.0
t.join(15)
check("the ingest stops when the disk runs low", t.is_alive(), False)
check("the archive stays queued, to resume",
      (harvest_queue.read()["current"], harvest_queue.read()["stage"]), ("dar", "ingesting"))
check("the rest of the queue is untouched", harvest_queue.read()["pending"], ["den"])
check("and the stop is reported as a hold", (h.held or {}).get("reason"), "low_disk")
harvest_worker.HERE = HERE


# --- an update waits for the archive in progress, then goes first ----------
def drop_update():
  path = os.path.join(LOGS, "pending_update.json")
  if os.path.exists(path):
    os.remove(path)

reset({"current": "dar", "pending": ["den"], "stage": "ingesting"})
harvest_queue.request_update("u1", "archival-harvester:pending")
harvest_queue.write_heartbeat(time.time(), "dar", None)
check("not ready while an archive is in progress", harvest_queue.update_ready(), False)
h = Recorder()
check("the archive in progress still finishes", (h.run_once(), h.ingested), (True, [("dar", True)]))
check("then nothing new starts", h.run_once(), False)
check("den waits in the queue", harvest_queue.read()["pending"], ["den"])
check("and the harvester says why", h.held, {"reason": "update_pending"})
harvest_queue.write_heartbeat(time.time(), None, h.held)
check("which tells the waiter it may swap now", harvest_queue.update_ready(), True)
check("the gateway shows the pending update",
      harvest.queue_snapshot()["update_pending"] is not None, True)

check("a waiter that stopped refreshing is ignored",
      harvest_queue.pending_update(time.time() + harvest_queue.UPDATE_STALE_SECONDS + 1), None)
check("a newer request replaces this one", harvest_queue.touch_update("u0"), False)
harvest_queue.clear_update("u1")
check("once applied, the queue moves on", h.run_once(), True)
check("with den", h.ingested[-1], ("den", True))
drop_update()

reset({"current": None, "pending": []})
harvest_queue.write_heartbeat(time.time(), None, None)
check("an idle harvester can be swapped at once", harvest_queue.update_ready(), True)


# --- a resumed run counts the files it skipped --------------------------------
reset({"current": "dar", "pending": [], "stage": "ingesting"})
with open(os.path.join(LOGS, "plan.json"), "w", encoding="utf-8") as f:
  json.dump({"started": time.time(), "files": ["dar.bev", "dar.bsg", "dar.bso", "dar.dtb_b"]}, f)
with open(os.path.join(LOGS, "ingest.log"), "w", encoding="utf-8") as f:
  f.write("  dar.bev: unchanged since 2026-11-22T10:00:00Z - skipped\n")
  f.write("  dar.bsg: unchanged since 2026-11-22T11:00:00Z - skipped\n")
  f.write("streaming dar.bso\n")
job = harvest._current_ingest()
check("skipped files count as done, so this reads file 3 of 4", (job["files_completed"], job["files_total"]), (2, 4))
check("and the run is still active", job["is_active"], True)
with open(os.path.join(LOGS, "ingest.log"), "a", encoding="utf-8") as f:
  f.write("  dar.bso: 1,000 records from 1,200 rows (3.0s total)\n")
  f.write("  dar.dtb_b: unchanged since 2026-11-22T12:00:00Z - skipped\n")
check("all four done, skipped or not", harvest._current_ingest()["files_completed"], 4)


# --- leftovers from a killed ingest are cleared at start -----------------------
tmp = tempfile.mkdtemp()
os.environ["INGEST_TMP_DIR"] = tmp
for name in ("den.bsg.csv.gz", "dar.bev.csv.gz", "notes.txt", "backup.csv.gz"):
  open(os.path.join(tmp, name), "w").close()
check("two leftover exports removed", harvest_worker.clear_staged_downloads(), 2)
check("nothing else touched", sorted(os.listdir(tmp)), ["backup.csv.gz", "notes.txt"])
del os.environ["INGEST_TMP_DIR"]


# --- the gateway reports from the shared queue ------------------------------
reset({"current": "dar", "pending": ["den"], "stage": "ingesting"})
snap = harvest.queue_snapshot()
check("gateway sees the harvester's queue", (snap["current"], snap["pending"]), ("dar", ["den"]))
check("and that no harvester is running", snap["worker"]["alive"], False)
check("the gateway has no worker of its own", hasattr(harvest, "_harvest_queue_worker"), False)


if fails:
    print("\nFAILURES:")
    for f in fails:
        print("  " + f)
    sys.exit(1)
print("\nALL HARVEST PROGRESS TESTS PASSED")
