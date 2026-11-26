# -*- coding: utf-8 -*-
"""The history-based batch ETA (eta_engine.history_eta)."""
import os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from eta_engine import history_eta, history_expected_seconds, is_rebuilding

fails = []
def check(label, got, want):
    if got != want: fails.append("%s: got %r want %r" % (label, got, want))
    else: print("  OK   %s" % label)


def batch(uid, minutes_per_step, total_minutes=None):
    """Samples every minute through document, facets and words, then a complete row."""
    rows, t = [], 0
    for step, minutes in zip(("document", "post-processing facets", "post-processing words"), minutes_per_step):
        for _ in range(minutes):
            rows.append({"event": "sample", "batch_uid": uid, "step": step, "elapsed_seconds": t * 60})
            t += 1
    total = (total_minutes or t) * 60
    rows.append({"event": "complete", "batch_uid": uid, "duration": "PT%dS" % total})
    return rows


history = batch(1, (10, 20, 30)) + batch(2, (10, 20, 30)) + batch(3, (10, 20, 30))

check("no finished batch: no estimate", history_eta([], 4, "document", 60), None)

# Each step is 1/6, 2/6 and 3/6 of a 60-minute batch.
now = [{"event": "sample", "batch_uid": 4, "step": "document", "elapsed_seconds": 0}]
check("5 min into a 60 min batch: 55 left", history_eta(history + now, 4, "document", 300), 55 * 60)

now += [{"event": "sample", "batch_uid": 4, "step": "post-processing words", "elapsed_seconds": 30 * 60}]
check("10 min into its last 30 min step: 20 left", history_eta(history + now, 4, "post-processing words", 40 * 60), 20 * 60)

check("a step that runs long counts down to the usual batch length",
      history_eta(history + now, 4, "document", 15 * 60), 45 * 60)
check("and keeps moving", history_eta(history + now, 4, "document", 16 * 60), 44 * 60)
check("past the usual batch length it is overdue (0)", history_eta(history + now, 4, "post-processing words", 90 * 60), 0)

check("an unknown step falls back to the whole-batch estimate",
      history_eta(history, 4, "settings", 600), 50 * 60)

# Only the 3 most recent batches count: an old regime does not linger.
slow = batch(10, (20, 40, 60)) + batch(11, (20, 40, 60)) + batch(12, (20, 40, 60))
check("recent batches outweigh older ones", history_eta(history + slow, 13, "document", 0), 120 * 60)

check("settings-only batches (seconds long) are ignored",
      history_eta(history + [{"event": "complete", "batch_uid": 3.5, "duration": "PT0.2S"}], 4, "document", 0), 60 * 60)

check("a batch is expected to take the median of the last 3", history_expected_seconds(history, 4), 60 * 60)
check("with no history, nothing is expected", history_expected_seconds([], 4), None)

# --- v1.58: a fourth level of progress, and no hyphen in the stage's name ------
def nested(stage, detail):
    return [{"step": "processing tasks"}, {"step": "indexing"}, {"step": stage}, {"step": detail}]


def batch58(uid, minutes):
    """A batch as v1.58 reports it: the deepest name in `step`, the stage third in `steps`."""
    rows, t = [], 0
    stages = (("extracting words", "document"), ("post processing facets", "strings bulk"),
              ("post processing words", "word prefix docids"))
    for (stage, detail), n in zip(stages, minutes):
        for _ in range(n):
            rows.append({"event": "sample", "batch_uid": uid, "step": detail, "elapsed_seconds": t * 60,
                         "steps": nested(stage, detail)})
            t += 1
    rows.append({"event": "complete", "batch_uid": uid, "duration": "PT%dS" % (t * 60),
                 "documents": 1000, "types": ["documentAdditionOrUpdate"]})
    return rows


h58 = batch58(21, (10, 20, 30)) + batch58(22, (10, 20, 30)) + batch58(23, (10, 20, 30))
# This batch reached its last stage at 20 minutes, not the usual 30. Only the
# stage says so: the whole-batch fallback would answer 35 minutes.
early = [{"event": "sample", "batch_uid": 24, "step": "word prefix docids", "elapsed_seconds": 20 * 60,
          "steps": nested("post processing words", "word prefix docids")}]
check("v1.58: the stage is the third level, not the deepest name",
      history_eta(h58 + early, 24, "word prefix position docids", 25 * 60,
                  nested("post processing words", "word prefix position docids")), 25 * 60)
check("a v1.12 history places a v1.58 batch (the hyphen went)",
      history_eta(history + [dict(early[0], batch_uid=4)], 4, "word prefix position docids", 25 * 60,
                  nested("post processing words", "word prefix position docids")), 25 * 60)
check("a stage the history never showed falls back to the whole batch",
      history_eta(h58, 24, "document", 600, nested("using experimental indexer", "document")), 50 * 60)

# --- batches that index no records ------------------------------------------------
quick = [{"event": "complete", "batch_uid": 23.5, "duration": "PT200S", "documents": None, "types": ["settingsUpdate"]},
         {"event": "complete", "batch_uid": 23.6, "duration": "PT200S", "documents": None, "types": ["taskDeletion"]}]
check("batches without records are not history", history_expected_seconds(h58 + quick, 24), 60 * 60)
deletion = [{"event": "complete", "batch_uid": 23.5, "duration": "PT4000S", "documents": None, "types": ["documentDeletion"]}]
check("nor is a long deletion, and it does not start history again", history_expected_seconds(h58 + deletion, 24), 60 * 60)

rebuild = [{"event": "complete", "batch_uid": 23.5, "duration": "PT30000S", "documents": None, "types": ["settingsUpdate"]}]
check("after a settings change that rebuilt the index, earlier batches predict nothing",
      (history_expected_seconds(h58 + rebuild, 24), history_eta(h58 + rebuild, 24, "document", 60)), (None, None))
check("history starts again with the first batch after it",
      history_expected_seconds(h58 + rebuild + batch58(24, (2, 3, 5)), 25), 10 * 60)
upgrade = [{"event": "complete", "batch_uid": 23.5, "duration": "PT414S", "documents": None}]
check("the same for an upgrade recorded before batch types were",
      history_expected_seconds(h58 + upgrade, 24), None)

# --- batches no estimate can be made for ------------------------------------------
check("a settings change is one, by the engine's batch type", is_rebuilding(["settingsUpdate"]), True)
check("so are an upgrade and a compaction", (is_rebuilding(["upgradeDatabase"]), is_rebuilding(["indexCompaction"])), (True, True))
check("a batch of records is not", is_rebuilding(["documentAdditionOrUpdate"], nested("post processing words", "word docids")), False)
check("without types, the steps say so (v1.58 nests 'apply the settings' above the detail)",
      is_rebuilding(None, [{"step": "processing tasks"}, {"step": "apply the settings"}, {"step": "deleting from all filters"}, {"step": "database"}]), True)
check("and say nothing for a batch of records", is_rebuilding([], nested("extracting words", "document")), False)

if fails:
    print("\nFAILURES:")
    for f in fails: print("  " + f)
    sys.exit(1)
print("\nALL ETA HISTORY TESTS PASSED")
