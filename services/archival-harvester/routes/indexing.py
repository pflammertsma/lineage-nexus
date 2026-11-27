"""
Indexing progress, system status, coverage, and telemetry endpoints.
"""

import json
import logging
import os
import time
import urllib.request
import psutil
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Query, Depends
from fastapi.responses import Response

from config import meili_client, INDEX_NAME, MEILI_HOST, MEILI_MASTER_KEY, START_TIME, ARCHIVE_NAMES, INGEST_LOG_DIR, REGISTER_KIND_LABELS
from auth import require_admin

logger = logging.getLogger("indexing")

# Telemetry row format. See docs/telemetry_methodology.md.
#   1  samples only; no index size, no completion rows
#   2  adds schema_version, event, archive, kind, index_documents,
#      and a per-batch completion row carrying the engine duration
TELEMETRY_SCHEMA_VERSION = 3
from metrics import _get_disk_io_rates, _metrics, _metrics_30d, _metrics_daily
from telemetry import batch_telemetry, save_batch_telemetry, _meili_get, _elapsed_since, synthesize_past_batch_samples
from eta_engine import calculate_virtual_progress, compute_phase_weighted_eta
from eta_engine import EtaEngine, history_eta, history_expected_seconds, is_rebuilding

router = APIRouter()
global_eta_engine = EtaEngine()


def _count_tasks(statuses: str) -> int:
  """Total matching tasks."""
  try:
    if statuses == "failed":
      res = _meili_get("/tasks?statuses=failed&limit=100").get("results", [])
      return sum(1 for t in res if (t.get("error") or {}).get("code") != "index_already_exists")
    return _meili_get(f"/tasks?statuses={statuses}&limit=0").get("total", 0)
  except Exception:
    return 0


def _document_rate(window_seconds: int = 600) -> Optional[float]:
  """Documents per second over recent metrics samples."""
  cutoff = time.time() - window_seconds
  samples = [p for p in _metrics if p["t"] >= cutoff and p.get("docs") is not None]
  if len(samples) < 2:
    return None
  span = samples[-1]["t"] - samples[0]["t"]
  if span <= 0:
    return None
  return max(0.0, (samples[-1]["docs"] - samples[0]["docs"]) / span)


def _seconds_since_progress() -> Optional[int]:
  """How long nothing has moved across metrics signals."""
  from routes.harvest import _current_ingest
  ingest_info = _current_ingest() or {}
  log_age = ingest_info.get("log_age_seconds")
  if ingest_info.get("is_active") and log_age is not None and log_age < 120:
    return 0

  if len(_metrics) < 2:
    return None

  newest = _metrics[-1]
  now = time.time()
  for prev in reversed(_metrics):
    if (
      prev.get("docs") != newest.get("docs") or
      prev.get("enqueued") != newest.get("enqueued") or
      prev.get("processing") != newest.get("processing") or
      prev.get("virtual_pct") != newest.get("virtual_pct")
    ):
      return int(now - prev["t"])

  return int(now - _metrics[0]["t"])


@router.get("/api/v1/admin/status", dependencies=[Depends(require_admin)])
def admin_status():
  """System resource usage and Meilisearch statistics."""
  mem = psutil.virtual_memory()
  disk = psutil.disk_usage("/")

  meili_stats = {}
  try:
    stats = meili_client.index(INDEX_NAME).get_stats()
    meili_stats = {
      "number_of_documents": getattr(stats, "number_of_documents", 0) if not isinstance(stats, dict) else stats.get("numberOfDocuments", 0),
      "is_indexing": getattr(stats, "is_indexing", False) if not isinstance(stats, dict) else stats.get("isIndexing", False),
    }
  except Exception as e:
    meili_stats = {"error": str(e)}

  iowait_percent = 0.0
  try:
    iowait_percent = round(psutil.cpu_times_percent(interval=None).iowait, 1)
  except (AttributeError, ValueError):
    iowait_percent = 0.0

  return {
    "status": "online",
    "uptime_seconds": round(time.time() - START_TIME, 2),
    "system": {
      "cpu_percent": psutil.cpu_percent(interval=None),
      "iowait_percent": iowait_percent,
      "disk_io": _get_disk_io_rates(),
      "memory": {
        "total_mb": round(mem.total / (1024 * 1024), 2),
        "used_mb": round(mem.used / (1024 * 1024), 2),
        "free_mb": round(mem.free / (1024 * 1024), 2),
        "percent": mem.percent
      },
      "disk": {
        "total_gb": round(disk.total / (1024 ** 3), 2),
        "used_gb": round(disk.used / (1024 ** 3), 2),
        "free_gb": round(disk.free / (1024 ** 3), 2),
        "percent": disk.percent
      }
    },
    "archival_engine": {
      "meilisearch_url": MEILI_HOST,
      "index_name": INDEX_NAME,
      "stats": meili_stats
    }
  }


# A chart draws about this many points; more is payload nobody sees.
MAX_HISTORY_POINTS = 360

_RATE_FIELDS = ("cpu", "iowait", "mem", "disk")


def _downsample_points(points, target):
  """
  Buckets points by time, averaging rates and taking the last document count.

  Averaging `docs` would understate a monotonically growing series inside every
  bucket, which is exactly the line the corpus chart is drawing.
  """
  if len(points) <= target:
    return points
  size = len(points) / target
  out = []
  for i in range(target):
    lo = int(i * size)
    hi = max(int((i + 1) * size), lo + 1)
    chunk = points[lo:hi]
    if not chunk:
      continue
    merged = dict(chunk[-1])
    for field in _RATE_FIELDS:
      vals = [c[field] for c in chunk if isinstance(c.get(field), (int, float))]
      if vals:
        merged[field] = round(sum(vals) / len(vals), 2)
    out.append(merged)
  return out


@router.get("/api/v1/admin/history", dependencies=[Depends(require_admin)])
@router.get("/api/v1/admin/metrics-history", dependencies=[Depends(require_admin)])
def admin_history(
  minutes: Optional[int] = Query(None, ge=1),
  window_seconds: Optional[int] = Query(None, ge=1)
):
  """
  Metrics history over three tiers, downsampled to a size a phone can render.

  Tier is chosen by how far back the caller asks:

      <= 24h    15-second samples
      <= 30d    15-minute samples
      >  30d    one row per day on which the corpus changed

  The result is then bucketed to at most MAX_POINTS. A 6-hour window off the
  15-second tier is 1,440 raw samples for a chart that draws 360 — four times
  the payload for detail no screen resolves, which is felt on a phone and not on
  a desktop.

  Rates are averaged within a bucket; the document count takes the last value,
  because averaging a monotonically growing series would understate it.
  """
  raw_sec = window_seconds if window_seconds is not None else (minutes * 60 if minutes is not None else 21600)
  points, tier, raw_count = history_points(raw_sec)

  return {
    "status": "success",
    "minutes": minutes or (raw_sec // 60),
    "window_seconds": raw_sec,
    "resolution": tier,
    "raw_count": raw_count,
    "count": len(points),
    "points": points,
  }


def history_points(raw_sec: int):
  """
  Samples covering the last `raw_sec` seconds from the fitting tier, bucketed
  to MAX_HISTORY_POINTS and anchored to the live sample. Returns
  (points, tier, raw_count). Shared by the admin history and the public
  growth chart, which strips everything but the counts.
  """
  if raw_sec <= 86400:
    source, tier = _metrics, "15s"
  elif raw_sec <= 30 * 86400:
    source, tier = _metrics_30d, "15m"
  else:
    source, tier = _metrics_daily, "1d"

  # The all-time tier is never trimmed by age; the others are.
  cutoff = 0 if tier == "1d" else time.time() - raw_sec

  points = []
  for p in source:
    if p.get("t", 0) < cutoff:
      continue
    pt = dict(p)
    if "iowait" not in pt:
      pt["iowait"] = pt.get("io", {}).get("iowait", 0.0)
    if "mem" not in pt:
      pt["mem"] = 16.8
    if "disk" not in pt:
      pt["disk"] = 17.1
    if "indexing" not in pt:
      pt["indexing"] = pt.get("is_indexing", False)
    points.append(pt)

  raw_count = len(points)
  points = _downsample_points(points, MAX_HISTORY_POINTS)

  # A day on which nothing changed is not stored, so the daily series can end
  # well before now. Anchoring it to the live sample keeps the line reaching the
  # present instead of implying the corpus stopped existing.
  if points and _metrics:
    latest = _metrics[-1]
    if latest.get("t", 0) > points[-1].get("t", 0):
      tail = dict(latest)
      tail.setdefault("iowait", tail.get("io", {}).get("iowait", 0.0))
      points.append(tail)

  return points, tier, raw_count


@router.get("/api/v1/admin/coverage", dependencies=[Depends(require_admin)])
def admin_coverage():
  """Facet breakdown of index by archive and record type."""
  index = meili_client.index(INDEX_NAME)
  try:
    stats = index.get_stats()
    docs_cnt = getattr(stats, "number_of_documents", 0) if not isinstance(stats, dict) else stats.get("numberOfDocuments", 0)
    is_idx = getattr(stats, "is_indexing", False) if not isinstance(stats, dict) else stats.get("isIndexing", False)
    facets = index.search("", {"limit": 0, "facets": ["archive", "kind"]})
    distribution = facets.get("facetDistribution", {}) or {}
  except Exception as exc:
    return {"status": "error", "error_message": str(exc)}

  by_archive = distribution.get("archive", {}) or {}
  by_kind = distribution.get("kind", {}) or {}

  institutions: Dict[str, str] = {}
  for code in list(by_archive)[:60]:
    try:
      hit = index.search("", {
        "limit": 1,
        "filter": f"archive = {code}",
        "attributesToRetrieve": ["institution"],
      }).get("hits", [])
      if hit and hit[0].get("institution"):
        institutions[code] = hit[0]["institution"]
    except Exception:
      continue

  import archive_directory
  directory = archive_directory.archives()

  return {
    "status": "success",
    "total_records": docs_cnt,
    "is_indexing": is_idx,
    "archive_count": len(by_archive),
    "by_archive": sorted(
      (
        {
          "archive": k, "records": v, "institution": institutions.get(k),
          # Open Archieven's own entry: official name, website, ISIL code.
          "directory": directory.get(k),
        }
        for k, v in by_archive.items()
      ),
      key=lambda r: -r["records"],
    ),
    "by_kind": sorted(
      ({"kind": k, "records": v} for k, v in by_kind.items()),
      key=lambda r: -r["records"],
    ),
  }


@router.post("/api/v1/admin/indexing/cancel", dependencies=[Depends(require_admin)])
def admin_cancel_indexing(mode: str = Query("now", pattern="^(now|after_batch)$")):
  """
  Cancels the engine's tasks when nothing is being harvested (an archive in
  progress is cancelled through /admin/harvest/cancel, which also stops the
  harvester and records what was lost). after_batch drops only the waiting
  batches and lets the one being processed finish; now drops that one too.
  """
  import urllib.request
  statuses = "enqueued" if mode == "after_batch" else "enqueued,processing"
  try:
    req = urllib.request.Request(
      f"{MEILI_HOST}/tasks/cancel?statuses={statuses}&indexUids={INDEX_NAME}",
      data=b"",
      headers={
        "Authorization": f"Bearer {MEILI_MASTER_KEY}",
        "Content-Type": "application/json",
      },
      method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
      result = json.loads(resp.read().decode("utf-8"))
      return {
        "status": "success",
        "message": "Cancellation request submitted to Meilisearch engine.",
        "task": result,
      }
  except Exception as exc:
    return {"status": "error", "error_message": f"Failed to cancel indexing tasks: {str(exc)}"}


@router.get("/api/v1/admin/indexing/failed_tasks", dependencies=[Depends(require_admin)])
def admin_failed_tasks(limit: int = Query(20, ge=1, le=100)):
  """Details of failed indexing tasks from Meilisearch task queue."""
  try:
    data = _meili_get(f"/tasks?statuses=failed&limit={limit}")
    results = data.get("results", [])
    failed_items = []
    for t in results:
      err = t.get("error") or {}
      code = err.get("code")
      # Filter out benign idempotent index creation tasks
      if code == "index_already_exists":
        continue
      failed_items.append({
        "uid": t.get("uid"),
        "index_uid": t.get("indexUid"),
        "status": t.get("status"),
        "error_code": code,
        "error_message": err.get("message"),
        "error_link": err.get("link"),
        "enqueued_at": t.get("enqueuedAt"),
        "duration": t.get("duration"),
      })
    return {"status": "success", "count": len(failed_items), "tasks": failed_items}
  except Exception as exc:
    return {"status": "error", "error_message": str(exc)}


@router.post("/api/v1/admin/indexing/clear_failed_tasks", dependencies=[Depends(require_admin)])
def admin_clear_failed_tasks():
  """Deletes all failed task history records from Meilisearch task queue."""
  try:
    req = urllib.request.Request(
      f"{MEILI_HOST}/tasks?statuses=failed",
      data=b"",
      headers={
        "Authorization": f"Bearer {MEILI_MASTER_KEY}",
        "Content-Type": "application/json",
      },
      method="DELETE",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
      result = json.loads(resp.read().decode("utf-8"))
      return {
        "status": "success",
        "message": "Cleared failed task history.",
        "task": result,
      }
  except Exception as exc:
    return {"status": "error", "error_message": f"Failed to clear failed tasks: {str(exc)}"}


def _format_step_label(step_val: Any, index: int) -> str:
  labels = {
    "1": "Extracting payload & updating settings",
    "2": "Parsing documents into memory",
    "3": "Indexing fields & computing facets",
    "4": "Writing database segment to disk",
    "updateIndex": "Updating index schema",
    "addDocuments": "Processing record batch",
  }
  str_val = str(step_val) if step_val is not None else ""
  if str_val in labels:
    return labels[str_val]
  if str_val:
    return f"Process {index + 1}: {str_val}"
  return f"Process {index + 1}"


def _get_task_archive_map() -> Dict[str, str]:
  mapping_path = os.path.join(INGEST_LOG_DIR, "task_archives.json")
  if os.path.exists(mapping_path):
    try:
      with open(mapping_path, "r", encoding="utf-8") as f:
        return json.load(f) or {}
    except Exception:
      pass
  return {}


@router.get("/api/v1/admin/indexing", dependencies=[Depends(require_admin)])
def admin_indexing():
  """Queue depth, active batch, and throughput metrics."""
  from routes.harvest import _current_ingest, queue_snapshot
  try:
    stats = meili_client.index(INDEX_NAME).get_stats()
    documents = getattr(stats, "number_of_documents", 0) if not isinstance(stats, dict) else stats.get("numberOfDocuments", 0)
    is_indexing = getattr(stats, "is_indexing", False) if not isinstance(stats, dict) else stats.get("isIndexing", False)
  except Exception as exc:
    return {"status": "error", "error_message": str(exc)}

  enqueued = _count_tasks("enqueued")
  processing = _count_tasks("processing")
  failed = _count_tasks("failed")

  # Read once and reuse: the samples below record which export is being
  # harvested, so a later analysis can separate "this archive is slow" from
  # "the index has grown". Population registers, notarial deeds and marriage
  # registers produce very differently shaped documents.
  harvest_queue_state = queue_snapshot()
  harvest_ctx = _current_ingest(harvest_queue_state) or {}

  current = None
  recent: List[Dict[str, Any]] = []
  try:
    task_map = _get_task_archive_map()
    batch_map: Dict[int, str] = {}
    try:
      tasks_res = _meili_get("/tasks?limit=100").get("results", []) or []
      for t in tasks_res:
        t_uid = str(t.get("uid"))
        b_uid = t.get("batchUid")
        arch = task_map.get(t_uid)
        if arch and b_uid is not None:
          batch_map[b_uid] = arch
    except Exception:
      pass

    batches = _meili_get("/batches?limit=12").get("results", []) or []
    for batch in batches:
      batch_stats = batch.get("stats", {}) or {}
      finished = batch.get("finishedAt")
      b_uid = batch.get("uid")
      arch_code = batch_map.get(b_uid) or harvest_queue_state["current"]

      if finished is None and current is None:
        progress = batch.get("progress") or {}
        started = batch.get("startedAt")
        steps_raw = progress.get("steps") or []

        first_active_idx = next(
          (idx for idx, s in enumerate(steps_raw)
           if s.get("finished") is None or s.get("total") is None or (s.get("finished") or 0) < (s.get("total") or 0)),
          None
        )

        steps = []
        for i, s in enumerate(steps_raw):
          fin = s.get("finished", 0) or 0
          tot = s.get("total", 0) or 0
          is_done = bool(s.get("finished") is not None and s.get("total") is not None and fin >= tot and tot > 0)
          is_active = not is_done and (fin > 0 or i == first_active_idx)
          steps.append({
            "step": s.get("currentStep"),
            "label": _format_step_label(s.get("currentStep"), i),
            "finished": fin,
            "total": tot,
            "status": "done" if is_done else ("active" if is_active else "pending"),
          })

        v_pct = calculate_virtual_progress(progress)
        elapsed_sec = _elapsed_since(started)
        smoothed_eta, _ = compute_phase_weighted_eta(b_uid, {"steps": steps_raw}, elapsed_sec)

        current = {
          "uid": b_uid,
          "archive": arch_code,
          "tasks": batch_stats.get("totalNbTasks"),
          "types": sorted(batch_stats.get("types") or {}),
          "documents": (batch.get("details") or {}).get("receivedDocuments"),
          "percentage": progress.get("percentage"),
          "virtual_progress_pct": v_pct if v_pct is not None else progress.get("percentage"),
          "progress_percent": v_pct if v_pct is not None else progress.get("percentage"),
          "started_at": started,
          "elapsed_seconds": elapsed_sec,
          "eta_seconds": smoothed_eta,
          "steps": steps,
        }
      elif finished is not None and len(recent) < 12:
        details = batch.get("details") or {}
        err = batch.get("error") or {}
        recent.append({
          "uid": b_uid,
          "archive": arch_code,
          # Meilisearch has no top-level batch status; it reports a tally under
          # stats.status, e.g. {"succeeded": 4}. Reading the absent key gave the
          # history a blank column for every row.
          "status": (max(batch_stats.get("status", {}) or {"unknown": 0},
                         key=(batch_stats.get("status") or {"unknown": 0}).get)
                     if batch_stats.get("status") else None),
          "error_code": err.get("code"),
          "error_message": err.get("message"),
          "tasks": batch_stats.get("totalNbTasks"),
          # What the batch did (documentAdditionOrUpdate, settingsUpdate, ...):
          # the estimate must not take an upgrade for a batch of records.
          "types": sorted(batch_stats.get("types") or {}),
          "duration": batch.get("duration"),
          "started_at": batch.get("startedAt"),
          "finished_at": finished,
          "documents": details.get("indexedDocuments") or details.get("receivedDocuments"),
        })
  except Exception:
    # Logged, not swallowed. A missing `import os` made every batch lookup in
    # this endpoint fail silently: the dashboard showed "0 batches" and an empty
    # Indexing History for as long as it took someone to ask why.
    logger.exception("failed to read batch state from the engine")

  # Persistent Batch History across container deployments
  try:
    history_path = os.path.join(INGEST_LOG_DIR, "batch_history.json")
    history_batches = []
    if os.path.exists(history_path):
      with open(history_path, "r", encoding="utf-8") as f:
        history_batches = json.load(f) or []

    by_uid = {b["uid"]: b for b in history_batches if isinstance(b, dict) and "uid" in b}
    for r in recent:
      if isinstance(r, dict) and "uid" in r:
        by_uid[r["uid"]] = r

    recent = sorted(by_uid.values(), key=lambda item: item.get("uid", 0), reverse=True)[:50]
    os.makedirs(INGEST_LOG_DIR, exist_ok=True)
    with open(history_path, "w", encoding="utf-8") as f:
      json.dump(recent, f)
  except Exception:
    pass

  rate = _document_rate()
  pending_documents = None
  eta_seconds = None
  naive_eta_seconds = None

  within_expected = False
  if current:
    b_uid = current.get("uid") or 0
    raw_pct = current.get("percentage") or 0.0
    virtual_pct = global_eta_engine.calculate_virtual_progress(current)
    elapsed = current.get("elapsed_seconds") or 0

    smoothed_eta, naive_eta = global_eta_engine.compute_phase_weighted_eta(b_uid, current, elapsed)
    # The estimate shown: recent batches' durations, split by step (see
    # eta_engine.history_eta for the backtest). The phase-weight model stays as
    # a fallback before any batch has finished, and in telemetry for comparison.
    steps_now = current.get("steps") or []
    step_now = steps_now[-1].get("step") if steps_now else None
    from_history = history_eta(batch_telemetry, b_uid, step_now, elapsed, steps_now) if elapsed else None
    current["expected_seconds"] = history_expected_seconds(batch_telemetry, b_uid)
    # A long batch is not a stall. "No progress" is only worth raising once
    # the batch has outrun what recent batches took.
    within_expected = bool(current["expected_seconds"]) and elapsed <= current["expected_seconds"]
    # A settings change, an upgrade or a compaction: no estimate, no bar, and
    # no stall warning, rather than the fallback model's guess. Seven minutes
    # into an in-place settings change that took hours, the panel read "about
    # 4 minutes left", 46%, and "no progress, the harvest may have crashed".
    rebuilding = is_rebuilding(current.get("types"), steps_now)
    if rebuilding:
      from_history, smoothed_eta, naive_eta, virtual_pct = None, None, None, None
      within_expected = True
    current["overdue"] = from_history == 0
    if from_history == 0:
      # Past the usual length of a whole batch: say so rather than guess.
      eta_seconds = None
    elif from_history is not None:
      eta_seconds = from_history
      virtual_pct = round(100.0 * elapsed / max(1.0, elapsed + from_history), 2)
    else:
      eta_seconds = smoothed_eta
    current["virtual_percentage"] = virtual_pct
    current["virtual_progress_pct"] = virtual_pct
    current["progress_percent"] = virtual_pct
    current["eta_seconds"] = eta_seconds
    current["naive_eta_seconds"] = naive_eta
    naive_eta_seconds = naive_eta

    if current.get("documents"):
      pending_documents = current["documents"]

    steps = current.get("steps") or []
    current_step_name = steps[-1]["step"] if steps else "indexing"
    is_indeterminate = rebuilding or "matrix" in current_step_name.lower()
    current["is_indeterminate"] = is_indeterminate
    io_rates = _get_disk_io_rates()
    read_mbs = io_rates.get("read_mbs", 0.0)
    write_mbs = io_rates.get("write_mbs", 0.0)
    read_gb = round((elapsed * read_mbs) / 1024, 2)
    iowait_pct = round(psutil.cpu_times_percent(interval=None).iowait, 1) if hasattr(psutil, "cpu_times_percent") else 0.0

    current["sub_step_details"] = {
      "step": current_step_name,
      "read_mbs": read_mbs,
      "write_mbs": write_mbs,
      "processed_gb": read_gb,
      # What we measured, not what we guessed from it. "Crunching word proximity
      # matrices" was inferred purely from read_mbs > 5 — plausible, but stated
      # as fact when the only thing actually known is the I/O rate. The step
      # name beside it already says which phase the engine is in.
      "summary": (
        f"Reading {read_mbs:.0f} MB/s ({read_gb:.1f} GB so far)"
        if read_mbs > 5.0
        else f"Writing {write_mbs:.0f} MB/s"
        if write_mbs > 1.0
        else "Working in memory"
      )
    }

    telemetry_sample = {
      # Bumped whenever the meaning or completeness of these rows changes, so a
      # file can be analysed correctly without knowing when it was captured.
      # See docs/telemetry_methodology.md for what each version contains.
      "schema_version": TELEMETRY_SCHEMA_VERSION,
      "event": "sample",
      "timestamp": int(time.time()),
      "iso_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
      "batch_uid": b_uid,
      "archive": harvest_ctx.get("archive"),
      "kind": harvest_ctx.get("kind"),
      "step": current_step_name,
      "steps": steps,
      "documents": current.get("documents"),
      # How big the index already was. Analysing 21.6 hours of these samples,
      # batch size correlated with duration at r = -0.06 and index size at
      # r = +0.81 — throughput fell from 4,775 docs/s under 1M documents to
      # 64 docs/s at 7.2M. Index size is the predictor, and it was the one
      # quantity the samples did not carry, so it had to be proxied by a
      # cumulative sum that is confounded with time-into-run.
      "index_documents": documents,
      "tasks": current.get("tasks"),
      "raw_progress_pct": raw_pct,
      "virtual_progress_pct": virtual_pct,
      "elapsed_seconds": elapsed,
      # v3: the estimate shown, from recent batch history when there is
      # any. The phase-weight model's is kept beside it for comparison.
      "eta_seconds": eta_seconds,
      "eta_model": "history" if from_history is not None else "phase_weights",
      "phase_weight_eta_seconds": smoothed_eta,
      "naive_eta_seconds": naive_eta,
      "cpu_percent": psutil.cpu_percent(interval=None),
      "iowait_percent": iowait_pct,
      "read_mbs": io_rates.get("read_mbs", 0.0),
      "write_mbs": io_rates.get("write_mbs", 0.0),
    }
    batch_telemetry.append(telemetry_sample)
    save_batch_telemetry()

  # A completion row per finished batch, carrying the engine's authoritative
  # duration.
  #
  # Samples alone cannot give a batch's duration: `elapsed_seconds` is whatever
  # the last poll saw, and a batch that ends between polls is recorded as far
  # shorter than it was — median 1.2x understated, worst case 702x (one batch
  # logged 10s for a run of about 26 minutes). Reconstructing the truth needed
  # the *next* batch's start time, which only works when batches run
  # back-to-back, and left 23 of 71 batches with no determinable end at all.
  #
  # Meilisearch reports `duration` on a finished batch. Recording it once
  # removes the guesswork.
  try:
    recorded = {t.get("batch_uid") for t in batch_telemetry if t.get("event") == "complete"}
    newly_done = [b for b in recent if b.get("uid") not in recorded and b.get("duration")]
    if newly_done:
      for b in newly_done:
        batch_telemetry.append({
          "schema_version": TELEMETRY_SCHEMA_VERSION,
          "event": "complete",
          "timestamp": int(time.time()),
          "iso_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
          "batch_uid": b.get("uid"),
          "archive": b.get("archive") or harvest_ctx.get("archive"),
          "kind": harvest_ctx.get("kind"),
          "status": b.get("status"),
          "tasks": b.get("tasks"),
          "types": b.get("types"),
          "documents": b.get("documents"),
          "index_documents": documents,
          "duration": b.get("duration"),
          "started_at": b.get("started_at"),
          "finished_at": b.get("finished_at"),
        })
      save_batch_telemetry()
  except Exception:
    logger.exception("could not record batch completions")

  current_arch = harvest_queue_state["current"]
  pending_archs = harvest_queue_state["pending"]

  ingest_status = harvest_ctx
  is_active_ingest = ingest_status.get("is_active", False)
  is_actually_busy = bool((enqueued + processing) > 0 or current_arch or pending_archs or is_active_ingest)

  _sample_archive(harvest_ctx, current_arch, eta_seconds, enqueued + processing)

  return {
    "status": "success",
    "documents": documents,
    "is_indexing": is_actually_busy,
    "archive_names": ARCHIVE_NAMES,
    "kind_labels": REGISTER_KIND_LABELS,
    "queue": {
      "enqueued": enqueued,
      "processing": processing,
      "failed": failed,
      "total_pending": enqueued + processing,
    },
    "harvest_queue": {
      "current": current_arch,
      "pending": pending_archs,
      "pending_count": len(pending_archs),
      # Whether the harvester container is running. Queued archives go
      # nowhere without it, and nothing else would say so.
      "worker_alive": harvest_queue_state["worker"]["alive"],
      "worker_last_seen_seconds": harvest_queue_state["worker"]["last_seen_seconds"],
      # Set when the harvester is pausing queued work on purpose, e.g.
      # {"reason": "low_disk", "free_gb": 17.2, "min_free_gb": 20}.
      "worker_held": harvest_queue_state["worker"].get("held"),
      # A harvester update waiting for the archive in progress to finish.
      "update_pending": harvest_queue_state.get("update_pending"),
      # Whether the running harvester can cancel the archive in progress.
      "can_cancel": "cancel" in (harvest_queue_state["worker"].get("can") or []),
      "cancel_request": harvest_queue_state.get("cancel_request"),
      "last_cancel": harvest_queue_state.get("last_cancel"),
    },
    "current_batch": current,
    "rebuild": _rebuild_status(),
    "current_ingest": ingest_status,
    "recent_batches": recent,
    "documents_per_second": round(rate, 1) if (rate is not None and is_actually_busy) else None,
    "stalled_seconds": _seconds_since_progress() if is_actually_busy and not within_expected else None,
    "pending_documents": pending_documents,
    "eta_seconds": eta_seconds if is_actually_busy else None,
    "naive_eta_seconds": naive_eta_seconds if is_actually_busy else None,
  }


REBUILD_STALE_SECONDS = 120


def _rebuild_status() -> Optional[Dict[str, Any]]:
  """
  What the index rebuild on a temporary disk is doing, as ops/rebuild/report.py
  writes it on the host every few seconds. None when no such disk is attached.
  """
  try:
    with open(os.path.join(INGEST_LOG_DIR, "rebuild_status.json"), "r", encoding="utf-8") as f:
      status = json.load(f)
  except (OSError, ValueError):
    return None
  if not isinstance(status, dict):
    return None
  status["stale"] = time.time() - (status.get("updated") or 0) > REBUILD_STALE_SECONDS
  return status


ARCHIVE_SAMPLE_SECONDS = 60
_last_archive_sample = {"time": 0.0}


def _sample_archive(ingest: Dict[str, Any], archive: Optional[str], engine_eta, engine_tasks: int):
  """
  Once a minute while an archive is in progress: what the panel showed. The
  time left there is the harvest's estimate while files are being read, and
  the search engine's once only indexing is left.
  """
  if not archive or time.time() - _last_archive_sample["time"] < ARCHIVE_SAMPLE_SECONDS:
    return
  _last_archive_sample["time"] = time.time()
  import harvest_queue
  plan = harvest_queue._read_file("plan.json") or {}
  finishing = ingest.get("phase") == "indexing_in_engine"
  try:
    harvest_queue.record_archive_event(
      "sample", archive,
      started=plan.get("started"),
      stage="indexing" if finishing else "harvesting",
      shown_eta_seconds=engine_eta if finishing else ingest.get("eta_seconds"),
      harvest_eta_seconds=ingest.get("eta_seconds"),
      engine_eta_seconds=engine_eta,
      progress_percent=100 if finishing else ingest.get("progress_percent"),
      files_done=ingest.get("files_completed"),
      files_total=ingest.get("files_total"),
      records_sent=ingest.get("submitted"),
      engine_tasks=engine_tasks,
    )
  except Exception:
    logger.exception("could not record an archive sample")


@router.get("/api/v1/admin/archive-telemetry", dependencies=[Depends(require_admin)])
def admin_archive_telemetry(archive: Optional[str] = Query(None, description="One archive code")):
  """Every archive run's events: start, samples of the time left shown, completion."""
  import harvest_queue
  rows = harvest_queue.archive_events(archive)
  return {"status": "success", "count": len(rows), "events": rows}


@router.get("/api/v1/admin/batch-telemetry", dependencies=[Depends(require_admin)])
def admin_batch_telemetry(
  batch_uid: Optional[int] = Query(None, description="Filter by batch UID"),
  format: str = Query("json", description="Output format: 'json' or 'csv'")
):
  """Provides time-series telemetry samples of engine batch execution."""
  samples = list(batch_telemetry)
  if batch_uid is not None:
    samples = [s for s in samples if s.get("batch_uid") == batch_uid]
    if not samples:
      samples = synthesize_past_batch_samples(batch_uid)

  if format == "csv":
    import csv
    import io

    output = io.StringIO()
    writer = csv.DictWriter(
      output,
      fieldnames=[
        "timestamp", "batch_uid", "step", "raw_progress_pct",
        "virtual_progress_pct", "elapsed_seconds", "eta_seconds",
        "naive_eta_seconds", "cpu_percent", "iowait_percent",
        "read_mbs", "write_mbs"
      ]
    )
    writer.writeheader()
    for row in samples:
      writer.writerow(row)

    return Response(
      content=output.getvalue(),
      media_type="text/csv",
      headers={"Content-Disposition": f"attachment; filename=batch_telemetry_{batch_uid or 'all'}.csv"}
    )

  return {
    "status": "success",
    "count": len(samples),
    "samples": samples
  }
