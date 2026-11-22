"""
Public, unauthenticated corpus statistics for the homepage.

Deliberately narrow: record counts by register type and by archive, and the
total. Nothing about the host, the harvest queue or indexing state — those
belong to the admin panel and say more about the infrastructure than a
visitor needs to know.

Served from an in-process cache. A facet query over tens of millions of
documents is not free, and the engine is often busy indexing; an anonymous
page load must not be able to add to that load more than once per TTL,
however many visitors arrive at once.
"""

import logging
import threading
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from config import meili_client, INDEX_NAME, ARCHIVE_NAMES
from routes.indexing import history_points

logger = logging.getLogger("public")
router = APIRouter()

STATS_TTL_SECONDS = 600

# What a growth sample may carry in public. The admin history rows also hold
# CPU, memory, disk and I/O figures; those describe the host, not the corpus.
GROWTH_FIELDS = ("t", "docs", "archives", "kinds")
GROWTH_MIN_MINUTES = 1440          # 24h; shorter windows are a flat line
GROWTH_MAX_MINUTES = 5256000       # ten years, read as "all time"

_cache: Dict[str, Any] = {"data": None, "at": 0.0}
_lock = threading.Lock()


def _institution_names(index, codes) -> Dict[str, str]:
  """
  The holding institution as the records themselves name it.

  Preferred over ARCHIVE_NAMES, which is maintained by hand and has been wrong
  before: `frl` records name AlleFriezen, not Tresoar, and `dom` Regioarchief
  Sittard-Geleen. Looked up for every archive, because the homepage can list
  them all; that is one single-hit search each, once per cache TTL.
  """
  names: Dict[str, str] = {}
  for code in codes:
    try:
      hits = index.search("", {
        "limit": 1,
        "filter": f"archive = {code}",
        "attributesToRetrieve": ["institution"],
      }).get("hits", [])
      if hits and hits[0].get("institution"):
        names[code] = hits[0]["institution"]
    except Exception:
      continue
  return names


def _compute() -> Dict[str, Any]:
  index = meili_client.index(INDEX_NAME)
  stats = index.get_stats()
  total = (stats.get("numberOfDocuments", 0) if isinstance(stats, dict)
           else getattr(stats, "number_of_documents", 0))
  facets = index.search("", {"limit": 0, "facets": ["archive", "kind"]})
  distribution = facets.get("facetDistribution", {}) or {}
  by_archive = sorted((distribution.get("archive") or {}).items(), key=lambda kv: -kv[1])
  by_kind = sorted((distribution.get("kind") or {}).items(), key=lambda kv: -kv[1])

  named = _institution_names(index, [code for code, _ in by_archive])
  return {
    "total_records": total,
    "archive_count": len(by_archive),
    "by_kind": [{"kind": k, "records": v} for k, v in by_kind],
    "by_archive": [
      {"archive": code, "records": count,
       "name": named.get(code) or ARCHIVE_NAMES.get(code) or code.upper()}
      for code, count in by_archive
    ],
    "updated_at": int(time.time()),
  }


@router.get("/api/v1/stats")
def public_stats():
  """Corpus size and composition, cached for STATS_TTL_SECONDS."""
  now = time.time()
  cached: Optional[Dict[str, Any]] = _cache["data"]
  if cached and now - _cache["at"] < STATS_TTL_SECONDS:
    return {"status": "success", **cached}

  # One refresh at a time. Requests arriving meanwhile wait here and then find
  # the fresh value, rather than each starting a facet query of their own.
  with _lock:
    if _cache["data"] and time.time() - _cache["at"] < STATS_TTL_SECONDS:
      return {"status": "success", **_cache["data"]}
    try:
      data = _compute()
      _cache["data"], _cache["at"] = data, time.time()
      return {"status": "success", **data}
    except Exception:
      logger.exception("could not compute public stats")
      # A stale figure is better than an empty homepage section.
      if _cache["data"]:
        return {"status": "success", "stale": True, **_cache["data"]}
      return JSONResponse(status_code=503, content={"status": "error"})


@router.get("/api/v1/stats/growth")
def public_growth(
  minutes: int = Query(GROWTH_MAX_MINUTES, ge=GROWTH_MIN_MINUTES, le=GROWTH_MAX_MINUTES),
):
  """
  Corpus size over time, for the homepage growth chart.

  Same tiers and downsampling as the admin history (at most a few hundred
  points from in-process samples, no engine query), reduced to the counts.
  """
  points, tier, _ = history_points(minutes * 60)
  return {
    "status": "success",
    "resolution": tier,
    "points": [{k: p[k] for k in GROWTH_FIELDS if k in p} for p in points],
  }
