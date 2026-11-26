import React from 'react';
import { HardDrive, Loader2, CheckCircle2, Circle, AlertTriangle } from 'lucide-react';
import { formatDuration, formatEstimate } from '../utils/formatters';

const gb = (bytes) => (Number.isFinite(bytes) ? `${(bytes / 1e9).toFixed(1)} GB` : null);

// The index rebuild on a temporary disk (docs/runbooks/index-rebuild.md), as
// ops/rebuild/report.py on the server describes it. Shown only while that disk
// exists.
export const RebuildStatus = ({ rebuild }) => {
  if (!rebuild || !Array.isArray(rebuild.steps)) return null;
  const { progress, disk } = rebuild;
  const percent = Number.isFinite(progress?.percent) ? progress.percent : null;
  const waiting = rebuild.waiting_for;
  const done = progress?.done_bytes != null
    ? `${gb(progress.done_bytes)}${progress.total_bytes ? ` of ${gb(progress.total_bytes)}` : ''}`
    : progress?.done_records != null
      ? `${progress.done_records.toLocaleString()} of ${(progress.total_records || 0).toLocaleString()} records`
      : null;
  const rate = Number.isFinite(progress?.bytes_per_second) ? `${Math.round(progress.bytes_per_second / 1e6)} MB/s` : null;

  return (
    <div className="rounded-lg border border-border p-4 mb-5">
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <div className="flex items-center gap-2 text-[10px] uppercase tracking-widest text-secondary/70">
          <HardDrive size={13} />
          Index rebuild
        </div>
        {disk && (
          <p className="text-xs text-secondary tabular-nums">
            Temporary disk {disk.size_gb} GB · in use {formatDuration(rebuild.updated - disk.attached_at)} · ${disk.cost_usd.toFixed(2)} so far (${disk.usd_per_day.toFixed(2)} a day)
          </p>
        )}
      </div>

      <div className={`flex items-center gap-2.5 text-sm mt-3 ${waiting ? 'text-amber-500' : 'text-primary'}`}>
        {waiting
          ? <AlertTriangle size={15} className="shrink-0" />
          : <Loader2 size={15} className="animate-spin text-accent shrink-0" />}
        <span>
          {rebuild.headline}
          {Number.isFinite(progress?.eta_seconds) && progress.eta_seconds > 0
            ? ` — about ${formatEstimate(progress.eta_seconds)} left`
            : ''}
        </span>
      </div>

      {percent != null && (
        <div className="mt-3 flex items-center gap-3">
          <div className="flex-1 h-2 rounded-full bg-muted overflow-hidden">
            <div className="h-full rounded-full bg-accent transition-all duration-500" style={{ width: `${Math.max(2, percent)}%` }} />
          </div>
          <span className="text-sm font-semibold tabular-nums text-primary shrink-0">{Math.floor(percent)}%</span>
        </div>
      )}
      {(done || rate) && (
        <p className="mt-2 text-xs text-secondary tabular-nums">{[done, rate].filter(Boolean).join(' · ')}</p>
      )}

      <ol className="mt-4 space-y-1.5">
        {rebuild.steps.map((step) => (
          <li key={step.key} className="flex items-center gap-2.5 text-xs">
            {step.state === 'done'
              ? <CheckCircle2 size={14} className="text-green-600 shrink-0" />
              : step.state === 'active'
                ? <Loader2 size={14} className={`shrink-0 text-accent ${waiting ? '' : 'animate-spin'}`} />
                : <Circle size={14} className="text-secondary/40 shrink-0" />}
            <span className={step.state === 'pending' ? 'text-secondary' : 'text-primary'}>{step.label}</span>
            {step.detail && <span className="text-secondary tabular-nums">· {step.detail}</span>}
          </li>
        ))}
      </ol>

      <p className="mt-3 text-xs text-secondary tabular-nums">
        {[
          gb(rebuild.live_index_bytes) && `Index in production ${gb(rebuild.live_index_bytes)}`,
          gb(rebuild.main_disk_free_bytes) && `main disk ${gb(rebuild.main_disk_free_bytes)} free`,
          gb(disk?.free_bytes) && `temporary disk ${gb(disk.free_bytes)} free`,
          rebuild.stale && 'not updated for a while',
        ].filter(Boolean).join(' · ')}
      </p>
    </div>
  );
};

export default RebuildStatus;
