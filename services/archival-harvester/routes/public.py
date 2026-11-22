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

from fastapi import APIRouter, Response
from fastapi.responses import JSONResponse

from config import meili_client, INDEX_NAME, ARCHIVE_NAMES
from routes.indexing import history_points

logger = logging.getLogger("public")
router = APIRouter()

STATS_TTL_SECONDS = 600

# Browsers may reuse a response this long. Shorter than the server cache, so a
# returning visitor never sees figures older than both put together.
BROWSER_MAX_AGE_SECONDS = 300

# What a growth sample may carry in public. The admin history rows also hold
# CPU, memory, disk and I/O figures; those describe the host, not the corpus.
# Per-archive counts are left out too: the homepage stacks by record type, and
# 25 archives per sample would make this the bulk of the payload.
GROWTH_FIELDS = ("t", "docs", "kinds")
GROWTH_ALL_TIME_SECONDS = 10 * 365 * 86400   # read by history_points as "daily tier"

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
  points, _, _ = history_points(GROWTH_ALL_TIME_SECONDS)
  return {
    "total_records": total,
    "archive_count": len(by_archive),
    "by_kind": [{"kind": k, "records": v} for k, v in by_kind],
    "by_archive": [
      {"archive": code, "records": count,
       "name": named.get(code) or ARCHIVE_NAMES.get(code) or code.upper()}
      for code, count in by_archive
    ],
    # In the same response as the totals, so the homepage makes one request
    # for everything it draws.
    "growth": [{k: p[k] for k in GROWTH_FIELDS if k in p} for p in points],
    "updated_at": int(time.time()),
  }


@router.get("/api/v1/stats")
def public_stats(response: Response):
  """Corpus size, composition and growth, cached for STATS_TTL_SECONDS."""
  response.headers["Cache-Control"] = f"public, max-age={BROWSER_MAX_AGE_SECONDS}"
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
      # A stale figure is better than an empty homepage section, but should
      # not be kept by the browser past the next attempt.
      response.headers["Cache-Control"] = "no-cache"
      if _cache["data"]:
        return {"status": "success", "stale": True, **_cache["data"]}
      return JSONResponse(status_code=503, content={"status": "error"},
                          headers={"Cache-Control": "no-store"})
