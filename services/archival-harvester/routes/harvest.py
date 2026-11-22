"""
Archival catalog listing and harvest queue management endpoints.
"""

import os
import sys
import re
import time
import json
import logging
import threading
import pydantic
import subprocess
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, HTTPException, Depends

from config import meili_client, INDEX_NAME, ARCHIVE_NAMES
from auth import require_admin
from telemetry import _meili_get
import manifest

logger = logging.getLogger("ingest.queue")
router = APIRouter()

INGEST_LOG_DIR = os.environ.get("INGEST_LOG_DIR", "/ingest-logs")

_INGEST_STREAMING = re.compile(r"streaming ([a-z0-9_]+)\.([a-z0-9_]+)")
_INGEST_SUBMITTED = re.compile(
  r"([a-z0-9_]+)\.([a-z0-9_]+): ([\d,]+) submitted \(([\d.]+) rec/s\)"
)
# The trailing percentage is optional so logs written before it existed still
# parse. It is position in the compressed file, which is the only real fraction
# available: the row total is unknown until the file has been read.
_INGEST_PROGRESS = re.compile(
  r"([a-z0-9_]+)\.([a-z0-9_]+): ([\d,]+) rows parsed, ([\d,]+) records generated "
  r"\(([\d.]+) rows/s(?:, ([\d.]+)%)?\)"
)
_INGEST_FINISHED = re.compile(
  r"([a-z0-9_]+)\.([a-z0-9_]+): ([\d,]+) records from ([\d,]+) rows"
)
_INGEST_SKIPPED = re.compile(r"([a-z0-9_]+)\.([a-z0-9_]+): unchanged since .* - skipped")

# Below this much elapsed time the average rate is mostly start-up cost (HEAD
# requests, the first engine batch), and a time remaining built on it swings by
# hours from one refresh to the next.
ETA_MIN_ELAPSED_SECONDS = 120


def byte_progress(plan_bytes, planned, done_labels, current_label, file_percent, started, now):
  """
  How far through the run, weighted by each file's compressed size, and the
  time remaining at the average rate so far. Returns (percent, eta_seconds),
  either of which may be None.

  By bytes because files are nothing alike: within one archive a population
  register can be a hundred times the size of a burial register, so "file 1 of
  7" can mean 60% done. Needs every planned file's size — with any missing,
  the total would be wrong, and a wrong total is worse than none.
  """
  if not planned or not plan_bytes or any(label not in plan_bytes for label in planned):
    return None, None
  total = float(sum(plan_bytes[label] for label in planned))
  if total <= 0:
    return None, None
  done = float(sum(plan_bytes[label] for label in planned if label in done_labels))
  if current_label in plan_bytes and current_label not in done_labels and file_percent is not None:
    done += plan_bytes[current_label] * max(0.0, min(100.0, file_percent)) / 100.0
  percent = round(min(100.0, done / total * 100.0), 1)

  elapsed = (now - started) if started else 0
  if done <= 0 or elapsed < ETA_MIN_ELAPSED_SECONDS:
    return percent, None
  return percent, int((total - done) * elapsed / done)

_active_ingest_process: Optional[subprocess.Popen] = None
_harvest_queue_list: List[str] = []
# Delta by default: a full re-harvest of an already-indexed file re-submits
# every record it contains, which is exactly the cost the manifest exists to
# avoid. The dashboard's "Full harvest" checkbox is what sets this False.
_harvest_delta_mode: bool = True
_harvest_queue_lock = threading.Lock()
_harvest_runner_thread: Optional[threading.Thread] = None

# Only the production gateway runs harvests. A deploy first starts a candidate
# container on the same /ingest-logs and /state volumes to verify it; when that
# candidate also restored the queue, it launched a second ingest of the archive
# already in progress, truncated the live ingest.log, and the swap then
# restarted the archive from its first file. deploy_remote.sh sets this "off"
# for the candidate.
HARVEST_WORKER_ENABLED = os.environ.get("HARVEST_WORKER", "on").lower() != "off"


def _start_worker_if_idle():
  global _harvest_runner_thread
  if not HARVEST_WORKER_ENABLED:
    return
  if _harvest_runner_thread is None or not _harvest_runner_thread.is_alive():
    _harvest_runner_thread = threading.Thread(target=_harvest_queue_worker, daemon=True)
    _harvest_runner_thread.start()
_current_harvest_archive: Optional[str] = None


def _wait_for_meili_indexing_to_complete(timeout_seconds: int = 7200, check_interval: int = 3):
  """Waits until all pending and processing tasks in Meilisearch reach zero."""
  time.sleep(4)  # Allow initial task submissions to settle
  start = time.time()
  while time.time() - start < timeout_seconds:
    try:
      data = _meili_get("/tasks?statuses=enqueued,processing&limit=1")
      total_pending = data.get("total", 0)
      if total_pending == 0:
        logger.info("[Queue Worker] Meilisearch queue empty — indexing finished!")
        break
    except Exception as exc:
      logger.warning(f"[Queue Worker] Error checking task queue: {exc}")
    time.sleep(check_interval)


def _save_persistent_queue():
  try:
    os.makedirs(INGEST_LOG_DIR, exist_ok=True)
    queue_file = os.path.join(INGEST_LOG_DIR, "queue_state.json")
    with open(queue_file, "w", encoding="utf-8") as f:
      json.dump({
        "current": _current_harvest_archive,
        "pending": _harvest_queue_list,
        # Saved so a restart resumes a full harvest as a full harvest. It used
        # to come back as the default (delta), silently changing what was asked.
        "delta": _harvest_delta_mode,
      }, f)
  except Exception as exc:
    logger.warning(f"Could not save persistent queue state: {exc}")


def _load_persistent_queue():
  global _harvest_delta_mode
  queue_file = os.path.join(INGEST_LOG_DIR, "queue_state.json")
  if not os.path.exists(queue_file):
    return
  try:
    with open(queue_file, "r", encoding="utf-8") as f:
      data = json.load(f) or {}
    current = data.get("current")
    pending = data.get("pending") or []
    if isinstance(data.get("delta"), bool):
      _harvest_delta_mode = data["delta"]

    with _harvest_queue_lock:
      items_to_add = []
      if current and current not in _harvest_queue_list and current != _current_harvest_archive:
        items_to_add.append(current)
      for p in pending:
        if p not in _harvest_queue_list and p != _current_harvest_archive and p not in items_to_add:
          items_to_add.append(p)

      if items_to_add:
        _harvest_queue_list.extend(items_to_add)
        logger.info(f"[Queue Worker] Restored persistent queue state from disk: {items_to_add}")

    if _harvest_queue_list:
      _start_worker_if_idle()
  except Exception as exc:
    logger.warning(f"Could not load persistent queue state: {exc}")


def _harvest_queue_worker():
  """Background daemon worker executing queued archive harvests sequentially."""
  global _current_harvest_archive, _active_ingest_process
  service_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

  while True:
    archive_code = None
    with _harvest_queue_lock:
      if not _harvest_queue_list:
        _current_harvest_archive = None
        _save_persistent_queue()
        break
      archive_code = _harvest_queue_list.pop(0)
      _current_harvest_archive = archive_code
      _save_persistent_queue()

    logger.info(f"[Queue Worker] Starting harvest for archive: {archive_code}")
    # A queue entry is either an archive code ("bhi") or a single export label
    # ("bhi.dtb_d"). Re-running one file is the common case when a single export
    # failed, and harvesting its whole archive to get at it costs hours.
    if "." in archive_code:
      cmd = [sys.executable, "ingest.py", "--files", archive_code]
    else:
      cmd = [sys.executable, "ingest.py", archive_code]
    if _harvest_delta_mode:
      cmd.append("--delta")
    log_dir = INGEST_LOG_DIR
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "ingest.log")

    try:
      with open(log_path, "w", encoding="utf-8") as log_file:
        _active_ingest_process = subprocess.Popen(
          cmd, stdout=log_file, stderr=subprocess.STDOUT, cwd=service_root
        )
        _active_ingest_process.wait()
    except Exception as exc:
      logger.error(f"[Queue Worker] Error ingesting archive {archive_code}: {exc}")

    logger.info(f"[Queue Worker] Harvest ingest payload finished for {archive_code}. Waiting for Meilisearch indexing...")
    _wait_for_meili_indexing_to_complete()
    logger.info(f"[Queue Worker] Meilisearch indexing complete for {archive_code}.")

  with _harvest_queue_lock:
    _current_harvest_archive = None
    _save_persistent_queue()


def _current_ingest() -> Optional[Dict[str, Any]]:
  """What the harvester is working on, read from the tail of its log."""
  try:
    logs = [
      os.path.join(INGEST_LOG_DIR, name)
      for name in os.listdir(INGEST_LOG_DIR)
      if name.endswith(".log")
    ]
    if not logs:
      return None
    newest = max(logs, key=os.path.getmtime)
    age = time.time() - os.path.getmtime(newest)
    if age > 300:
      return None

    with open(newest, "r", encoding="utf-8", errors="replace") as handle:
      lines = handle.read().splitlines()
    tail = lines[-200:]
  except OSError:
    return None

  archive = kind = None
  submitted = None
  file_percent = None
  rate = None
  waiting = False
  completed = 0
  is_active = False

  total_submitted = 0
  done_labels = set()
  for line in lines:
    match = _INGEST_FINISHED.search(line)
    if match:
      completed += 1
      total_submitted += int(match.group(3).replace(",", ""))
      done_labels.add("%s.%s" % (match.group(1), match.group(2)))
      continue
    match = _INGEST_SKIPPED.search(line)
    if match:
      done_labels.add("%s.%s" % (match.group(1), match.group(2)))

  for line in tail:
    match = _INGEST_STREAMING.search(line)
    if match:
      archive, kind = match.group(1), match.group(2)
      submitted, rate, file_percent = None, None, None
      is_active = True
    match = _INGEST_SUBMITTED.search(line) or _INGEST_PROGRESS.search(line)
    if match:
      archive, kind = match.group(1), match.group(2)
      submitted = int(match.group(3 if match.re == _INGEST_SUBMITTED else 4).replace(",", ""))
      rate = float(match.group(4 if match.re == _INGEST_SUBMITTED else 5))
      if match.re == _INGEST_PROGRESS and match.group(6):
        file_percent = float(match.group(6))
      is_active = True
    if "waiting for queue" in line:
      waiting = True
      is_active = True

  if not archive:
    for line in reversed(lines):
      match = _INGEST_STREAMING.search(line) or _INGEST_SUBMITTED.search(line)
      if match:
        archive, kind = match.group(1), match.group(2)
        break

  planned = None
  plan_bytes: Dict[str, int] = {}
  plan_started = None
  try:
    with open(os.path.join(INGEST_LOG_DIR, "plan.json"), "r", encoding="utf-8") as handle:
      plan = json.load(handle) or {}
    planned = plan.get("files")
    plan_bytes = plan.get("bytes") or {}
    plan_started = plan.get("started")
  except (OSError, ValueError):
    planned = None

  planned_cnt = len(planned) if isinstance(planned, list) else None
  if planned_cnt and completed >= planned_cnt:
    is_active = False

  active_archive = _current_harvest_archive or archive
  has_active_archive = bool(_current_harvest_archive)
  phase = "streaming" if is_active else ("indexing_in_engine" if has_active_archive else "idle")

  final_submitted = (total_submitted + (submitted or 0)) if is_active else (total_submitted if total_submitted > 0 else submitted)

  progress_percent = eta_seconds = None
  if is_active and isinstance(planned, list):
    progress_percent, eta_seconds = byte_progress(
      plan_bytes, planned, done_labels,
      "%s.%s" % (archive, kind) if archive and kind else None,
      file_percent, plan_started, time.time(),
    )

  return {
    "archive": active_archive,
    "kind": kind,
    "files_total": planned_cnt,
    "submitted": final_submitted,
    "rows_per_second": rate if is_active else None,
    # How far through the current export, by position in the compressed file.
    # Row counts cannot give this: the total is unknown until the file is read.
    # Validated against two real exports — within 3.4 and 5.3 percentage points
    # of true row progress, converging to exactly 100% at the end.
    "file_percent": file_percent if is_active else None,
    "waiting_for_queue": waiting if is_active else False,
    "files_completed": completed,
    # Size-weighted progress through this run and the time remaining at its
    # average rate so far. None until the run plan carries file sizes (runs
    # started before it did) or there is enough history to extrapolate from.
    "progress_percent": progress_percent,
    "eta_seconds": eta_seconds,
    "log_age_seconds": int(age),
    "is_active": is_active or has_active_archive,
    "phase": phase,
  }


@router.get("/api/v1/admin/harvest/exports", dependencies=[Depends(require_admin)])
def admin_harvest_exports():
  """Catalog of all Open Archieven CSV exports across Dutch regional archives."""
  from ingest import list_exports
  try:
    available_files = list_exports()
  except Exception as exc:
    return {"status": "error", "error_message": f"Failed to list exports: {str(exc)}"}

  index = meili_client.index(INDEX_NAME)
  indexed_by_archive = {}
  try:
    facets = index.search("", {"limit": 0, "facets": ["archive"]})
    indexed_by_archive = facets.get("facetDistribution", {}).get("archive", {}) or {}
  except Exception:
    pass

  with _harvest_queue_lock:
    current_active = _current_harvest_archive
    pending_queue = list(_harvest_queue_list)

  manifest_data = manifest.load()

  archives_dict: Dict[str, Dict[str, Any]] = {}
  for item in available_files:
    if isinstance(item, str):
      file_name = item
      code = item.split(".")[0]
    elif isinstance(item, dict):
      file_name = item.get("file", "")
      code = item.get("archive", "")
    else:
      continue

    if code not in archives_dict:
      archives_dict[code] = {
        "code": code,
        "name": ARCHIVE_NAMES.get(code, f"Archive {code.upper()}"),
        "indexed_records": indexed_by_archive.get(code, 0),
        "export_count": 0,
        "files": [],
        "kinds": [],
        "status": "unindexed"
      }
    archives_dict[code]["export_count"] += 1

    kind = file_name.split(".", 1)[1] if "." in file_name else ""
    entry = manifest_data.get(file_name) or {}
    archives_dict[code]["files"].append({
      "label": file_name,
      "kind": kind,
      # When this file was last harvested, and how much of it we have. Absent
      # for anything indexed before provenance tracking existed, or never
      # harvested at all — the dashboard shows those the same way.
      "harvested_iso": entry.get("harvested_iso"),
      "mode": entry.get("mode"),
      "complete": entry.get("complete"),
      "records": entry.get("records"),
    })

    if kind and kind not in archives_dict[code]["kinds"]:
      archives_dict[code]["kinds"].append(kind)

  for code in archives_dict:
    if code == current_active:
      archives_dict[code]["status"] = "harvesting"
    elif code in pending_queue:
      archives_dict[code]["status"] = "queued"
    elif archives_dict[code]["indexed_records"] > 0:
      archives_dict[code]["status"] = "indexed"

  archives_list = sorted(archives_dict.values(), key=lambda a: (-a["indexed_records"], a["code"]))

  return {
    "status": "success",
    "summary": {
      "total_archives": len(archives_list),
      "indexed_archives": sum(1 for a in archives_list if a["indexed_records"] > 0),
      "harvesting_archive": current_active,
      "queued_archives_count": len(pending_queue),
      "total_export_files": len(available_files),
    },
    "current_archive": current_active,
    "pending_queue": pending_queue,
    "archives": archives_list
  }


class HarvestQueueRequest(pydantic.BaseModel):
  # Each entry is an archive code ("bhi") or one export label ("bhi.dtb_d").
  archives: List[str] = []
  # Only ingest records changed since the last completed harvest of each file.
  # Defaults on: re-submitting records already in the index is the expensive
  # case, not the safe one. Falls back to a full pass for any file with no
  # completed prior harvest, so a first-time archive is unaffected. The
  # dashboard's "Full harvest" checkbox sends False to override this.
  delta: bool = True


@router.post("/api/v1/admin/harvest/queue", dependencies=[Depends(require_admin)])
def admin_queue_harvest(req: HarvestQueueRequest):
  """Queues selected archive codes for sequential background ingestion."""
  if not req.archives:
    raise HTTPException(status_code=400, detail="No archive codes specified to queue.")

  global _harvest_delta_mode

  added = []
  with _harvest_queue_lock:
    _harvest_delta_mode = bool(req.delta)
    for code in req.archives:
      code = code.strip()
      if code.endswith(".csv.gz"):
        code = code[: -len(".csv.gz")]
      if not code:
        continue
      if code != _current_harvest_archive and code not in _harvest_queue_list:
        _harvest_queue_list.append(code)
        added.append(code)
    _save_persistent_queue()

  _start_worker_if_idle()

  return {
    "status": "success",
    "queued_archives": added,
    "pending_queue": list(_harvest_queue_list),
    "current_archive": _current_harvest_archive,
    "message": f"Queued {len(added)} archive(s) for background processing."
  }


@router.post("/api/v1/admin/harvest/queue/clear", dependencies=[Depends(require_admin)])
def admin_clear_harvest_queue():
  """Clears all pending archives from the harvest queue."""
  with _harvest_queue_lock:
    cleared_count = len(_harvest_queue_list)
    _harvest_queue_list.clear()
    _save_persistent_queue()
  return {
    "status": "success",
    "cleared_count": cleared_count,
    "message": f"Cleared {cleared_count} pending archives from queue."
  }


@router.post("/api/v1/admin/harvest/queue/remove", dependencies=[Depends(require_admin)])
def admin_remove_from_harvest_queue(data: Dict[str, str]):
  """Removes a specific archive code from the pending harvest queue."""
  code = data.get("archive")
  removed = False
  with _harvest_queue_lock:
    if code in _harvest_queue_list:
      _harvest_queue_list.remove(code)
      removed = True
      _save_persistent_queue()
  return {
    "status": "success",
    "removed": removed,
    "pending_queue": list(_harvest_queue_list)
  }


# Auto-restore persistent harvest queue state on module load. Production only:
# a deploy's candidate container must leave the running harvest alone.
try:
  if HARVEST_WORKER_ENABLED:
    _load_persistent_queue()
except Exception as exc:
  logger.warning(f"Failed to auto-restore queue on startup: {exc}")

