# -*- coding: utf-8 -*-
"""
Open Archieven's own list of its archives: the official name, ISIL code and
website of each. The exports carry none of this beyond the institution's name
(and its place, per record), so the admin panel uses it to say what an archive
code like `cod` is (CODA, coda-apeldoorn.nl).

Fetched at most once a day; a failure leaves the last good copy, or nothing.
"""
import json
import logging
import time
import urllib.request
from typing import Any, Dict

logger = logging.getLogger(__name__)

DIRECTORY_URL = "https://api.openarch.nl/1.1/stats/archives.json"
REFRESH_SECONDS = 24 * 3600
RETRY_SECONDS = 15 * 60

_cache: Dict[str, Any] = {"at": 0.0, "by_code": {}}


def _fetch() -> Dict[str, Dict[str, Any]]:
  request = urllib.request.Request(DIRECTORY_URL, headers={"User-Agent": "LineageNexus/1.0"})
  with urllib.request.urlopen(request, timeout=10) as response:
    rows = json.loads(response.read().decode("utf-8"))
  return {
    row["archive_code"]: {
      "name": row.get("name"),
      "isil": row.get("isilcode"),
      "homepage": row.get("homepage"),
    }
    for row in rows if isinstance(row, dict) and row.get("archive_code")
  }


def archives(fetch=_fetch, now=time.time) -> Dict[str, Dict[str, Any]]:
  """Archive code to {name, isil, homepage}; empty when never fetched."""
  age = now() - _cache["at"]
  if age < (REFRESH_SECONDS if _cache["by_code"] else RETRY_SECONDS):
    return _cache["by_code"]
  _cache["at"] = now()
  try:
    _cache["by_code"] = fetch() or _cache["by_code"]
  except Exception as exc:
    logger.warning("could not fetch the Open Archieven archive list: %s", exc)
  return _cache["by_code"]
