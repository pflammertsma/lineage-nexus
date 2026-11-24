import React, { useState } from 'react';
import { Layers, Loader2, AlertTriangle, CheckCircle2, XCircle, Trash2, History, ChevronRight, X } from 'lucide-react';
import { getArchiveName, ADMIN_API_BASE_URL } from '../config';
import { kindName } from '../corpusColors';
import { formatDuration, formatAgo } from '../utils/formatters';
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

  const handleCancelIndexing = async () => {
    setCancelling(true);
    setCancelFeedback(null);
    try {
      const token = getIdToken ? await getIdToken() : null;
      const res = await fetch(`${ADMIN_API_BASE_URL}/api/v1/admin/indexing/cancel`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
      });
      const data = await res.json();
      if (data.status === 'success') {
        setCancelFeedback({ type: 'success', text: 'All active and queued indexing tasks cancelled.' });
        if (onRefresh) onRefresh();
      } else {
        setCancelFeedback({ type: 'error', text: data.error_message || 'Failed to cancel tasks.' });
      }
    } catch (err) {
      setCancelFeedback({ type: 'error', text: err.message || 'Network error submitting cancellation.' });
    } finally {
      setCancelling(false);
      setConfirmCancelOpen(false);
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

      <div className="flex items-center justify-between gap-3 mb-5 flex-wrap">
        <div className="flex items-center gap-2">
          <Layers size={14} className="text-secondary" />
          <span className="text-[10px] font-bold uppercase tracking-widest text-secondary">
            Indexing
          </span>
        </div>
        <div className="flex items-center gap-2 flex-wrap">
          {busy && (
            <Button
              onClick={() => setConfirmCancelOpen(true)}
              variant="danger"
              icon={XCircle}
              title="Stop the current harvest and everything queued in the search engine"
            >
              Cancel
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
                  ? `~${formatDuration(etaSeconds)}`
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
        </div>
      ) : (
        <div className="flex items-center gap-2.5 text-sm">
          {busy ? (
            <>
              <Loader2 size={15} className="animate-spin text-accent shrink-0" />
              <span className="text-primary">
                Search engine is indexing
                {Number.isFinite(indexing.eta_seconds) && indexing.eta_seconds > 0
                  ? ` — about ${formatDuration(indexing.eta_seconds)} left`
                  : ''}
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
      )}

      {/* 2. What happens next */}
      <div className="mt-6 pt-4 border-t border-border/60">
        <div className="flex items-center justify-between mb-2">
          <p className="text-[10px] uppercase tracking-widest text-secondary/70">Up next</p>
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
        {upNext.length > 0 ? (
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
        ) : (
          <p className="text-xs text-secondary">
            Nothing queued{harvesting ? ' — the queue is done after this archive' : ''}.
          </p>
        )}
        {queueError && <p className="text-xs text-red-400 mt-2">{queueError}</p>}
        {updatePending && (
          <p className="text-xs text-secondary mt-2 flex items-center gap-1.5">
            <Loader2 size={12} className="animate-spin shrink-0" />
            {harvesting
              ? 'A harvester update is waiting: it applies when this archive is done, before the next one starts.'
              : 'A harvester update is being applied; queued archives start right after.'}
          </p>
        )}
      </div>

      {/* Problems stay visible: they are the one thing here that needs action */}
      {harvesterDown && (
        <div className="flex items-start gap-2.5 rounded-lg p-3 mt-4 border border-red-500/40 text-red-500">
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
        <div className="flex items-start gap-2.5 rounded-lg p-3 mt-4 border border-amber-500/40 text-amber-500">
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
          className={`flex items-start gap-2.5 rounded-lg p-3 mt-4 border ${stallLevel === 'alert'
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
            <dt className="text-secondary/70" title="Submissions of up to 10,000 records waiting in the search engine. Capped by backpressure, so this is work in flight, not work remaining.">Engine tasks queued</dt>
            <dd className="text-primary tabular-nums">{pending.toLocaleString()}</dd>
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
                {batch.eta_seconds != null && ` · ~${formatDuration(batch.eta_seconds)} left`}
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
          <div className="bg-card border border-border rounded-xl p-5 max-w-md w-full shadow-2xl space-y-4">
            <div className="flex items-center gap-3 text-red-400">
              <AlertTriangle size={20} className="shrink-0 text-red-400" />
              <h3 className="text-sm font-bold text-primary">Cancel Active Indexing?</h3>
            </div>
            <p className="text-xs text-secondary leading-relaxed">
              Are you sure you want to cancel all enqueued and currently processing tasks in Meilisearch?
              Active batch processing will be aborted by the engine.
            </p>
            <div className="flex items-center justify-end gap-3 pt-2">
              <button
                type="button"
                onClick={() => setConfirmCancelOpen(false)}
                disabled={cancelling}
                className="px-3 py-1.5 text-xs text-secondary hover:text-primary transition-colors cursor-pointer"
              >
                Keep Indexing
              </button>
              <button
                type="button"
                onClick={handleCancelIndexing}
                disabled={cancelling}
                className="px-3.5 py-1.5 text-xs font-semibold text-white bg-red-600 hover:bg-red-500 rounded-lg transition-colors cursor-pointer flex items-center gap-2"
              >
                {cancelling && <Loader2 size={13} className="animate-spin" />}
                {cancelling ? 'Cancelling...' : 'Yes, cancel indexing'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};

export default IndexingProgress;
