# -*- coding: utf-8 -*-
"""
The harvest queue, kept in a file both containers share.

The gateway and the harvester run in separate containers so that deploying
the gateway no longer kills the ingest in progress. They meet here: the
gateway's admin endpoints add and remove entries, the harvester (see
harvest_worker.py) takes entries one at a time and runs them. Every change is
a read-modify-write under an exclusive lock on the shared /ingest-logs volume,
and every write is atomic (temp file + rename), so a reader never sees half a
file and the two writers never lose each other's changes.

State, in queue_state.json:
  current  the entry being harvested, or None. Left set when the harvester is
           stopped mid-run, so its next start picks the same entry up again.
  pending  entries waiting, in order. An entry is an archive code ("bhi") or a
           single export label ("bhi.dtb_d").
  delta    whether the run only ingests records changed since the last
           completed harvest of each file.
  stage    "ingesting" while ingest.py runs, "indexing" once it has finished
           and the engine is working through what it submitted. A harvester
           stopped in the second stage only waits on restart; without this it
           would harvest the whole archive again.

The harvester also writes worker.json every few seconds, separately so the
heartbeat never contends for the queue lock. The gateway reads it to tell the
admin when queued archives are going nowhere because the harvester is down.
"""
import contextlib
import json
import os
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional

try:
  import fcntl  # the containers; flock works across containers on one bind mount
except ImportError:  # Windows, where the tests run
  fcntl = None

# Older than this, the harvester is reported as not running. Several times the
# heartbeat interval, so one slow write is not an outage.
WORKER_STALE_SECONDS = 60
HEARTBEAT_SECONDS = 10
STAGES = ("ingesting", "indexing")

_local_lock = threading.Lock()


def log_dir() -> str:
  # Read on every call, not at import, so tests can point it somewhere else.
  return os.environ.get("INGEST_LOG_DIR", "/ingest-logs")


def _path(name: str) -> str:
  return os.path.join(log_dir(), name)


def _empty() -> Dict[str, Any]:
  return {"current": None, "pending": [], "delta": True, "stage": None}


def _normalise(data: Any) -> Dict[str, Any]:
  state = _empty()
  if isinstance(data, dict):
    if isinstance(data.get("current"), str) and data["current"]:
      state["current"] = data["current"]
    if isinstance(data.get("pending"), list):
      state["pending"] = [p for p in data["pending"] if isinstance(p, str) and p]
    if isinstance(data.get("delta"), bool):
      state["delta"] = data["delta"]
    if state["current"] and data.get("stage") in STAGES:
      state["stage"] = data["stage"]
    elif state["current"]:
      # Written by the in-gateway worker, which had no stages: assume the
      # ingest was interrupted, the only safe reading.
      state["stage"] = "ingesting"
  return state


def _read_file(name: str) -> Any:
  try:
    with open(_path(name), "r", encoding="utf-8") as handle:
      return json.load(handle)
  except (OSError, ValueError):
    return None


def _write_file(name: str, data: Any) -> None:
  os.makedirs(log_dir(), exist_ok=True)
  target = _path(name)
  temp = "%s.%d.tmp" % (target, os.getpid())
  with open(temp, "w", encoding="utf-8") as handle:
    json.dump(data, handle)
  os.replace(temp, target)


@contextlib.contextmanager
def _locked():
  os.makedirs(log_dir(), exist_ok=True)
  with _local_lock:
    if fcntl is None:
      yield
      return
    with open(_path("queue.lock"), "a") as handle:
      fcntl.flock(handle, fcntl.LOCK_EX)
      try:
        yield
      finally:
        fcntl.flock(handle, fcntl.LOCK_UN)


def read() -> Dict[str, Any]:
  """The queue as it stands. Safe without the lock: writes are atomic."""
  return _normalise(_read_file("queue_state.json"))


def mutate(change: Callable[[Dict[str, Any]], Any]) -> Any:
  """Applies change(state) under the lock, saves the state, returns change's result."""
  with _locked():
    state = read()
    result = change(state)
    _write_file("queue_state.json", state)
    return result


def _label(code: str) -> str:
  code = (code or "").strip()
  if code.endswith(".csv.gz"):
    code = code[: -len(".csv.gz")]
  return code


def enqueue(codes: Iterable[str], delta: bool) -> Dict[str, Any]:
  """Adds entries not already current or waiting. The mode applies to the whole queue."""
  def change(state):
    state["delta"] = bool(delta)
    added = []
    for raw in codes:
      code = _label(raw)
      if code and code != state["current"] and code not in state["pending"]:
        state["pending"].append(code)
        added.append(code)
    return {"added": added, "pending": list(state["pending"]), "current": state["current"]}
  return mutate(change)


def clear() -> int:
  def change(state):
    count = len(state["pending"])
    state["pending"] = []
    return count
  return mutate(change)


def remove(code: str) -> Dict[str, Any]:
  def change(state):
    removed = code in state["pending"]
    if removed:
      state["pending"].remove(code)
    return {"removed": removed, "pending": list(state["pending"])}
  return mutate(change)


# --- harvester side ---------------------------------------------------------

def hold_worker_lock(on_wait: Optional[Callable[[], None]] = None):
  """
  Blocks until this is the only harvester, and stays so while the returned
  handle is open. Two harvesters would both resume the same `current` entry,
  which is how a deploy's candidate once ran a second ingest of the archive in
  progress. Waiting rather than exiting lets a new container start before the
  old one has quite let go.
  """
  os.makedirs(log_dir(), exist_ok=True)
  handle = open(_path("harvester.lock"), "a")
  if fcntl is None:
    return handle
  try:
    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
  except OSError:
    if on_wait:
      on_wait()
    fcntl.flock(handle, fcntl.LOCK_EX)
  return handle


def claim_next() -> Optional[Dict[str, Any]]:
  """
  The entry to run next: {code, delta, stage}, or None when there is nothing
  to do. An entry left in `current` (the harvester was stopped during it) is
  returned again, at the stage it reached, rather than skipped.
  """
  def change(state):
    if not state["current"]:
      if not state["pending"]:
        return None
      state["current"] = state["pending"].pop(0)
      state["stage"] = "ingesting"
    return {"code": state["current"], "delta": state["delta"], "stage": state["stage"]}
  return mutate(change)


def mark_indexing(code: str) -> None:
  def change(state):
    if state["current"] == code:
      state["stage"] = "indexing"
  mutate(change)


def finish(code: str) -> None:
  def change(state):
    if state["current"] == code:
      state["current"] = None
      state["stage"] = None
  mutate(change)


def write_heartbeat(started: float, current: Optional[str], held: Optional[dict] = None) -> None:
  _write_file("worker.json", {
    "pid": os.getpid(),
    "started": started,
    "heartbeat": time.time(),
    "current": current,
    # Why the harvester is not starting queued work, e.g. low disk. None when
    # it is free to run.
    "held": held,
    # What this harvester supports, so the gateway can tell an older one
    # apart instead of sending it requests it would ignore.
    "can": ["cancel"],
  })


def worker_status(now: Optional[float] = None) -> Dict[str, Any]:
  """Whether a harvester is running, from its last heartbeat."""
  data = _read_file("worker.json")
  now = time.time() if now is None else now
  beat = data.get("heartbeat") if isinstance(data, dict) else None
  if not isinstance(beat, (int, float)):
    return {"alive": False, "last_seen_seconds": None, "held": None}
  age = max(0, int(now - beat))
  alive = age < WORKER_STALE_SECONDS
  return {"alive": alive, "last_seen_seconds": age, "held": data.get("held") if alive else None,
          "can": (data.get("can") or []) if alive else []}


# --- updates that wait for the current archive -----------------------------
#
# `deploy_harvester.sh --when-idle` builds the new harvester at once, writes
# pending_update.json and leaves a small waiter process on the host. The
# harvester sees the file and starts no new archive; the one in progress
# finishes, the waiter swaps containers, and the new harvester carries on with
# the queue. The waiter refreshes `waiter_heartbeat`; a stale file (the waiter
# died, or the host rebooted) is ignored, so the harvester can never be left
# paused for nothing.
UPDATE_STALE_SECONDS = 120


def request_update(request_id: str, image: str) -> None:
  now = time.time()
  _write_file("pending_update.json", {
    "id": request_id, "image": image, "requested_at": now, "waiter_heartbeat": now,
  })


def touch_update(request_id: str) -> bool:
  """Refreshes the waiter's heartbeat. False when another request replaced this one."""
  data = _read_file("pending_update.json")
  if not isinstance(data, dict) or data.get("id") != request_id:
    return False
  data["waiter_heartbeat"] = time.time()
  _write_file("pending_update.json", data)
  return True


def clear_update(request_id: str) -> None:
  data = _read_file("pending_update.json")
  if isinstance(data, dict) and data.get("id") == request_id:
    try:
      os.remove(_path("pending_update.json"))
    except OSError:
      pass


def pending_update(now: Optional[float] = None) -> Optional[Dict[str, Any]]:
  """The waiting update, if its waiter is still alive to apply it."""
  data = _read_file("pending_update.json")
  now = time.time() if now is None else now
  if not isinstance(data, dict) or not isinstance(data.get("waiter_heartbeat"), (int, float)):
    return None
  if now - data["waiter_heartbeat"] > UPDATE_STALE_SECONDS:
    return None
  return data


def update_ready(now: Optional[float] = None) -> bool:
  """
  Whether the waiter may replace the harvester now: no archive in progress,
  and either nothing queued, the harvester holding the queue for this update,
  or no harvester running at all.
  """
  state = read()
  if state["current"]:
    return False
  worker = worker_status(now)
  held = (worker.get("held") or {}).get("reason")
  return not state["pending"] or not worker["alive"] or held == "update_pending"


# --- cancelling the archive in progress -------------------------------------
#
# The gateway writes cancel_request.json; the harvester acts on it. Two modes:
#   after_batch  stop harvesting, drop the engine batches that are only
#                waiting, and let the one being processed finish, so the work
#                already spent on it is kept
#   now          drop the batch in progress too
# Either way the archive leaves the queue, and every file whose records did
# not all reach the index is marked unfinished, so it is harvested again next
# time. The result is kept in last_cancel.json for the admin panel.
CANCEL_MODES = ("after_batch", "now")


def request_cancel(code: str, mode: str, clear_queue: bool) -> Dict[str, Any]:
  if mode not in CANCEL_MODES:
    raise ValueError("mode must be one of %s" % ", ".join(CANCEL_MODES))
  request = {"code": code, "mode": mode, "clear_queue": bool(clear_queue), "requested_at": time.time()}
  _write_file("cancel_request.json", request)
  return request


def cancel_request(code: Optional[str] = None) -> Optional[Dict[str, Any]]:
  """The pending cancel, if any; with `code`, only one aimed at that archive."""
  data = _read_file("cancel_request.json")
  if not isinstance(data, dict) or data.get("mode") not in CANCEL_MODES:
    return None
  if code is not None and data.get("code") != code:
    return None
  return data


def finish_cancel(result: Dict[str, Any]) -> None:
  _write_file("last_cancel.json", dict(result, finished_at=time.time()))
  try:
    os.remove(_path("cancel_request.json"))
  except OSError:
    pass


def last_cancel() -> Optional[Dict[str, Any]]:
  data = _read_file("last_cancel.json")
  return data if isinstance(data, dict) else None


# --- archive telemetry --------------------------------------------------------
#
# One line per event in archive_telemetry.jsonl, so the time left shown in the
# admin panel can be checked against what an archive really took, and the
# estimate improved from that:
#   start      an archive's harvest begins (the queue entry is claimed)
#   harvested  every file has been read and sent to the search engine
#   complete   the search engine has indexed the last of it: the archive is
#              fully searchable. Carries the real duration.
#   cancelled  the run was cancelled from the admin panel
#   sample     written by the gateway every minute in between: progress and
#              the time left the panel showed at that moment
ARCHIVE_TELEMETRY = "archive_telemetry.jsonl"


def record_archive_event(event: str, archive: str, **fields) -> None:
  row = dict(fields, event=event, archive=archive, time=time.time())
  with _locked():
    with open(_path(ARCHIVE_TELEMETRY), "a", encoding="utf-8") as handle:
      handle.write(json.dumps(row) + "\n")


def archive_events(archive: Optional[str] = None) -> List[Dict[str, Any]]:
  rows = []
  try:
    with open(_path(ARCHIVE_TELEMETRY), encoding="utf-8") as handle:
      for line in handle:
        try:
          row = json.loads(line)
        except ValueError:
          continue
        if archive is None or row.get("archive") == archive:
          rows.append(row)
  except OSError:
    pass
  return rows
