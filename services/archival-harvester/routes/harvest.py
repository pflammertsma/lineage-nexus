"""
Archival catalog listing and harvest queue management endpoints.

The gateway does not run harvests. It edits the queue that the harvester
container works through (harvest_queue.py, harvest_worker.py) and reports on
progress from the harvester's log, so a gateway deploy never interrupts one.
"""

import os
import re
import time
import json
import logging
import pydantic
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, HTTPException, Depends

from config import meili_client, INDEX_NAME, ARCHIVE_NAMES
from auth import require_admin
import manifest
import harvest_queue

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


def queue_snapshot() -> Dict[str, Any]:
  """The queue, and whether a harvester is there to work through it."""
  state = harvest_queue.read()
  state["worker"] = harvest_queue.worker_status()
  update = harvest_queue.pending_update()
  state["update_pending"] = {"requested_at": update["requested_at"]} if update else None
  state["cancel_request"] = harvest_queue.cancel_request()
  state["last_cancel"] = harvest_queue.last_cancel()
  return state


def _current_ingest(queue: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
  """What the harvester is working on, read from the tail of its log."""
  current_archive = (queue or harvest_queue.read()).get("current")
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
  is_active = False

  total_submitted = 0
  done_labels = set()
  for line in lines:
    match = _INGEST_FINISHED.search(line)
    if match:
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
  # Files done in this run: ingested, or skipped because a previous run had
  # already finished them. After an interruption the restart skips those, and
  # counting only ingested ones made a resumed run read "file 1 of 7".
  files_done = len(done_labels & set(planned)) if isinstance(planned, list) else len(done_labels)
  if planned_cnt and files_done >= planned_cnt:
    is_active = False

  active_archive = current_archive or archive
  has_active_archive = bool(current_archive)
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
    "files_completed": files_done,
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

  queue = harvest_queue.read()
  current_active = queue["current"]
  pending_queue = queue["pending"]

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
  """Queues archive codes for the harvester, which runs them one at a time."""
  if not req.archives:
    raise HTTPException(status_code=400, detail="No archive codes specified to queue.")
  result = harvest_queue.enqueue(req.archives, req.delta)
  return {
    "status": "success",
    "queued_archives": result["added"],
    "pending_queue": result["pending"],
    "current_archive": result["current"],
    "message": f"Queued {len(result['added'])} archive(s) for background processing.",
  }


class HarvestCancelRequest(pydantic.BaseModel):
  # after_batch: stop harvesting, drop the engine's waiting batches, let the
  # one being processed finish. now: drop that one too.
  mode: str = "after_batch"
  # Also empty the queue, so the next archive does not start afterwards.
  clear_queue: bool = False


@router.post("/api/v1/admin/harvest/cancel", dependencies=[Depends(require_admin)])
def admin_cancel_harvest(req: HarvestCancelRequest):
  """Asks the harvester to cancel the archive in progress. See harvest_queue."""
  if req.mode not in harvest_queue.CANCEL_MODES:
    raise HTTPException(status_code=400, detail="mode must be one of: " + ", ".join(harvest_queue.CANCEL_MODES))
  current = harvest_queue.read()["current"]
  if not current:
    raise HTTPException(status_code=409, detail="Nothing is being harvested.")
  worker = harvest_queue.worker_status()
  if not worker["alive"]:
    raise HTTPException(status_code=409, detail="The harvester is not running, so it cannot be cancelled cleanly.")
  if "cancel" not in (worker.get("can") or []):
    raise HTTPException(status_code=409, detail="The harvester running now predates cancelling; "
                        "it can once its pending update is applied.")
  request = harvest_queue.request_cancel(current, req.mode, req.clear_queue)
  return {"status": "success", "cancel": request}


@router.post("/api/v1/admin/harvest/queue/clear", dependencies=[Depends(require_admin)])
def admin_clear_harvest_queue():
  """Clears all pending archives from the harvest queue."""
  cleared_count = harvest_queue.clear()
  return {
    "status": "success",
    "cleared_count": cleared_count,
    "message": f"Cleared {cleared_count} pending archives from queue.",
  }


@router.post("/api/v1/admin/harvest/queue/remove", dependencies=[Depends(require_admin)])
def admin_remove_from_harvest_queue(data: Dict[str, str]):
  """Removes a specific archive code from the pending harvest queue."""
  result = harvest_queue.remove(data.get("archive"))
  return {
    "status": "success",
    "removed": result["removed"],
    "pending_queue": result["pending"],
  }
