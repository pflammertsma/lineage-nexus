import React, { useState } from 'react';
import { Layers, Loader2, AlertTriangle, CheckCircle2, XCircle, Trash2, History, ChevronRight, X, RefreshCw } from 'lucide-react';
import { getArchiveName, ADMIN_API_BASE_URL } from '../config';
import { kindName } from '../corpusColors';
import { formatDuration, formatAgo, formatEstimate } from '../utils/formatters';
import IndexingHistory from './IndexingHistory';
import Button from './Button';

const STALL_WARN_SECONDS = 300;
const STALL_ALERT_SECONDS = 900;

export const IndexingProgress = ({ indexing, onOpenTelemetry, getIdToken, onRefresh }) => {
  const [confirmCancelOpen, setConfirmCancelOpen] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [cancelFeedback, setCancelFeedback] = useState(null);
  const [showFailedDetails, setShowFailedDetails] = useState(false);
  const [loadingFailedTasks, setLoadingFailedTasks] = useState(false);
  const [clearingFailed, setClearingFailed] = useState(false);
  const [failedTasks, setFailedTasks] = useState(null);
  const [showBatchesModal, setShowBatchesModal] = useState(false);

  const fetchFailedTasks = async () => {
    if (showFailedDetails) {
      setShowFailedDetails(false);
      return;
    }
    setLoadingFailedTasks(true);
    try {
      const token = getIdToken ? await getIdToken() : null;
      const res = await fetch(`${ADMIN_API_BASE_URL}/api/v1/admin/indexing/failed_tasks?limit=20`, {
        headers: token ? { Authorization: `Bearer ${token}` } : {},
      });
      const data = await res.json();
      if (data.status === 'success') {
        setFailedTasks(data.tasks || []);
      }
    } catch (err) {
      console.error(err);
    } finally {
      setLoadingFailedTasks(false);
      setShowFailedDetails(true);
    }
  };

  const handleClearFailedTasks = async () => {
    setClearingFailed(true);
    try {
      const token = getIdToken ? await getIdToken() : null;
      const res = await fetch(`${ADMIN_API_BASE_URL}/api/v1/admin/indexing/clear_failed_tasks`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
      });
      const data = await res.json();
      if (data.status === 'success') {
        setFailedTasks([]);
        if (onRefresh) onRefresh();
      } else {
        alert(data.error_message || 'Failed to clear failed task history.');
      }
    } catch (err) {
      alert(String(err));
    } finally {
      setClearingFailed(false);
    }
  };

  // Taking archives out of the harvest queue. Only entries still waiting: the
  // archive being harvested is not in this list, and stopping it is a different
  // and costlier decision. Hidden at once, so a slow refresh doesn't make the
  // click look ignored; restored if the gateway refuses.
  const [unqueued, setUnqueued] = useState([]);
  // Cancel dialog: which mode, whether to empty the queue too, and which
  // finished cancel the admin has already dismissed.
  const [cancelMode, setCancelMode] = useState('after_batch');
  const [clearQueueToo, setClearQueueToo] = useState(false);
  const [dismissedCancelAt, setDismissedCancelAt] = useState(null);
  const [queueError, setQueueError] = useState(null);

  const unqueue = async (codes) => {
    setQueueError(null);
    setUnqueued((prev) => [...prev, ...codes]);
    try {
      const token = getIdToken ? await getIdToken() : null;
      const headers = {
        'Content-Type': 'application/json',
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      };
      const all = codes.length > 1;
      const res = await fetch(
        `${ADMIN_API_BASE_URL}/api/v1/admin/harvest/queue/${all ? 'clear' : 'remove'}`,
        { method: 'POST', headers, body: all ? undefined : JSON.stringify({ archive: codes[0] }) },
      );
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.status !== 'success') throw new Error(data.detail || data.error_message || `HTTP ${res.status}`);
      if (onRefresh) onRefresh();
    } catch (err) {
      setUnqueued((prev) => prev.filter((c) => !codes.includes(c)));
      setQueueError(`Could not update the queue: ${err.message}`);
    }
  };

  // With an archive in progress, the harvester cancels it: it stops the
  // ingest, drops engine batches as the mode says, marks files that lost
  // records as unfinished and takes the archive out of the queue. With
  // nothing being harvested, only the engine's batches are dropped.
  const handleCancelIndexing = async () => {
    setCancelling(true);
    setCancelFeedback(null);
    try {
      const token = getIdToken ? await getIdToken() : null;
      const headers = {
        'Content-Type': 'application/json',
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      };
      const harvestCancel = Boolean(indexing?.harvest_queue?.current);
      const res = harvestCancel
        ? await fetch(`${ADMIN_API_BASE_URL}/api/v1/admin/harvest/cancel`, {
          method: 'POST', headers, body: JSON.stringify({ mode: cancelMode, clear_queue: clearQueueToo }),
        })
        : await fetch(`${ADMIN_API_BASE_URL}/api/v1/admin/indexing/cancel?mode=${cancelMode}`, {
          method: 'POST', headers,
        });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.status !== 'success') {
        throw new Error(data.detail || data.error_message || `HTTP ${res.status}`);
      }
      if (!harvestCancel) {
        setCancelFeedback({
          type: 'success',
          text: cancelMode === 'now'
            ? 'Indexing cancelled.'
            : 'Waiting batches dropped; the batch in progress finishes.',
        });
      }
      setConfirmCancelOpen(false);
      if (onRefresh) onRefresh();
    } catch (err) {
      setCancelFeedback({ type: 'error', text: `Could not cancel: ${err.message || 'network error'}` });
    } finally {
      setCancelling(false);
    }
  };

  if (!indexing) {
    return (
      <div className="bg-card border border-border rounded-lg p-5">
        <div className="flex items-center gap-2 text-secondary text-xs">
          <Loader2 size={14} className="animate-spin text-accent" />
          <span>Connecting to archival harvester...</span>
        </div>
      </div>
    );
  }

  if (indexing.status === 'error') {
    return (
      <div className="bg-card border border-amber-500/40 rounded-lg p-5">
        <div className="flex items-start gap-3">
          <AlertTriangle size={15} className="text-amber-500 shrink-0 mt-0.5" />
          <p className="text-xs text-secondary">{indexing.error_message}</p>
        </div>
      </div>
    );
  }

  const rawBatch = indexing.current_batch;
  const queue = indexing.queue || {};
  const pending = queue.total_pending || 0;
  const job = indexing.current_ingest;
  const busy = Boolean(indexing.is_indexing);
  const batch = rawBatch || (busy ? indexing.recent_batches?.[0] : null);
  const stalled = indexing.stalled_seconds;
  const serverPending = indexing.harvest_queue?.pending || [];
  // Once the gateway no longer lists a removed entry, forget it, so that
  // queueing the same archive again later shows it.
  if (unqueued.some((code) => !serverPending.includes(code))) {
    setUnqueued(unqueued.filter((code) => serverPending.includes(code)));
  }
  const upNext = serverPending.filter((code) => !unqueued.includes(code));
  // The harvester is its own container. If it is down, queued archives sit
  // there with nothing to say so. Strictly false: a gateway from before the
  // split doesn't send the field at all.
  const harvesterDown =
    indexing.harvest_queue?.worker_alive === false &&
    (upNext.length > 0 || Boolean(indexing.harvest_queue?.current));
  const harvesterLastSeen = indexing.harvest_queue?.worker_last_seen_seconds;
  // The harvester pauses queued archives itself when the disk is nearly full,
  // rather than let the search engine fail mid-batch.
  // A harvester update waiting for the archive in progress (deploy_harvester.sh
  // --when-idle). Queued archives start once it is applied.
  const updatePending = Boolean(indexing.harvest_queue?.update_pending);
  const hq = indexing.harvest_queue || {};
  const cancelPending = hq.cancel_request && hq.cancel_request.code === hq.current ? hq.cancel_request : null;
  const lastCancel = hq.last_cancel;
  const showLastCancel = Boolean(lastCancel) && lastCancel.finished_at > Date.now() / 1000 - 3600
    && lastCancel.finished_at !== dismissedCancelAt;
  // The batch the engine is processing is the work a cancel can keep; the
  // waiting ones have had nothing spent on them yet.
  const batchRecords = rawBatch?.documents;
  const batchEta = rawBatch?.eta_seconds;
  const fileName = (label) => kindName(String(label).split('.')[1]);
  const heldForDisk = indexing.harvest_queue?.worker_held?.reason === 'low_disk'
    ? indexing.harvest_queue.worker_held
    : null;

  const stallLevel =
    busy && Number.isFinite(stalled) && stalled > 0
      ? stalled >= STALL_ALERT_SECONDS
        ? 'alert'
        : stalled >= STALL_WARN_SECONDS
          ? 'warn'
          : null
      : null;

  const lastIndexTime = indexing.recent_batches?.[0]?.finished_at || indexing.recent_batches?.[0]?.started_at;

  // What the admin needs, in order: what is running, how far along it is, and
  // how long is left. The harvester's internals (engine tasks, batches, steps,
  // I/O) are real but answer a different question — "why is it slow?" — and
  // live under Engine details.
  const harvesting = Boolean(job?.archive) && job.is_active !== false;
  const finishing = harvesting && job.phase === 'indexing_in_engine';

  // Size-weighted progress from the harvester when it has the run's file sizes;
  // otherwise files completed plus position in the current one, which treats a
  // 2 MB burial register and a 400 MB population register as equal.
  const fileFraction = Number.isFinite(job?.file_percent) ? Math.min(1, Math.max(0, job.file_percent / 100)) : 0;
  const weighted = Number.isFinite(job?.progress_percent);
  const percent = finishing
    ? 100
    : weighted
      ? job.progress_percent
      : job?.files_total > 0
        ? (((job.files_completed || 0) + fileFraction) / job.files_total) * 100
        : null;

  // Time left: the harvest's own estimate while streaming, the engine's once
  // everything has been handed over and only indexing remains.
  const etaSeconds = finishing ? indexing.eta_seconds : job?.eta_seconds;
  const fileNumber = job?.files_total > 0
    ? Math.min(job.files_total, (job.files_completed || 0) + (finishing ? 0 : 1))
    : null;

  const statusLine = finishing
    ? 'Harvest complete — search engine is indexing the last records'
    : [
      job?.kind && kindName(job.kind),
      fileNumber && `file ${fileNumber} of ${job.files_total}`,
      Number.isFinite(job?.submitted) && `${job.submitted.toLocaleString()} records so far`,
    ].filter(Boolean).join(' · ');

  return (
    <div className="bg-card border border-border rounded-lg p-5">
      {cancelFeedback && (
        <div className={`p-3 rounded-lg mb-4 text-xs flex items-center justify-between gap-2 border ${cancelFeedback.type === 'success' ? 'bg-green-500/10 border-green-500/30 text-green-400' : 'bg-red-500/10 border-red-500/30 text-red-400'
          }`}>
          <span>{cancelFeedback.text}</span>
          <button type="button" onClick={() => setCancelFeedback(null)} className="hover:opacity-80 cursor-pointer font-bold px-1">✕</button>
        </div>
      )}

      {showLastCancel && (
        <div className="p-3 rounded-lg mb-4 text-xs flex items-start justify-between gap-2 border bg-green-500/10 border-green-500/30 text-green-400">
          <span>
            Cancelled {getArchiveName(String(lastCancel.code).split('.')[0])}
            {lastCancel.mode === 'after_batch' ? ' after its batch' : ''}.
            {' '}{lastCancel.files_kept?.length
              ? `Kept: ${lastCancel.files_kept.map(fileName).join(', ')}.`
              : 'No file was finished.'}
            {lastCancel.files_to_redo?.length
              ? ` Harvested again next time: ${lastCancel.files_to_redo.map(fileName).join(', ')}.`
              : ''}
            {lastCancel.cleared_queue ? ' The queue was emptied.' : ''}
          </span>
          <button type="button" onClick={() => setDismissedCancelAt(lastCancel.finished_at)} className="hover:opacity-80 cursor-pointer font-bold px-1" aria-label="Dismiss">✕</button>
        </div>
      )}

      <div className="flex items-center justify-between gap-3 mb-5 flex-wrap">
        <div className="flex items-center gap-2">
          <Layers size={14} className="text-secondary" />
          <span className="text-[10px] font-bold uppercase tracking-widest text-secondary">
            Indexing
          </span>
        </div>
        <div className="flex items-center gap-2 flex-wrap">
          {updatePending && (
            <span
              className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-full border border-accent/40 bg-accent/10 text-accent text-xs font-medium cursor-help"
              title={harvesting
                ? 'A harvester update is waiting: it applies when this archive is done, before the next one starts.'
                : 'A harvester update is being applied; queued archives start right after.'}
            >
              <RefreshCw size={13} className="shrink-0" />
              Update
            </span>
          )}
          {busy && (
            <Button
              onClick={() => setConfirmCancelOpen(true)}
              variant="danger"
              icon={XCircle}
              disabled={Boolean(cancelPending)}
              title={cancelPending ? 'Cancelling' : 'Stop the current harvest or the engine\'s indexing'}
            >
              {cancelPending ? 'Cancelling…' : 'Cancel'}
            </Button>
          )}
          <Button
            onClick={() => setShowBatchesModal(true)}
            icon={History}
            title="Every indexing batch the search engine has completed"
          >
            History
          </Button>
        </div>
      </div>

      {/* 1. What is running, how far along, how long is left */}
      {harvesting ? (
        <div>
          <div className="flex items-baseline justify-between gap-4 flex-wrap">
            <div className="min-w-0">
              <p className="text-[10px] uppercase tracking-widest text-secondary/70 mb-1">
                {finishing ? 'Finishing' : 'Harvesting'}
              </p>
              <p className="font-serif text-2xl text-primary leading-tight truncate">
                {getArchiveName(job.archive)}
              </p>
            </div>
            <div className="text-right shrink-0">
              <p className="text-[10px] uppercase tracking-widest text-secondary/70 mb-1">Time left</p>
              <p className="font-serif text-2xl text-primary leading-tight">
                {Number.isFinite(etaSeconds) && etaSeconds > 0
                  ? formatEstimate(etaSeconds)
                  : weighted || finishing
                    ? <span className="text-secondary text-base">estimating…</span>
                    : (
                      <span
                        className="text-secondary text-base cursor-help"
                        title="This run started before the harvester recorded file sizes, so there is nothing to estimate from. Runs started from now on show time left."
                      >
                        —
                      </span>
                    )}
              </p>
            </div>
          </div>

          <div className="mt-4 flex items-center gap-3">
            <div className="flex-1 h-2 rounded-full bg-muted overflow-hidden">
              <div
                className={`h-full rounded-full transition-all duration-500 ${finishing ? 'bg-amber-500 animate-pulse' : 'bg-accent'}`}
                style={{ width: `${Math.max(2, Math.min(100, percent ?? 2))}%` }}
              />
            </div>
            {percent != null && (
              <span
                className="text-sm font-semibold tabular-nums text-primary shrink-0"
                title={weighted || finishing ? undefined : 'Approximate: counts every file as the same size'}
              >
                {weighted || finishing ? '' : '~'}{Math.floor(percent)}%
              </span>
            )}
          </div>
          {statusLine && <p className="mt-2 text-xs text-secondary">{statusLine}</p>}
          {cancelPending && (
            <p className="mt-2 text-xs text-amber-500 flex items-center gap-1.5">
              <Loader2 size={12} className="animate-spin shrink-0" />
              {cancelPending.mode === 'after_batch'
                ? `Cancelling: the engine finishes its current batch${Number.isFinite(batchEta) && batchEta > 0 ? `, about ${formatEstimate(batchEta)}` : ''}, then this archive stops.`
                : 'Cancelling now.'}
            </p>
          )}
        </div>
      ) : (
        <div>
        <div className="flex items-center gap-2.5 text-sm">
          {busy ? (
            <>
              <Loader2 size={15} className="animate-spin text-accent shrink-0" />
              <span className="text-primary">
                Search engine is indexing
                {Number.isFinite(indexing.eta_seconds) && indexing.eta_seconds > 0
                  ? ` — about ${formatEstimate(indexing.eta_seconds)} left`
                  : indexing.current_batch?.overdue ? ' — taking longer than usual' : ''}
              </span>
            </>
          ) : (
            <>
              <CheckCircle2 size={15} className="text-green-600 shrink-0" />
              <span className="text-primary">Idle</span>
              <span className="text-secondary">· last indexed {formatAgo(lastIndexTime)}</span>
            </>
          )}
        </div>
        {/* A batch's tasks all finish at once, when it is saved, so progress
            within one is time spent against what recent batches took. */}
        {busy && rawBatch && (rawBatch.overdue || Number.isFinite(rawBatch.progress_percent)) && (
          <div className="mt-3 flex items-center gap-3">
            <div className="flex-1 h-2 rounded-full bg-muted overflow-hidden">
              <div
                className={`h-full rounded-full transition-all duration-500 ${rawBatch.overdue ? 'bg-amber-500 animate-pulse' : 'bg-accent'}`}
                style={{ width: `${rawBatch.overdue ? 100 : Math.max(2, Math.min(100, rawBatch.progress_percent))}%` }}
              />
            </div>
            {!rawBatch.overdue && (
              <span className="text-sm font-semibold tabular-nums text-primary shrink-0">
                {Math.floor(rawBatch.progress_percent)}%
              </span>
            )}
          </div>
        )}
        {busy && (queue.enqueued || 0) > 0 && (
          <p className="mt-2 text-xs text-secondary">
            {queue.enqueued.toLocaleString()} more task{queue.enqueued === 1 ? '' : 's'} waiting after this batch
          </p>
        )}
        </div>
      )}

      {/* Problems stay visible: they are the one thing here that needs action */}
      {harvesterDown && (
        <div className="flex items-start gap-2.5 rounded-lg p-3 mt-3 border border-red-500/40 text-red-500">
          <AlertTriangle size={16} className="shrink-0" />
          <p className="text-xs">
            The harvester isn&apos;t running, so queued archives won&apos;t start.
            {' '}
            <span className="text-secondary">
              {Number.isFinite(harvesterLastSeen)
                ? `Last seen ${formatDuration(harvesterLastSeen)} ago.`
                : 'It has not reported in yet.'}
              {' '}Check the harvester container on the host.
            </span>
          </p>
        </div>
      )}

      {heldForDisk && (
        <div className="flex items-start gap-2.5 rounded-lg p-3 mt-3 border border-amber-500/40 text-amber-500">
          <AlertTriangle size={16} className="shrink-0" />
          <p className="text-xs">
            Harvesting is paused: the disk is nearly full ({heldForDisk.free_gb} GB free, needs {heldForDisk.min_free_gb} GB).
            {' '}
            <span className="text-secondary">
              Queued archives resume once there is room. Freeing it is the index rebuild in
              {' '}<code className="text-[11px]">docs/runbooks/index-rebuild.md</code>.
            </span>
          </p>
        </div>
      )}

      {stallLevel && (
        <div
          className={`flex items-start gap-2.5 rounded-lg p-3 mt-3 border ${stallLevel === 'alert'
            ? 'border-red-500/40 text-red-500'
            : 'border-amber-500/40 text-amber-500'
            }`}
        >
          <AlertTriangle size={16} className="shrink-0" />
          <p className="text-xs">
            No progress for {formatDuration(stalled)}.
            {' '}
            <span className="text-secondary">
              If the disk is idle under Engine details, the harvest may have crashed.
            </span>
          </p>
        </div>
      )}

      {queue.failed > 0 && (
        <div className="mt-4">
          <button
            type="button"
            onClick={fetchFailedTasks}
            className="flex items-center gap-2 text-xs text-red-400 hover:text-red-300 transition-colors cursor-pointer font-medium"
          >
            <AlertTriangle size={13} className="shrink-0" />
            <span>
              {queue.failed.toLocaleString()} indexing task{queue.failed === 1 ? '' : 's'} failed — show details
            </span>
            {loadingFailedTasks && <Loader2 size={11} className="animate-spin ml-1" />}
          </button>

          {showFailedDetails && (
            <div className="mt-2.5 p-3 rounded-lg bg-red-950/20 border border-red-500/30 space-y-2 text-xs animate-in fade-in duration-150">
              <div className="flex items-center justify-between font-semibold text-red-400 text-[11px] uppercase tracking-wider">
                <span>Failed Indexing Tasks</span>
                <div className="flex items-center gap-3">
                  <span>Showing up to {failedTasks?.length || 0}</span>
                  <button
                    type="button"
                    onClick={handleClearFailedTasks}
                    disabled={clearingFailed}
                    className="px-2 py-0.5 rounded text-[10px] text-red-300 hover:text-red-100 bg-red-500/20 hover:bg-red-500/30 border border-red-500/40 transition-colors flex items-center gap-1 cursor-pointer font-medium"
                    title="Clear all failed task records from Meilisearch history"
                  >
                    {clearingFailed ? <Loader2 size={10} className="animate-spin" /> : <Trash2 size={10} />}
                    Clear History
                  </button>
                </div>
              </div>
              {failedTasks && failedTasks.length > 0 ? (
                <div className="space-y-2 max-h-56 overflow-y-auto pr-1">
                  {failedTasks.map((t) => (
                    <div key={t.uid} className="p-2 rounded bg-card/90 border border-red-500/20 text-xs space-y-1">
                      <div className="flex items-center justify-between text-secondary text-[11px]">
                        <span>Engine Task #{t.uid} ({t.index_uid || 'records'})</span>
                        {t.error_code && <span className="text-red-400 font-bold">{t.error_code}</span>}
                      </div>
                      <p className="text-primary text-xs leading-snug">{t.error_message || 'No detailed error message returned by engine.'}</p>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="text-secondary text-xs italic">No detailed error records returned from engine queue.</p>
              )}
            </div>
          )}
        </div>
      )}

      {/* 2. What happens next */}
      <details className="mt-5 group">
        <summary className="text-xs text-secondary hover:text-primary cursor-pointer select-none inline-flex items-center gap-1.5">
          <ChevronRight size={13} className="transition-transform group-open:rotate-90" />
          Queue
          <span className="text-secondary/70 group-open:hidden">· {upNext.length > 0 ? upNext.length : <em>empty</em>}</span>
        </summary>
        <div className="mt-3">
          {upNext.length > 0 ? (
            <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
            <ol className="flex flex-wrap gap-2">
              {upNext.map((code, idx) => {
                const label = code.includes('.')
                  ? `${getArchiveName(code.split('.')[0])} — ${kindName(code.split('.')[1])}`
                  : getArchiveName(code);
                return (
                  <li
                    key={code}
                    className="pl-2.5 pr-1 py-1 rounded-md bg-muted/50 border border-border text-xs text-primary flex items-center gap-1.5"
                  >
                    <span className="text-secondary/70 tabular-nums">{idx + 1}</span>
                    <span>{label}</span>
                    <button
                      type="button"
                      onClick={() => unqueue([code])}
                      aria-label={`Remove ${label} from the queue`}
                      title="Remove from the queue"
                      className="p-0.5 rounded text-secondary/70 hover:text-red-400 hover:bg-red-500/10 transition-colors cursor-pointer"
                    >
                      <X size={12} />
                    </button>
                  </li>
                );
              })}
            </ol>
            {upNext.length > 1 && (
              <button
                type="button"
                onClick={() => unqueue(upNext)}
                className="text-[11px] text-secondary hover:text-red-400 transition-colors cursor-pointer"
              >
                Clear all
              </button>
            )}
            </div>
          ) : (
            <p className="text-xs text-secondary italic">empty</p>
          )}
          {queueError && <p className="text-xs text-red-400 mt-2">{queueError}</p>}
        </div>
      </details>

      {/* 3. Engine internals, for diagnosing a slow or stuck run */}
      <details className="mt-5 group">
        <summary className="text-xs text-secondary hover:text-primary cursor-pointer select-none inline-flex items-center gap-1.5">
          <ChevronRight size={13} className="transition-transform group-open:rotate-90" />
          Engine details
        </summary>

        <dl className="mt-3 grid gap-x-6 gap-y-2 grid-cols-2 sm:grid-cols-4 text-xs">
          <div>
            <dt className="text-secondary/70" title="Records searchable right now. Re-harvesting rewrites records under the same ids, so this only climbs for genuinely new records.">Searchable</dt>
            <dd className="text-primary tabular-nums">{(indexing.documents ?? 0).toLocaleString()}</dd>
          </div>
          <div>
            <dt className="text-secondary/70" title="Submissions of up to 10,000 records in the search engine, being processed or waiting. A batch's tasks all finish together.">Engine tasks pending</dt>
            <dd className="text-primary tabular-nums">
              {pending.toLocaleString()}
              {(queue.enqueued || 0) > 0 && (
                <span className="text-secondary font-normal"> ({queue.enqueued.toLocaleString()} waiting)</span>
              )}
            </dd>
          </div>
          <div>
            <dt className="text-secondary/70">Harvest rate</dt>
            <dd className="text-primary tabular-nums">
              {job?.rows_per_second > 0 ? `${Math.round(job.rows_per_second).toLocaleString()} rows/s` : '—'}
            </dd>
          </div>
          <div>
            <dt className="text-secondary/70">Harvester</dt>
            <dd className="text-primary">
              {job?.waiting_for_queue ? 'waiting for the engine' : harvesting ? 'reading' : '—'}
            </dd>
          </div>
        </dl>

        {batch && (rawBatch || busy) && (
          <div className="mt-4 rounded-lg border border-border/60 bg-muted/30 p-3 text-xs">
            <div className="flex items-center justify-between gap-3 flex-wrap mb-2">
              <span className="text-primary font-medium">
                Engine batch {batch.uid}
                {batch.archive ? ` · ${getArchiveName(batch.archive)}` : ''}
              </span>
              <span className="text-secondary tabular-nums">
                {batch.documents?.toLocaleString()} records · {formatDuration(batch.elapsed_seconds)}
                {batch.eta_seconds != null && ` · about ${formatEstimate(batch.eta_seconds)} left`}
                {batch.overdue && ' · longer than usual'}
                {' · '}{(batch.virtual_progress_pct ?? batch.progress_percent ?? 0).toFixed(0)}%
              </span>
            </div>
            {batch.steps?.length > 0 && (
              <ul className="space-y-1">
                {batch.steps.map((s, i) => (
                  <li key={i} className="flex items-center justify-between">
                    <span className="flex items-center gap-2">
                      {s.status === 'done' ? (
                        <CheckCircle2 size={12} className="text-green-500 shrink-0" />
                      ) : s.status === 'active' ? (
                        <Loader2 size={12} className="animate-spin text-amber-500 shrink-0" />
                      ) : (
                        <span className="w-3 h-3 rounded-full border border-border/80 shrink-0 inline-block" />
                      )}
                      <span className={s.status === 'active' ? 'text-primary' : 'text-secondary'}>
                        {s.label || s.step || `Step ${i + 1}`}
                      </span>
                    </span>
                    <span className="tabular-nums font-mono text-[11px] text-secondary">{s.finished}/{s.total}</span>
                  </li>
                ))}
              </ul>
            )}
            {busy && batch.sub_step_details?.summary && (
              <p className="mt-2 pt-2 border-t border-border/50 text-secondary">
                {batch.sub_step_details.summary}
              </p>
            )}
          </div>
        )}
      </details>

      <IndexingHistory
        isOpen={showBatchesModal}
        onClose={() => setShowBatchesModal(false)}
        recentBatches={indexing.recent_batches}
        onOpenTelemetry={onOpenTelemetry}
      />

      {confirmCancelOpen && (
        <div className="fixed inset-0 z-[100] flex items-center justify-center p-4 bg-black/60 backdrop-blur-xs">
          <div role="dialog" aria-modal="true" aria-labelledby="cancel-title"
            className="bg-card border border-border rounded-xl p-5 max-w-md w-full shadow-2xl space-y-4">
            <div className="flex items-center gap-3">
              <AlertTriangle size={20} className="shrink-0 text-red-400" />
              <h3 id="cancel-title" className="text-sm font-bold text-primary">
                {hq.current ? `Cancel harvesting ${getArchiveName(String(hq.current).split('.')[0])}?` : 'Cancel indexing?'}
              </h3>
            </div>

            {hq.current && !hq.can_cancel ? (
              <p className="text-xs text-secondary leading-relaxed">
                The harvester running now predates clean cancelling, so it cannot be stopped from here
                without losing track of what it finished.
                {updatePending
                  ? ' Its update is waiting and applies when this archive is done; cancelling works from then on.'
                  : ' Update the harvester (pnpm deploy:harvester -- --when-idle) and cancelling works from then on.'}
              </p>
            ) : (
              <>
                <fieldset className="space-y-2">
                  <legend className="sr-only">When to cancel</legend>
                  {[
                    {
                      value: 'after_batch',
                      title: 'After the current batch',
                      eta: Number.isFinite(batchEta) && batchEta > 0 ? `about ${formatEstimate(batchEta)}` : null,
                      detail: rawBatch
                        ? `The engine finishes the batch it is working on${Number.isFinite(batchRecords) ? ` (${batchRecords.toLocaleString()} records)` : ''}, so that work is kept.`
                        : 'Nothing is being processed right now, so this stops straight away.',
                    },
                    {
                      value: 'now',
                      title: 'Immediately',
                      eta: null,
                      detail: rawBatch
                        ? `The batch in progress${Number.isFinite(batchRecords) ? ` (${batchRecords.toLocaleString()} records)` : ''} is dropped as well.`
                        : 'Stops straight away.',
                    },
                  ].map((option) => (
                    <label
                      key={option.value}
                      className={`flex items-start gap-3 rounded-lg border p-3 cursor-pointer transition-colors ${cancelMode === option.value ? 'border-red-500/50 bg-red-500/5' : 'border-border hover:bg-muted/40'}`}
                    >
                      <input
                        type="radio"
                        name="cancel-mode"
                        value={option.value}
                        checked={cancelMode === option.value}
                        onChange={() => setCancelMode(option.value)}
                        className="mt-0.5 accent-red-500"
                      />
                      <span className="min-w-0">
                        <span className="flex items-baseline justify-between gap-2">
                          <span className="text-xs font-semibold text-primary">{option.title}</span>
                          {option.eta && <span className="text-[11px] text-secondary tabular-nums shrink-0">{option.eta}</span>}
                        </span>
                        <span className="block text-[11px] text-secondary leading-relaxed mt-0.5">{option.detail}</span>
                      </span>
                    </label>
                  ))}
                </fieldset>

                {hq.current && upNext.length > 0 && (
                  <label className="flex items-center gap-2 text-xs text-primary cursor-pointer">
                    <input
                      type="checkbox"
                      checked={clearQueueToo}
                      onChange={(e) => setClearQueueToo(e.target.checked)}
                      className="accent-red-500"
                    />
                    Also clear the queue
                  </label>
                )}
              </>
            )}

            <div className="flex items-center justify-end gap-3 pt-1">
              <button
                type="button"
                onClick={() => setConfirmCancelOpen(false)}
                disabled={cancelling}
                className="px-3 py-1.5 text-xs text-secondary hover:text-primary transition-colors cursor-pointer"
              >
                {hq.current && !hq.can_cancel ? 'Close' : hq.current ? 'Keep harvesting' : 'Keep indexing'}
              </button>
              {!(hq.current && !hq.can_cancel) && (
                <button
                  type="button"
                  onClick={handleCancelIndexing}
                  disabled={cancelling}
                  className="px-3.5 py-1.5 text-xs font-semibold text-white bg-red-600 hover:bg-red-500 rounded-lg transition-colors cursor-pointer flex items-center gap-2"
                >
                  {cancelling && <Loader2 size={13} className="animate-spin" />}
                  {cancelling ? 'Cancelling…' : hq.current ? 'Cancel harvest' : 'Cancel indexing'}
                </button>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
};

export default IndexingProgress;
