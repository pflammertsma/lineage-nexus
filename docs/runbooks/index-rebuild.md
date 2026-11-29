# Runbook: rebuild the search index on a temporary disk

**Status:** done on 2026-11-27, with `clone.sh` and `compact.sh`. The index file went from
166.5 GB to 108.9 GB and the main disk from 34 GB to 86 GB free. See "The run of 2026-11-27"
at the end. The rest of this page describes the situation before that run, and how to do it
again.
**Last updated:** 2026-11-27.

## Why

The search index is nearly the whole disk: a 166 GB file on the server's 193 GB, for 37.6
million records, with 33 GB free. It does not fit the full corpus of about 51.6 million records.
The trimmed settings (facet search off, prefix search off, 11 unused filter fields dropped;
`TODO.md` A2i) are in place, and the index now uses 109 GB of that file. The other 57 GB is slack
that only a compacted copy gives back, and there is no room for one on the main disk.

Two things the rebuild was first meant to do are already done in place, and are no longer part
of it (`TODO.md` A2j):

- **The engine upgrade.** Production has run Meilisearch v1.58 since 2026-11-24. Both engines in
  the rebuild are v1.58.
- **Prefix search off.** Applied in place 2026-11-25. It took 8 hours and grew the file by 11 GB.

- **The rest of the trim.** Applied in place 2026-11-26 (`ops/reindex_settings.sh --when-idle`).
  Another 8.6 hours, and the file grew by 6 GB more.

So the temporary disk has only one job left: an index file never shrinks by itself, and the
freed space stays inside it. With the settings already in place there is nothing to re-index, so
step 4 copies the index's files as they are (`clone.sh`, about an hour) instead of every record
(`copy.sh`, days), and step 5's compaction is what makes the file smaller.

A compacted copy needs room beside the original, which the main disk does not have. So it is made
on a **temporary** disk while production keeps serving search. Then the old index is replaced,
and the temporary disk is deleted. Billing is per second, so the temporary disk costs a few dollars at most. A permanently
bigger disk would cost about $8.50 a month and could never shrink back.

## When

The harvester pauses itself when the disk runs low, and the admin panel shows *"Harvesting is
paused: the disk is nearly full"*:

- below 10 GB free, it starts no new archive;
- below 8 GB free, it stops the one in progress, which stays queued.

That warning is the cue to start; an empty harvest queue is as good a moment. Queued archives
wait safely until the rebuild is done.

## What it costs

- **Temporary disk:** 350 GB on Balanced performance, about $0.0425 per GB-month, billed per
  second. That is about **$0.49 a day**. It has to hold the clone (166 GB) and, beside it, the
  compacted copy (about 110 GB) at the same time.
- **Duration, cloning:** about 5.5 hours of work, measured: half an hour to copy 166 GB, 4 hours
  41 minutes of compaction, 20 minutes for the swap.
- **Duration, re-indexing with `copy.sh`:** the copy probably takes 1–4 days. It writes a fresh
  index of 37.6 million records, and it slows as the index grows. `status.sh` shows the real rate
  and time left after the first hour, and the cost so far at any time.
- **Expected total:** under $1 cloning, $1–3 re-indexing.

## Who does what

- **You:** the OCI console steps, marked **[you]**.
- **Me:** everything on the server, marked **[Claude]**. I connect with the deploy key, run the
  scripts in `services/archival-harvester/ops/rebuild/`, and report back.
- **Your go-ahead:** the steps marked ⚠ can't be undone, and need your go-ahead first.

| # | Who | Step | Search |
|---|-----|------|--------|
| 0 | you, once | Pay-as-you-go account and a budget alert | up |
| 1 | Claude | Ship the trimmed schema | up |
| 2 | you | Create and attach the temporary disk | up |
| 3 | Claude | `prepare.sh`: format, mount, pause the harvester, start the rebuild engine (v1.58) | up |
| 4 | Claude | `clone.sh` (an hour), or `copy.sh` then `status.sh` until done (days) | up |
| 5 | Claude | `compact.sh`, then `verify.sh` | up |
| 6 ⚠ | Claude, on your go-ahead | `swap.sh --yes` | **offline ~20–30 min** |
| 7 | Claude | `cleanup.sh`, right after the swap | up |
| 8 | you, right away | Detach and **delete** the temporary disk | up |

---

## 0. [you] Once, ahead of time

1. **Pay-as-you-go:** the free tier alone doesn't allow storage beyond 200 GB. Upgrade in
   **Billing & Cost Management → Upgrade and Manage Payment**. It can take a while to be
   approved, so do it before you need it.
2. **Budget alert:** in **Billing & Cost Management → Budgets → Create budget**, choose your
   compartment, a monthly amount of $5, and an alert rule at 50% to your email. This catches a
   forgotten disk early.

## 1. [Claude] Ship the trimmed schema

1. Merge `index-trim` into `main`.
2. Run `pnpm deploy:archival`.
3. Run `pnpm deploy:harvester -- --when-idle`.

Done 2026-11-26. The guard in `schema.apply_index_settings` holds the new settings back from
the live index; the deploy logs *"Index settings differ from schema.py … not applied"*. The
rebuild tools need the new schema in the harvester image.

Nothing needs deploying for the engine version: both engines run v1.58 (`meili_engine.sh`).

## 2. [you] Create and attach the temporary disk

1. **Storage → Block Storage → Block Volumes → Create block volume**:
   - Name: `lineage-rebuild-temp`
   - Compartment: the server's
   - Availability domain: the server's (`EU-ZURICH-1-AD-1`)
   - Size: **350 GB**
   - Target volume performance: **Balanced**
   - Leave backups off.
2. When it shows **Available**: **Compute → Instances →** the server **→ Attached block volumes**
   (the **Storage** tab in the newer console) **→ Attach block volume**:
   - Volume: `lineage-rebuild-temp`
   - Device path: **`/dev/oracleoci/oraclevdb`**. The scripts look for exactly this path.
   - Attachment type: **Paravirtualized**
   - Access: Read/write
3. Tell me when it shows **Attached**. Billing has started.

## 3. [Claude] Prepare

```bash
bash /opt/archival-harvester/ops/rebuild/prepare.sh
```

`prepare.sh` does five things:

1. **Formats the new disk.** It refuses if the device is the main disk, has partitions, or holds
   any filesystem it didn't create itself.
2. **Mounts it at `/mnt/rebuild`.** It isn't added to `fstab`, so a reboot never waits for a
   disk that's about to be deleted.
3. **Stops the harvester.** It refuses if an archive is mid-ingest, unless the harvester paused
   for low disk. The queue is kept.
4. **Starts the rebuild engine:** a second Meilisearch, v1.58, on `127.0.0.1:7701`, with its
   data on the temporary disk.
5. **Copies the master key** from the production container into root-only tmpfs. The key
   never appears on a command line.

It's safe to run again, for example after a reboot: it remounts and reuses the disk, and never
formats it twice.

## 4. [Claude] Clone, or copy

### Clone: when production already has `schema.py`'s settings

```bash
bash /opt/archival-harvester/ops/rebuild/clone.sh
```

`clone.sh` copies production's index files to the temporary disk and opens them with the rebuild
engine. No record is indexed again.

- **Refuses** unless production is idle and its settings are exactly `schema.py`'s: a clone
  carries the settings it was made from.
- **Reads, never writes.** Search stays up, a little slower while 160 GB is read.
- **Thrown away if production changed.** It compares every file's size and time before and
  after, and production's last task; any difference and the copy is deleted, to be run again.
- The clone is as large as the original. Step 5's compaction is what shrinks it.

### Copy: to build a fresh index from every record

```bash
bash /opt/archival-harvester/ops/rebuild/copy.sh
bash /opt/archival-harvester/ops/rebuild/status.sh
```

`copy.sh` starts `copy_documents.py` in the background, as a container called `rebuild-copy`.

- **Settings first:** it applies `schema.py`'s settings to the empty rebuild index before the
  first record, so the index is built once, already trimmed.
- **Reads, never writes:** it reads every record from production 10,000 at a time, and drops the
  fields the trimmed schema no longer has.
- **Resumable:** progress is saved after every batch, so running `copy.sh` again continues where
  it stopped.
- **Guarded:** it stops if production's record count changes, which would mean something wrote
  to it, or if the rebuild engine rejects a batch.

`status.sh` shows records copied, rate, time left, the size of both indexes, free space and the
temporary disk's cost so far. Search stays up throughout, though it may be a little slower:
both engines share the server's memory.

## 5. [Claude] Compact, then verify

```bash
bash /opt/archival-harvester/ops/rebuild/compact.sh
bash /opt/archival-harvester/ops/rebuild/verify.sh
```

`compact.sh` rewrites the index on the temporary disk without its slack: about a tenth smaller
for a freshly built one, about a third for a clone of today's file. Production is not involved.
The engine writes the tight copy beside the original without checking for room, so
`compact.sh` checks: with less free space than the index uses, it skips itself and says so. The
index is fine either way. Compacting after a verification cancels that
verification, so verify last.

`verify.sh` changes nothing. It only writes `verified.json` if all of these pass:

- **Counts:** the same number of records as production, and nothing left to index.
- **Settings:** exactly `schema.py`'s.
- **Records:** 300 records sampled across the index, each identical to production's (for a
  re-indexed copy, once the dropped fields are taken out).
- **Search:** 30 of those records, searched by their own names, are found just as in production.
- **Room:** enough space on the main disk for the new index once the old one is removed.

## 6. ⚠ [Claude, on your go-ahead] Swap

```bash
bash /opt/archival-harvester/ops/rebuild/swap.sh --yes
```

1. Verifies again.
2. Stops the copy tool, the harvester, the rebuild engine and production search.
3. **Deletes the old index.** This can't be undone.
4. Copies the rebuilt index into `/opt/meili_data`.
5. Starts production search in a new container, and checks it: record count, settings, and
   that a search answers. The old container is kept, stopped, until those checks pass.
6. Starts the harvester again. The queue resumes.

There is no way back after step 3: the old index is gone.

Search is offline for the copy, roughly 20 minutes for about 110 GB.

If anything fails after step 3, the verified index is still on the temporary disk, and
`swap.sh --resume --yes` redoes the copy. `cleanup.sh` refuses to run while a swap is half done,
so the temporary disk can't be released while it holds the only good index.

## 7. [Claude] Clean up, right after the swap

```bash
bash /opt/archival-harvester/ops/rebuild/cleanup.sh
```

1. Removes the rebuild containers.
2. Unmounts the disk.
3. Erases the copied key.
4. Prints how long the disk was in use and what it cost.
5. Prints the console steps for step 8.

## 8. [you] Delete the temporary disk, right away

1. **Compute → Instances →** the server **→ Attached block volumes →** `lineage-rebuild-temp`
   **→ ⋮ → Detach**. Wait until it's gone from the list.
2. **Storage → Block Storage → Block Volumes →** `lineage-rebuild-temp` **→ Terminate**. Don't
   keep a backup.
3. Confirm it shows as **Terminated**. The next day, check **Cost Analysis**: block volume charges
   should stop at the time you terminated it.

---

## Giving up

Any time **before** the swap:

```bash
bash /opt/archival-harvester/ops/rebuild/cleanup.sh --abandon
```

Production was never touched. This removes the rebuild containers and starts the harvester
again. Then do step 8.

## If the server reboots mid-rebuild

The rebuild engine restarts by itself, but the temporary disk isn't remounted automatically.
Run `prepare.sh`, then `copy.sh`. Both pick up where they left off. The harvester stays stopped.

## Afterwards

- **Engine:** still Meilisearch v1.58. A later upgrade is `ops/upgrade_engine.sh`: a newer engine
  needs `--upgrade-db` to open an older index, which `deploy_meili.sh` does not pass.
- **Disk:** production runs the trimmed index: about 2.9 kB per record compacted (109 GB for
  37.6 million). It grows slack back as records are added.
- **Free space:** with 37.6 million records, 86 GB was free. **That is not room for the rest of
  the corpus:** the 51.6 million on this page was far too low. On 2026-11-29, with 44 of 83
  archives indexed (48.4 million records, 143 GB used in a 163 GB file, 38 GB free), the other 39
  archives' export files are 3.8 GB against 5.2 GB for those indexed: another 35–47 million
  records, so a compacted index of roughly 250–280 GB. No compaction makes that fit a 193 GB
  disk (`TODO.md` A2j).
- **The disk guard keeps watching.** If the main disk fills up again, the remaining options are:
  - a larger permanent disk;
  - dropping more fields, or storing less in each record (`persons` is a third of it);
  - compressing stored records, which no Meilisearch version does and would mean our own fork.

## The run of 2026-11-27

37,622,539 records, Meilisearch v1.58, a 350 GB Balanced disk. Times in UTC.

| step | when | took | result |
|---|---|---|---|
| Disk attached, `prepare.sh` | 26 Nov 23:36 | minutes | 344 GiB usable |
| `clone.sh` | 23:38 | 27 min, 95 MB/s | 166.5 GB copied |
| `compact.sh` | 27 Nov 00:06 – 04:47 | 4 h 41 min | 166.5 GB → 108.9 GB (35% smaller) |
| `verify.sh` | after it | minutes | counts equal, 300 sampled records identical |
| waiting for the go-ahead | 04:50 – 14:53 | 10 h | |
| `swap.sh --yes` | 14:55 – 15:15 | 20 min offline, 93 MB/s | production on the compacted index |
| `cleanup.sh` | 15:16 | seconds | disk unmounted |

- **Main disk:** 34 GB free before, 86 GB after.
- **Cost:** about $0.34 for 16 hours of disk, of which 10 were the wait for the go-ahead.
- **The compaction's pace is very uneven.** It wrote 20–100 MB/s for the first 85%, then 1–5 MB/s
  for the rest, with the disk reading at its limit (165 MB/s) the whole time: that part of the
  index lies scattered across the file. The first estimate of 45 minutes was wrong by a factor of
  six. A disk with a higher throughput limit would shorten this step.
- **Two faults found and fixed:** `swap.sh` could not write its re-check into the work folder
  and stopped before touching anything (81171c4); the admin panel's time left jumped about,
  and now uses the last 15 minutes' pace (5ebe4ba).
