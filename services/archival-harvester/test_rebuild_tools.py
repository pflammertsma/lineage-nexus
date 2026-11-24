# -*- coding: utf-8 -*-
"""
Exercises the index rebuild tools (ops/rebuild/copy_documents.py, verify.py) against
two small fake Meilisearch servers, so their logic is checked before the day
they run against 35 million documents:

- the copy applies schema.py's settings first, strips dropped fields, keeps
  the rest, and resumes after an interruption
- it refuses to continue if the live index changed underneath it
- verify passes a faithful copy and fails a short, altered, misconfigured or
  oversized one, and checks production after the swap
"""
import json
import os
import shutil
import sys
import tempfile
import threading
from collections import namedtuple
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
fails = []


def check(label, got, want):
    if got != want:
        fails.append("%s: got %r want %r" % (label, got, want))
    else:
        print("  OK   %s" % label)


class FakeMeili:
    """The slice of the Meilisearch API the rebuild tools use."""

    def __init__(self):
        self.exists, self.settings, self.docs, self.order = False, {}, {}, []
        self.tasks, self.fail_next_post = 0, False
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def body(self):
                return json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"null")

            def task(self):
                fake.tasks += 1
                self.reply(202, {"taskUid": fake.tasks})

            def do_GET(self):
                url = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                path = url.path
                if path == "/tasks":
                    return self.reply(200, {"total": 0, "results": []})
                if path == "/indexes/records":
                    return self.reply(200 if fake.exists else 404, {})
                if path == "/indexes/records/stats":
                    return self.reply(200, {"numberOfDocuments": len(fake.order)})
                if path == "/indexes/records/settings":
                    return self.reply(200, dict(fake.settings))
                if path == "/indexes/records/documents":
                    o, n = int(q.get("offset", 0)), int(q.get("limit", 20))
                    return self.reply(200, {"results": [fake.docs[i] for i in fake.order[o:o + n]]})
                if path.startswith("/indexes/records/documents/"):
                    doc = fake.docs.get(path.rsplit("/", 1)[1])
                    return self.reply(200 if doc else 404, doc or {})
                self.reply(404, {})

            def do_POST(self):
                path, body = urlparse(self.path).path, self.body()
                if path == "/indexes":
                    fake.exists = True
                    return self.task()
                if path == "/indexes/records/documents":
                    if fake.fail_next_post:
                        fake.fail_next_post = False
                        return self.reply(500, {"message": "simulated outage"})
                    for doc in body:
                        if doc["id"] not in fake.docs:
                            fake.order.append(doc["id"])
                        fake.docs[doc["id"]] = doc
                    return self.task()
                if path == "/indexes/records/search":
                    words = body["q"].lower().split()
                    hits = [{"id": i} for i in fake.order
                            if all(w in fake.docs[i].get("names", "").lower() for w in words)]
                    return self.reply(200, {"hits": hits[: body.get("limit", 20)],
                                            "estimatedTotalHits": len(hits)})
                self.reply(404, {})

            def do_PATCH(self):
                fake.settings.update(self.body())
                self.task()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.server.server_port

    def load(self, docs):
        self.exists = True
        for doc in docs:
            self.order.append(doc["id"])
            self.docs[doc["id"]] = doc


live, rebuild = FakeMeili(), FakeMeili()
WORK, DATA = tempfile.mkdtemp(), tempfile.mkdtemp()
for name, size in (("live", 1000), ("rebuild", 800)):
    os.makedirs(os.path.join(DATA, name, "data.ms"))
    with open(os.path.join(DATA, name, "data.ms", "data.mdb"), "wb") as f:
        f.write(b"\0" * size)
os.environ.update({
    "LIVE_URL": live.url, "REBUILD_URL": rebuild.url, "REBUILD_WORK": WORK,
    "REBUILD_DATA_DIR": os.path.join(DATA, "rebuild"), "LIVE_DATA_DIR": os.path.join(DATA, "live"),
    "MEILI_MASTER_KEY": "test",
})
os.environ.setdefault("HARVESTER_APP", HERE)  # another schema.py can be tried by setting it
sys.path.insert(0, os.environ["HARVESTER_APP"])
sys.path.insert(0, os.path.join(HERE, "ops", "rebuild"))

# Free space on the main disk, as verify.py reads it. statvfs is POSIX-only.
StatVFS = namedtuple("StatVFS", "f_bavail f_frsize")
FREE = {"bytes": 10**12}
os.statvfs = lambda path: StatVFS(FREE["bytes"], 1)

import common  # noqa: E402
import copy_documents as copy_tool  # noqa: E402
import verify  # noqa: E402
import schema  # noqa: E402

copy_tool.BATCH = 500
verify.SPACE_MARGIN_BYTES = 0


def doc(i):
    return {
        "id": "x_%04d" % i, "archive": "x", "kind": "bsh", "event_date": "1850-01-0%d" % (i % 9 + 1),
        "names": "Jan Jansen %d Antje Bakker" % i, "names_p": ["jan", "jansen"],
        "persons": [{"n": "Jan Jansen", "role": "groom"}, {"n": "Klaas Smit", "role": "witness"}],
        "g_groom": ["jan"], "s_groom": ["jansen"], "by_groom": 1825,
        "g_witness": ["klas"], "s_witness": ["smit"], "person_names": ["Jan Jansen"],
    }


live.load([doc(i) for i in range(1, 2001)])

# --- the copy ----------------------------------------------------------------
rebuild.fail_next_post = False
original_call = common.call
posts = {"n": 0}


def flaky_call(base, method, path, body=None, timeout=600):
    # The third batch fails, as an engine restart would.
    if base == rebuild.url and method == "POST" and path.endswith("/documents"):
        posts["n"] += 1
        if posts["n"] == 3:
            raise RuntimeError("simulated outage")
    return original_call(base, method, path, body, timeout)


common.call = flaky_call
try:
    copy_tool.main()
    check("an interrupted copy stops", True, False)
except RuntimeError:
    check("an interrupted copy stops", True, True)
common.call = original_call
saved = common.load("copy.json")
check("and saved how far it got", saved["offset"], 1000)
check("schema.py's settings were applied before the first document",
      schema.settings_diff(rebuild.settings, schema.index_settings()), {})

check("run again, it finishes", copy_tool.main(), 0)
check("every document arrived once", len(rebuild.order), 2000)
copied = rebuild.docs["x_0007"]
# Whatever schema.py this runs with decides: on the trimmed schema witnesses
# lose their own filter fields, on the current one they keep them.
witness_kept = "witness" in schema.ROLES
check("role filters follow schema.ROLES", "g_witness" in copied and "s_witness" in copied, witness_kept)
check("obsolete fields are gone", "person_names" in copied, False)
check("kept role filters and birth year stay", (copied["g_groom"], copied["by_groom"]), (["jan"], 1825))
check("everything else is untouched", copied["persons"], doc(7)["persons"])
check("the copy is recorded as done", common.load("copy.json")["done"], True)
check("running it again does nothing", copy_tool.main(), 0)

# --- verification ------------------------------------------------------------
check("a faithful copy verifies", verify.main([]), 0)
check("and is recorded for swap.sh", common.load("verified.json")["documents"], 2000)

os.remove(os.path.join(WORK, "verified.json"))
rebuild.docs["x_0007"] = dict(copied, names="Someone Else")
verify.SAMPLES = 2000  # sample everything, so the altered document is seen
check("an altered document fails verification", verify.main([]), 1)
check("and nothing is recorded", common.load("verified.json"), None)
rebuild.docs["x_0007"] = copied

rebuild.order.pop()
check("a missing document fails verification", verify.main([]), 1)
rebuild.order.append("x_2000")

rebuild.settings["filterableAttributes"] = ["archive"]
check("the wrong settings fail verification", verify.main([]), 1)
rebuild.settings["filterableAttributes"] = schema.index_settings()["filterableAttributes"]

# 800 B new index, 100 B free, and no old index to remove: no room.
FREE["bytes"] = 100
os.remove(os.path.join(DATA, "live", "data.ms", "data.mdb"))
check("no room for the new index fails verification", verify.main([]), 1)
with open(os.path.join(DATA, "live", "data.ms", "data.mdb"), "wb") as f:
    f.write(b"\0" * 1000)
FREE["bytes"] = 10**12
check("all fixed, it verifies again", verify.main([]), 0)

# After the swap, production is the rebuilt index.
common.LIVE = rebuild.url
check("production checks pass after the swap", verify.main(["--live-only"]), 0)
rebuild.order.pop()
check("and fail if production lost documents", verify.main(["--live-only"]), 1)
rebuild.order.append("x_2000")
common.LIVE = live.url

# --- the live index must not change during a copy ------------------------------
os.remove(os.path.join(WORK, "copy.json"))
common.save("copy.json", {"offset": 500, "total": 2000, "started": 0, "first_task_uid": 1, "done": False})
live.load([doc(9999)])
try:
    copy_tool.main()
    check("a copy refuses to continue if the live index changed", "continued", "refused")
except SystemExit as exc:
    check("a copy refuses to continue if the live index changed", "changed during the copy" in str(exc), True)

shutil.rmtree(WORK, ignore_errors=True)
shutil.rmtree(DATA, ignore_errors=True)
if fails:
    print("\nFAILURES:")
    for f in fails:
        print("  " + f)
    sys.exit(1)
print("\nALL REBUILD TOOL TESTS PASSED")
