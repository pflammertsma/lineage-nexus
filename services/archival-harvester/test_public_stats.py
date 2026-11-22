# -*- coding: utf-8 -*-
"""
Guards the public /api/v1/stats endpoint.

It is unauthenticated, so two things matter more than usual: it must expose
nothing beyond corpus composition, and it must not let page loads turn into
facet queries against an engine that is often busy indexing.
"""
import os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import routes.public as public
from fastapi import Response

fails = []
def check(label, got, want):
    if got != want: fails.append("%s: got %r want %r" % (label, got, want))
    else: print("  OK   %s" % label)


class StubIndex:
    def __init__(self):
        self.facet_calls = 0
        self.broken = False

    def get_stats(self):
        if self.broken:
            raise RuntimeError("engine unavailable")
        return {"numberOfDocuments": 34445116, "isIndexing": True}

    def search(self, q, params):
        if params.get("facets"):
            self.facet_calls += 1
            return {"facetDistribution": {
                "archive": {"frl": 9000000, "bhi": 7000000, "arg": 110971},
                "kind": {"bev": 12000000, "bsg": 8000000},
            }}
        code = params["filter"].split("=")[1].strip()
        names = {"frl": "AlleFriezen", "arg": "Gemeentearchief Alphen aan den Rijn"}
        return {"hits": [{"institution": names.get(code, "")}]}


class StubClient:
    def __init__(self, index): self._index = index
    def index(self, name): return self._index


def reset(index):
    public.meili_client = StubClient(index)
    public._cache["data"], public._cache["at"] = None, 0.0


idx = StubIndex()
reset(idx)
body = public.public_stats(Response())

check("succeeds", body["status"], "success")
check("total records", body["total_records"], 34445116)
check("archive count", body["archive_count"], 3)
check("kinds sorted by size", [k["kind"] for k in body["by_kind"]], ["bev", "bsg"])
check("archives sorted by size", [a["archive"] for a in body["by_archive"]], ["frl", "bhi", "arg"])
check("name from the records themselves", body["by_archive"][0]["name"], "AlleFriezen")
check("falls back to the static table", body["by_archive"][1]["name"],
      public.ARCHIVE_NAMES["bhi"])
check("even the smallest archive is named from its records", body["by_archive"][2]["name"],
      "Gemeentearchief Alphen aan den Rijn")
check("exposes no indexing state", "is_indexing" in body, False)
check("only the intended fields", sorted(k for k in body if k != "status"),
      ["archive_count", "by_archive", "by_kind", "growth", "total_records", "updated_at"])

# --- caching ---------------------------------------------------------------
public.public_stats(Response()); public.public_stats(Response())
check("repeat loads within the TTL hit the cache", idx.facet_calls, 1)

public._cache["at"] -= public.STATS_TTL_SECONDS + 1
public.public_stats(Response())
check("an expired cache refreshes", idx.facet_calls, 2)

# --- failure ---------------------------------------------------------------
idx.broken = True
public._cache["at"] -= public.STATS_TTL_SECONDS + 1
stale_resp = Response()
stale = public.public_stats(stale_resp)
check("engine failure serves the last good figures", stale["total_records"], 34445116)
check("and says they are stale", stale.get("stale"), True)
check("which the browser must not keep", stale_resp.headers.get("cache-control"), "no-cache")

reset(idx)
resp = public.public_stats(Response())
check("nothing cached and engine down is a 503", getattr(resp, "status_code", None), 503)

# --- growth ----------------------------------------------------------------
import routes.indexing as indexing
from fastapi import Response
sample = {"t": 1795000000, "docs": 34000000, "archives": {"frl": 8000000},
          "kinds": {"bev": 9000000}, "cpu": 93.0, "mem": 41.0, "disk": 70.0,
          "iowait": 12.0, "io": {"read_mb": 98.0}, "enqueued": 4, "indexing": True}
for series, rows in ((indexing._metrics_daily, [dict(sample, t=1794000000, docs=33000000), sample]),
                     (indexing._metrics, [dict(sample, t=1795000100, docs=34100000)])):
    series.clear(); series.extend(rows)   # deques in production
reset(StubIndex())
resp = Response()
body = public.public_stats(resp)
check("growth comes in the same response", [p["docs"] for p in body["growth"]],
      [33000000, 34000000, 34100000])
check("growth carries only corpus counts",
      sorted({k for p in body["growth"] for k in p}), sorted(public.GROWTH_FIELDS))
check("browsers may cache a good response", resp.headers.get("cache-control"),
      "public, max-age=%d" % public.BROWSER_MAX_AGE_SECONDS)

if fails:
    print("\nFAILURES:")
    for f in fails:
        print("  " + f)
    sys.exit(1)
print("\nALL PUBLIC STATS TESTS PASSED")
