# -*- coding: utf-8 -*-
"""
Tells the admin panel what the index rebuild is doing.

Runs on the host as root for as long as the temporary disk is attached, started
by prepare.sh. Every few seconds it writes rebuild_status.json into the ingest
log folder, which the gateway serves with the indexing status. It only reads:
the rebuild's own records on the temporary disk, the sizes of the two indexes,
and the rebuild engine's progress.

    sudo python3 /opt/archival-harvester/ops/rebuild/report.py          (the loop)
    sudo python3 /opt/archival-harvester/ops/rebuild/report.py --once   (print one status)

Standard library only, and nothing from the service: it must run on the host's
own Python, and keep running while a deploy rewrites the files around it.

It ends by itself when the disk has been detached, and removes the file.
"""
import collections
import glob
import json
import math
import os
import sys
import time
import urllib.request

MOUNT = os.environ.get("REBUILD_MOUNT", "/mnt/rebuild")
DEVICE = os.environ.get("REBUILD_DEVICE", "/dev/oracleoci/oraclevdb")
WORK = os.path.join(MOUNT, "work")
DATA = os.path.join(MOUNT, "meili_data", "data.ms")
LIVE = os.path.join(os.environ.get("REBUILD_LIVE_DATA", "/opt/meili_data"), "data.ms")
OUT = os.path.join(os.environ.get("REBUILD_REPORT_DIR", "/opt/ingest-logs"), "rebuild_status.json")
KEY_FILE = os.environ.get("REBUILD_KEY_FILE", "/run/lineage-rebuild/meili.env")
LOCK = os.environ.get("REBUILD_REPORT_LOCK", "/run/lineage-rebuild-report.lock")
REBUILD_URL = os.environ.get("REBUILD_URL", "http://127.0.0.1:7701")
INTERVAL = 10
# The pace is very uneven (the first compaction ran between 3 and 100 MB/s), so
# a short window makes the time left jump about. No estimate until there is two
# minutes of it to go on.
RATE_WINDOW_SECONDS = 900
MIN_RATE_SECONDS = 120
# Balanced performance: storage $0.0255 + 10 VPUs $0.017 per GB-month (Oracle
# price list, November 2026), billed per second on the size Oracle calls GB,
# which is 2^30 bytes.
USD_PER_GB_MONTH = 0.0425

STEPS = (
    ("disk", "Temporary disk attached"),
    ("copy", "Copy the index to the temporary disk"),
    ("compact", "Compact the copy"),
    ("verify", "Check the copy against production"),
    ("swap", "Swap it in (search is offline for this step)"),
    ("release", "Release the disk, then delete it in the Oracle console"),
)


def load(name):
    try:
        with open(os.path.join(WORK, name), encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def tree_bytes(root, skip=()):
    total = 0
    for folder, _, files in os.walk(root):
        for name in files:
            if name in skip:
                continue
            try:
                total += os.path.getsize(os.path.join(folder, name))
            except OSError:
                pass
    return total


def free_bytes(path):
    try:
        stat = os.statvfs(path)
        return stat.f_bavail * stat.f_frsize
    except (OSError, AttributeError):
        return None


def engine(path):
    """A GET to the rebuild engine, or None: it is stopped for part of the rebuild."""
    try:
        key = ""
        with open(KEY_FILE, encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MEILI_MASTER_KEY="):
                    key = line.split("=", 1)[1].strip()
        request = urllib.request.Request(REBUILD_URL + path, headers={"Authorization": "Bearer " + key})
        with urllib.request.urlopen(request, timeout=8) as response:
            return json.load(response)
    except Exception:
        return None


class Pace:
    """How fast a byte count has been growing lately, and so how long is left."""

    def __init__(self):
        self.phase, self.points = None, collections.deque()

    def measure(self, phase, done, total, now):
        if phase != self.phase:
            self.phase, self.points = phase, collections.deque()
        self.points.append((now, done))
        while len(self.points) > 2 and now - self.points[0][0] > RATE_WINDOW_SECONDS:
            self.points.popleft()
        progress = {"done_bytes": done, "total_bytes": total, "percent": None,
                    "bytes_per_second": None, "eta_seconds": None}
        if total:
            progress["percent"] = round(min(100.0, 100.0 * done / total), 1)
        (t0, d0), (t1, d1) = self.points[0], self.points[-1]
        if t1 - t0 >= MIN_RATE_SECONDS and d1 > d0:
            rate = (d1 - d0) / (t1 - t0)
            progress["bytes_per_second"] = int(rate)
            if total and total > done:
                progress["eta_seconds"] = int((total - done) / rate)
        return progress


def status(pace, memo, now=None):
    now = now or time.time()
    mounted = os.path.ismount(MOUNT)
    out = {"updated": int(now), "phase": None, "headline": "", "progress": None, "waiting_for": None,
           "disk": None, "main_disk_free_bytes": free_bytes(os.path.dirname(LIVE))}

    if not mounted:
        # cleanup.sh has run. All that is left costs money until it is done.
        out.update(phase="release", waiting_for="delete_disk",
                   headline="Detach and delete the temporary disk in the Oracle console: it is still billed")
        done_until = "swap"
    else:
        attached = load("attached.json") or {}
        if attached:
            gib = attached["size_gb"] * 1e9 / 2**30
            hours = (now - attached["attached_at"]) / 3600.0
            out["disk"] = {"size_gb": int(math.ceil(gib)),  # recorded rounded down
                           "attached_at": attached["attached_at"],
                           "usd_per_day": round(gib * USD_PER_GB_MONTH / 30.4, 2),
                           "cost_usd": round(gib * USD_PER_GB_MONTH * hours / (30.4 * 24), 2),
                           "free_bytes": free_bytes(MOUNT)}
        copy = load("copy.json") or {}
        compacted = load("compacted.json")
        live_bytes = tree_bytes(LIVE, skip=("lock.mdb",))
        rebuild_bytes = tree_bytes(DATA, skip=("lock.mdb", "data.mdb.cpy"))
        out["live_index_bytes"], out["rebuild_index_bytes"] = live_bytes, rebuild_bytes
        partial = glob.glob(os.path.join(DATA, "indexes", "*", "data.mdb.cpy"))

        if load("swapped.json"):
            out.update(phase="release", headline="Swapped in. Releasing the temporary disk")
            done_until = "swap"
        elif os.path.exists(os.path.join(WORK, "swap_started")):
            out.update(phase="swap", headline="Swapping the compacted index in. Search is offline",
                       progress=pace.measure("swap", live_bytes, rebuild_bytes, now))
            done_until = "verify"
        elif load("verified.json"):
            out.update(phase="swap", waiting_for="go_ahead",
                       headline="Checked and ready. Waiting for the go-ahead to swap it in")
            done_until = "verify"
        elif copy.get("done") and (compacted or partial):
            if partial:
                # The engine writes the tight copy beside the index; what the
                # index uses is how big that copy will be.
                written = sum(os.path.getsize(p) for p in partial if os.path.exists(p))
                if not memo.get("used_bytes"):
                    memo["used_bytes"] = (engine("/indexes/records/stats") or {}).get("usedIndexSize")
                out.update(phase="compact", headline="Compacting the copy",
                           progress=pace.measure("compact", written, memo.get("used_bytes"), now))
                done_until = "copy"
            else:
                out.update(phase="verify", headline="Compacted. Checking the copy against production")
                done_until = "compact"
        elif copy.get("done"):
            stats = engine("/indexes/records/stats") or {}
            if stats.get("usedIndexSize"):
                memo["used_bytes"] = stats["usedIndexSize"]
            out.update(phase="compact", headline="Copied. Compaction is next")
            done_until = "copy"
        elif copy:
            # copy.sh: every record indexed again, counted in records.
            total, sent = copy.get("total") or 0, copy.get("offset") or 0
            out.update(phase="copy", headline="Indexing every record again on the temporary disk",
                       progress={"done_records": sent, "total_records": total,
                                 "percent": round(100.0 * sent / total, 1) if total else None,
                                 "eta_seconds": copy.get("eta_seconds")})
            done_until = "disk"
        elif load("clone.json"):
            out.update(phase="copy", headline="Copying the index to the temporary disk",
                       progress=pace.measure("copy", rebuild_bytes, live_bytes, now))
            done_until = "disk"
        else:
            out.update(phase="copy", headline="The temporary disk is ready. The copy is next")
            done_until = "disk"

        details = {}
        if copy.get("done"):
            details["copy"] = "%.1f GB" % (((compacted or {}).get("before") or rebuild_bytes) / 1e9)
        if compacted and compacted.get("skipped"):
            details["compact"] = "skipped: not enough room"
        elif compacted:
            details["compact"] = "%.1f GB to %.1f GB" % (compacted["before"] / 1e9, compacted["after"] / 1e9)
        out["details"] = details

    order = [key for key, _ in STEPS]
    done = order.index(done_until)
    out["steps"] = [{"key": key, "label": label,
                     "state": "done" if i <= done else ("active" if key == out["phase"] else "pending"),
                     "detail": (out.get("details") or {}).get(key)}
                    for i, (key, label) in enumerate(STEPS)]
    out.pop("details", None)
    return out


def write(data):
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    os.chmod(tmp, 0o644)
    os.replace(tmp, OUT)


def main(argv):
    pace, memo = Pace(), {}
    if "--once" in argv:
        print(json.dumps(status(pace, memo), indent=1))
        return 0
    import fcntl  # POSIX only, like the host this runs on
    lock = open(LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0  # one is already running
    while True:
        if not os.path.ismount(MOUNT) and not os.path.exists(DEVICE):
            # Detached: the rebuild is over and nothing is billed any more.
            try:
                os.remove(OUT)
            except OSError:
                pass
            return 0
        try:
            write(status(pace, memo))
        except Exception as exc:  # a status that fails must not end the reporting
            sys.stderr.write("report: %s\n" % exc)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
