# -*- coding: utf-8 -*-
"""
Shared by the index rebuild tools. See docs/runbooks/index-rebuild.md.

These run inside the harvester image (for schema.py), started by the shell
scripts beside them with the master key in an --env-file, never on a command
line. They talk to two Meilisearch instances on the host:

  live     the production engine, http://127.0.0.1:7700
  rebuild  the one on the temporary disk, http://127.0.0.1:7701

and keep their records in /work, a folder on the temporary disk.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.environ.get("HARVESTER_APP", "/app"))
import schema  # noqa: E402

KEY = os.environ.get("MEILI_MASTER_KEY", "")
LIVE = os.environ.get("LIVE_URL", "http://127.0.0.1:7700")
REBUILD = os.environ.get("REBUILD_URL", "http://127.0.0.1:7701")
WORK = os.environ.get("REBUILD_WORK", "/work")
# Where the tool containers mount the two engines' data folders (read only).
REBUILD_DATA_DIR = os.environ.get("REBUILD_DATA_DIR", "/rebuild-data")
LIVE_DATA_DIR = os.environ.get("LIVE_DATA_DIR", "/live-data")
INDEX = "records"

# Fields earlier schemas emitted and nothing reads any more.
OBSOLETE_FIELDS = {"person_names", "person_phonetics", "given_p", "surnames_p"}
_ROLE_FIELD = re.compile(r"^[gs]_(.+)$")


def call(base, method, path, body=None, timeout=600):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(base + path, data=data, method=method, headers={
        "Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        raise RuntimeError("%s %s%s -> HTTP %s: %s" % (
            method, base, path, exc.code, exc.read()[:300].decode(errors="replace")))


def count(base):
    return call(base, "GET", "/indexes/%s/stats" % INDEX)["numberOfDocuments"]


def busy_tasks(base):
    return call(base, "GET", "/tasks?statuses=enqueued,processing&limit=1")["total"]


def failed_tasks(base, since_uid=0):
    tasks = call(base, "GET", "/tasks?statuses=failed&limit=20")["results"]
    return [t for t in tasks if t["uid"] >= since_uid]


def wait_idle(base, poll=5, say=None):
    while True:
        left = busy_tasks(base)
        if left == 0:
            return
        if say:
            say(left)
        time.sleep(poll)


def strip(doc):
    """A live document as the trimmed schema would have written it."""
    keep_roles = set(schema.ROLES)
    out = {}
    for key, value in doc.items():
        if key in OBSOLETE_FIELDS:
            continue
        match = _ROLE_FIELD.match(key)
        if match and match.group(1) not in keep_roles:
            continue
        out[key] = value
    return out


def load(name, default=None):
    try:
        with open(os.path.join(WORK, name), encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def save(name, data):
    os.makedirs(WORK, exist_ok=True)
    path = os.path.join(WORK, name)
    with open(path + ".tmp", "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=1)
    os.replace(path + ".tmp", path)


def duration(seconds):
    if seconds is None:
        return "unknown"
    seconds = int(seconds)
    if seconds < 3600:
        return "%dm" % (seconds // 60)
    if seconds < 86400:
        return "%dh %02dm" % (seconds // 3600, seconds % 3600 // 60)
    return "%dd %02dh" % (seconds // 86400, seconds % 86400 // 3600)
