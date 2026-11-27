# -*- coding: utf-8 -*-
"""The Open Archieven archive list: fetched once a day, kept through failures."""
import sys

import archive_directory as d

failures = 0


def check(label, got, want):
  global failures
  ok = got == want
  failures += not ok
  print(("ok   " if ok else "FAIL ") + label + ("" if ok else "  got %r, want %r" % (got, want)))


clock = {"t": 1_000_000.0}
now = lambda: clock["t"]
calls = []


def fetch():
  calls.append(clock["t"])
  return {"cod": {"name": "CODA", "isil": "NL-ApCODA", "homepage": "https://www.coda-apeldoorn.nl/nl/archief"}}


def failing():
  calls.append(clock["t"])
  raise OSError("down")


check("the first call fetches", d.archives(fetch, now)["cod"]["name"], "CODA")
clock["t"] += 3600
d.archives(fetch, now)
check("within a day it is not fetched again", len(calls), 1)
clock["t"] += d.REFRESH_SECONDS
check("a failed refresh keeps the last good copy", d.archives(failing, now)["cod"]["isil"], "NL-ApCODA")

d._cache.update(at=0.0, by_code={})
calls.clear()
check("with nothing fetched yet, a failure gives nothing", d.archives(failing, now), {})
clock["t"] += 60
d.archives(fetch, now)
check("and it is retried after a while, not on every request", len(calls), 1)
clock["t"] += d.RETRY_SECONDS
check("then fetched", d.archives(fetch, now).get("cod", {}).get("name"), "CODA")

sys.exit(1 if failures else 0)
