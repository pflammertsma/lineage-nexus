import React, { useEffect, useState } from 'react';
import { ARCHIVE_API_BASE_URL } from '../config';

// Public-facing names for the register types. The admin panel's labels are
// terse codes for someone who already knows the exports; these are for a
// visitor who doesn't.
const KIND_NAMES = {
  bev: 'Population registers',
  bsg: 'Births',
  bsh: 'Marriages',
  bso: 'Deaths',
  dtb_d: 'Baptisms',
  dtb_t: 'Church marriages',
  dtb_b: 'Burials',
  not: 'Notarial deeds',
};

const ARCHIVES_SHOWN = 8;

// "34.4 million" — three significant figures. Exact counts move by the
// thousands every hour while the harvest runs, so precision past that is noise.
const headline = new Intl.NumberFormat('en', {
  notation: 'compact', compactDisplay: 'long', maximumSignificantDigits: 3,
});
const short = new Intl.NumberFormat('en', {
  notation: 'compact', compactDisplay: 'short', maximumSignificantDigits: 3,
});
const exact = new Intl.NumberFormat('en');

function BarList({ title, rows, footer }) {
  const max = Math.max(...rows.map((r) => r.records), 1);
  return (
    // min-w-0 here and on the label: a grid or flex item defaults to
    // min-width:auto, which counts a truncated name at its full unwrapped
    // width, so "Brabants Historisch Informatie Centrum" pushed the card 40px
    // past a phone's edge instead of truncating.
    <div className="card text-left min-w-0">
      <h3 className="text-[10px] font-bold uppercase tracking-widest text-secondary mb-5">{title}</h3>
      <ul className="space-y-3.5">
        {rows.map((r) => (
          <li key={r.key} title={`${exact.format(r.records)} records`}>
            <div className="flex items-baseline justify-between gap-4 text-sm">
              <span className="text-primary truncate min-w-0">{r.label}</span>
              <span className="tabular-nums text-secondary shrink-0">{short.format(r.records)}</span>
            </div>
            <div className="mt-1.5 h-1.5 rounded-full bg-muted overflow-hidden">
              <div
                className="h-full rounded-full bg-accent"
                style={{ width: `${Math.max(1, (r.records / max) * 100)}%` }}
              />
            </div>
          </li>
        ))}
      </ul>
      {footer && <p className="text-xs text-secondary mt-5">{footer}</p>}
    </div>
  );
}

/**
 * How much of the Dutch archival record is indexed, for visitors.
 *
 * Renders nothing until the figures arrive, and nothing at all if the archive
 * API is unconfigured or unreachable — an absent section is better than a
 * broken one on the first page anyone sees.
 */
const CorpusStats = () => {
  const [stats, setStats] = useState(null);

  useEffect(() => {
    if (!ARCHIVE_API_BASE_URL) return undefined;
    const controller = new AbortController();
    fetch(`${ARCHIVE_API_BASE_URL}/api/v1/stats`, { signal: controller.signal })
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (data?.status === 'success' && data.total_records > 0) setStats(data);
      })
      .catch(() => {});
    return () => controller.abort();
  }, []);

  if (!stats) return null;

  const kinds = stats.by_kind
    .filter((k) => k.records > 0)
    .map((k) => ({ key: k.kind, label: KIND_NAMES[k.kind] || k.kind, records: k.records }));
  const archives = stats.by_archive
    .slice(0, ARCHIVES_SHOWN)
    .map((a) => ({ key: a.archive, label: a.name, records: a.records }));
  const more = stats.archive_count - archives.length;

  return (
    <section className="py-24 divider">
      <div className="container">
        <div className="text-center mb-12">
          <p className="font-serif text-[40px] sm:text-[56px] font-semibold tracking-tight leading-none">
            {headline.format(stats.total_records)}
          </p>
          <p className="text-secondary mt-3">
            historical records indexed so far, from {stats.archive_count} Dutch{' '}
            {stats.archive_count === 1 ? 'archive' : 'archives'}
          </p>
        </div>
        <div className="grid md:grid-cols-2 gap-8">
          <BarList title="By record type" rows={kinds} />
          <BarList
            title="Largest archives"
            rows={archives}
            footer={more > 0 ? `and ${more} more ${more === 1 ? 'archive' : 'archives'}` : null}
          />
        </div>
      </div>
    </section>
  );
};

export default CorpusStats;
