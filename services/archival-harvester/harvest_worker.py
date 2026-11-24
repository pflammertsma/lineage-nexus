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
MIN_FREE_GB = float(os.environ.get("HARVEST_MIN_FREE_GB", "20"))
STOP_FREE_GB = float(os.environ.get("HARVEST_STOP_FREE_GB", "8"))
DISK_POLL_SECONDS = 30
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
  def __init__(self, engine_idle=None, sleep=time.sleep, disk_free=None):
    self.started = time.time()
    self.held: Optional[dict] = None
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

    if entry["stage"] == "ingesting":
      logger.info("harvesting %s (%s)", code, "delta" if entry["delta"] else "full")
      self.ingest(code, entry["delta"])
      if self.stopping.is_set() or self.held:
        return True  # leave it as current, still ingesting
      harvest_queue.mark_indexing(code)
    else:
      logger.info("resuming %s: ingest already finished, waiting on the engine", code)

    self.wait_for_engine()
    if self.stopping.is_set():
      return True  # leave it as current, indexing
    harvest_queue.finish(code)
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
        while True:
          try:
            code_ = self.process.wait(timeout=DISK_POLL_SECONDS)
            break
          except subprocess.TimeoutExpired:
            if self._hold_for_disk(STOP_FREE_GB):
              logger.warning("stopping the ingest of %s to keep the disk from filling; "
                             "it stays queued", code)
              self.process.terminate()
    except Exception:
      logger.exception("ingest of %s could not run", code)
      return None
    finally:
      self.process = None
    if code_ != 0 and not self.stopping.is_set() and not self.held:
      # Moves on, as the in-gateway worker did: one broken export must not
      # hold up the whole queue. The log and the engine's failed tasks show it.
      logger.error("ingest of %s exited with %s", code, code_)
    return code_

  def wait_for_engine(self):
    """Until the engine has no enqueued or processing tasks, or the timeout."""
    self._sleep(4)  # let the last submissions register
    deadline = time.time() + ENGINE_WAIT_TIMEOUT_SECONDS
    while not self.stopping.is_set() and time.time() < deadline:
      try:
        if self._engine_idle():
          return
      except Exception as exc:
        logger.warning("could not read the engine's task queue: %s", exc)
      self.stopping.wait(ENGINE_POLL_SECONDS)
    if not self.stopping.is_set():
      logger.warning("engine still busy after %ss; starting the next archive", ENGINE_WAIT_TIMEOUT_SECONDS)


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
