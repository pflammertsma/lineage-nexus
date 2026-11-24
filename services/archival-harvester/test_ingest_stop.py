# -*- coding: utf-8 -*-
"""
A stopped ingest must not leave its download behind.

The harvester stops ingest.py with SIGTERM. Before install_stop_handler,
Python died on the spot, skipping the `finally` that deletes the staged
export, and the file stayed in /tmp until the container was replaced.

Runs ingest_file in a child process, with the download and the parsing
replaced by slow stand-ins, and stops it in each. POSIX only: Windows has
no SIGTERM to send, so there this prints a skip.
"""
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time

if os.name != "posix":
    print("SKIPPED: needs POSIX signals (run under Linux or WSL)")
    sys.exit(0)

HERE = os.path.dirname(os.path.abspath(__file__))
fails = []


def check(label, got, want):
    if got != want:
        fails.append("%s: got %r want %r" % (label, got, want))
    else:
        print("  OK   %s" % label)


CHILD = textwrap.dedent("""
    import os, sys, time, types
    sys.path.insert(0, %(here)r)
    try:
        import meilisearch  # noqa: F401
    except ImportError:  # not needed for this; the container has it
        sys.modules["meilisearch"] = types.ModuleType("meilisearch")
    import ingest

    stage = sys.argv[1]
    ingest.manifest.source_version = lambda url, agent: {}

    def download(url, path):
        with open(path, "wb") as f:
            f.write(b"x" * 1000)
            f.flush()
            if stage == "download":
                print("ready", flush=True)
                time.sleep(60)
        return 1000

    def parse(*args, **kwargs):
        print("ready", flush=True)
        time.sleep(60)

    ingest.download_export = download
    ingest._ingest_staged = parse
    ingest.install_stop_handler()
    ingest.ingest_file(None, "dar", "bev")
""") % {"here": HERE}

for stage in ("download", "parse"):
    tmp = tempfile.mkdtemp()
    env = dict(os.environ, INGEST_TMP_DIR=tmp)
    child = subprocess.Popen([sys.executable, "-c", CHILD, stage], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    child.stdout.readline()  # "ready": the staged file exists
    staged = os.path.join(tmp, "dar.bev.csv.gz")
    check("%s: the export is staged while it runs" % stage, os.path.exists(staged), True)
    child.send_signal(signal.SIGTERM)
    code = child.wait(15)
    check("%s: SIGTERM ends it as an ordinary exit" % stage, code, 128 + signal.SIGTERM)
    check("%s: and the staged export is deleted" % stage, os.path.exists(staged), False)

if fails:
    print("\nFAILURES:")
    for f in fails:
        print("  " + f)
    sys.exit(1)
print("\nALL INGEST STOP TESTS PASSED")
