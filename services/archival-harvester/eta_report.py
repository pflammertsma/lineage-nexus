# -*- coding: utf-8 -*-
"""
How accurate was the time left shown for each archive?

For every finished archive run in the archive telemetry, compares the time
left the admin panel showed with what really remained, at 10, 25, 50, 75 and
90% of the run. Reads a download from the admin panel (the JSON of
/api/v1/admin/archive-telemetry) or archive_telemetry.jsonl itself.

  python eta_report.py archive_telemetry.json
"""
import json
import statistics
import sys
from typing import Any, Dict, List

CHECKPOINTS = (0.10, 0.25, 0.50, 0.75, 0.90)


def load(path: str) -> List[Dict[str, Any]]:
    text = open(path, encoding="utf-8").read().strip()
    if text.startswith("{") and '"events"' in text[:200]:
        return json.loads(text)["events"]
    if text.startswith("["):
        return json.loads(text)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def runs(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Each archive's start .. complete, with the samples taken in between."""
    out, open_runs = [], {}
    for e in sorted(events, key=lambda e: e.get("time") or 0):
        archive = e.get("archive")
        if e["event"] == "start":
            open_runs[archive] = {"archive": archive, "start": e["time"], "mode": e.get("mode"), "samples": []}
        elif e["event"] == "sample" and archive in open_runs:
            open_runs[archive]["samples"].append(e)
        elif e["event"] in ("complete", "cancelled") and archive in open_runs:
            run = open_runs.pop(archive)
            run.update(end=e["time"], outcome=e["event"], complete=e)
            out.append(run)
    return out


def report(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    rows, errors = [], []
    for run in runs(events):
        if run["outcome"] != "complete" or not run["samples"]:
            continue
        duration = run["end"] - run["start"]
        points = []
        for fraction in CHECKPOINTS:
            at = run["start"] + fraction * duration
            sample = min(run["samples"], key=lambda s: abs(s["time"] - at))
            shown = sample.get("shown_eta_seconds")
            truth = run["end"] - sample["time"]
            points.append((fraction, truth, shown))
            if shown is not None:
                errors.append(shown - truth)
        rows.append({"archive": run["archive"], "mode": run["mode"], "duration": duration,
                     "engine_wait": run["complete"].get("engine_wait_seconds"), "points": points})
    return {"runs": rows, "errors": errors}


def minutes(seconds) -> str:
    return "—" if seconds is None else "%dm" % round(seconds / 60)


def main(argv) -> int:
    if not argv:
        print(__doc__)
        return 1
    result = report(load(argv[0]))
    if not result["runs"]:
        print("No finished archive with samples yet.")
        return 0
    head = "  ".join("at %d%%: true/shown" % (f * 100) for f in CHECKPOINTS)
    print("%-6s %-5s %8s %12s   %s" % ("archive", "mode", "took", "engine wait", head))
    for r in result["runs"]:
        cells = "  ".join("%14s" % ("%s / %s" % (minutes(t), minutes(s))) for _, t, s in r["points"])
        print("%-7s %-5s %8s %12s   %s" % (r["archive"], r["mode"] or "", minutes(r["duration"]),
                                            minutes(r["engine_wait"]), cells))
    errs = result["errors"]
    if errs:
        print("\nShown minus true time left: mean %s, median %s, mean absolute %s "
              "(negative: the panel promised too little)." % (
                  minutes(statistics.mean(errs)), minutes(statistics.median(errs)),
                  minutes(statistics.mean(abs(e) for e in errs))))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
