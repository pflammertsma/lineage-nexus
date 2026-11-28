import React, { useEffect, useMemo, useRef, useState } from 'react';
import { X } from 'lucide-react';

const MAX_POINTS = 360;

function downsample(values, target) {
  if (values.length <= target) return values;
  const size = values.length / target;
  const out = [];
  for (let i = 0; i < target; i++) {
    const slice = values.slice(
      Math.floor(i * size),
      Math.max(Math.floor((i + 1) * size), Math.floor(i * size) + 1)
    );
    if (!slice.length) continue;
    out.push({
      t: slice[Math.floor(slice.length / 2)].t,
      v: slice.reduce((a, b) => a + b.v, 0) / slice.length,
      item: slice[Math.floor(slice.length / 2)].item,
    });
  }
  return out;
}

/**
 * Fritsch-Carlson Monotone Cubic Hermite Interpolation.
 * Guarantees zero undershoot/overshoot dips on sharp steps.
 */
// Pure helper shared with other components, co-located with the chart that
// defines its behaviour. The rule below only governs hot-reload granularity.
// eslint-disable-next-line react-refresh/only-export-components
export function smoothPath(pts, top, bottom) {
  const n = pts.length;
  if (n < 2) return '';
  const clamp = (y) => Math.max(top, Math.min(bottom, y));

  if (n === 2) {
    return `M${pts[0].x.toFixed(1)},${clamp(pts[0].y).toFixed(1)}L${pts[1].x.toFixed(1)},${clamp(pts[1].y).toFixed(1)}`;
  }

  const dxs = new Float64Array(n - 1);
  const dys = new Float64Array(n - 1);
  const secants = new Float64Array(n - 1);

  for (let i = 0; i < n - 1; i++) {
    dxs[i] = pts[i + 1].x - pts[i].x;
    dys[i] = clamp(pts[i + 1].y) - clamp(pts[i].y);
    secants[i] = dxs[i] !== 0 ? dys[i] / dxs[i] : 0;
  }

  const ms = new Float64Array(n);
  ms[0] = secants[0];
  for (let i = 1; i < n - 1; i++) {
    if (secants[i - 1] * secants[i] <= 0) {
      ms[i] = 0;
    } else {
      ms[i] = (secants[i - 1] + secants[i]) / 2;
    }
  }
  ms[n - 1] = secants[n - 2];

  for (let i = 0; i < n - 1; i++) {
    if (secants[i] === 0) {
      ms[i] = 0;
      ms[i + 1] = 0;
    } else {
      const alpha = ms[i] / secants[i];
      const beta = ms[i + 1] / secants[i];
      const dist2 = alpha * alpha + beta * beta;
      if (dist2 > 9) {
        const tau = 3 / Math.sqrt(dist2);
        ms[i] = tau * alpha * secants[i];
        ms[i + 1] = tau * beta * secants[i];
      }
    }
  }

  let d = `M${pts[0].x.toFixed(1)},${clamp(pts[0].y).toFixed(1)}`;
  for (let i = 0; i < n - 1; i++) {
    const dx = dxs[i];
    const c1x = pts[i].x + dx / 3;
    const c1y = clamp(pts[i].y + ms[i] * (dx / 3));
    const c2x = pts[i + 1].x - dx / 3;
    const c2y = clamp(pts[i + 1].y - ms[i + 1] * (dx / 3));
    const px = pts[i + 1].x;
    const py = clamp(pts[i + 1].y);
    d += `C${c1x.toFixed(1)},${c1y.toFixed(1)} ${c2x.toFixed(1)},${c2y.toFixed(1)} ${px.toFixed(1)},${py.toFixed(1)}`;
  }
  return d;
}

const DEFAULT_RANGES = [
  { minutes: 60, label: '1h' },
  { minutes: 360, label: '6h' },
  { minutes: 1440, label: '24h' },
  { minutes: 43200, label: '30d' },
];

/**
 * Shared SVG Time-Series Chart Component.
 * Supports standard multi-line and stacked area chart modes with smooth monotone curves.
 */
// A hover lists at most this many series, largest first; a click shows them all.
const HOVER_SERIES = 8;

const SmoothLineChart = ({
  icon: Icon,
  title,
  points = [],
  series = [],
  stacked = false,
  autoScaleY = false,
  maxY = 100,
  height = 200,
  rangeMinutes = 360,
  ranges = DEFAULT_RANGES,
  onRangeChange,
  controls = null,
  summaryValue = null,
  emptyMessage = 'Collecting samples…',
  header,
}) => {
  const [hoverIndex, setHoverIndex] = useState(null);
  // A click keeps the overlay open at that point, with every series in a
  // scrollable list; only for charts with more series than a hover shows.
  // Pinned by timestamp, not index, so a refresh that adds samples keeps it
  // on the same moment (and open).
  const [pinnedT, setPinnedT] = useState(null);
  // The series whose list row is under the pointer: its band is highlighted.
  const [highlight, setHighlight] = useState(null);
  const containerRef = useRef(null);
  const manySeries = series.length > HOVER_SERIES;
  const unpin = () => { setPinnedT(null); setHighlight(null); };

  useEffect(() => {
    if (pinnedT === null) return undefined;
    const onKey = (e) => { if (e.key === 'Escape') unpin(); };
    const onDown = (e) => {
      if (containerRef.current && !containerRef.current.contains(e.target)) unpin();
    };
    document.addEventListener('keydown', onKey);
    document.addEventListener('mousedown', onDown);
    return () => {
      document.removeEventListener('keydown', onKey);
      document.removeEventListener('mousedown', onDown);
    };
  }, [pinnedT]);

  const fitToData = Boolean(ranges.find((r) => r.minutes === rangeMinutes)?.fit);

  const W = 1000;
  const PAD_TOP = 10;
  const PAD_BOTTOM = 10;

  const chart = useMemo(() => {
    if (!points || points.length < 2 || !series.length) return null;

    const t1 = points[points.length - 1].t;
    // A fixed window is a *minimum* span: six hours of sparse data should look
    // sparse. A `fit` range ("All") has no window of its own — it starts at the
    // first sample, otherwise a few days of history is squeezed into the last
    // sliver of a ten-year axis.
    const reqSpan = rangeMinutes && !fitToData ? rangeMinutes * 60 : 0;
    const t0 = reqSpan ? Math.min(points[0].t, t1 - reqSpan) : points[0].t;
    const span = Math.max(1, t1 - t0);

    const x = (t) => ((t - t0) / span) * W;

    if (stacked) {
      // Calculate cumulative totals per point for stacked area layers
      const stackedPoints = points.map((p) => {
        let acc = 0;
        const cum = {};
        series.forEach((s) => {
          const val = typeof p[s.field] === 'number' ? p[s.field] : 0;
          acc += val;
          cum[s.field] = acc;
        });
        return { ...p, _cum: cum, _total: acc };
      });

      const maxVRaw = Math.max(...stackedPoints.map((p) => p._total), 1);
      const pad = maxVRaw * 0.05;
      const minV = 0;
      const maxV = maxVRaw + pad;

      const y = (v) =>
        height - PAD_BOTTOM - ((Math.max(minV, Math.min(maxV, v)) - minV) / (maxV - minV || 1)) * (height - PAD_TOP - PAD_BOTTOM);

      const processedSeries = series.map((s, sIdx) => {
        const rawTop = stackedPoints.map((p) => ({ t: p.t, v: p._cum[s.field] }));
        const rawBot =
          sIdx > 0
            ? stackedPoints.map((p) => ({ t: p.t, v: p._cum[series[sIdx - 1].field] }))
            : stackedPoints.map((p) => ({ t: p.t, v: 0 }));

        const sampledTop = downsample(rawTop, MAX_POINTS);
        const sampledBot = downsample(rawBot, MAX_POINTS);

        const ptsTop = sampledTop.map((p) => ({ x: x(p.t), y: y(p.v) }));
        const ptsBot = sampledBot.map((p) => ({ x: x(p.t), y: y(p.v) }));

        const topLine = smoothPath(ptsTop, PAD_TOP, height - PAD_BOTTOM);
        const botLine = sIdx > 0 ? smoothPath([...ptsBot].reverse(), PAD_TOP, height - PAD_BOTTOM) : null;

        const startX = ptsTop[0]?.x ?? 0;
        const endX = ptsTop[ptsTop.length - 1]?.x ?? W;

        const area = botLine
          ? `${topLine} ${botLine.replace(/^M/, 'L')} Z`
          : `${topLine} L${endX},${height - PAD_BOTTOM} L${startX},${height - PAD_BOTTOM} Z`;

        return {
          ...s,
          line: topLine,
          area,
          last: points[points.length - 1]?.[s.field] ?? 0,
        };
      });

      return { points: stackedPoints, processedSeries, x, minV, maxV, t0, t1 };
    }

    // Standard unstacked line chart mode
    let minV = 0;
    let maxV = maxY;

    if (autoScaleY) {
      let allValues = [];
      series.forEach((s) => {
        points.forEach((p) => {
          const val = typeof p[s.field] === 'number' ? p[s.field] : null;
          if (val !== null) allValues.push(val);
        });
      });
      if (allValues.length > 0) {
        minV = Math.min(...allValues);
        maxV = Math.max(...allValues);
        if (minV === maxV) {
          minV = Math.max(0, minV - 100);
          maxV = maxV + 100;
        } else {
          const pad = (maxV - minV) * 0.08;
          minV = Math.max(0, minV - pad);
          maxV = maxV + pad;
        }
      }
    }

    const y = (v) =>
      height - PAD_BOTTOM - ((Math.max(minV, Math.min(maxV, v)) - minV) / (maxV - minV || 1)) * (height - PAD_TOP - PAD_BOTTOM);

    const processedSeries = series.map((s) => {
      const raw = points
        .map((p) => ({ t: p.t, v: typeof p[s.field] === 'number' ? p[s.field] : null }))
        .filter((p) => p.v !== null);
      const sampled = downsample(raw, MAX_POINTS);
      const pts = sampled.map((p) => ({ x: x(p.t), y: y(p.v) }));
      const topLine = smoothPath(pts, PAD_TOP, height - PAD_BOTTOM);
      const startX = pts[0]?.x ?? 0;
      const endX = pts[pts.length - 1]?.x ?? W;
      const area = topLine
        ? `${topLine} L${endX},${height - PAD_BOTTOM} L${startX},${height - PAD_BOTTOM} Z`
        : '';
      return {
        ...s,
        line: topLine,
        area,
        last: raw[raw.length - 1]?.v ?? 0,
      };
    });

    return { points, processedSeries, x, minV, maxV, t0, t1 };
  }, [points, series, stacked, autoScaleY, maxY, height, rangeMinutes, fitToData]);

  // `header` replaces the toolbar entirely — the homepage shows a headline
  // there instead of the admin's selector, summary and range buttons.
  const toolbar = header ?? (
    <div className="flex items-center justify-between gap-4 flex-wrap mb-4">
      <div className="flex items-center gap-3 flex-wrap">
        <div className="flex items-center gap-2">
          {Icon && <Icon size={14} className="text-secondary shrink-0" />}
          <span className="text-[10px] font-bold uppercase tracking-widest text-secondary">
            {title}
          </span>
        </div>
        {controls}
      </div>

      <div className="flex items-center gap-4">
        {summaryValue}
        <div className="flex rounded-md border border-border overflow-hidden">
          {ranges.map((r) => (
            <button
              key={r.minutes}
              type="button"
              onClick={() => onRangeChange?.(r.minutes)}
              aria-pressed={rangeMinutes === r.minutes}
              className={`px-2 py-0.5 text-[10px] transition-colors cursor-pointer ${rangeMinutes === r.minutes
                ? 'bg-accent text-on-accent'
                : 'text-secondary hover:text-primary'
                }`}
            >
              {r.label}
            </button>
          ))}
        </div>
      </div>
    </div>
  );

  if (!chart) {
    return (
      <div className="bg-card border border-border rounded-lg p-5">
        {toolbar}

        <div className="flex items-center justify-center text-xs text-secondary" style={{ height }}>
          {emptyMessage}
        </div>
      </div>
    );
  }

  const { processedSeries, x, t0, t1 } = chart;
  const pinned = pinnedT === null ? null : points.find((p) => p.t === pinnedT) ?? null;
  const lit = pinned ? highlight : null;
  const dim = (field) => (lit && lit !== field ? 0.15 : 1);
  const hovered = pinned ?? (hoverIndex === null ? null : points[hoverIndex]);

  const indexAt = (clientX, element) => {
    const box = element.getBoundingClientRect();
    const ratio = Math.max(0, Math.min(1, (clientX - box.left) / box.width));
    const targetT = t0 + ratio * (t1 - t0);

    let bestIdx = 0;
    let minDiff = Infinity;
    for (let i = 0; i < points.length; i++) {
      const diff = Math.abs(points[i].t - targetT);
      if (diff < minDiff) {
        minDiff = diff;
        bestIdx = i;
      }
    }
    return bestIdx;
  };
  const pick = (clientX, element) => {
    if (!points.length) return;
    setHoverIndex(indexAt(clientX, element));
  };
  const pin = (e) => {
    if (!manySeries || !points.length) return;
    setPinnedT(points[indexAt(e.clientX, e.currentTarget)].t);
    setHighlight(null);
  };

  // With many series: largest first, and a hover shows only the top ones.
  const rows = (() => {
    if (!hovered) return [];
    const all = processedSeries.map((s) => ({ s, val: hovered[s.field] }));
    if (!manySeries) return all;
    return all.sort((a, b) => (Number(b.val) || 0) - (Number(a.val) || 0));
  })();
  const shown = pinned || !manySeries ? rows : rows.slice(0, HOVER_SERIES);
  const hiddenCount = rows.length - shown.length;

  const stamp = (t) =>
    new Date(t * 1000).toLocaleString([], {
      day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', second: '2-digit',
    });

  return (
    <div className="bg-card border border-border rounded-lg p-5">
      {toolbar}

      <div className="relative" ref={containerRef}>
        <svg
          viewBox={`0 0 ${W} ${height}`}
          preserveAspectRatio="none"
          className={`w-full block touch-none ${manySeries ? 'cursor-pointer' : ''}`}
          style={{ height }}
          onClick={pin}
          onMouseLeave={() => setHoverIndex(null)}
          onMouseMove={(e) => pick(e.clientX, e.currentTarget)}
          onTouchStart={(e) => pick(e.touches[0].clientX, e.currentTarget)}
          onTouchMove={(e) => pick(e.touches[0].clientX, e.currentTarget)}
          onTouchEnd={() => setHoverIndex(null)}
        >
          <defs>
            {processedSeries.map((s) => (
              <linearGradient key={s.field} id={`g-${s.field}`} x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={s.colour} stopOpacity={stacked ? '0.85' : '0.4'} />
                <stop offset="100%" stopColor={s.colour} stopOpacity={stacked ? '0.65' : '0.00'} />
              </linearGradient>
            ))}
          </defs>

          {[0.25, 0.5, 0.75].map((f) => {
            const gy = height - PAD_BOTTOM - f * (height - PAD_TOP - PAD_BOTTOM);
            return (
              <line
                key={f}
                x1="0"
                y1={gy}
                x2={W}
                y2={gy}
                stroke="var(--color-border)"
                strokeWidth="1"
                vectorEffect="non-scaling-stroke"
              />
            );
          })}

          {/* Draw stacked areas from top to bottom or bottom to top */}
          {processedSeries.map((s) => (
            <path
              key={`a-${s.field}`}
              d={s.area}
              fill={`url(#g-${s.field})`}
              opacity={dim(s.field)}
              style={{ transition: 'opacity 120ms' }}
            />
          ))}

          {!stacked &&
            processedSeries.map((s) => (
              <path
                key={`l-${s.field}`}
                d={s.line}
                fill="none"
                stroke={s.colour}
                opacity={dim(s.field)}
                strokeWidth="2"
                vectorEffect="non-scaling-stroke"
                strokeLinejoin="round"
                strokeLinecap="round"
              />
            ))}

          {hovered && (
            <line
              x1={x(hovered.t)}
              y1={PAD_TOP}
              x2={x(hovered.t)}
              y2={height - PAD_BOTTOM}
              stroke="var(--color-secondary)"
              strokeWidth="1"
              strokeDasharray="4 3"
              vectorEffect="non-scaling-stroke"
              opacity="0.8"
            />
          )}
        </svg>

        {hovered && (
          <div
            className={`absolute top-0 z-[100] ${pinned ? '' : 'pointer-events-none'}`}
            style={{
              left: `${(x(hovered.t) / W) * 100}%`,
              // width: max-content, not the default auto. A `left`-only
              // absolutely positioned box with width:auto is sized by the
              // CSS shrink-to-fit algorithm, which bounds it to the space
              // remaining between `left` and the containing block's own
              // right edge — before the transform below ever gets to move
              // it. Past ~90% that remaining space is a sliver, so the card
              // got laid out squeezed into it and only *then* translated
              // into open space, arriving already narrowed. max-content
              // sizes to the label text with no such ceiling.
              width: 'max-content',
              transform:
                x(hovered.t) / W > 0.5
                  ? 'translateX(calc(-100% - 10px))'
                  : 'translateX(10px)',
            }}
          >
            <div className="bg-card/95 border border-border-strong rounded-xl px-3.5 py-2.5 shadow-2xl backdrop-blur-md">
              <div className="flex items-center justify-between gap-3 mb-2">
                <p className="text-[10px] tabular-nums text-secondary font-mono whitespace-nowrap">
                  {stamp(hovered.t)}
                </p>
                {pinned && (
                  <button
                    type="button"
                    onClick={unpin}
                    aria-label="Close"
                    className="-mr-1.5 p-1 rounded text-secondary hover:text-primary hover:bg-muted cursor-pointer"
                  >
                    <X size={12} />
                  </button>
                )}
              </div>
              <ul
                className={`space-y-1 text-[11px] ${manySeries ? 'min-w-[17rem]' : 'min-w-[11rem]'} ${
                  pinned ? 'max-h-72 overflow-y-auto overscroll-contain pr-2' : ''
                }`}
              >
                {shown.map(({ s, val }) => {
                  const formatted = s.formatter
                    ? s.formatter(val, hovered)
                    : Number.isFinite(val)
                      ? `${val.toFixed(1)}%`
                      : '—';
                  return (
                    <li
                      key={s.field}
                      className={`flex items-center justify-between gap-3 ${pinned ? 'rounded px-1 -mx-1 hover:bg-muted' : ''}`}
                      onMouseEnter={pinned ? () => setHighlight(s.field) : undefined}
                      onMouseLeave={pinned ? () => setHighlight(null) : undefined}
                    >
                      <span className="flex items-center gap-1.5 truncate max-w-[13rem]">
                        <span
                          className="w-2.5 h-2.5 rounded-xs shrink-0 shadow-xs"
                          style={{ background: s.colour }}
                        />
                        <span className="text-secondary truncate">{s.label}</span>
                      </span>
                      <span className="tabular-nums font-mono shrink-0 font-medium" style={{ color: s.colour }}>
                        {formatted}
                      </span>
                    </li>
                  );
                })}
              </ul>
              {hiddenCount > 0 && (
                <p className="text-[10px] text-secondary mt-2 whitespace-nowrap">
                  +{hiddenCount} more · click to see all
                </p>
              )}
            </div>
          </div>
        )}
      </div>
    </div>
  );
};

export default SmoothLineChart;
