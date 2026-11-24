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
import json, os, statistics, sys, tempfile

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


# --- cancelling the archive in progress ----------------------------------------
import manifest as manifest_mod

def setup_cancel(queue):
  reset(queue)
  for name in ("cancel_request.json", "last_cancel.json"):
    if os.path.exists(os.path.join(LOGS, name)):
      os.remove(os.path.join(LOGS, name))
  with open(os.path.join(LOGS, "plan.json"), "w", encoding="utf-8") as f:
    json.dump({"started": time.time() - 60, "files": ["den.bev", "den.bsg", "den.bsh", "den.bso"]}, f)
  with open(os.path.join(LOGS, "task_files.json"), "w", encoding="utf-8") as f:
    json.dump({"1": "den.bev", "2": "den.bsg", "3": "dar.bev"}, f)
  records = {}
  for label in ("den.bev", "den.bsg", "dar.bev"):
    manifest_mod.record(records, *label.split("."), {}, rows=1, records=1, max_last_changed="")
  manifest_mod.save(records)

# 1. During an ingest, after the current batch: a real child is stopped.
setup_cancel({"current": None, "pending": ["den", "ehb"]})
harvest_worker.HERE = fake
harvest_worker.CANCEL_POLL_SECONDS = 0.2
engine_calls = []
h = harvest_worker.Harvester(
  engine_idle=lambda: True, sleep=lambda s: None, disk_free=lambda: 100.0,
  engine_cancel=engine_calls.append, dropped_tasks=lambda since: {2, 3})
t = threading.Thread(target=h.run_once)
t.start()
began = time.time()
while h.process is None and time.time() - began < 10:
  time.sleep(0.05)
harvest_queue.request_cancel("den", "after_batch", clear_queue=False)
t.join(15)
check("a cancel stops the ingest promptly", t.is_alive(), False)
check("after_batch drops only the waiting batches", engine_calls, ["enqueued"])
done = manifest_mod.load()
check("a file that lost records is marked unfinished",
      (done["den.bsg"]["complete"], done["den.bsg"].get("incomplete_reason")), (False, "cancelled"))
check("a file whose records all landed stays done", done["den.bev"]["complete"], True)
check("another archive's files are left alone", done["dar.bev"]["complete"], True)
check("the archive leaves the queue", harvest_queue.read()["current"], None)
check("the rest of the queue stays", harvest_queue.read()["pending"], ["ehb"])
last = harvest_queue.last_cancel()
check("the outcome is recorded for the panel",
      (last["files_kept"], last["files_to_redo"]), (["den.bev"], ["den.bsg", "den.bsh", "den.bso"]))
check("and the request is gone", harvest_queue.cancel_request(), None)
harvest_worker.HERE = HERE

# 2. While the engine indexes, immediately, emptying the queue too.
setup_cancel({"current": None, "pending": ["den", "ehb"]})
engine_calls = []
class ClickedDuringIndexing(harvest_worker.Harvester):
  def ingest(self, code, delta):
    harvest_queue.request_cancel(code, "now", clear_queue=True)
    return 0
h = ClickedDuringIndexing(
  engine_idle=lambda: bool(engine_calls), sleep=lambda s: None, disk_free=lambda: 100.0,
  engine_cancel=engine_calls.append, dropped_tasks=lambda since: set())
h.run_once()
check("now drops the batch in progress too", engine_calls, ["enqueued,processing"])
check("nothing was lost, so nothing is marked unfinished", manifest_mod.load()["den.bsg"]["complete"], True)
check("and the queue is emptied when asked", harvest_queue.read(),
      {"current": None, "pending": [], "delta": True, "stage": None})

# 3. A request for another archive is not this one's.
setup_cancel({"current": "den", "pending": [], "stage": "ingesting"})
harvest_queue.request_cancel("dar", "now", clear_queue=False)
check("a cancel aimed at another archive is ignored", harvest_queue.cancel_request("den"), None)

# 4. The gateway: only a harvester that can cancel is asked to.
from fastapi import HTTPException
setup_cancel({"current": "den", "pending": [], "stage": "ingesting"})
with open(os.path.join(LOGS, "worker.json"), "w", encoding="utf-8") as f:
  json.dump({"heartbeat": time.time()}, f)  # an older harvester: no "can"
try:
  harvest.admin_cancel_harvest(harvest.HarvestCancelRequest(mode="now"))
  check("an older harvester is refused", "accepted", "refused")
except HTTPException as exc:
  check("an older harvester is refused", (exc.status_code, "predates" in exc.detail), (409, True))
harvest_queue.write_heartbeat(time.time(), "den")
result = harvest.admin_cancel_harvest(harvest.HarvestCancelRequest(mode="after_batch", clear_queue=True))
check("a current one is asked", (result["cancel"]["code"], harvest_queue.cancel_request("den")["mode"]), ("den", "after_batch"))
reset({"current": None, "pending": []})
try:
  harvest.admin_cancel_harvest(harvest.HarvestCancelRequest(mode="now"))
  check("nothing to cancel is refused", "accepted", "refused")
except HTTPException as exc:
  check("nothing to cancel is refused", exc.status_code, 409)


# --- archive telemetry: what each archive really took -------------------------
def telemetry():
  return harvest_queue.archive_events()

tel = os.path.join(LOGS, harvest_queue.ARCHIVE_TELEMETRY)
if os.path.exists(tel):
  os.remove(tel)
reset({"current": None, "pending": ["eal"], "delta": False})
with open(os.path.join(LOGS, "plan.json"), "w", encoding="utf-8") as f:
  json.dump({"started": time.time() - 3600, "files": ["eal.bev", "eal.bsg"], "bytes": {"eal.bev": 900, "eal.bsg": 100}}, f)
h = Recorder()
h.run_once()
events = telemetry()
check("a run records start, harvested and complete", [e["event"] for e in events], ["start", "harvested", "complete"])
done = events[-1]
check("complete carries the real duration, from the run plan's start", round(done["duration_seconds"] / 60), 60)
check("and how long the search engine took after the last file", done["engine_wait_seconds"] is not None, True)
check("and what was harvested", (done["files"], done["bytes"], done["archive"]), (2, 1000, "eal"))

setup_cancel({"current": None, "pending": ["den"]})
class CancelsAtOnce(harvest_worker.Harvester):
  def ingest(self, code, delta):
    harvest_queue.request_cancel(code, "now", clear_queue=False)
    self.cancelling = harvest_queue.cancel_request(code)
    return 0
CancelsAtOnce(engine_idle=lambda: True, sleep=lambda s: None, disk_free=lambda: 100.0,
              engine_cancel=lambda s: None, dropped_tasks=lambda since: set()).run_once()
check("a cancelled run is recorded as such", telemetry()[-1]["event"], "cancelled")

# The gateway samples what the panel showed, once a minute.
import routes.indexing as indexing
indexing._last_archive_sample["time"] = 0
before = len(telemetry())
ingest = {"phase": "streaming", "eta_seconds": 1800, "progress_percent": 40.0, "files_completed": 1, "files_total": 2, "submitted": 1000}
indexing._sample_archive(ingest, "eal", 600, 5)
indexing._sample_archive(ingest, "eal", 600, 5)
sample = telemetry()[-1]
check("one sample a minute, however often the panel asks", len(telemetry()) - before, 1)
check("while harvesting it records the harvest's time left", (sample["stage"], sample["shown_eta_seconds"]), ("harvesting", 1800))
indexing._last_archive_sample["time"] = 0
indexing._sample_archive(dict(ingest, phase="indexing_in_engine"), "eal", 600, 5)
check("once only indexing is left, the engine's", (telemetry()[-1]["stage"], telemetry()[-1]["shown_eta_seconds"]), ("indexing", 600))

# The report compares what was shown with what remained.
import eta_report
t0 = 1_000_000
synthetic = [{"event": "start", "archive": "x", "time": t0, "mode": "full"}]
synthetic += [{"event": "sample", "archive": "x", "time": t0 + m * 60, "shown_eta_seconds": (100 - m) * 60 - 1200}
              for m in range(0, 100, 5)]
synthetic += [{"event": "complete", "archive": "x", "time": t0 + 100 * 60, "engine_wait_seconds": 1200}]
result = eta_report.report(synthetic)
check("the report finds the run", len(result["runs"]), 1)
check("and that the panel promised 20 minutes too little", round(statistics.median(result["errors"]) / 60), -20)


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
