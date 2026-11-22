import React, { useEffect, useState } from 'react';
import { ChevronDown, PieChart } from 'lucide-react';
import { ARCHIVE_API_BASE_URL, HOME_STATS_SNAPSHOT_STORAGE } from '../config';
import { getArchiveColor, getKindColor } from '../corpusColors';
import CorpusGrowthChart from './CorpusGrowthChart';
import DonutChart from './DonutChart';

// Public-facing names for the register types. The admin panel leads with the
// export codes for someone who already knows them; a visitor gets a name, and
// the longer description on hover.
const KINDS = {
  bev: ['Population registers', 'Households and residents, as recorded by each municipality'],
  bsg: ['Births', 'Civil birth registers, 1811 onwards'],
  bsh: ['Marriages', 'Civil marriage registers, 1811 onwards'],
  bso: ['Deaths', 'Civil death registers, 1811 onwards'],
  dtb_d: ['Baptisms', 'Church baptism registers, mostly before 1811'],
  dtb_t: ['Church marriages', 'Church marriage registers, mostly before 1811'],
  dtb_b: ['Burials', 'Church burial registers, mostly before 1811'],
  not: ['Notarial deeds', 'Wills, estates and contracts'],
};

const ARCHIVES_COLLAPSED = 10;

// The growth series is the all-time daily tier; the chart has no range picker.
const GROWTH_ALL = 5256000;

const usable = (data) => data?.status === 'success' && data.total_records > 0;

/**
 * The stats response, as early as it can be had: index.html starts the request
 * in the document head (see earlyStatsRequest in vite.config.js), so it runs
 * alongside the bundle download rather than after it. Taken once; a remount or
 * a visit via client-side navigation fetches afresh.
 */
let inFlight = null;
function loadStats() {
  // Shared while in flight, so a remount before it settles (StrictMode runs
  // every effect twice in development) doesn't send a second request.
  if (!inFlight) {
    const early = window.__lineageStats;
    window.__lineageStats = undefined;
    inFlight = (early || fetch(`${ARCHIVE_API_BASE_URL}/api/v1/stats`).then((res) => (res.ok ? res.json() : null)))
      .finally(() => { inFlight = null; });
  }
  return inFlight;
}

// The previous visit's figures, so a returning visitor sees the section in the
// first render instead of after a round trip. Fresh figures replace them as
// soon as they arrive; at most they are one visit old.
function readSnapshot() {
  try {
    const data = JSON.parse(localStorage.getItem(HOME_STATS_SNAPSHOT_STORAGE));
    return usable(data) ? data : null;
  } catch {
    return null;
  }
}

function writeSnapshot(data) {
  try {
    localStorage.setItem(HOME_STATS_SNAPSHOT_STORAGE, JSON.stringify(data));
  } catch {
    // Storage full or blocked: the next visit simply waits for the network.
  }
}

// "34.6 million" — three significant figures. Exact counts move by the
// thousands every hour while the harvest runs, so precision past that is noise
// in a headline. The lists below keep exact counts, as the admin panel does.
const headline = new Intl.NumberFormat('en', {
  notation: 'compact', compactDisplay: 'long', maximumSignificantDigits: 3,
});

function BarRow({ label, records, max, color, description }) {
  return (
    <li className="text-sm" title={description}>
      <div className="flex justify-between gap-3 mb-1.5">
        <div className="flex items-center gap-2 min-w-0">
          <span className="w-2 h-2 rounded-full shrink-0" style={{ background: color }} />
          <span className="text-primary truncate min-w-0">{label}</span>
        </div>
        <span className="text-secondary font-mono text-xs tabular-nums shrink-0">
          {records.toLocaleString('en')}
        </span>
      </div>
      <div aria-hidden="true" className="h-1.5 rounded-full bg-muted overflow-hidden">
        <div
          className="h-full rounded-full transition-all duration-300"
          style={{ width: `${Math.max(0.5, (records / max) * 100)}%`, background: color }}
        />
      </div>
    </li>
  );
}

function BreakdownCard({ title, donutTitle, rows, total, children }) {
  return (
    // min-w-0: a grid item defaults to min-width:auto, which counts a
    // truncated name at its full unwrapped width and pushes the card past a
    // phone's edge instead of truncating.
    <div className="card text-left min-w-0">
      <div className="flex items-center gap-2 mb-5">
        <PieChart size={14} className="text-secondary shrink-0" />
        <h3 className="text-[10px] font-bold uppercase tracking-widest text-secondary">{title}</h3>
      </div>
      <DonutChart
        data={rows.map((r) => ({ key: r.key, label: r.label, value: r.records, color: r.color }))}
        totalValue={total}
        title={donutTitle}
        className="mb-8"
      />
      {children}
    </div>
  );
}

/**
 * How much of the Dutch archival record is indexed, for visitors.
 *
 * Renders nothing until figures are available — from the last visit or the
 * network — and nothing at all if the archive API is unconfigured or
 * unreachable: an absent section is better than a broken one on the first page
 * anyone sees.
 */
const CorpusStats = () => {
  const [stats, setStats] = useState(() => (ARCHIVE_API_BASE_URL ? readSnapshot() : null));
  const [showAllArchives, setShowAllArchives] = useState(false);

  useEffect(() => {
    if (!ARCHIVE_API_BASE_URL) return undefined;
    let cancelled = false;
    loadStats()
      .then((data) => {
        if (cancelled || !usable(data)) return;
        setStats(data);
        writeSnapshot(data);
      })
      .catch(() => {});
    return () => { cancelled = true; };
  }, []);

  if (!stats) return null;

  const kinds = stats.by_kind
    .filter((k) => k.records > 0)
    .map((k, i) => ({
      key: k.kind,
      label: KINDS[k.kind]?.[0] || k.kind,
      description: KINDS[k.kind]?.[1],
      records: k.records,
      color: getKindColor(k.kind, i),
    }));
  // Colors come from each archive's place in the full ranking, matching the
  // admin panel, so expanding the list never repaints the rows above.
  const archives = stats.by_archive.map((a, i) => ({
    key: a.archive,
    label: a.name,
    description: a.name,
    records: a.records,
    color: getArchiveColor(i),
  }));
  const kindTotal = kinds.reduce((sum, k) => sum + k.records, 0);
  const archiveTotal = archives.reduce((sum, a) => sum + a.records, 0);
  const visibleArchives = showAllArchives ? archives : archives.slice(0, ARCHIVES_COLLAPSED);
  const hidden = archives.length - ARCHIVES_COLLAPSED;

  const headlineBlock = (
    <div className="text-center pt-6 pb-8">
      <p className="font-serif text-[40px] sm:text-[56px] font-semibold tracking-tight leading-none">
        {headline.format(stats.total_records)}
      </p>
      <p className="text-secondary mt-3">
        {/* Not "Dutch archives": Gent, Aalst and Lommel are Flemish. */}
        historical records indexed so far, from {stats.archive_count}{' '}
        {stats.archive_count === 1 ? 'archive' : 'archives'} in the Netherlands and Flanders
      </p>
    </div>
  );

  return (
    <section className="py-24 divider">
      <div className="container">
        {/* The headline sits in the chart's own card, in place of the admin
            toolbar: the line underneath is what the number is made of. */}
        <div className="mb-8 text-left">
          {stats.growth?.length > 1 ? (
            <CorpusGrowthChart
              points={stats.growth}
              height={220}
              rangeMinutes={GROWTH_ALL}
              ranges={[{ minutes: GROWTH_ALL, label: 'All', fit: true }]}
              defaultFilter="stacked-kinds"
              header={headlineBlock}
            />
          ) : (
            <div className="bg-card border border-border rounded-lg p-5">{headlineBlock}</div>
          )}
        </div>

        <div className="grid gap-8 lg:grid-cols-2 items-start">
          <BreakdownCard title="Records by type" donutTitle="Record types" rows={kinds} total={kindTotal}>
            <ul className="space-y-3">
              {kinds.map((k) => (
                <BarRow key={k.key} {...k} max={kinds[0].records} />
              ))}
            </ul>
          </BreakdownCard>

          <BreakdownCard title="Records by archive" donutTitle="Archives" rows={archives} total={archiveTotal}>
            <ul className="space-y-3">
              {visibleArchives.map((a) => (
                <BarRow key={a.key} {...a} max={archives[0].records} />
              ))}
            </ul>
            {hidden > 0 && (
              <button
                type="button"
                onClick={() => setShowAllArchives((v) => !v)}
                aria-expanded={showAllArchives}
                className="mt-5 inline-flex items-center gap-1.5 text-xs font-semibold text-accent hover:underline"
              >
                {showAllArchives ? 'Show top 10' : `View ${hidden} more ${hidden === 1 ? 'archive' : 'archives'}`}
                <ChevronDown
                  size={14}
                  className={`transition-transform ${showAllArchives ? 'rotate-180' : ''}`}
                />
              </button>
            )}
          </BreakdownCard>
        </div>
      </div>
    </section>
  );
};

export default CorpusStats;
