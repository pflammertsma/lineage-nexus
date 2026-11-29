# Lineage Nexus Development Roadmap

## 🎯 Current Priorities

**The app is live at https://lineage.nexus with real users possible**, so
correctness and observability now outrank new features. Grouped by that.

### A. Live-site risks (do first)
- [x] **Firestore restructured: one document per message.** The session document
  now holds metadata only (`title`, `updatedAt`, `messageCount`); messages live in
  a `messages` subcollection. This removed three problems at once, not just the
  size ceiling:
  - **No session ceiling.** Only a single message would have to exceed 1 MiB,
    which a biography never does. The size guard moved to per-message.
  - **No write amplification.** Appending a message was rewriting the entire
    history — hundreds of kilobytes per turn on a long session. Now one small
    document.
  - **No read amplification, and no last-writer-wins.** Snapshots carry only the
    documents that changed rather than the whole transcript, and two devices
    writing different messages no longer clobber each other. This also closes the
    "multi-device conflict handling" item under Unverified.

  Messages are fetched per open session rather than all at once, so a sidebar of
  fifty conversations does not open fifty listeners. Legacy sessions migrate
  lazily on first load, and `deleteField()` removes the old inline array —
  without which a merge write would leave it in place for ever and the new rules
  would reject the document.

  Deletion now removes the subcollection first; Firestore does not cascade, and a
  session document deleted before its messages leaves orphans nothing can reach.

  *Verified: 25 unit tests on the pure helpers; rules deployed before the client
  so no write hit an outdated ruleset.*
- [x] **Error monitoring built** (`monitoring.js`), scrubbed of research content and
  inert until `VITE_SENTRY_DSN` is set — supply a DSN to switch it on. Original note: We are live and blind — nothing reports a broken
  deploy, an SSE failure, or a Firestore rejection. Sentry (or equivalent) on
  both the frontend and the Cloud Run service. Must be configured to scrub
  research content, to keep the "we do not log your research" claim true.

### A2. Migrate to the self-hosted API (deprecate Cloud Run)

Move the research orchestrator off Cloud Run and onto the OCI-hosted archival
gateway at `api.lineage.nexus`, so there is one API instead of two.

- [x] **SSE through the Cloudflare Tunnel: tested, and it works with keepalives.**
  Measured against the live tunnel with a deliberately silent stream:

  | silence | result |
  |---|---|
  | 20 / 30 / 45 / 90 / 110s | survived |
  | 130s | dropped, ~126s in |

  So the tolerance is about **120 seconds**, and `QUOTA_MAX_WAIT_SECONDS = 120`
  sat exactly on that boundary — a single quota pause was a coin flip.
- [x] **Keepalive added** (`main.py`, `KEEPALIVE_SECONDS = 15`). The stream now
  emits an SSE comment frame during any silence. Wrapping the iterator covers
  every silent period rather than each place that happens to wait, and clients
  skip lines that are not `data: `, so the UI never sees them.
  - Implementation note worth keeping: the pull is held in a Task across
    timeouts. `asyncio.wait_for` cancels the coroutine it is waiting on, which
    tears down the async generator — a unit test caught research turns ending
    silently after the first keepalive.
  - *Verified: all frames delivered across two silent gaps, keepalives invisible
    to the client parser.*
- [ ] Port `apps/cloud-backend` onto the OCI service. Carry over, because these
  are easy to lose in a port: the per-key rate limiter, the request/history caps,
  `LOG_RESEARCH_CONTENT=false` (the privacy policy promises research is not
  logged, and the VM logs to disk by default), and the AI-generation marker.
- [ ] Run both APIs in parallel and complete a full research turn against OCI
  before switching anything.
- [ ] Flip `VITE_API_BASE_URL`; `VITE_ADMIN_API_BASE_URL` then collapses into it.
- [ ] Decommission the Cloud Run service.
- [ ] Accept what Cloud Run was providing: managed TLS, instant revision
  rollback, and no OS to patch. On the VM those become ours.

**Note:** the migration does *not* fix the Open Archieven rate limit. It changes
which single IP the requests come from. The limit only stops mattering when
searches are served from our own index.

- [ ] **Fall back to Open Archieven on an index miss.** The archival API is
  authoritative only for what has been harvested; anything it does not know must
  still be answerable. The research tools should query our index first and fall
  back to Open Archieven when it returns nothing, so coverage grows with the
  index instead of gating on it.
- [ ] Harvest the corpus into Meilisearch. This is the change that actually
  removes the rate-limit constraint, and it is a project rather than a task —
  check Open Archieven's terms on bulk retrieval before starting.
  - [x] `ade` — 773,234 records, indexed.
  - [x] Download and submit `frl` (10,205,019) and `gra` (2,680,560) via
    `services/archival-harvester/ingest.py`. Streamed from the sanctioned bulk
    CSV exports; no file ever staged to disk.
  - [x] **Volume grown to 200 GB** (193 GB filesystem, 179 GB free). The Oracle
    Cloud agent grew the partition live; no reboot, no manual `growpart`. Disk is
    no longer a constraint on the full corpus — at the measured ~1.29 KB/record
    the whole 51.6M-record set is ~66 GB. It does **not** address the stall
    below, which is memory-bound.
  - [x] **Indexing progress exposed on the dashboard**
    (`/api/v1/admin/indexing` + `IndexingProgress.jsx`). Coverage reports what is
    *searchable*; documents accepted but not yet merged are invisible there, so a
    stalled harvest and a finished one looked identical. The panel shows queue
    depth, the batch in flight with the engine's own step counters, throughput,
    and how long the document count has been unchanged. Completed batch durations
    sit underneath as the yardstick — a batch that has run 20x longer than the
    ones before it is the signal worth acting on.
  - [x] **Diagnosed and cleared: the engine was thrashing, not working.** The
    ingest submitted far faster than the engine indexes, so 1,289 tasks (5.4 GB
    of pending payloads) piled up and Meilisearch auto-grouped 266 of them into
    one 2.66M-document batch. That batch ran 45 minutes and indexed nothing.

    Proving it was genuinely stuck, rather than slow, needed `/proc/<pid>/io` —
    the engine's own counters could not distinguish the two:

    | signal | reading |
    |---|---|
    | `read_bytes` | +7.5 GB in 81s (~92 MB/s), 178 GB cumulative |
    | `write_bytes` | +20 KB in 81s |
    | `rchar` | unchanged |

    `rchar` flat while `read_bytes` climbs means memory-mapped page faults, not
    `read()` calls — LMDB faulting pages back in. 178 GB of reads against a 5 GB
    database is the same data ~35 times over, and near-zero writes means nothing
    was being produced. Note the process to measure is the container's *child*:
    `docker inspect -f '{{.State.Pid}}'` returns the tini shim, which is idle and
    reads zero, and measuring it suggests a healthy engine doing nothing.

    Fixed by recreating the container with `MEILI_MAX_INDEXING_MEMORY=2GiB` so the
    indexer spills to disk instead of thrashing the page cache. Non-destructive:
    enqueued tasks are durable and LMDB is crash-safe, so all 3,659,141 documents
    and all 1,121 tasks survived — only the wasted in-flight batch was discarded.
    The step counter, frozen at `payload 200/266` for 45 minutes, resumed
    immediately and passed 800 within three minutes.
  - [x] **Backpressure added to `ingest.py`.** After each submission it waits for
    the queue to fall to `INGEST_MAX_PENDING_TASKS` (default 8) before sending
    more, which bounds how much the engine can group into one batch — the thing
    that actually has to fit in memory. It gives up after
    `INGEST_STALL_SECONDS` (default 900) rather than blocking for ever, and skips
    waiting entirely if the count cannot be read, so a broken status endpoint
    slows the ingest rather than halting it. Costs nothing in throughput: the
    engine was always the bottleneck. *Verified against stubs: drains, unreadable
    count, frozen queue, and already-empty all behave.*
    **Not yet deployed** — deploying restarts the gateway and wipes the metrics
    history, which is worth avoiding while the current run is being watched.
  - [ ] Consider more RAM before attempting the full corpus. 6 GB was enough to
    thrash at 13M documents; the 2 GiB cap works but leaves little headroom.
  - [x] **Dashboard polish.** Rate reads `—` when the index is idle rather than
        `0/s`, which looked like a stall instead of "nothing to do" (`0/s` still
        shows while actively indexing, where it genuinely means stalled).
        "Records held" is now "Records", with a `?` that opens a glossary of both
        archive codes and record types — `title` tooltips need a mouse, so on a
        phone the abbreviations were simply unexplained. Archive names come from
        the index's own `institution` field rather than a table maintained here:
        `ade` is **Archief Delft**, which the abbreviation does not suggest, and a
        hardcoded list would be wrong the first time an unfamiliar archive is
        harvested. Chart readouts moved from the legend into a card pinned to the
        crosshair, flipping side near the right edge, with touch scrubbing.
        *Verified in a temporary harness against real geometry: card stays inside
        the plot at 25% and 95%, clears on mouseout and touchend, glossary opens
        and closes, nested steps render indented.*
- [x] **VM scaled to 2 OCPU / 12 GB** — `VM.Standard.A1.Flex` in `eu-zurich-1`,
  up from 1 OCPU / 6 GB. The stop/start was clean: `gateway` and `meilisearch`
  are `restart: always`, `cloudflared` is an enabled systemd unit, Docker starts
  at boot, and the Meilisearch bind mount is on the root filesystem.

  **Correction to earlier advice in this file, which said to go to 4 OCPU /
  24 GB: that is no longer free.** Oracle halved the Always Free Ampere
  allowance to **2 OCPUs / 12 GB** effective 15 June 2026 (documented as 1,500
  OCPU hours and 9,000 GB hours per month), with no announcement — the docs
  simply changed. Tenancies over the limit had until **18 August 2026** to
  comply. 2/12 is now the ceiling, and the instance sits exactly on it.
- [ ] **Idle reclamation is a live risk.** Oracle may reclaim an Always Free A1
  instance idle for 7 days — 95th-percentile CPU under 20%, network under 20%,
  *and* memory under 20% (the memory clause applies to A1 only). With no users,
  this box is idle nearly all the time. Worth confirming what the sampled
  metrics actually show against those thresholds before assuming we are safe.
- [x] **Metrics history now survives a deploy.** The ring buffer is mirrored to
  `/opt/archival-state/metrics.jsonl` through a bind mount, as JSON Lines so a
  truncated final line costs one sample rather than the file. Loaded on startup
  filtered to the retention window, compacted hourly to stay ~0.5 MB, and it
  degrades to memory-only rather than raising if the path is unwritable.
  The dashboard also tolerates one missed poll — a redeploy shows
  "Reconnecting…" with the last good reading still on screen, instead of an
  error banner, since a rebuild takes the API down for a few seconds.
  *Verified end to end: 5 samples before a redeploy, same oldest timestamp
  after, gateway logged `restored 5 metric samples`. Unit tests cover reload,
  window filtering, truncated lines, compaction and an unwritable path.*
  - [x] **It finished: 11,782,742 records searchable, 0 tasks failed.** That one
        batch took **9h 2m** (`PT32555.9S`). It was thrashing the whole time and
        still completed, so "no forward progress" was the wrong call — the right
        reading was "progressing at a rate that makes the run untenable".
  - [x] **Dashboard now shows I/O wait.** `cpu_percent` excludes it, so a box
        pinned at 98 MB/s of page-fault reads reported 4.9% CPU and 20% memory
        while `vmstat` showed 0% idle and 94% iowait — idle-looking on every
        metric we had. Memory misleads the same way: psutil counts page cache as
        "available", but during indexing the cache *is* the working set (4.87 GB
        cached, 70 MB free). Both now visible.
  - [x] **Nested step counters no longer read as contradictory.** Meilisearch
        reports a stack — `processing tasks 0/2` contains `computing document
        changes 1/3` contains `payload 911/1121` — and rendering it flat made one
        batch look like four disagreeing progress bars.
  - [x] **Found and fixed silent person-loss in `not` and `bev`.** Confirmed
        against the finished index: six of eight `frl` record types matched their
        submitted counts exactly, while `bev` lost 320,907 and `not` lost
        1,555,164.

        Cause: those exports emit **one row per person**, not one per record. In
        `frl.not`, 40,000 rows carry 17,930 distinct GUIDs, and a single notarial
        deed appears as three rows naming three different people. Keying on
        `{archive}_{guid}` made Meilisearch treat them as repeated updates of one
        document, so only the last person survived and the rest became
        unfindable. The earlier 30,000-row GUID check missed it because it
        sampled `dtb_d`, which is genuinely one row per record.

        `merged_documents()` now merges consecutive rows sharing a GUID into one
        document holding every person. Safe to stream: across 200,000 rows of
        `frl.not`, zero GUIDs reappear after a gap, so runs are always contiguous
        and only one record is held at a time.

        *Verified against the live export: 40,000 rows collapse to exactly 17,930
        records with unique ids, retaining 39,912 people where the old code kept
        17,930.* Longest legitimate run is 127 people on one deed.
  - [ ] **Re-ingest running: `frl` + `ade`.** Started 2026-08-20 18:16 UTC in an
        isolated `ingest` container, logging to `/opt/ingest-logs/reingest.log`.
        `gra` is skipped — its submitted and indexed counts matched exactly, so
        it has no multi-row records. `ade` does: `ade.bev` has 4,959 repeated
        GUIDs per 30,000 rows.

        Chosen as a controlled comparison against the 9-hour baseline: same
        data, now with the merge fix, backpressure, and 12 GB instead of 6 GB.
        Early results, all verified live:

        | | before | now |
        |---|---|---|
        | batch size | 1,121 tasks / 11.1M docs | 24 tasks / 240k docs |
        | queue depth | 1,289, climbing | pinned at 25 |
        | submit rate | "24,000/s" into a queue | 2,178/s, engine-paced |

        Merge confirmed in the live index: a `frl.bev` household now holds three
        residents where it previously kept only the last.

        The record count stays at 11,782,742 throughout — these are updates to
        existing ids, not additions. Progress shows in the ingest log and the
        queue, not the document count.
  - [x] **Stall detection no longer trips on a re-ingest.** It compared document
        counts, but an update-in-place run leaves that flat for hours while the
        engine works normally — the panel would have reported a multi-hour stall
        during a perfectly healthy run. It now treats a completed task as
        progress too. *Verified live at `stalled_seconds: 70` mid-re-ingest;
        unit tests cover flat-docs-rising-tasks, both-frozen, and rising-docs.*
  - [x] **Dashboard corrections from watching a real run.**
        - Dropped the `local` / `live` chips and the retrieval-path counts from
          the query panel. Every hit is served from our own index, so the
          distinction implied a choice that is not being made. It comes back
          with the Open Archieven fallback, when it becomes true.
        - Query rows expand inline to the full stored document. This panel
          exists to answer "did that export ingest correctly", and the
          transformed fields are exactly what a bad transform would hide.
        - **The stall warning was firing over healthy work.** It watched the
          document count, which a re-ingest leaves flat for hours, and it fired
          while the batch was visibly advancing at 47% and the box was at 48%
          I/O wait. The signal is now documents *or* completed tasks *or* the
          engine's own batch percentage, and the wording no longer claims it is
          only about documents. *Verified live at `stalled_seconds: 23` during
          the run that previously showed 7m 10s.*
        - Replaced the "steps are nested" explainer with what is actually being
          harvested — archive, record type, rows submitted, rows/s, files done,
          and whether backpressure is currently throttling. Meilisearch cannot
          know this (it only sees documents), so the gateway reads the
          harvester's log through a read-only mount. Parsed from the log rather
          than published by the ingest so a run already in flight is visible —
          which is precisely when someone wants to know. Ignores a log untouched
          for 5 minutes, because a stale line is worse than no line.
  - [x] **Fixed: completed-file count was reading a 16 kB window.** The panel
        showed "3 files done" when 7 were finished — the earlier completion lines
        had scrolled out of the tail the parser read. Completions are now counted
        over the whole log (tens of kB, free); the tail still decides *current*
        state, which is the only part that should be recent.
  - [x] **Run progress is now "file 8 of 15".** The harvester writes a
        `plan.json` listing every file it intends to process before it starts
        work, so the panel can show position in the run rather than only naming
        the file in flight. Batches cannot answer this: Meilisearch forms one
        from whatever happens to be queued when it goes idle, so their number is
        emergent, not planned. Tooltips on Searchable and Queued tasks now say
        so — the first cannot move during a re-ingest, and the second is capped
        by backpressure, so neither is a measure of work remaining.
  - [x] **Fixed: backpressure was killing the download connection.** Two files
        failed the re-ingest with `[Errno 32] Broken pipe` — `frl.not` after a
        340s wait and `ade.bsg` after 270s, the two longest waits of the run.
        `await_queue()` blocks *inside* the row loop, so with a full queue the
        HTTPS connection to the export host sat idle for minutes and was closed
        underneath us.

        Exports are now staged to local disk and parsed from there, so a long
        pause cannot break anything. The original no-staging rule was written
        when the host had ~40 GB free for a ~40 GB corpus; the volume is now
        200 GB and the largest export is under a gigabyte, so the constraint
        that justified the risk is gone. Files are deleted as soon as they are
        read. *Verified: download, round-trip and merge all tested against a
        local HTTP server.*

        A failed file is now retried once, reported as `FAILED` in the summary,
        and makes the process exit non-zero. Previously the run exited 0 having
        silently skipped both files, and nothing on the dashboard said otherwise
        — which is why this took a day to notice.
  - [ ] **Re-run `frl.not` and `ade.bsg`.** Both are partially merged: sampling
        800 `frl.not` records shows 500 already multi-person (max 36), so the
        run enriched a lot before dying, but neither file completed.
  - [x] **Raised `INGEST_BATCH_SIZE` to 100,000, `INGEST_MAX_PENDING_TASKS` to 5.**
        The batch history explains why this is the only lever that works.
        Consecutive batches start **0.00–0.03s** apart: Meilisearch takes work
        the instant it is idle, and one submission costs us ~0.3–0.5s round
        trip. We can never get a second task in before the scheduler grabs the
        first, so queuing *more* tasks cannot make batches bigger — only making
        each task bigger can.

        Measured within one file (`frl.not`), so difficulty is held constant:

        | | docs | time | rate |
        |---|---|---|---|
        | 6-task batches | 354,272 | 1,585s | 224/s |
        | 19-task batches | 950,000 | 1,680s | 566/s |

        Solving the two gives **~232s fixed cost per batch** plus ~0.55 ms per
        document. Half the wall-clock time went to batches carrying a quarter of
        the documents. Projected: ~1.7x faster at 250k per batch, ~2.7x at 600k.

        The alternating 6/19 pattern is the cap itself — while a batch of N runs,
        the harvester fills the remaining slots and those become the next batch.
        The oscillation is unavoidable; making each task large is what stops it
        from mattering.
        Showing per-batch timings on the dashboard immediately exposed this:

        | batch | tasks | docs | duration | rate |
        |---|---|---|---|---|
        | 125 | 1 | 10,000 | 95.6s | 104/s |
        | 124 | 24 | 240,000 | 203.2s | 1,181/s |
        | 123 | 1 | 10,000 | 75.6s | 132/s |
        | 122 | 24 | 240,000 | 182.1s | 1,317/s |
        | 121 | 1 | 10,000 | 111.0s | 90/s |

        There is a **fixed cost of roughly 90 seconds per batch** regardless of
        size — a 24x larger batch takes about twice as long, not 24x. The runs
        alternate because Meilisearch starts a batch the moment it is idle: when
        a big batch finishes it grabs whichever single task is queued right then,
        spends ~95s on 10,000 documents, and only while *that* runs does the
        harvester refill the queue to 25. Roughly a third of wall-clock time is
        going into batches carrying 4% of the documents.

        Bigger submissions fix it without touching the memory ceiling that caused
        the 9-hour batch: at 100,000 per task even a one-task batch amortises the
        fixed cost 10x, and `INGEST_MAX_PENDING_TASKS` can drop to ~4 to keep the
        same ~400k documents in flight.
  - [ ] **Harvest the remaining 80 archives** once the re-ingest lands and its
        throughput is known. 375 files across 83 archives; 22 done. At the
        measured ~1.5 KB/record the full ~51.6M corpus is ~77 GB, well inside
        the 200 GB volume — RAM, not disk, sets the pace.
  - [ ] Confirm the final document count against the 13,658,813 submitted.
    Per-task stats report ~9% fewer `indexedDocuments` than received. Sampling
    30,000 rows of `frl.dtb_d` found no repeated `SOURCE_RECORD_GUID`, so it is
    not intra-file duplication; if the final count really is ~9% short, the id
    scheme (`{archive}_{guid}`, no `kind`) is collapsing records that appear in
    two exports, and needs `kind` mixed in.

### A2b. Search was broken at the schema level

- [x] **Names were not searchable at all.** `searchableAttributes` named six
  fields; four of them exist in **zero** of 15.4M documents:

  | attribute | documents containing it |
  |---|---|
  | `full_names` | 0 |
  | `person_names` | 0 |
  | `deed_type` | 0 |
  | `archive_name` | 0 |
  | `event_place` | 15,382,172 |
  | `event_year` | 15,382,172 |

  Those four belong to `harvester.py`, a legacy builder that only ever wrote the
  seed document. The live corpus is written by `ingest.py` (`names`, `persons`,
  `event_type`, `institution`), and `routes/harvest.py` runs `ingest.py`. So
  every name query fell through to `event_place`: "Jan de Vries" returned
  records from "Sint Jan bij Yperen", and the quoted phrase returned nothing at
  all, because a phrase can only match a searchable attribute.

  Fixed in `config.py`, ordered so a name match outranks a place match on the
  same term. `archive_code` and `province` were removed from
  `filterableAttributes` for the same reason — filtering on them could only ever
  return nothing.
- [x] **Query now requires every term** (`matchingStrategy: "all"`). The default
  `last` drops trailing words until something matches, which is why a one-word
  place hit could answer a three-word name query.
- [x] **`names_only` (default on) restricts a person search to person names** via
  `attributesToSearchOn`. Measured: "Jan" across all attributes returns the
  "Sint Jan bij Yperen" record; restricted to names it does not.
- Verified on a throwaway Meilisearch instance rather than by reasoning, because
  each settings change costs a full reindex. That also disproved two plausible
  theories: indexing `persons.n` instead of the concatenated `names` changed
  nothing, and `proximityPrecision` (`byWord` vs `byAttribute`) changed nothing.
- [ ] **Known remaining edge case:** a phrase can still span two people. A record
  with `["Pieter Jan", "de Vries Anna"]` matches `"Jan de Vries"` because
  Meilisearch does not put positional distance between array elements. Rare, and
  not fixable through settings — it needs either a person-per-document schema or
  a separator that breaks adjacency.
- [ ] **Blocked: apply the corrected settings.** They are queued behind batch
  227, a rebuild started 09:36 against the *non-existent* attributes — hours of
  work that cannot produce anything searchable. Cancelling it was denied by the
  permission classifier, so it needs to be run by hand:

  ```
  curl -X POST -H "Authorization: Bearer $MEILI_KEY" \
    'http://127.0.0.1:7700/tasks/cancel?statuses=processing'
  ```

### A2c. Proposed indexing schema for genealogical search

Measured against the live corpus (2,000 records sampled across all eight record
types): **2.96 persons per record**, **52 distinct roles** but heavily
concentrated, and tussenvoegsels dominate the token counts — `van` 1,446,
`der` 468, `de` 417.

**The finding that decides the design:** typo tolerance does *not* cover Dutch
orthographic drift. On the raw name field, `Sijbrand` matches and **`Sybrand`
returns nothing**; `Siebrand` matches only because it happens to fall within one
edit. ij↔y is the single most common variation in these registers, so a
normalised field is required rather than optional. This was worth testing — the
answer was not guessable in either direction.

Proposed document:

```
id, archive, kind, institution, guid, url, last_changed    unchanged
event_type, event_year (int), event_date, event_place      unchanged

n_principal []   Kind, Bruidegom, Bruid, Overledene, Geregistreerde
n_parent    []   Vader, Moeder + the four bruid/bruidegom parent variants
n_witness   []   Getuige
n_other     []   notarial parties, Vermeld, Relatie, Partner
names_norm  []   ij->y, ck->k; required, see above
surnames    []   filterable, for surname browse
role_groups []   filterable: principal / parent / witness / other
persons     []   {n, r, s, g, p} display, role, surname, given, patronym — stored
```

The four `n_*` fields **replace** the `names` blob rather than adding to it, so
partitioning by role is close to free. Verified behaviour:

| query | result |
|---|---|
| "Jan de Vries" any role | target + as_parent |
| "Jan de Vries" **as parent** | as_parent only |
| "Jan de Vries" **as principal** | target only |
| filter `surnames = 'Feikema'` | all four Feikema records |
| "Jan" restricted to name fields | no longer returns "Sint Jan bij Yperen" |

Role-scoped search is the primitive that makes tree-walking possible: a person's
own events versus the records where they appear as somebody's parent.

**Cost: this needs a full re-ingest, not a settings rebuild.** The structured
name parts (`*_NAME_SURN`, `*_NAME_GN`, `*_NAME_PATR`) are read by `ingest.py`
and then discarded into a single display string, so surnames and normalised
forms cannot be recovered from the index — only from the exports.

That argues for settling this **before** harvesting the remaining 80 archives:
re-ingesting 15.4M records now is far cheaper than re-ingesting 51M later.

- [ ] **Known limitation, unchanged by this design:** a phrase can still span two
  people *within the same role group*, because Meilisearch puts no positional
  distance between array elements. Only a person-per-document schema fixes it,
  which at 2.96 persons/record means ~45M documents instead of 15.4M.

**Revision: singular roles must be scalar fields, not arrays.** Tested against
the compound query "a de Vries born after 1899, married before 1935, to an
Antje":

| shape | result |
|---|---|
| scalar `groom_*` / `bride_*` fields | the one intended record |
| arrays of persons ("any person is a Vries AND any person is an Antje") | 4 records, **3 false positives** |

Array filters match *any* element independently, so they cannot bind two
constraints to the same person — a record with Klaas Vries marrying Antje
Dijkstra satisfies "a Vries" and "an Antje" without a de Vries ever marrying an
Antje. The dominant record types have fixed singular roles, so scalars are
available: `bsg` has one PR/PR_FTHR/PR_MTHR, `bsh` one GROOM/BRIDE plus their
four parents, `bso` one PR. Only WITNESS_1..5 and OTHER are variable and stay as
arrays.

**Fields the exports carry that ingest.py currently discards** (measured over
20,000 rows of each `frl` export):

| field | fill rate | value |
|---|---|---|
| `GROOM_AGE` / `BRIDE_AGE` | 98.5% / 98.4% | uniformly "N jaar"; **birth year = EVENT_YEAR − AGE** |
| `GROOM_BIR_PLACE` / `BRIDE_BIR_PLACE` | 96.6% / 96.5% | birth place of both spouses |
| `PR_BIR_YEAR` (births) | 99.9% | exact birth year |
| `PR_AGE` (deaths) | 94.1% | mixed units — jaar/maanden/weken/dagen, needs care for infants |
| `GROOM_BIR_YEAR` | 0.1% | effectively absent — the age field is the real source |

Deriving birth year from age is what makes the example query answerable inside a
single marriage record, with no cross-record join.

**Verified end to end** — "a de Vries, father named Jan, married before 1935 to
an Antje" against seven near-miss records:

```
kind='bsh' AND groom_surname_n='vries' AND groom_father_given_n='jan'
          AND bride_given_n='antje'  AND event_year < 1935
```

Returns the intended couple and the same couple spelled differently, and
correctly rejects: father Pieter, bride Grietje, married 1940, **a record where
Jan de Vries is the groom rather than the father**, and one where the bride is
Aaltje. The role binding is what makes the fourth of those work.

Two things the test settled about "or similar":

- **Normalised filter values** (lowercase, diacritics folded, tussenvoegsel
  dropped, ij→y) make `de Vries` / `De Vries` / `vries` interchangeable. That is
  the systematic half of Dutch variation, and it is handled deterministically.
- **Filters stay exact even after normalising**: `de Vriess` matches nothing.
  Typos need the *search* half — `q="Vriess"` with
  `attributesToSearchOn=["groom_surname"]` plus filters for the role bindings
  finds it. So the API needs both: filters for structure, `q` for fuzziness on
  one chosen field.

- [x] **Phonetic key built and validated** (`phonetics.py`, `test_phonetics.py`).
  Rejected Soundex and Metaphone (English pronunciation) and Beider-Morse (tuned
  for Ashkenazi surnames across languages) in favour of rules derived from the
  corpus itself. Measured over 80,000 rows each of `frl.dtb_d` and `frl.bsg`:

  | key | spellings collapsed |
  |---|---|
  | `anti` | Antje 1509, Antie 1041, Antjen 51, Antien 36, Antye 24, Anttie 22 |
  | `trinti` | Trijntje 900, Tryntie 510, Tryntje 486, Trijntie 368, Trintie 83 |
  | `piter` | Pieter 812, Pyter 293, Pytter 221, Pijtter 192, Pijter 172 |
  | `klas` | Klaas 458, Claas 374, Claes 331, Klaes 48 |

  **An exact search for "Antje" reaches 56% of that name's pre-1811 records;
  "Trijntje" 37%; "Klaas" 38%.** That is the recall this closes.

  Reduction in distinct spellings: **51.5% pre-1811, 30.2% post-1811** — the gap
  is itself evidence the rules track real orthographic drift rather than
  over-merging. Inspected the largest groups by record count: every one reads as
  a single name. Tests cover 11 families and 8 pairs that must *not* merge
  (Antje/Aaltje, Vries/Visser, Dijkstra/Dijksma, Sietse/Sipke).

  Rule order is load-bearing: the trailing schwa is stripped *before* vowel
  folding, because -je/-ie/-e/-en is one ending written four ways.
- [ ] **Vernacular/Latin name pairs still need a curated table.** Jan/Johannes,
  Klaas/Nicolaas, Pieter/Petrus share no orthography, so no phonetic rule can
  merge them without also merging genuinely different names. Keep the table
  separate from the key so its false positives stay auditable.
- [ ] ~~Given-name variants remain unsolved.~~ `Sytse` does not find `Sietse` —
  neither typo tolerance nor the normalisation above bridges it, because the
  difference is `ie`↔`y` inside the stem. Dutch given names vary far more than
  surnames (Sietse/Sytse/Sydse, Jan/Johannes/Joannes). This needs a phonetic key
  (Dutch-tuned Soundex/Metaphone) as an extra indexed field, or a curated
  variant dictionary. Worth deciding on before the re-ingest, since it is
  another derived field.

### A2e. Schema implemented and proven on a test archive

- [x] **Old index destroyed** — 26 GB, 15.4M documents, deliberately.
- [x] **`phonetics.py`, `schema.py` written and tested** (32 schema tests, 11
  phonetic families, 8 must-not-merge pairs). `ingest.py` and `config.py` both
  take their settings from `schema.py`, so the gateway and the harvester can no
  longer disagree about which fields exist — the failure that made names
  unsearchable in the first place.
- [x] **Test archive `arg`** (Streekarchief Rijnlands Midden): 10 MB compressed,
  **all eight record types**, spans the 1811 boundary. 110,971 documents in ~30s.
- [x] **Search verified against real records** — see
  [`docs/search_test_records.md`](docs/search_test_records.md):

  | check | result |
  |---|---|
  | "Hogervecht" literal vs phonetic | **60 -> 207 hits** |
  | children of Kors Hogervegt, any spelling | 18 |
  | "Antonia Plaisier, father Cornelis, married before 1880" | **exactly 1** |
  | same query with Cornelis in the wrong role | **0** |
  | derived birth-year filter on `by_bride` | works |

  All in 0 ms. The negative control is the one that matters: it proves role
  binding is real rather than incidental.

- [x] **Two bugs the rebuild exposed:**
  - **Primary key must be explicit.** Meilisearch refuses to infer one when two
    fields end in `id` (`id` and `guid`), so on a fresh index *every* submission
    failed. The old index predated the check and already had a key, which is why
    it only appeared once the index was rebuilt from empty.
  - **The harvester reported success while every task failed** — "110,971
    documents submitted", exit 0, empty index. It now waits for the queue and
    checks for rejected tasks *enqueued during this run*, and exits non-zero.

- [x] **Query is now keyed the same way the documents are.** The phonetic field
  was inert: it stores keys (`klasina kornelia spruit`) but the query sent raw
  text, and `cornelia` never matches `kornelia`. Searching "Klasina Cornelia
  Spruijt" therefore missed the 1848 baptism of *Clasina* despite both keying
  identically. `/admin/query` now runs the query as typed and again phonetically,
  merging with **exact spellings ranked first** — spelling a name the way the
  clerk did is evidence, and burying it under variants would be a worse search.
  Each hit carries `match: exact|phonetic`, shown in the UI as a "sounds alike"
  badge. `fuzzy=false` restores the strict behaviour.
  *Verified through the live API: fuzzy off 8 hits without the 1848 record,
  fuzzy on 11 hits with it.*
- [x] **Two silent regressions caught by the test suite**, both in
  `rebuild_search_fields`:
  - Birth year fell back to the recorded field only. That column is filled 0.1%
    of the time against age's 98.5%, so `by_*` vanished from nearly every record
    and birth-year filtering quietly stopped working.
  - The patronymic was dropped from the given-name keys. Pre-1811 most people
    have no surname — 133 distinct surnames per 80,000 baptisms — so the
    patronymic is the identifying name for that whole era.

  Both are now covered by regression guards, since neither failed anything when
  it was lost.
- [ ] **`arg` contains every record twice**, under a lowercase-hex and an
  uppercase-hex GUID: 20,278 duplicates in 110,971. Decide whether to dedupe at
  ingest before harvesting more archives.

### A2d. Role structure across all record types

Surveyed 8,000 rows of each `frl` export. The exports come in **two structural
shapes**, and the schema has to handle both:

**Wide** — fixed named column slots, one row per record, role given by position:

| kind | slots and fill rate |
|---|---|
| `dtb_d` baptism | PR (Dopeling) 99.1%, PR_FTHR 97.1%, PR_MTHR 60.0%, WITNESS_1 4.9% |
| `dtb_t` church marriage | GROOM 100%, BRIDE 99.9% — **parents absent (0.0%)**, unlike civil |
| `dtb_b` burial | PR (Overledene) 69.5%, PR_FTHR 2.4%, OTHER 3.2%; SPOUSE/PREV_HUSB unused in frl |
| `bsh` civil marriage | GROOM, BRIDE + all four parents |
| `bsg` / `bso` | PR, PR_FTHR, PR_MTHR |

**Tall** — 44 columns, one person per row, many rows per record, role given by
`RELATIONTYPE`:

| kind | roles observed |
|---|---|
| `bev` population | Geregistreerde 7811, other:Vermeld 110, Vader 41, Moeder 38 |
| `not` notarial | Vermeld 2829, Verkoper 1249, Koper 1212, Schuldenaar 580, Schuldeiser 532, Huurder 279, Verhuurder 160, Debiteur 74 |

Design consequence: **one field per role**, scalar where the role is singular
(groom, bride, father) and an array where it repeats (witnesses, notarial
parties). Filters bind correctly either way, because binding only has to be
exact *between* roles — Meilisearch matching any element of `role_verkoper`
against any element of `role_koper` is still a correct seller/buyer pairing.

Notarial deeds become queryable this way: "Verkoper named X to Koper named Y".

### A2f. The harvester hang — docker-proxy and an 88 MB POST

- [x] **Diagnosed: it was hung, not dead.** The dashboard said "Working" with 0
  queued and 0/s, stalled 39m. The process was alive the whole time — 47 minutes
  elapsed, 1.0 GB RSS, one thread asleep in `wait_woken`, blocked on a socket:

  ```
  ESTAB  Send-Q 4176576  127.0.0.1:41924 -> 127.0.0.1:7700   python3.12 (ingest.py bhi)
  ESTAB  Recv-Q 1600123  127.0.0.1:7700  <- ...              docker-proxy
  ```

  4.2 MB stuck in the harvester's send buffer, and **six docker-proxy relay
  connections holding 10.6 MB** that had stopped draining. It had written 324 MB
  and then stopped; `wchar` did not move across a 5-second sample. Meilisearch
  was idle throughout, because the body never arrived.

- [x] **Two causes, both ours.**
  - **Meilisearch was on bridge networking** with a `127.0.0.1:7700` port
    mapping, while the gateway runs `--net=host`. Every byte therefore crossed
    `docker-proxy`, a userspace TCP relay, and it wedged under a large body.
    Moved to `--net=host` with `MEILI_HTTP_ADDR=127.0.0.1:7700` — verified still
    refused from the host's external address, and docker-proxy is out of the
    path entirely.
  - **The batch had grown to 88 MB.** `INGEST_BATCH_SIZE=100000` was chosen from
    the 232s-fixed-cost measurement, taken when a document was small. Under the
    per-role schema a document serialises to **923 bytes**, so the same count is
    a 10x larger payload. Batches are now capped by **bytes** (32 MB), which is
    what the transport actually cares about; the count is a poor proxy for size
    the moment the schema changes.

- [x] **A hang now surfaces as an error.** The Meilisearch client had no
  timeout, so the stall produced no exception, no log line and no failed task.
  Set to 600s.

- [x] **`create_index` no longer enqueues a doomed task.** It is asynchronous, so
  calling it on an existing index queues a task that fails with "Index `records`
  already exists" — 13 had accumulated, each one inflating the failed-task count
  the dashboard shows and the run's own success check reads.

**Result**, same file, before and after:

| | wedged run | after |
|---|---|---|
| batch | 88 MB, never delivered | uniform 32 MB / ~35,200 docs |
| throughput | 3,500 rows/s then 0 | **6,893 rec/s** |
| stuck in send queues | 10.6 MB | **0.0 MB** |
| harvester RSS | 1.0 GB | 262 MB |

- [x] **Bug I introduced and caught mid-fix.** The `batch_bytes = 0` reset did
  not land, because the flush site had gained a line since I last read it and I
  had not asserted on that one replacement. `batch_bytes` stayed above the cap,
  so every subsequent document submitted its own batch — 410 rec/s. Both flush
  sites now reset, proven by simulating the loop and asserting every batch is
  uniform and under the cap. Four of the five replacements in that patch were
  asserted; the unasserted one is the one that silently did nothing.

- [ ] **The dashboard cannot tell "working" from "hung".** It correctly reported
  a 39-minute stall, but "Working / In progress" came from harvest state that
  nothing checks for liveness, and the panel had no way to say *what* the process
  was blocked on. `_current_ingest` already computes `log_age_seconds` with a
  five-minute staleness rule; the newer panel uses a different signal. Worth
  driving "in progress" from: process alive **and** log written recently.

### A2g. Empty Indexing History — a missing import behind a bare except

- [x] **Root cause: `routes/indexing.py` never imported `os`.**

  ```
  NameError: name 'os' is not defined   (routes/indexing.py:299)
  ```

  `_get_task_archive_map()` is the first call inside `admin_indexing`'s try
  block, and its first statement is `os.path.join(...)`. So the endpoint threw on
  every request, `except Exception: pass` swallowed it, and `current_batch` and
  `recent_batches` stayed `None` and `[]` for good. The modal was reporting
  honestly — the API had nothing to give it. Five `os.*` calls in that file were
  unreachable the whole time and nothing said so.

  The bare except is the real defect; it now logs with `logger.exception`.

- [x] **The two halves of the service disagreed about where their shared state
  lived.** `routes/harvest.py` defaulted `INGEST_LOG_DIR` to `/ingest-logs` (the
  bind mount); `config.py` defaulted it to `<module>/scratch`, which is *inside
  the image*. `routes/indexing.py` uses the latter, so `batch_history.json` — the
  "persistent batch history across container deployments" — was written into the
  container and discarded on every deploy, and `task_archives.json` was read from
  a directory the harvester never writes to, so batch-to-archive attribution
  never resolved either. `config.py` now defaults to `/ingest-logs` and the state
  files land on the mount.

- [x] **Batch status was always blank.** The code read `batch["status"]`, which
  Meilisearch does not return; it reports a tally under `stats.status`, e.g.
  `{"succeeded": 4}`. Now derived from the dominant entry, so a batch containing
  any failures reads `failed` rather than blank.

**Verified live:** `recent_batches: 14`, `current_batch: 301 (48.7%)`, statuses
populated, and `batch_history.json` / `task_archives.json` present in
`/opt/ingest-logs`.

### A2h. Meilisearch review — measured, not assumed

Same 150,000 live documents indexed five times with different settings, so each
line is the cost of one decision:

| variant | per doc | vs deployed |
|---|---|---|
| **A** as deployed | 4.76 kB | — |
| **B** + `proximityPrecision: byAttribute` | 4.32 kB | −9% |
| **C** B + drop duplicate name fields | 3.96 kB | −17% |
| **D** C + drop `given_p` / `surnames_p` | 3.50 kB | **−26%** |
| **E** D + Dutch stop words | 3.51 kB | −26% (no further gain) |

- [ ] **The new schema cost 3.1x in index size**, 1.50 -> 4.72 kB/document. That
  is the headline number: the full 51.6M corpus projects to **238 GB against a
  200 GB volume**. Trimmed to 3.50 kB it is ~172 GB — it fits, but only just.
- [ ] **Two settings were silently reverted by my own `configure_index`.** It
  replaces the whole settings object, so `proximityPrecision` fell back from
  `byAttribute` to `byWord` (9% of index size) and the 13 Dutch stop words were
  dropped. `config.py` still logs *"Configured Meilisearch proximityPrecision:
  'byAttribute' successfully"* on every start while the live value reads
  `byWord`. Two modules writing the same settings, last writer wins.
- [ ] **`person_names` / `person_phonetics` do not do what they were added for.**
  They exist so a phrase cannot span two people. Tested on exactly that case —
  the phrase `"Boekesteijn Pietertje"`, which straddles two persons in one
  record — and both `names` and `person_names` returned **4 hits**. No benefit,
  17% of the index.
- [ ] **`given_p` / `surnames_p` are the union of `g_*` / `s_*`** and cost a
  further 9%. Only worth keeping if role-agnostic filtering is a real query;
  role-agnostic *search* is already served by `names_p`.
- [ ] Stop words now buy nothing, because the phonetic keys already strip
  tussenvoegsels. Restore them for correctness of the display field, not size.

**Latency is fine, and my first reading was wrong.** A cold query at 4.5M
documents takes 1770 ms; the next four take 9, 9, 9 and 17 ms. That is page
cache, not scale — I nearly reported a latency problem that does not exist for
warm queries. What *does* scale badly is the cold fraction: 19.7 GB of index
against ~9 GB of usable page cache today, and ~172 GB projected. The
index-to-RAM ratio is the binding constraint, exactly as it was for the 9-hour
batch and the 88 MB hang.

**Indexing throughput is 348 docs/s and falling** — 710 down to 265 across the
last eleven batches as the index grew. At that rate 51.6M documents is 40+ hours
of engine time, and decelerating.

- [x] **Trim written, deliberately not deployed.** `schema.py` now drops
  `person_names`, `person_phonetics`, `given_p` and `surnames_p`, sets
  `proximityPrecision: byAttribute` and restores the 13 Dutch stop words. The
  document itself also shrinks, since those fields are no longer emitted at all:
  **2,171 -> 1,797 bytes, 33 -> 29 fields (-17%)**, on top of the measured −26%
  index saving.

  | corpus | before | after |
  |---|---|---|
  | frl+gra+ade | 62 GB | **46 GB** |
  | full 51.6M | 234 GB | **172 GB** |

  **Deploy this after the current harvest finishes** — changing
  `searchableAttributes` or `filterableAttributes` reindexes every document, and
  the live index is still on `byWord` with 7 searchable fields until then.

- [x] **One owner for index settings.** `schema.index_settings()` is now the
  single definition; `config.py` and `ingest.py` both apply it and neither holds
  a dict of its own. The false success line is gone — `config.py` used to log
  *"Configured proximityPrecision: 'byAttribute' successfully"* while the live
  value read `byWord`, because the harvester had overwritten the whole object
  behind it. It now logs what it actually applied.

  Guarded by tests: every searchable and filterable attribute must be a field the
  transform can emit (four of six once referred to fields present in zero of
  15.4M documents), the trim must stay trimmed, and neither module may reintroduce
  an inline settings dict.

### A2i. Disk: the index is the disk — measured 2026-11-23

The host's 193 GB disk was 75% full. **139 GB of the 146 GB used is one file**,
Meilisearch's `data.mdb`, for 35.2M records (~3.95 kB each). Everything else was
small: 1.8 GB of Meilisearch DEBUG logs (truncated), 111 unused images and a
3-month-old `ingest` container (removed), 2 GB reclaimed in all. v1.12 has no
compression setting, and its file never shrinks: freed pages are reused, not
returned to the disk.

150,000 live records (30 evenly spaced slices of the index), indexed four times
in a fresh v1.12 container, each line adding one change to the one above:

| variant | per doc | vs A |
|---|---|---|
| **A** as deployed | 4.05 kB | — |
| **B** + `facetSearch: false` (nothing uses facet search) | 3.92 kB | −3% |
| **C** + drop 16 filterable fields nothing filters on | 3.46 kB | **−15%** |
| **D** + `prefixSearch: "disabled"` | 3.23 kB | **−20%** |

- C drops `event_date` (stays in the document, it is displayed), `by_*` (all
  five; the API never filters on birth year) and `g_*` / `s_*` for witness,
  seller, buyer, other and registered. The record JSON also shrinks 4%.
- D's cost: a search for "Lammerts" found 908 records instead of 980; the
  difference is names that only *start* with it ("Lammertsma"). Full words are
  unaffected. A product decision, not a free saving.
- Indexing time did not separate at this sample size (79–93 s each), so the
  speed-up from skipping prefix post-processing is unmeasured here.

| full corpus (51.6M) | index |
|---|---|
| as deployed | ~209 GB — **does not fit the 193 GB disk** |
| C | ~178 GB |
| D | ~167 GB |

- [x] **Decided 2026-11-24: no permanent enlargement** (it would cost ~$8.50 a
  month and can never shrink). The trim (C + D, keeping `by_*`) waits on
  branch `index-trim`. When the disk fills, the harvester pauses itself, and
  the index is rebuilt on a temporary 250 GB disk that is deleted straight
  after (a few dollars, billed per second): **`docs/runbooks/index-rebuild.md`**,
  scripts in `services/archival-harvester/ops/rebuild/`.
- [ ] Run that runbook when the admin panel shows "Harvesting is paused: the
  disk is nearly full". Before then: pay-as-you-go account and a $5 budget
  alert (runbook step 0).

### A2j. Engine version: v1.12.8 against v1.58.0 — measured 2026-11-24

We run Meilisearch **1.12.8** (image built January 2025); upstream is at 1.58.0.
The pin dates from the first deploy script and has no recorded reason. Asked
whether to upgrade or to fork the engine, so: 150,000 live records (same
sampling as A2i), indexed in both versions on 2 cores with 3 GiB indexing
memory, 154 queries run through the gateway's own `admin_query` /
`search_records` against each.

| variant | file per doc | after compaction |
|---|---|---|
| v1.12, as deployed | 3.81 kB | not available |
| v1.12, trimmed (`index-trim`) | 3.10 kB | not available |
| v1.58, as deployed | 3.82 kB | 3.31 kB (−13%) |
| v1.58, trimmed | 3.10 kB | 2.81 kB (−10%) |

- **Upgrading does not shrink the index.** Same bytes per record in both
  versions. What v1.58 adds is the compaction task (`POST /indexes/records/compact`,
  since v1.23), which needs temporary space of about the index's size.
- **Search is unchanged by the version.** All 154 queries returned the same
  records in the same order in v1.12 and v1.58, for both settings. One visible
  difference: v1.58 reports `estimatedTotalHits` above `maxTotalHits` (6,375
  where v1.12 said 1,000).
- **The trim changes results on about half the queries**, in both versions,
  because of `prefixSearch: disabled`: "Otter" 562 → 384, a four-letter start
  such as "Corn" 13,103 → 53. That is the known cost from A2i, now sized.
- **In-place upgrade works on the sample**: `--upgrade-db` took the v1.12 index
  to v1.58 in under a second, and it then answered all 154 queries exactly like
  a fresh v1.58 build. Without the flag v1.58 refuses to start on a v1.12
  index. Unmeasured at 139 GB, and it is not atomic.
- **Speed is not shown at this size.** With nothing cached, adding 5,000
  records read 41–48% of the file in v1.12 and 44–52% in v1.58 (deployed
  settings); trimmed, 33–38% and 28–35%. So the trim cuts disk reads by a third
  to a half, and the upgrade by itself does not cut them. In v1.58 "post-processing words" took
  436 ms with prefix search on and 31 ms with it off. Each such batch also grew
  the file by 14% for 3% more records (rewritten pages, reused later).

Where the bytes are (v1.58 reports sizes per internal database; trimmed
settings, used bytes per record, 2.81 kB in all):

| part | per doc | share |
|---|---|---|
| stored documents | 1.44 kB | 51% |
| per-document copies of filter values (`fieldIdDocidFacetStrings`, `…F64S`) | 0.79 kB | 28% |
| filter lookup trees | 0.25 kB | 9% |
| word databases | 0.24 kB | 8% |
| id map and the rest | 0.09 kB | 3% |

- The word databases, where the engine's indexing work has been improved since
  v1.12, are 8% of the index. Stored documents and the per-document filter
  copies are 79%, and no release since v1.12 touches either.
- Equality-only filters (v1.14 granular `filterableAttributes`) saved 2%: they
  drop the lookup-tree levels but keep the per-document copies.
  `wordPosition.enabled: false` (v1.58) saved 4% and reordered results on 114
  of 154 queries. Neither is worth taking.
- A stored record is 1.09 kB of JSON, a third of it the `persons` list. One
  record compresses 2.3x on its own and 7.2x in a block of 2,000, so compressed
  document storage is the one fork target with a large pay-off (an estimated
  quarter to a third of the trimmed index, not built or measured). Upstream
  has none.

- [x] **Decided 2026-11-24: the rebuild is also the upgrade to v1.58**, with a
  compaction step before the swap. `meili_engine.sh` names the target version;
  production starts whichever version wrote the index on disk, so
  `deploy:meili` stays on v1.12 until `swap.sh` and follows to v1.58 after.
  Tested end to end on made-up records (v1.12 live engine, v1.58 rebuild
  engine): copy, compact, verify, the settings guard, the client's
  `add_documents`, and every gateway endpoint the deploy probes. Not tested:
  `prepare.sh`, `swap.sh` and `cleanup.sh` themselves, which need the host.
- [x] **Upgraded in place 2026-11-24, 04:02 UTC, without a backup** (the user's
  call): `ops/upgrade_engine.sh`, started by a waiter once the harvester and
  the engine were idle. 1.12.8 -> 1.58.0 in 7 minutes for 36.1M records; record
  count and five probe searches unchanged; the settings guard reports the
  index as matching. The rebuild no longer upgrades anything, it only trims.
- What v1.58 shows on the real index (36.5M records, same day):
  - **148.9 GB file, 121.6 GB used: 18% slack** (27 GB) that only compaction
    returns, and compaction needs a second disk.
  - Stored documents 50%, per-document filter copies 30%, all word and prefix
    databases together 9%. The sample's picture holds.
  - **Batches are no faster.** 6,931 s for 30,703 records and 8,030 s for
    369,727, against 5,155 s and 5,662 s for like batches just before.
  - **"post-processing words" is 80-88% of every batch** (6,132 s and 6,386 s
    of those two). That step builds the prefix databases, 5% of the index.
    `prefixSearch: disabled` is therefore worth roughly a fivefold cut in batch
    time, at the cost to partial-name matching measured above.
- [x] Turn prefix search off in place, rather than waiting for the rebuild.
  Measured first on a sample (160,000 records, built in v1.12, upgraded to
  v1.58, then `prefixSearch: disabled` as the only change):
  - It works in place and the prefix databases are gone afterwards.
  - It is not a cheap delete: the engine passes every document through facet
    and word extraction again (8 s + 20 s of a 29 s task; a full load of the
    same records took about 25 s). Expect hours on 36.5M records, with
    harvesting queued behind it and search up. Unmeasured at that size.
  - The file grew 6% during the task and did not shrink; used space fell 5%.
  - "post-processing words" on a 5,000-record batch: 343 ms before, 31 ms
    after. The batch as a whole: 1.9 s to 1.35 s.
  - 83 of 153 queries return different records, none fail. Short names lose
    most: "Ven" 59,153 hits to 1,150, "Hes" 718 to 28.
- Applied on production 2026-11-25 with `ops/reindex_settings.sh --when-idle`
  (07:06 to 15:29 UTC, engine task 1857):
  - **503 minutes for 37.6M records**, harvesting stopped, search up. 485 of
    them were "extracting words"; the facet steps after it took 15.
  - The prefix databases are gone. Used space 117.4 GB (121.6 GB before, with
    1.1M fewer records).
  - **The file grew 148.9 GB to 160.4 GB and free disk fell 51 GB to 38 GB.**
    Slack is now 27%; only compaction on a second disk returns it.
  - Record count unchanged, the index matches schema.py, searches answer.
  - [x] Batch time afterwards, measured 2026-11-28 on the 65 batches since
    the swap (4.36M records in 9.0 h): **134 records/s against 30**, the last
    four batches before it (922k records in 8.6 h). "Post processing words"
    fell from 6,271-7,377 s a batch to about 1 s; a batch now takes 4-16
    minutes, most of it "merging word caches".
- The rest of the trim (facet search off, 11 unused filter fields dropped)
  applied in place 2026-11-26, the same way (00:46 to 09:23 UTC, task 1858):
  - **516 minutes**, as long as prefix search: the engine passed every record
    through word extraction again, though no searchable field changed.
  - Used space 117.4 GB to 108.9 GB (-7%; the sample said -15% of a fresh
    index, which also rewrites the records without the dropped fields).
  - **The file grew again, 160.4 GB to 166.5 GB, and free disk is 33 GB.**
    Slack is now 35% (57 GB). Getting it back is the temporary disk's job:
    `ops/rebuild/clone.sh` and `compact.sh` (docs/runbooks/index-rebuild.md).
  - While it ran the admin panel read "about 4 minutes left" and "may have
    crashed"; it now shows no estimate for such a run (0f4735a).
- The slack returned on a temporary 350 GB disk, 2026-11-27 (clone, compact,
  swap; docs/runbooks/index-rebuild.md has the times):
  - **File 166.5 GB to 108.9 GB; main disk 34 GB to 86 GB free.** That is
    2.9 kB per record.
  - Compaction took 4 h 41 min, not the 45 minutes first estimated: the last
    15% wrote 1-5 MB/s with the disk reading at its limit.
  - Search was offline for 20 minutes (the swap). Disk cost: $0.34.
- **The corpus is nearly twice the 51.6M assumed above**, sized 2026-11-29
  from the export files (HEAD on each; records per byte from the manifest):
  - Indexed: 44 of 83 archives, 48.43M records. Used 143.2 GB (2.96 kB per
    record, 58% of it the stored records at 1.7 kB each), file 163.1 GB,
    38 GB free. Since the swap the file grew 5.0 kB per record added.
  - Not indexed: 39 archives, 3.83 GB of exports against 5.25 GB for the
    indexed ones: **35-47M more records** (saa 12.7M, srt 8.3M, zar 4.3M,
    wba 3.2M, rat 3.0M lead). Total 85-95M.
  - So the whole corpus is **250-280 GB compacted**, 340-400 GB as the file
    grows by itself, on a 193 GB disk. What is free now holds about 7M more.
  - [ ] Decide: a larger permanent disk (about $0.0425 per GB a month above
    the free 200 GB), or stop at a chosen set of archives. Slimmer stored
    records (fetch the full record from Open Archieven on demand) would save
    perhaps 40%, needs every record indexed again, and is not enough alone.
- [ ] A fork is only worth it for document compression; decide later.

### A2h. Telemetry made measurable

- [x] **Fixed: a batch's duration was not recorded.** `elapsed_seconds` is the
  last poll, so a batch finishing between polls was logged far shorter than it
  ran — median 1.2x understated, worst case **702x** (10s recorded for a ~26
  minute batch). Reconstructing it needed the next batch's start, which only
  holds while batches run back-to-back, leaving **48 of 71** batches usable.
  There is now one `event: "complete"` row per batch carrying Meilisearch's own
  `duration`.

- [x] **Fixed: the strongest predictor was not recorded.** `documents` is the
  *batch* size; nothing captured how large the index already was, which is what
  governs duration (r = +0.81, against **r = −0.06** for batch size). Samples now
  carry `index_documents`.

- [x] **Fixed: no harvest context.** Samples now carry `archive` and `kind`, so
  throughput can be separated by record type instead of assumed uniform — a
  population register and a notarial deed produce very different documents.

- [x] **Rows are self-describing.** `schema_version` is on every row (absent = v1),
  and `docs/telemetry_methodology.md` records which captures we hold, what each
  version can answer, how to analyse v1 correctly, and the findings so far.

- [x] **Correction recorded.** The earlier "~232s fixed cost per batch" was an
  artefact: index size barely moved during that measurement, so a cost
  proportional to index size was indistinguishable from a constant.

  *Tested: completion rows written once per batch, unfinished batches skipped,
  v1/v2 rows distinguishable, throughput separable by kind.*

- [ ] **Next capture on a different archive**, once the trim is deployed — same
  archive before and after, to see whether the trim moves the throughput curve
  rather than shaving a constant.

### A3. Deploy reliability

- [x] **CRLF line endings were breaking deploys on the server.** An edit made on
  Windows wrote `deploy_remote.sh` with CRLF; bash on Linux then failed with
  `set: - : invalid option` before running a single line. Git Bash tolerates CRLF
  locally, so `bash -n` passed on the workstation and the failure appeared only
  mid-deploy. Fixed three ways: the file normalised, `.gitattributes` pins
  `*.sh text eol=lf`, and the deploy normalises every `.sh` before upload.
- [x] **Production is now verified after the swap, with automatic rollback.**
  The candidate was probed on `:8099` in bridge networking, then production
  started with `--net=host` and *nothing checked it*. A host-mode-only failure
  would have reported a successful deploy while the API was down. The same probe
  now runs against `:8090` after the swap; on failure it restores
  `archival-gateway:previous` and re-verifies.
- [x] **Probes are bounded.** Every `curl` has `--max-time`, so one hung endpoint
  can no longer stall the deploy indefinitely.
- [x] **"Zero downtime" claim corrected.** Production binds `:8090` via
  `--net=host`, so the old container must release the port before the new one
  binds it — a few seconds' gap. Genuine zero-downtime needs a proxy in front.
- [x] **Web deploy now runs lint first.** `vite build` neither type-checks nor
  lints, so a reference to an undefined variable builds cleanly and fails in the
  browser. Five errors had accumulated on `main` unnoticed, which is exactly how
  the next real one would have been missed.

### B. Post-launch cleanups
- [x] **Admin dashboard** at `/admin`, gated on a Firebase `admin` custom claim,
  with the gateway verifying the ID token against Google's public certs — no
  service account key on the VM, and no shared secret in the browser.
- [x] **Rotated the archival secrets.** `MEILI_MASTER_KEY` and
  `ADMIN_SECRET_TOKEN` were pasted into a chat transcript and were briefly staged
  for commit to a public repository. They are gitignored now, but the values are
  burned. Generate new ones, update `.deploy.env`, redeploy the gateway.
- [ ] **Rotate `MEILI_MASTER_KEY` again.** The replacement value was printed into
  a chat transcript a second time, by a `docker inspect ... .Config.Env` whose
  filter matched `MEILI_MASTER_KEY` alongside the memory settings it was actually
  looking for. Same remedy as above. Reading a container's environment is the
  hazard here — filter for the specific variable wanted, never a prefix that a
  secret also matches.
- [x] **Admin token comparison is now constant-time** (`secrets.compare_digest`); it was
  a plain `!=`, which is not constant-time and leaks length/prefix information through
  timing. Use `secrets.compare_digest`.
- [x] **Simplify API key management** *(implemented, not yet deployed)*. One
  prominent "Gemini API key" field; the second key is now behind an understated
  "Add a backup key" link, expanded automatically if one is already set. The
  "Paid / Main" and "Optional Free Tier" badges are gone — they implied we bill
  for something, when every key is the user's own Google account, and framed the
  backup as expected rather than optional.
- [x] **Firestore lazy-loaded** — first load dropped 307 kB -> 182 kB gzip (-41%).
  Superseded note: The bundle is ~1 MB (307 kB gzip) in a single
  chunk, mostly Firebase. `useAuth` calls `getFirebaseAuth()` synchronously, so
  this needs an async init path rather than a config tweak.
- [ ] **Ask Open Archives to raise the per-IP limit** — see Known Issues. Worth
  doing now that we send a descriptive user-agent, since they can reach us.
- [ ] **`www.lineage.nexus` does not resolve.** Only the apex is configured. If
  wanted, it needs its own DNS record plus adding the domain in Firebase Hosting.
- [ ] **Uncommitted work.** Analytics, consent banner, confirm dialog, chips,
  hero, auth hardening and the deploy script are all live but uncommitted.
- [ ] **Visual pass at 768 / 2560px**, and the vertical rhythm between message
  blocks, the wikitext card and the research trail. Never eyeballed.

### C. Product features
- [ ] **Self-Hosted Archival Engine (OCI)**: Replace OpenArchieven and WieWasWie HTTP dependencies with a self-hosted OCI search mirror to eliminate rate-limit bottlenecks and reduce search turn latency to <500ms. Architectural plan drafted in [`docs/self_hosted_archive_plan.md`](file:///c:/Users/pflam/StudioProjects/lineage-nexus/docs/self_hosted_archive_plan.md).
- [ ] **Relationship graph**: generate a relationship graph component to show the relationships between the people in the conversation.
- [ ] **Holocaust Records**: implement the `HolocaustAgent` toolset (ITS/Arolsen Archives, USHMM). Legacy prompts and API clients are in `archived/adk-app/agent/holocaust.py` and `archived/adk-app/api/` for reference.
- [ ] **Wikitext Wizard**: refine 'Biography' output to include specific WikiTree citation templates (e.g., `<ref>` tags).
- [ ] **Dynamic Resource Tuning**: add a UI slider to adjust `MAX_SEARCH_PER_TURN` for advanced research sessions.
- [ ] **Auto-Focus Logic**: improve the `SYSTEM_INSTRUCTION` to strictly prioritize reading existing WikiTree context before any archival queries.
- [x] **Delete Profiles Confirmation**: `ConfirmDialog` names the conversation
  being deleted, and says explicitly when sync is on that it will disappear from
  other devices too. Cancel takes focus rather than Confirm, so a stray Enter
  dismisses rather than destroys. *Verified: click does not delete; Cancel and
  Escape both keep it; Confirm removes only the targeted session; body scroll
  lock released in every path.*
- [x] **Standardize the Research Suggestion Chips**: one `ACTIONS` array and one
  render path replace four near-duplicate JSX blocks — which is how the Holocaust
  chip drifted to a rose palette and read as a warning rather than a peer. All
  four now share sizing and colour, with `shrink-0`/`whitespace-nowrap` keeping
  them on a single horizontally-scrolling line on mobile.

## 🚀 Production Readiness Checklist

Target: publish the web frontend on a custom domain with the API on Cloud Run.
**Both are now live**; what remains is listed unchecked below. Substitute your
own values for every `<placeholder>` — nothing here is tied to a particular
account or project.

Phases 0 and 1 are the safety rails: skipping them is how you deploy into the
wrong project or ship a bundle that silently fakes sign-in. Both proved their
worth — the project guard caught a real mismatch, and the simulated login had
already fooled us into thinking there was no login at all.

### 0. Safety rails (do these first)
- [x] ⚠️ **Guard against deploying into the wrong project.** `gcloud` deploys to
  whatever `gcloud config get-value project` returns; at the time this was
  written that was an unrelated project, so `pnpm deploy` would have shipped the
  API into it. Every command in `scripts/deploy.mjs` now refuses to run unless
  the configured project is also the active one, and prints the fix.
  *Verified: it caught exactly that mismatch and exited 1 without deploying.*
- [x] Configuration lives in a gitignored `.deploy.env` (template:
  `.deploy.env.example`), so no project id, domain or account detail is committed
  to this public repository. `firebase --project` is passed explicitly, so no
  `.firebaserc` is needed either.
- [x] `--max-instances` defaults to **1**, overridable via
  `LINEAGE_MAX_INSTANCES`, which warns when raised. This is a correctness
  requirement, not a cost tweak — see Operational caveats.
- [ ] Set a **billing budget + alert** on the project *(console — cannot be done
  from the repo)*. The API is `--allow-unauthenticated` with long-lived SSE
  turns; Gemini spend is on the caller (BYOK) but Cloud Run CPU and egress are
  on you.

### Prerequisites
- One Google Cloud project for the app, with **Firebase added to that same project**, so Cloud Run, Auth and Firestore share a project and billing account.
- `gcloud` and `firebase` CLIs installed and authenticated.
- Copy `.deploy.env.example` to `.deploy.env` and fill it in.

### 1. Firebase console (one-time, manual)

Google sign-in is **already implemented** — `useAuth.js` uses `signInWithPopup`
with `GoogleAuthProvider`, plus `onAuthStateChanged` and `signOut`. It is inert
only because no project is configured, in which case the hook falls back to the
simulated local login. These console steps are all that stand between the
existing code and a working login.

- [x] Firebase added to the GCP project.
- [x] **Google provider enabled** — confirmed via the Identity Toolkit admin API
      (`google.com -> enabled: True`), not assumed.
- [x] **Authorized domains** include `lineage.nexus`, `localhost` and the two
      default Firebase domains. (Missing these gives `auth/unauthorized-domain`.)
- [x] **OAuth consent screen** configured in *Google Cloud Console* → Google Auth
      Platform → Branding — it is **not** in the Firebase console, which is the
      confusing part. App name, support email, home page and privacy URL set.
- [x] **Firestore** database created.
- [x] **Publishing status is "In production"** (Audience page). In Testing
      only manually-added test users can sign in, which for a public site means
      nobody.
- [ ] Brand verification is pending, triggered *solely by uploading a logo*. The
      failures listed were all "URL unresponsive", caused by nothing being
      deployed yet; they should clear once the domain resolves. "Not registered
      to you" needs domain ownership verification in Google Search Console.
      Removing the logo skips this entirely.
- [x] Client-side auth hardening done ahead of the above:
  - [x] **Popup → redirect fallback.** `signInWithPopup` fails outright in
    in-app browsers (a link opened from a mail or social app), behind popup
    blockers, and in some privacy modes. Those cases now fall back to
    `signInWithRedirect`, with `getRedirectResult` on mount to surface errors
    that would otherwise strand the user back on the landing page.
  - [x] **Actionable error messages.** Firebase's raw text is written for
    developers; the two configuration failures above are now named explicitly,
    since they are exactly what a fresh deployment hits.
  - [x] **Fixed a routing race that would have appeared on day one.** The routes
    read `isSignedIn` before `onAuthStateChanged` had fired, so a signed-in user
    reloading `/chat` was bounced to the landing page and only then redirected
    back — a visible flash and a lost deep link. Routing now waits on
    `auth.ready`, which is true immediately when Firebase is unconfigured.
  - [x] **The simulated login is now labelled.** It was indistinguishable from a
    real session, which is how it gets shipped by accident — and it is why the
    app appeared to have no login process at all. The header shows an amber
    "Simulated login" badge whenever Firebase is unconfigured. *Verified in the
    browser.*

### 2. Backend → Cloud Run
```bash
pnpm deploy:api
```
- [x] CORS, the 900s timeout and `--max-instances` are all applied by the deploy
  script, which also refuses to run if `LINEAGE_ALLOWED_ORIGINS` is unset —
  the backend defaults CORS to `*`, and that default must never reach production.
  The default 300s timeout is not enough: a turn can span several paced archive
  searches (~15s each) plus quota waits (~47s each), and the connection must stay
  open throughout or the stream is cut mid-research.
- [x] **Deployed.** Cloud Run, Cloud Build and Artifact Registry enabled;
  service live at the printed URL, `max-instances=1`, 900s timeout.
- [x] Service URL wired into `VITE_API_BASE_URL`.
- [x] *Verified live:* health 200; CORS allows both deployed origins and
  **rejects a foreign origin with 400**; `/api/v1/chat` returns 401 without a
  key header; `/api/v1/validate-key` round-trips correctly.
- No secrets are needed on the service — BYOK means the Gemini key arrives per-request from the browser.

### 3. Frontend config
- [x] ⚠️ **Build-time guard added** (`vite.config.js`). Both config fallbacks fail
  silently and are unsafe in production, so a production build now refuses to
  emit either:
  - Unset `VITE_FIREBASE_*` → `isFirebaseConfigured === false` → `useAuth.js`
    falls back to the **simulated login**, so "Sign in with Google" merely sets a
    localStorage boolean and shows the visitor as "Researcher". Shipping that
    publicly is worse than having no sign-in at all.
  - Unset `VITE_API_BASE_URL` → the bundle calls `http://localhost:8081`, i.e.
    the visitor's own machine, blocked as mixed content over HTTPS.

  Also rejects a non-HTTPS API URL. Escape hatch for a deliberate local-only
  build: `VITE_ALLOW_INCOMPLETE_CONFIG=true`.
  *Verified: `pnpm build` fails with both problems listed, and succeeds with the
  escape hatch set.*
- [x] `.env` written. The `VITE_FIREBASE_*` values were pulled with
  `firebase apps:sdkconfig WEB` rather than copied by hand. Note a Web app had
  to be **registered first** (`firebase apps:create WEB`) — the config does not
  exist until one does, which is why Project settings showed nothing.
- These are compiled into the bundle at build time, so changing them requires a rebuild. That is expected: Firebase web config is a public client identifier, and `firestore.rules` is what actually enforces access.

### 4. Firestore rules
```bash
pnpm deploy:rules
```
- [x] Deployed — rules compiled and released.

### 5. Frontend hosting
- [x] `firebase.json` added: serves `apps/web-frontend/dist`, rewrites all routes
  to `/index.html` (client-side routing would otherwise 404 on deep links and
  refreshes), caches hashed assets immutably while keeping `index.html`
  uncached, and sets `X-Content-Type-Options`, `Referrer-Policy` and
  `X-Frame-Options`.
- [x] `pnpm deploy:web` builds and deploys; `pnpm deploy` does rules, API, then
  web, in that order — rules first, because sync fails silently against
  default deny-all rules and should never lag behind the client.
- [x] Project id stays out of the repo (see phase 0).
- [x] **Live at the Firebase Hosting URL.** *Verified:* SPA rewrites serve
  `/privacy`, `/terms`, `/chat` and unknown paths instead of 404ing;
  robots.txt and sitemap.xml serve; security headers present.
- [x] Fixed two cache-header bugs found only after deploying: the `no-cache`
  rule targeted `/index.html`, which never matches because the rewritten path
  stays `/privacy`, so HTML was served with `max-age=3600` and deploys would
  take an hour to reach users. Then the catch-all overrode the asset rule —
  Firebase applies **every** matching rule with the **last** winning, the
  opposite of first-match. Final state confirmed by curl: HTML `no-cache`,
  hashed assets `immutable`, security headers on both.

### 6. Domain & DNS
- [x] Apex A + TXT records created; `lineage.nexus` already in Firebase
  Authorized domains (verified via the Identity Toolkit API, along with the
  Google provider being enabled).
- [x] **Proxy disabled on the A record.** While proxied it resolved to the CDN
  edge instead of Firebase, so Firebase served its default `firebaseapp.com`
  certificate and a "Site Not Found" body — `https://lineage.nexus` failed with
  a name-mismatch error. DNS-only now resolves to `199.36.158.100` on both
  8.8.8.8 and 1.1.1.1, with no leftover AAAA records.
- [x] Certificate issued and live (`CN=lineage.nexus`). Was: waiting on Firebase (async, minutes to ~24h).
  Status moves Needs setup → Pending → **Connected**; only Connected means the
  cert is live. Nothing else depends on this.
- [ ] ⚠️ **Do not proxy the API through a CDN that buffers responses.** Research
  turns are long-lived SSE streams; a buffering proxy (or a short edge request
  timeout) will cut them mid-turn. Keep the API on its Cloud Run URL, or set the
  DNS record to DNS-only rather than proxied.
- [ ] A proxying CDN in front of Firebase Hosting's own CDN and certificate is a
  common source of redirect loops and cert errors. If it fights you, host the
  static site on the CDN provider's own static hosting instead.
- [ ] Force HTTPS; verify the certificate covers apex and `www`.
- [ ] If the production domain ever changes, update it in `index.html`
  (canonical + OG), `public/robots.txt`, `public/sitemap.xml`, the extension's
  `manifest.json` and `popup/popup.js`, and `content_script.js`'s
  `isLineageAppPage()`.

### 7. UI optimization (mobile + desktop)

**Mobile — sidebar is now an overlay**
- [x] `Sidebar` was `w-64` inside a flex row, so on a 375px viewport it took
  256px and left ~119px for the chat, which wrapped the research trail to
  roughly one character per line.
- [x] Below `md` it is a fixed drawer over the transcript; at `md` and up it is
  an ordinary flex child again, so desktop behaviour is unchanged.
- [x] Dismisses on backdrop tap, Escape, the hamburger, choosing a session, and
  starting a new one. Also auto-closes when the viewport crosses the breakpoint,
  so a resize cannot strand the scroll lock on a desktop layout.
- [x] Hamburger toggle added to `Header`, shown only when signed in. It toggles
  rather than only opening, and the drawer starts below the header, so it stays
  reachable while the drawer is open — no in-drawer close button needed.
- [x] Body scroll locked while open, restoring the previous value on close.
- [x] `Sidebar`'s `h-screen` fixed — it was 70px taller than its own row.
- [x] `100vh` → `100dvh` so mobile browser chrome no longer clips the composer.
- [x] Per-session delete is always visible below `md` (hover is not a gesture a
  phone has) and is a 40px target; drawer controls are 44px.
- [x] `ResearchTrail` rows wrap: below `sm` the result drops to its own line
  instead of being pushed by `ml-auto`, and `break-all` → `break-words`.
- [x] Safe-area insets on the composer and the sidebar footer.
- [x] `ChatInput` action row: `.no-scrollbar` was **referenced but never
  defined**, so the row showed a raw scrollbar on a phone (the same failure mode
  as the missing colour tokens). Defined it, tightened the gutters, and raised
  the action buttons from 24px to 36px tall on touch while leaving the dense
  desktop row unchanged.

**Desktop — weighting**
- [x] **The two competing centre lines are gone.** `Header` used `.container`
  (max 1100px, centred on the viewport) while the transcript was capped to 800px
  centred inside `main` — i.e. the viewport minus the sidebar — leaving the
  wordmark ~320px left of the column it sat above. On `/chat` the header is now
  full-bleed with the wordmark over the sidebar, so the transcript is the only
  centred element.
- [x] Magic numbers replaced by tokens: `--h-header`, `--w-sidebar`,
  `--w-reading`, `--h-composer` in `index.css`. The scroll spacer and the
  scroll-to-bottom offset are both derived from the composer height, and the
  composer shares `.reading-column` with the transcript so it can never be a
  different width from the text it answers.
- [x] Measure widened 800 → 820px with padding that grows at `sm`/`lg`.

**Verified in the browser**
- [x] 375px: drawer overlays the transcript with a dimmed backdrop; closes on
  backdrop tap, Escape, and choosing a session, releasing the body scroll lock
  each time. When closed it is `visibility: hidden`, so it is out of the tab
  order rather than merely off-screen.
- [x] 375px: the research trail is readable — label, query, then the result on
  its own line. Previously one character per line.
- [x] 1440px: sidebar reverts to `static` (272px flex child); transcript and
  composer both span exactly 438→1258px, i.e. perfectly aligned at 820px wide;
  the wordmark sits at x=60 over the sidebar instead of competing with the
  column at x=450. Gutters are symmetric (166 / 182px).
- [x] No horizontal document overflow at either width; the wikitext block
  scrolls inside its own container as intended.
- [x] `pnpm lint` clean, `pnpm build` succeeds, and the generated CSS contains
  every new token and component class.

- [x] **Theme toggle left stale colours** (found while checking the policy page,
  but it affected the whole app). Elements with `transition-colors` take their
  colour from a theme custom property; changing the property does not restart a
  running transition, so they kept the outgoing palette. Switching light → dark
  left small links at the light colour on a dark ground — about 2:1, effectively
  invisible — and it persisted rather than settling. `applyPreference()` now
  suppresses transitions for one frame across the swap, with a forced reflow so
  the browser cannot coalesce the two class changes. *Verified across a full
  light → dark → system → light cycle: no stale colours.*
- [x] `/privacy` and `/terms` render, all routes resolve, unknown paths fall back
  to `/`, and contrast passes AA in both themes (prose 13.7–16.4:1, links
  5.8–8.9:1, small print 5.1–7.6:1). Raised the page's small text from the muted
  chrome tokens, which measured 3.4–4.3:1.

**Still to eyeball** *(subjective)*
- [ ] 768 / 2560px.
- [ ] Vertical rhythm between message blocks, the wikitext card and the trail.

### 8. Legal & trust
- [x] `/privacy` and `/terms` added (`components/LegalPage.jsx`) and routed.
- [x] **Linked from everywhere**, which it was not at first — the header's
  marketing nav and the landing footer both disappear once signed in, and `/`
  redirects to `/chat`, so a signed-in user had no route to the policy at all.
  Now also in the sidebar footer and the account dropdown, and the two pages
  cross-link each other.
- [x] Fixed the header nav on non-landing routes: "Platform" was `href="#features"`,
  which resolved against the current path (`/privacy#features`) and went nowhere.
  It is now "Home" → `/` off the landing page, and the wordmark is a home link.
- [x] Privacy covers: the API key (browser-local, per-request, never stored,
  never synced), research storage and opt-in sync, what Google sign-in provides,
  the third parties queried, no analytics/ads/training, and a note on the living
  people who appear in genealogical records.
- [x] Deletion documented — per-conversation, delete-everything, and clearing
  site data.
- [x] Terms cover: verify-before-publish (model output can be wrong), that the
  Gemini key and its costs are the user's, fair use of the archives, source
  attribution, availability, and liability.
- [x] Claims checked against the code. Two proposed wordings were **false** and
  have been corrected or made true:
  - *"We don't have access to your keys, they are passed directly to Gemini"* —
    **not true, and not fixable without a rearchitecture.** The orchestrator runs
    server-side, so `main.py` receives the key in a header and constructs
    `genai.Client(api_key=...)` on our server. The policy now says plainly that
    the key reaches our server, is held in memory for the request only, and is
    never stored or logged. Making the original claim true would mean calling
    Gemini from the browser, which the tool-calling loop cannot do.
  - *"We don't track your research, not even in our server logs"* — was false,
    **now true.** `orchestrator.py` printed the full user query, and
    `report_status` printed every status line (names, archives, queries) to
    stdout, which Cloud Run persists to Cloud Logging. Content-bearing output now
    goes through `debug_log()`, off unless `LOG_RESEARCH_CONTENT=true`. Error
    paths log the exception *type* only. *Verified: suppressed by default,
    emitted when opted in.*
  - *"We don't train on your research"* — true of us, with a caveat now stated:
    queries are processed by Google under the user's own key, and Google's free
    API tier may use submitted content to improve its services.
  - *"Only Google Analytics for analytics"* — policy updated to name it. The
    previous blanket "no analytics" claim is gone.
- [ ] **Google Analytics is not integrated yet** — the policy now describes it,
  so either add it or drop that paragraph before launch. When adding:
  - [ ] **A consent banner is now required**, and GA must stay off until the
    visitor agrees. GA sets cookies and processes a device identifier, so under
    EU ePrivacy rules consent is needed before it loads — this is a harder
    requirement than a cookieless EU-hosted tool would have been, and it is new
    work the PostHog plan did not need.
  - [ ] Disable Google Signals and ads data sharing, or the "no advertising"
    line in the policy stops being true.
  - [ ] Send page views only. Never pass the query, a biography, a person's name
    or an archive result into an event parameter or a custom dimension — that
    would contradict the "we do not log your research" claim made two paragraphs
    earlier in the same policy.
  - [ ] Note `/chat` is `Disallow`ed in robots.txt but still reports page views;
    that is fine, the URL carries no research content.
- [ ] Read the pages and correct anything that still misstates your intent —
  these are a drafted starting point, not legal advice.

### 9. Onboarding & abuse
- [x] BYOK explained on the landing page, with a link to Google AI Studio and an
  inline way to add the key. Previously the first search silently bounced into
  the settings modal, which reads as an error rather than a setup step. Hidden
  once a key is present.
- [x] `/api/v1/chat` rate-limited: 20 requests per 5 minutes per key, in a
  sliding window, returning 429 with `Retry-After`. Keyed on a SHA-256 of the
  API key rather than the IP, so the limiter never holds a credential and a
  shared network is not collectively punished.
- [x] Request caps: 8k chars per message, 60 messages and 400k chars of history,
  1MB body. History is **trimmed rather than rejected** — a long research session
  is the normal case, and a 422 partway through one is indistinguishable from the
  app breaking.
  *Verified: 5 unit tests on trimming and the limiter.*
- [x] SSE `console.log` calls removed from `App.jsx`.
- [ ] Consider requiring a Firebase ID token as well. The rate limit bounds abuse
  per key but the endpoint is still open, and the in-process bucket is
  per-instance.

### 10. Observability & polish
- [x] Open Graph / Twitter tags, canonical URL, per-scheme `theme-color`,
  `robots.txt` and `sitemap.xml` added.
- [x] Extension: `http://localhost:*/*` removed from `host_permissions`, replaced
  with the production origin. The app-page bridge (`isLineageAppPage`) now
  recognises the real domain instead of only localhost, so the direct
  "Send to extension" push works in production rather than being dead code, and
  the popup's hardcoded `localhost:5173` link is now the deployed URL with a
  `chrome.storage` override for development.
- [x] `pnpm lint` clean again — fixed an unused `isAtBottom` state, two empty
  catch blocks, a stale `useEffect` import, and a `setState`-in-effect that now
  adjusts during render instead.
- [ ] Add error monitoring. Nothing currently reports that the site is broken.
- [ ] Firestore documents cap at 1 MiB and `messages` is unbounded, so long
  sessions will eventually fail to sync — and `useSyncedSessions` swallows the
  failure into `syncState: 'error'`. Trim, chunk, or surface it properly.
- [ ] Bundle is 1.0 MB (306 kB gzip) in a single chunk, mostly Firebase.
  Lazy-load `firebase/firestore` behind sign-in. Not attempted: `useAuth` calls
  `getFirebaseAuth()` synchronously, so this needs an async init path rather
  than a config tweak.

### 11. Post-deploy verification
These paths have never executed — see "Unverified" below.
- [ ] Google sign-in, end to end.
- [ ] Consent dialog appears once per account; declining leaves sync off.
- [ ] Two-device sync: a session created on one device appears on the other.
- [ ] Deleting one conversation removes it on both devices.
- [ ] "Delete everything" empties the Firestore subcollection.
- [ ] SSE streaming survives Cloud Run — verify no proxy buffering and no mid-turn disconnects.

### Operational caveats
- The backend keeps **in-process** state only: the OpenArchieven LRU cache and the global rate-limit clock. With more than one Cloud Run instance these are per-instance, so the archive pacing is no longer globally correct and cache hits drop. Consider `--max-instances=1` initially, or move both to shared storage.
- ⚠️ **`--max-instances=1` is a correctness requirement, not a cost tweak.**
  All archive traffic egresses from Cloud Run, so Open Archives sees a single IP
  for every user of the site — and their throttle is documented as **per IP
  address**. The pacing clock is per-process: with one instance it stays globally
  correct no matter how many people are researching, but each additional instance
  adds an independent clock, so N instances hit the archive at up to N x the
  documented rate from one address, risking a **block** rather than merely slow
  research. The deploy script defaults to 1 and warns if raised.
  - The cost is concurrency: simultaneous researchers share the budget, so a
    30-record search slows roughly in proportion to the number of active users.
  - To scale out safely, the limiter and cache must move to shared storage
    (e.g. Redis) so the rate is enforced across instances rather than per
    process. Until then, leave the ceiling at 1.
  - Their docs invite a request to raise the per-IP limit. Worth asking, now
    that we identify ourselves — see below.
- Cold starts discard those caches entirely.

## ⚠️ Unverified
- **The Firebase path has never executed.** Google sign-in, the Firestore mirror, `onSnapshot` merges and cloud deletion are all written but untested — there is no project to run them against. What *is* verified: the merge rules (10 unit tests), and that the app runs correctly local-only with Firebase unconfigured. Exercise sign-in, a two-device sync, and delete-all against a real project before trusting it.
- ~~**Multi-device conflict handling is last-writer-wins per session.**~~ Fixed by
  the per-message schema: concurrent edits write different documents, so they
  merge instead of overwriting. Still worth exercising on two real devices.

## 🐞 Known Issues / Tech Debt
- [ ] **Resume across a dropped turn**: quota pauses are now absorbed in-process, but if the wait budget is exhausted the turn still unwinds and `current_history` is lost, so Retry re-runs the research from scratch. Needs a resume token: stash `current_history` + `turn_count` + `seen_queries` server-side (or return them to the client), and accept it back on the next request. Requires an API contract change.
- [x] **Archival pacing corrected against the published limit.** Open Archives
  documents 4 req/s per IP; we had been pacing at 2 req/s from an empirical
  guess, i.e. half the allowance. Now ~3.3 req/s, keeping headroom because the
  clock stamps when a request is *issued* and jitter can bunch arrivals. A
  30-record search drops from ~15s to ~9s.
- [x] **We now identify ourselves.** Their docs ask for "a descriptive
  user-agent (with project url or e-mail) ... so we can contact you in case of
  curiousity or problems", and we were sending httpx's default — anonymous.
  Requests now carry `LineageNexus/0.1 (+https://lineage.nexus)`, with an
  optional contact address via `OPENARCH_CONTACT`. This is what makes a courtesy
  email possible instead of a silent block.
- [ ] **Ask Open Archives to raise the per-IP limit.** Their docs invite it
  ("contact Open Archives to increase this value"). A single Cloud Run egress IP
  serving many researchers is exactly the case worth explaining, and it is far
  cheaper than re-architecting. Do this before considering the browser-routing
  option or the self-hosted OCI mirror plan ([`docs/self_hosted_archive_plan.md`](file:///c:/Users/pflam/StudioProjects/lineage-nexus/docs/self_hosted_archive_plan.md)).
- [ ] **Persist the record cache.** Currently an in-process LRU, lost on every
  cold start. Their responses are already cached server-side for a day and carry
  `max-age`, so a shared cache mostly avoids re-asking for what we have seen.
- [ ] **Optional: route archive fetches through the user's browser.** Viable —
  the API sends `Access-Control-Allow-Origin: *`, allows `GET, OPTIONS`, and
  needs no credentials for search/show, and the throttle being per-IP means each
  user would spend their own budget rather than a shared one. Costs: the tool
  loop is server-side and synchronous, so it would need inverting over a
  WebSocket (SSE cannot carry results back); and it forfeits the shared cache,
  which for a tool where users cluster on the same parishes and registries could
  mean *more* total load on the archive, not less. Ask them first.
- [ ] **`model` is hardcoded**: the frontend always sends `gemini-flash-latest`; `ChatRequest` defaults to `gemini-flash-lite-latest`. Neither is user-selectable.
- [ ] **No test coverage** on the cloud backend. The archived `archived/adk-app/test/` suite covers the old API clients only.
- [ ] **WikiTree tool surface**: `get_person` and `get_relatives` are exposed to the model but undocumented in `WIKITREE_INSTRUCTIONS`, which still describes the legacy `get_person_info` / `get_relatives_info` names.
- [ ] **Archived `archived/adk-app/` cannot be imported**: modules import `adk_app.*` while the directory is `archived/adk-app`. Reference-only; needs a rename or path shim if it is ever run again.

## ✅ Completed Milestones
- [x] **Opt-in Cross-Device Sync**: Google sign-in via Firebase Auth replaces the simulated boolean login. Sync is off until the user accepts a consent dialog shown once per account, which states how many existing sessions will be uploaded. localStorage remains the working copy and Firestore mirrors it, so the app is unchanged offline or with no project configured. Users can delete individual conversations (removed locally and in the cloud) or erase everything from Settings behind a confirmation. `firestore.rules` restricts every document to its owner and validates session shape. The Gemini API key is deliberately never synced.
- [x] **Quota Pauses Instead of Restarts**: a 429 no longer unwinds the research turn. `generate_with_quota_retry` parses the server's advised `retryDelay` and waits in place, so the accumulated tool calls and results stay in memory and the turn genuinely continues — previously every archive lookup was re-run and every record re-sent as input tokens.
- [x] **Theme Toggle**: light / dark / system, driven by `data-theme` and resolved pre-paint in `index.html` so the stored preference never flashes. Replaces the `prefers-color-scheme`-only styling, which a user could not override.
- [x] **Brand Theme from the Logo**: navy/blue/gold palette sampled from `logo.svg`, with per-mode role assignment for contrast, gold reserved for the wikitext biography artefact, and a serif/sans split between agent prose and UI chrome. Also defined `--color-card`/`--color-muted`/`--color-accent-primary`, which were referenced throughout the components but never existed, leaving most secondary surfaces transparent.
- [x] **Frontend Defect Sweep**: fixed an undefined `navigate` (crashed sign-in and hero search), a stale-closure bug that silently discarded the first exchange and generated title of every new session, and the unused/mismatched API-key storage key.
- [x] **Deployable Frontend Config**: backend URL moved from a hardcoded `localhost:8081` into `src/config.js` / `VITE_API_BASE_URL` (see `.env.example`).
- [x] **Complete Archival Retrieval**: OpenArchieven enforces a global per-second rate limit; unpaced parallel fetches were silently dropping ~2/3 of records, which could make the orchestrator conclude a record did not exist. Requests are now paced process-wide with `Retry-After` handling, and any shortfall is reported to the user instead of hidden.
- [x] **Backend Hardening**: bounded LRU record cache, corrected CORS credentials, configurable `ALLOWED_ORIGINS`, and dead-code removal.
- [x] **Kill-Switch Preserves State**: stopping the agent now keeps the research log as a reviewable artifact rather than discarding it.
- [x] **Lint Clean**: `pnpm lint` passes with zero errors; `ignoreRestSiblings` added so prop-stripping destructures don't false-positive.
- [x] **Session Title Generation**: the orchestrator generates a 2–5 word title and streams it as a `{title}` SSE frame.
- [x] **Disciplined Orchestrator**: implemented strict turn limits, search de-duplication, and "BCE Hallucination" guardrails.
- [x] **Persistent Research Logs**: transformed transient "thoughts" into readable artifacts using SSE buffer retention.
- [x] **Interrupt-Driven UI**: added a "Stop Agent" kill-switch using `AbortController` and pulse-animated input states.
- [x] **GFM Table Support**: integrated `remark-gfm` to ensure complex genealogical family structures are professional and legible.
- [x] **WikiTree API Compliance**: satisfied the mandatory `appId` requirement and improved communicative status reporting.
- [x] **Session Management**: fully implemented session history deletion and state synchronization.
- [x] **"Modern Heritage" Design**: scaffolded React/Vite app with parchment/slate aesthetic.

# Appendix, ignore and do not remove

START PROMPT ONLY, IGNORE:

> First read @AGENTS.md and @README.md for context. Then take a look at @TODO.md. Identify the best task or tasks to work on next. Do not attempt to do everything at once, as you must confirm with me what your plans are and await my confirmation before proceeding with a next set of tasks.

COMPLETION PROMPT ONLY, IGNORE

> We have concluded all our tasks for this session. To wrap up, please update @AGENTS.md and README.md with any relevant documentation. Update @TODO.md by marking any finished tasks as completed, tidying it up to reduce the amount of noise regarding past tasks and taking care to add any new, unfinished tasks that should performed in the next session. Keep the documentation succinct and organized.

--- End of ignore ---
