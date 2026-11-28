# -*- coding: utf-8 -*-
"""
The harvester: runs queued archive harvests one at a time.

Its own container, apart from the gateway. ingest.py used to run as a child
of the gateway process, so every gateway deploy killed the harvest in
progress and the archive started again from its first file. Now a gateway
deploy leaves this process alone; only deploy_harvester.sh restarts it, and
that refuses while a harvest is running.

The queue lives in a file both containers share (harvest_queue.py). Each run
has two stages: ingest.py submits the archive's records, then this waits for
the search engine to finish indexing them before starting the next archive,
so harvests never pile work onto one another.

Stopping (docker stop sends SIGTERM) ends the ingest and leaves the entry as
`current`. The next start resumes it: from the first file if it was still
ingesting, or straight to waiting if only indexing remained.

  python harvest_worker.py
"""
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Optional

import harvest_queue
import manifest

logging.basicConfig(
  level=logging.INFO,
  format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("harvester")

HERE = os.path.dirname(os.path.abspath(__file__))
IDLE_POLL_SECONDS = 5
# How long one archive may keep the engine busy before the next starts anyway.
ENGINE_WAIT_TIMEOUT_SECONDS = 7200
ENGINE_POLL_SECONDS = 3

# Free space on the disk the index lives on (the /ingest-logs volume is on the
# same filesystem as /opt/meili_data). A full disk fails the engine mid-batch
# and takes logs and heartbeats with it, so the harvester stops short of it:
# below MIN_FREE_GB it starts nothing new; below STOP_FREE_GB it ends the
# ingest in progress, which stays queued and resumes once there is room.
# That is the cue for the index rebuild in docs/runbooks/index-rebuild.md.
MIN_FREE_GB = float(os.environ.get("HARVEST_MIN_FREE_GB", "10"))
STOP_FREE_GB = float(os.environ.get("HARVEST_STOP_FREE_GB", "8"))
DISK_POLL_SECONDS = 30
# How quickly a cancel from the admin panel is noticed.
CANCEL_POLL_SECONDS = 3
RUNBOOK = "docs/runbooks/index-rebuild.md"


def clear_staged_downloads() -> int:
  """
  Removes exports an earlier, killed ingest left in its temporary folder.
  Only run at start, when no ingest can be using them. ingest.py deletes its
  own on SIGTERM; this catches the cases it cannot, such as SIGKILL.
  """
  folder = os.environ.get("INGEST_TMP_DIR", "/tmp")
  removed = 0
  try:
    names = os.listdir(folder)
  except OSError:
    return 0
  for name in names:
    if name.endswith(".csv.gz") and name.count(".") == 3:  # <archive>.<kind>.csv.gz
      try:
        os.remove(os.path.join(folder, name))
        removed += 1
      except OSError:
        pass
  return removed


def free_gb() -> float:
  return shutil.disk_usage(harvest_queue.log_dir()).free / 1e9


class Harvester:
  def __init__(self, engine_idle=None, sleep=time.sleep, disk_free=None,
               engine_cancel=None, dropped_tasks=None):
    self.started = time.time()
    self.held: Optional[dict] = None
    self.cancelling: Optional[dict] = None
    self.run_started = 0.0
    self._engine_cancel = engine_cancel or _engine_cancel
    self._dropped_tasks = dropped_tasks or _dropped_tasks
    self._free_gb = disk_free or free_gb
    self.current: Optional[str] = None
    self.process: Optional[subprocess.Popen] = None
    self.stopping = threading.Event()
    self._engine_idle = engine_idle or _engine_idle
    self._sleep = sleep

  # --- lifecycle ------------------------------------------------------------

  def stop(self, *_):
    """Ends the ingest in progress; its entry stays queued as current."""
    if self.stopping.is_set():
      return
    logger.info("stopping; %s will resume on the next start", self.current or "nothing")
    self.stopping.set()
    process = self.process
    if process and process.poll() is None:
      process.terminate()

  def heartbeat_forever(self):
    while not self.stopping.is_set():
      try:
        harvest_queue.write_heartbeat(self.started, self.current, self.held)
      except OSError as exc:
        logger.warning("could not write heartbeat: %s", exc)
      self.stopping.wait(harvest_queue.HEARTBEAT_SECONDS)

  def run_forever(self):
    threading.Thread(target=self.heartbeat_forever, daemon=True).start()
    while not self.stopping.is_set():
      if not self.run_once():
        self.stopping.wait(IDLE_POLL_SECONDS)
    self.current = None

  # --- one queue entry ------------------------------------------------------

  def _hold_for_disk(self, floor: float) -> bool:
    """True, and reported in the heartbeat, when free space is below floor."""
    free = self._free_gb()
    if free >= floor:
      if self.held:
        logger.info("%.1f GB free again; harvesting resumes", free)
      self.held = None
      return False
    if not self.held:
      logger.warning("only %.1f GB free (minimum %.0f GB); harvesting paused. See %s",
                     free, MIN_FREE_GB, RUNBOOK)
    self.held = {"reason": "low_disk", "free_gb": round(free, 1), "min_free_gb": MIN_FREE_GB}
    return True

  def run_once(self) -> bool:
    """Runs the next queue entry to completion. False when there is nothing it can run."""
    state = harvest_queue.read()
    ingest_next = (state["current"] and state["stage"] == "ingesting") or (
      not state["current"] and state["pending"])
    # An update waits for the archive in progress, then goes before the next.
    if not state["current"] and state["pending"] and harvest_queue.pending_update():
      if (self.held or {}).get("reason") != "update_pending":
        logger.info("an update is waiting; starting nothing new until it is applied")
      self.held = {"reason": "update_pending"}
      return False
    # Waiting on the engine writes nothing of ours, so only an ingest is held.
    if ingest_next and self._hold_for_disk(MIN_FREE_GB):
      return False
    if not ingest_next:
      self.held = None  # nothing waiting is held back
    entry = harvest_queue.claim_next()
    if not entry:
      return False
    code = entry["code"]
    self.current = code
    self.run_started = self.run_started or time.time()

    # A cancel that arrived while no harvester was running.
    request = harvest_queue.cancel_request(code)
    if request and not self.cancelling:
      self.cancelling = request
      return self._finish_cancel(code)

    if entry["stage"] == "ingesting":
      logger.info("harvesting %s (%s)", code, "delta" if entry["delta"] else "full")
      self.run_started = time.time()
      self._telemetry("start", code, mode="delta" if entry["delta"] else "full")
      self.ingest(code, entry["delta"])
      if self.stopping.is_set():
        return True  # leave it as current, still ingesting
      if self.cancelling:
        return self._finish_cancel(code)
      if self.held:
        return True  # leave it as current, still ingesting
      harvest_queue.mark_indexing(code)
      self.harvested_at = time.time()
      self._telemetry("harvested", code, started=self.run_started)
    else:
      logger.info("resuming %s: ingest already finished, waiting on the engine", code)

    self.wait_for_engine()
    if self.stopping.is_set():
      return True  # leave it as current, indexing
    if self.cancelling:
      return self._finish_cancel(code)
    self._telemetry_complete(code)
    harvest_queue.finish(code)
    self.run_started = 0.0
    self.current = None
    logger.info("finished %s", code)
    return True

  def ingest(self, code: str, delta: bool) -> Optional[int]:
    # A queue entry is an archive code ("bhi") or one export label
    # ("bhi.dtb_d"). Re-running one file is the common case when a single
    # export failed, and harvesting its whole archive to get at it costs hours.
    cmd = [sys.executable, "ingest.py"]
    cmd += ["--files", code] if "." in code else [code]
    if delta:
      cmd.append("--delta")
    os.makedirs(harvest_queue.log_dir(), exist_ok=True)
    log_path = os.path.join(harvest_queue.log_dir(), "ingest.log")
    try:
      with open(log_path, "w", encoding="utf-8") as log_file:
        self.process = subprocess.Popen(cmd, stdout=log_file, stderr=subprocess.STDOUT, cwd=HERE)
        if self.stopping.is_set():  # a stop that arrived while starting
          self.process.terminate()
        last_disk_check = time.time()
        while True:
          try:
            code_ = self.process.wait(timeout=CANCEL_POLL_SECONDS)
            break
          except subprocess.TimeoutExpired:
            if not self.cancelling:
              request = harvest_queue.cancel_request(code)
              if request:
                logger.info("cancel requested (%s); stopping the ingest of %s", request["mode"], code)
                self.cancelling = request
                self.process.terminate()
                continue
            if time.time() - last_disk_check >= DISK_POLL_SECONDS:
              last_disk_check = time.time()
              if self._hold_for_disk(STOP_FREE_GB):
                logger.warning("stopping the ingest of %s to keep the disk from filling; "
                               "it stays queued", code)
                self.process.terminate()
    except Exception:
      logger.exception("ingest of %s could not run", code)
      return None
    finally:
      self.process = None
    if code_ != 0 and not self.stopping.is_set() and not self.held and not self.cancelling:
      # Moves on, as the in-gateway worker did: one broken export must not
      # hold up the whole queue. The log and the engine's failed tasks show it.
      logger.error("ingest of %s exited with %s", code, code_)
    return code_

  def wait_for_engine(self):
    """Until the engine has no enqueued or processing tasks, or the timeout."""
    self._sleep(4)  # let the last submissions register
    deadline = time.time() + ENGINE_WAIT_TIMEOUT_SECONDS
    while not self.stopping.is_set() and time.time() < deadline:
      if not self.cancelling and self.current:
        request = harvest_queue.cancel_request(self.current)
        if request:
          logger.info("cancel requested (%s) while the engine indexes %s", request["mode"], self.current)
          self.cancelling = request
          self._cancel_engine_tasks()
      try:
        if self._engine_idle():
          return
      except Exception as exc:
        logger.warning("could not read the engine's task queue: %s", exc)
      self.stopping.wait(ENGINE_POLL_SECONDS)
    if not self.stopping.is_set():
      logger.warning("engine still busy after %ss; starting the next archive", ENGINE_WAIT_TIMEOUT_SECONDS)


  # --- archive telemetry -----------------------------------------------------

  def _telemetry(self, event: str, code: str, **fields):
    try:
      harvest_queue.record_archive_event(event, code, **fields)
    except Exception as exc:  # telemetry must never stop a harvest
      logger.warning("could not record archive telemetry: %s", exc)

  def _telemetry_complete(self, code: str):
    """The archive is fully searchable: how long it really took, and in what parts."""
    archive = code.split(".")[0]
    plan = harvest_queue._read_file("plan.json") or {}
    started = plan.get("started") if plan.get("files") else None
    started = started or self.run_started or None
    now = time.time()
    records = manifest.load()
    files = [f for f in plan.get("files") or [] if f.split(".")[0] == archive]
    harvested = getattr(self, "harvested_at", None)
    self._telemetry(
      "complete", code,
      started=started, finished=now,
      duration_seconds=round(now - started) if started else None,
      # The part after every file was sent: the search engine catching up.
      engine_wait_seconds=round(now - harvested) if harvested else None,
      files=len(files),
      bytes=sum((plan.get("bytes") or {}).get(f, 0) for f in files) or None,
      records=sum((records.get(f) or {}).get("records") or 0 for f in files
                  if ((records.get(f) or {}).get("harvested_at") or 0) >= (started or 0) - 60) or None,
    )
    self.harvested_at = None

  # --- cancelling ------------------------------------------------------------

  def _cancel_engine_tasks(self):
    """Drops engine batches as the cancel mode says. Only once the ingest has stopped."""
    statuses = "enqueued" if self.cancelling["mode"] == "after_batch" else "enqueued,processing"
    try:
      self._engine_cancel(statuses)
    except Exception as exc:
      logger.warning("could not cancel the engine's tasks: %s", exc)
    self.cancelling["engine_cancelled"] = True

  def _finish_cancel(self, code: str) -> bool:
    """
    After a cancel: let the engine settle, mark every file that lost records as
    unfinished, take the archive out of the queue, and record what happened.
    """
    request = self.cancelling
    if not request.get("engine_cancelled"):
      self._cancel_engine_tasks()
    # after_batch: the batch being processed finishes here, and is kept.
    self.wait_for_engine()
    if self.stopping.is_set():
      return True  # the request is still on disk; the next start finishes it

    archive = code.split(".")[0]
    plan = harvest_queue._read_file("plan.json") or {}
    planned = [f for f in plan.get("files") or [] if f.split(".")[0] == archive]
    # From the start of the run, which can predate this harvester if it was
    # restarted mid-archive.
    since = (plan.get("started") if planned else None) or self.run_started or request["requested_at"] - 86400
    task_files = harvest_queue._read_file("task_files.json") or {}
    lost = set()
    try:
      for uid in self._dropped_tasks(since):
        label = task_files.get(str(uid))
        if label and label.split(".")[0] == archive:
          lost.add(label)
    except Exception as exc:
      logger.warning("could not list the dropped tasks: %s", exc)

    records = manifest.load()
    redo = manifest.mark_incomplete(records, sorted(lost), "cancelled")
    manifest.save(records)
    kept = sorted(f for f in planned if (records.get(f) or {}).get("complete"))
    unfinished = sorted(f for f in planned if f not in kept)

    self._telemetry("cancelled", code, mode=request["mode"], started=since,
                    files_kept=kept, files_to_redo=unfinished)
    harvest_queue.finish(code)
    if request.get("clear_queue"):
      harvest_queue.clear()
    harvest_queue.finish_cancel({
      "code": code, "mode": request["mode"], "requested_at": request["requested_at"],
      "files_kept": kept, "files_to_redo": unfinished, "lost_records_in": redo,
      "cleared_queue": bool(request.get("clear_queue")),
    })
    logger.info("cancelled %s (%s): kept %s; to harvest again: %s",
                code, request["mode"], ", ".join(kept) or "nothing", ", ".join(unfinished) or "nothing")
    self.cancelling = None
    self.current = None
    self.run_started = 0.0
    return True


def _engine_cancel(statuses: str) -> None:
  import urllib.request
  from config import MEILI_HOST, MEILI_MASTER_KEY, INDEX_NAME
  request = urllib.request.Request(
    "%s/tasks/cancel?statuses=%s&indexUids=%s" % (MEILI_HOST, statuses, INDEX_NAME),
    data=b"", method="POST", headers={"Authorization": "Bearer %s" % MEILI_MASTER_KEY})
  urllib.request.urlopen(request, timeout=30).read()


def _dropped_tasks(since: float) -> set:
  """Engine tasks enqueued since `since` that were cancelled or failed."""
  from telemetry import _meili_get
  after = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since))
  uids, start = set(), None
  while True:
    page = _meili_get("/tasks?statuses=canceled,failed&afterEnqueuedAt=%s&limit=1000%s"
                      % (after, "&from=%d" % start if start is not None else ""))
    uids.update(t["uid"] for t in page.get("results", []))
    start = page.get("next")
    if start is None:
      return uids


def _engine_idle() -> bool:
  from telemetry import _meili_get
  return _meili_get("/tasks?statuses=enqueued,processing&limit=1").get("total", 0) == 0


def main() -> int:
  removed = clear_staged_downloads()
  if removed:
    logger.info("removed %d export(s) a stopped ingest left behind", removed)
  harvester = Harvester()
  signal.signal(signal.SIGTERM, harvester.stop)
  signal.signal(signal.SIGINT, harvester.stop)
  lock = harvest_queue.hold_worker_lock(
    on_wait=lambda: logger.warning("another harvester holds the queue; waiting for it to stop"))
  logger.info("harvester started; queue in %s", harvest_queue.log_dir())
  try:
    harvester.run_forever()
  finally:
    lock.close()
  logger.info("harvester stopped")
  return 0


if __name__ == "__main__":
  sys.exit(main())
