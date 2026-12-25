// Hand-written SVG charts. Line style carries *who produced the number*: ours = solid, published
// research = dashed violet, the user's input = solid grey. within one chart our own series get a categorical
// palette with clearly different hues, ordered so neighbours differ most (slate-blue, orange, teal, purple, slate), and
// the 2nd series is also long-dashed, so two runs never look alike even without colour.
import { memo, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { metricSummary, metricText, num, srcOf } from './format.js';

const NONE = [];
export const SOURCE_KEY = {
  claude: 'Ours (run here)',
  research: 'Published research',
  user: 'Your input',
};

const STYLES = {
  claude: [
    { color: 'var(--c-1)', dash: '' },
    { color: 'var(--c-2)', dash: '9 4' },
    { color: 'var(--c-3)', dash: '' },
    { color: 'var(--c-4)', dash: '' },
    { color: 'var(--c-5)', dash: '' },
  ],
  research: [
    { color: 'var(--violet)', dash: '6 4' },
    { color: 'var(--violet-2)', dash: '2 3' },
    { color: 'var(--violet-3)', dash: '10 3 2 3' },
  ],
  user: [
    { color: 'var(--user)', dash: '' },
    { color: 'var(--user-2)', dash: '' },
  ],
};

// Stable style per series: index counted within its source, in input order.
export function styleSeries(series) {
  const count = { claude: 0, research: 0, user: 0 };
  return series.map((s) => {
    const src = srcOf(s.source);
    const list = STYLES[src];
    const st = list[count[src]++ % list.length];
    return { ...s, source: src, ...st };
  });
}

export function useWidth() {
  const ref = useRef(null);
  const [w, setW] = useState(0);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    setW(el.clientWidth);
    if (typeof ResizeObserver === 'undefined') return undefined;
    const ro = new ResizeObserver((entries) => setW(Math.floor(entries[0].contentRect.width)));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, w];
}

function niceTicks(min, max, count = 5) {
  if (!isFinite(min) || !isFinite(max)) return { ticks: [0, 1], lo: 0, hi: 1 };
  if (min === max) { const d = Math.abs(min) * 0.1 || 1; min -= d; max += d; }
  const raw = (max - min) / count;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const err = raw / mag;
  const step = (err >= 7.5 ? 10 : err >= 3.5 ? 5 : err >= 1.5 ? 2 : 1) * mag;
  const lo = Math.floor(min / step) * step;
  const hi = Math.ceil(max / step) * step;
  const ticks = [];
  for (let v = lo; v <= hi + step * 1e-9; v += step) ticks.push(+v.toFixed(12));
  return { ticks, lo, hi };
}

// one number of decimals per axis (taken from the tick step), so an axis never reads "1, 1.2, 1.4"
export function tickFmt(ticks) {
  const step = ticks.length > 1 ? Math.abs(ticks[1] - ticks[0]) : 0;
  const big = Math.max(...ticks.map((t) => Math.abs(t)));
  if (!step || !isFinite(step) || big >= 1e6 || (big !== 0 && big < 0.001)) return num;
  const d = Math.max(0, Math.min(6, -Math.floor(Math.log10(step) + 1e-9)));
  return (v) => v.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
}

function Swatch({ color, dash, kind = 'line' }) {
  if (kind === 'bar') {
    return (
      <svg width="16" height="12" aria-hidden="true" className="swatch">
        {/* a research swatch takes the same fill / border tokens as its bars (raised in dark) */}
        <rect x="1" y="1" width="14" height="10" rx="2" fill={color} fillOpacity={dash ? 0.25 : 0.9} className={dash ? 'bar-research' : undefined}
          style={dash ? { color } : undefined} stroke={color} strokeWidth="1.5" strokeDasharray={dash ? '3 2' : undefined} />
      </svg>
    );
  }
  return (
    <svg width="22" height="12" aria-hidden="true" className="swatch">
      <line x1="1" y1="6" x2="21" y2="6" stroke={color} strokeWidth="2.5" strokeDasharray={dash || undefined} strokeLinecap="round" />
    </svg>
  );
}

export function Legend({ items, kind = 'line' }) {
  if (!items.length) return null;
  return (
    <ul className="legend">
      {items.map((it, i) => (
        <li key={i} className={it.last != null ? (it.ref ? 'is-ref' : 'is-run') : undefined}>
          <Swatch color={it.color} dash={it.dash} kind={kind} />
          {/* name, numbers and source in one text box beside the swatch, so a wrapped line starts at the name's left edge */}
          {/* the name never splits (nowrap); the numbers and the source go on their own line under it, aligned to it */}
          <span className="legend-txt">
            <span className="legend-name">{it.name}</span>
            <span className="legend-stats">
              {it.last != null && <span className="legend-last">{it.ref ? '' : 'Latest '}{metricText(it.last)}{it.best != null && <span className="legend-best"> · best {metricText(it.best)}</span>}</span>}
              <span className="legend-src">{SOURCE_KEY[it.source]}</span>
            </span>
          </span>
        </li>
      ))}
    </ul>
  );
}

export function SourceKey({ sources, kind = 'line', labels = null }) {
  const list = ['claude', 'research', 'user'].filter((s) => sources.includes(s));
  if (!list.length) return null;
  return (
    <ul className="legend legend-key">
      {list.map((s) => (
        <li key={s}><Swatch color={STYLES[s][0].color} dash={STYLES[s][0].dash} kind={kind} /><span title={labels && labels[s] ? SOURCE_KEY[s] : undefined}>{(labels && labels[s]) || SOURCE_KEY[s]}</span></li>
      ))}
    </ul>
  );
}

// a bar chart of what we used next to the user's own budget / limit / cap reads "Used / Budget" in its key
// (was "Ours (run here) / Your input"); who produced each bar is still in each bar's tooltip and in the key's title
const LIMIT_WORD = /\b(budget|limit|cap|allowance|quota)\b/i;
function barKeyLabels(bars, sources) {
  if (sources.includes('research') || !sources.includes('claude') || !sources.includes('user')) return null;
  const m = LIMIT_WORD.exec(bars.filter((b) => b.source === 'user').map((b) => b.label).join(' '));
  return m ? { claude: 'Used', user: m[1][0].toUpperCase() + m[1].slice(1).toLowerCase() } : null;
}

function nearestIdx(points, x) {
  let lo = 0, hi = points.length - 1;
  if (hi < 0) return -1;
  while (hi - lo > 1) {
    const mid = (lo + hi) >> 1;
    if (points[mid][0] < x) lo = mid; else hi = mid;
  }
  return Math.abs(points[lo][0] - x) <= Math.abs(points[hi][0] - x) ? lo : hi;
}

// xDomain: [min, max] shared by small multiples so their step axes line up.
export const LineChart = memo(function LineChart({ series = NONE, xLabel, yLabel, height: baseH = 220, xDomain, aspect = null, solo = false }) {
  const [ref, width] = useWidth();
  const phoneW = typeof window !== 'undefined' && window.matchMedia && window.matchMedia('(max-width: 720px)').matches;
  // `aspect` (a lone chart): taller as it gets wider, never wider than aspect:1. it fills its card, so at most
  // 360 px tall
  // a solo line chart is at least 300 px tall and never flatter than aspect:1 (3:1), so a 1,360 px card no longer
  // flattens its curves
  // never taller than 4:3 (height <= 3/4 of the width), so a phone chart is never taller than it is wide
  const height0 = aspect && width ? Math.max(baseH, 300, Math.round(width / aspect)) : baseH;
  // a solo chart is full width with a fixed plot height: 320 px (desktop) / 240 px (phone)
  const height = solo ? (phoneW ? 240 : 320) : width ? Math.min(height0, Math.max(160, Math.round(width * 0.75))) : height0;
  const [hover, setHover] = useState(null);
  const styled = useMemo(() => styleSeries(series).map((s) => {
    const points = (Array.isArray(s.points) ? s.points : [])
      .filter((p) => Array.isArray(p) && isFinite(p[0]) && isFinite(p[1]) && p[1] !== null)
      .map((p) => [+p[0], +p[1]])
      .sort((a, b) => a[0] - b[0]);
    // a fixed target line of the user's (one value all along) is a quiet dashed 1.5 px line in the muted text colour
    // (--ref-line: text-2 light, text-3 dark), so it never outshines the curves; research lines keep their dashed violet
    const flat = points.length > 0 && points.every((p) => p[1] === points[0][1]);
    const target = flat && s.source === 'user';
    return { ...s, points, ...(target ? { color: 'var(--ref-line)', dash: '5 4', target: true } : {}), sw: flat && s.source !== 'claude' ? 1.5 : 2 };
  }), [series]);

  const all = styled.flatMap((s) => s.points);
  const hasData = all.length > 0;
  // every value says which it is. A run's value is its latest ("Latest 71.2"), from metricSummary (the same helper the
  // comparison, Versions and History use for "best"). A fixed reference line (a paper's number, your target: one value all
  // along) is named, with no "latest": "CRD paper 75.5".
  const isRef = (s) => s.points.length > 0 && s.points.every((p) => p[1] === s.points[0][1]) && (s.source !== 'claude' || s.points.length <= 2);
  const isConst = (s) => s.points.length > 1 && s.points.every((p) => Math.abs(p[1] - s.points[0][1]) <= Math.max(1e-9, Math.abs(s.points[0][1]) * 0.1)) || isRef(s);
  const sums = styled.map((s) => metricSummary({ points: s.points }, s.metric || yLabel || s.name));
  // a run whose best point is not its last one also names its best ("Latest 71.2 · best 71.8"), only when the two read differently
  const showBest = (s, i) => !isRef(s) && s.source === 'claude' && s.points.length > 2 && sums[i].best != null && sums[i].bestStep !== sums[i].latestStep
    && metricText(sums[i].best) !== metricText(sums[i].latest);
  // no end labels and no right-hand label gutter, so the plot fills the card. The per-series numbers sit in the legend
  // row above the plot (swatch, name, then muted "Latest 71.2 · best 71.8") at every width; the plot keeps a small end dot per
  // series, and a reference line gets a short inline label at its left end ("CRD paper 75.5").
  // on a wide chart the reference lines (a paper's number, your target) are named in a right gutter OUTSIDE the plot, each
  // label level with its line (nudged >= 16 px apart), so no label ever sits on a curve; the gutter fits the longest label (90-170 px)
  const wideRefs = width >= 480 && styled.some((s) => isRef(s));
  const refText = (s) => `${s.name} ${metricText(s.points[0][1])}`;
  const refW = (s) => Math.round(refText(s).length * 6.3) + 12;
  const gutter = wideRefs ? Math.min(170, Math.max(90, ...styled.filter((s) => isRef(s)).map((s) => refW(s) + 10))) : 0;
  const m = { t: 10, r: wideRefs ? gutter : 14, b: xLabel ? 38 : 26, l: 52 };
  const iw = Math.max(10, width - m.l - m.r);
  const ih = height - m.t - m.b;

  let xs = [0, 1], yt = { ticks: [0, 1], lo: 0, hi: 1 };
  if (hasData) {
    xs = Array.isArray(xDomain) && isFinite(xDomain[0]) && isFinite(xDomain[1]) ? [xDomain[0], xDomain[1]]
      : [Math.min(...all.map((p) => p[0])), Math.max(...all.map((p) => p[0]))];
    if (xs[0] === xs[1]) xs = [xs[0] - 1, xs[1] + 1];
    yt = niceTicks(Math.min(...all.map((p) => p[1])), Math.max(...all.map((p) => p[1])), ih < 160 ? 3 : 4);
  }
  const xt = niceTicks(xs[0], xs[1], width < 420 ? 3 : 5).ticks.filter((v) => v >= xs[0] && v <= xs[1]);
  const yFmt = tickFmt(yt.ticks), xFmt = tickFmt(xt);
  // the data stops 6 px before the plot's right edge, so the end dots (r 3.5 + 2 px ring) are drawn inside it
  const PAD_R = 6;
  const sx = (x) => m.l + ((x - xs[0]) / (xs[1] - xs[0])) * (iw - PAD_R);
  const sy = (y) => m.t + ih - ((y - yt.lo) / (yt.hi - yt.lo || 1)) * ih;

  // end dots (one per series, at its last point) and the inline labels of reference lines: each label sits just above its line at
  // the left end, or just below it when a label above would touch the previous one (label baselines >= 14 px apart)
  const ends = hasData ? styled.map((s, i) => ({ s, i })).filter(({ s }) => s.points.length).map(({ s, i }) => {
    const p = s.points[s.points.length - 1];
    return { s, i, x: sx(p[0]), y: sy(p[1]) };
  }) : [];
  const refLabels = [];
  // on a phone (plot < 480 px) the reference lines are named in the legend row only ("CRD paper 75.5", dashed swatch)
  if (hasData && wideRefs) {
    // labels are centred on their line's y in the gutter; from the top down each one is >= 16 px below the previous one, then
    // from the bottom up none runs below the plot
    const refs = ends.filter((x) => isRef(x.s)).sort((a, b) => a.y - b.y);
    let prev = -Infinity;
    refs.forEach((e) => { const ly = Math.max(e.y, prev + 16, m.t + 6); prev = ly; refLabels.push({ ...e, ly }); });
    const maxY = m.t + ih - 2;
    for (let k = refLabels.length - 1; k >= 0; k--) {
      const lim = k === refLabels.length - 1 ? maxY : Math.min(maxY, refLabels[k + 1].ly - 16);
      if (refLabels[k].ly > lim) refLabels[k].ly = lim;
    }
  }
  // where a run's best point is not its last one, it gets a small ring (the legend says "best 71.8")
  const bests = hasData && width >= 360 ? styled.map((s, i) => ({ s, i, sm: sums[i] })).filter(({ s, i }) => showBest(s, i)) : [];

  function onMove(e) {
    if (!hasData) return;
    const rect = e.currentTarget.getBoundingClientRect();
    const px = e.clientX - rect.left;
    const xVal = xs[0] + ((px - m.l) / iw) * (xs[1] - xs[0]);
    // snap to the closest real x among all series
    let best = null;
    for (const s of styled) {
      const i = nearestIdx(s.points, xVal);
      if (i >= 0 && (best == null || Math.abs(s.points[i][0] - xVal) < Math.abs(best - xVal))) best = s.points[i][0];
    }
    if (best == null) return;
    const rows = styled.map((s) => {
      const i = nearestIdx(s.points, best);
      return i >= 0 ? { s, p: s.points[i] } : null;
    }).filter(Boolean);
    setHover({ x: best, px: sx(best), rows });
  }

  return (
    <div className="chart" ref={ref}>
      {/* the legend row carries every series' numbers at every width ("Latest 71.2 · best 71.8"; a reference its value) */}
      <Legend items={styled.map((s, i) => ({ ...s, ref: isRef(s), last: s.points.length ? (isRef(s) ? s.points[0][1] : sums[i].latest) : null,
        best: showBest(s, i) ? sums[i].best : null }))} />
      {width > 0 && (
        <div className="chart-plot">
          <svg width={width} height={height} role="img"
            aria-label={`Line chart${yLabel ? ` of ${yLabel}` : ''}${xLabel ? ` by ${xLabel}` : ''}, ${styled.length} series`}
            onPointerMove={onMove} onPointerLeave={() => setHover(null)} onPointerDown={onMove}>
            {yt.ticks.map((t) => (
              <g key={`y${t}`}>
                <line x1={m.l} x2={m.l + iw} y1={sy(t)} y2={sy(t)} className="grid" />
                <text x={m.l - 6} y={sy(t)} className="tick" textAnchor="end" dominantBaseline="middle">{yFmt(t)}</text>
              </g>
            ))}
            {xt.map((t) => (
              <text key={`x${t}`} x={sx(t)} y={m.t + ih + 16} className="tick" textAnchor="middle">{xFmt(t)}</text>
            ))}
            <line x1={m.l} x2={m.l + iw} y1={m.t + ih} y2={m.t + ih} className="axis" />
            {xLabel && <text x={m.l + iw / 2} y={height - 4} className="axis-label" textAnchor="middle">{xLabel}</text>}
            {yLabel && <text x={4} y={m.t - 2} className="axis-label" dominantBaseline="hanging" transform={`rotate(-90 4 ${m.t})`} textAnchor="end">{yLabel}</text>}
            {styled.map((s, i) => s.points.length > 1 ? (
              <polyline key={i} fill="none" stroke={s.color} strokeWidth={s.sw || 2} strokeDasharray={s.dash || undefined} className={s.target ? 'line-target' : undefined}
                strokeLinejoin="round" strokeLinecap="round"
                points={s.points.map((p) => `${sx(p[0]).toFixed(1)},${sy(p[1]).toFixed(1)}`).join(' ')} />
            ) : s.points.length === 1 ? (
              <circle key={i} cx={sx(s.points[0][0])} cy={sy(s.points[0][1])} r="4" fill={s.color} />
            ) : null)}
            {bests.map(({ s, i, sm }) => (
              <circle key={`b${i}`} className="best-mark" cx={sx(sm.bestStep)} cy={sy(sm.best)} r="4" fill="var(--panel)" stroke={s.color} strokeWidth="2">
                <title>{`${s.name}: best ${metricText(sm.best)} at step ${num(sm.bestStep)}`}</title>
              </circle>
            ))}
            {/* / fixed lines (one value all along: a reference, a cached teacher loss) are drawn first, under the runs'
                end dots; a marker that would sit on another dot is a small ring (r 4) moved 9 px left, so the run's own end dot stays visible */}
            {[...ends].sort((a, b) => Number(isConst(b.s)) - Number(isConst(a.s))).map(({ s, i, x, y }, k, arr2) => (arr2.some((o, kk) => kk !== k && (isConst(s) || (kk < k && !isConst(o.s))) && Math.hypot(o.x - x, o.y - y) < 7)
              ? <circle key={`e${i}`} className={`end-dot end-dot-ring ${isConst(s) ? 'end-dot-fixed' : ''}`} cx={x - 9} cy={y} r="4" fill="var(--panel)" stroke={s.color} strokeWidth="1.75" />
              : <circle key={`e${i}`} className={`end-dot ${isRef(s) ? 'end-dot-ref' : ''}`} cx={x} cy={y} r="3.5" fill={s.color} stroke="var(--panel)" strokeWidth="2" />))}
            {/* each reference label sits in the right gutter, outside the plot, level with its line (a short tick joins them) */}
            {refLabels.map(({ s, i, y, ly }) => {
              const w = Math.min(gutter - 10, refW(s));
              const xl = m.l + iw + 8;
              return (
                <g key={`r${i}`} className="end-ref">
                  <line className="ref-tick" x1={m.l + iw - PAD_R + 2} x2={xl} y1={y} y2={ly} stroke={s.color} strokeWidth="1" strokeDasharray="2 2" />
                  <rect className="ref-chip" x={xl} y={ly - 9} width={w} height={18} rx="4" />
                  <text x={xl + 6} y={ly} className="ref-label" textAnchor="start" dominantBaseline="central">
                    <tspan className="ref-name">{s.name}</tspan><tspan className="end-val" dx={4}>{metricText(s.points[0][1])}</tspan>
                  </text>
                </g>
              );
            })}
            {hover && (
              <g>
                <line x1={hover.px} x2={hover.px} y1={m.t} y2={m.t + ih} className="crosshair" />
                {hover.rows.map(({ s, p }, i) => (
                  <circle key={i} cx={sx(p[0])} cy={sy(p[1])} r="4" fill={s.color} stroke="var(--panel)" strokeWidth="2" />
                ))}
              </g>
            )}
            {!hasData && <text x={m.l + iw / 2} y={m.t + ih / 2} className="tick" textAnchor="middle">No data points yet</text>}
            <rect x={m.l} y={m.t} width={iw} height={ih} fill="transparent" />
          </svg>
          {hover && (
            <div className="tooltip" style={{ left: Math.min(Math.max(hover.px + 12, 4), Math.max(4, width - 190)), top: 8 }}>
              <div className="tooltip-head">{xLabel || 'x'} {num(hover.x)}</div>
              {hover.rows.map(({ s, p }, i) => (
                <div key={i} className="tooltip-row">
                  <Swatch color={s.color} dash={s.dash} />
                  <span className="tooltip-name">{s.name}</span>
                  <b>{num(p[1])}</b>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
});

// Small multiples: one chart per unit (accuracy-like, loss-like, anything else), sharing the step axis.
const UNIT = [['acc', /acc|score|f1|bleu|auc|top-?1|top-?5/i, 'Accuracy'], ['loss', /loss|perplex|error/i, 'Loss']];
export function unitOf(name) {
  const n = String(name ?? '');
  for (const [k, re, label] of UNIT) if (re.test(n)) return { key: k, label };
  return { key: 'other', label: 'Other' };
}
export function SmallMultiples({ series = [], xLabel, height = 150 }) {
  const groups = [];
  for (const s of series) {
    const u = unitOf(s.name);
    let g = groups.find((x) => x.key === u.key);
    if (!g) { g = { ...u, series: [] }; groups.push(g); }
    g.series.push(s);
  }
  const xsAll = series.flatMap((s) => (Array.isArray(s.points) ? s.points : [])).filter((p) => Array.isArray(p) && isFinite(p[0])).map((p) => +p[0]);
  const xDomain = xsAll.length ? [Math.min(...xsAll), Math.max(...xsAll)] : undefined;
  if (groups.length <= 1) return <LineChart series={series} xLabel={xLabel} height={height + 30} xDomain={xDomain} />;
  return (
    <div className="multiples">
      {groups.map((g, i) => (
        <div key={g.key} className="multiple">
          <div className="multiple-title">{g.label}</div>
          <LineChart series={g.series} xLabel={i === groups.length - 1 ? xLabel : undefined} height={height} xDomain={xDomain} />
        </div>
      ))}
    </div>
  );
}

function trim(s, n) {
  s = String(s ?? '');
  return s.length > n ? `${s.slice(0, n - 1)}…` : s;
}

// Horizontal bars. one layout per platform for every bar chart: wide (>= 480 px, desktop) = label left, bar, value
// right-aligned in its own column; narrow (phone) = label above, then the bar with its value right-aligned on the same row.
export const BarChart = memo(function BarChart({ bars = NONE, yLabel, best = -1, showLegend = true, fmt = num }) {
  const [ref, width] = useWidth();
  const items = bars.filter((b) => b && isFinite(+b.value)).map((b) => ({ ...b, value: +b.value, source: srcOf(b.source) }));
  // Bars are labelled individually, so one colour per source keeps the meaning clear.
  const styled = items.map((b) => ({ ...b, ...STYLES[b.source][0] }));
  const lo = Math.min(0, ...styled.map((b) => b.value));
  const hi = Math.max(0, ...styled.map((b) => b.value));
  const wide = width >= 480;
  // the value column is as wide as its longest value, so the track runs up to the numbers
  const valW = Math.max(28, Math.ceil(Math.max(0, ...styled.map((b) => String(fmt(b.value)).length)) * 7.6) + 6);
  const labelW = wide ? Math.min(240, Math.max(120, Math.round(width * 0.3))) : 0;
  const bx = wide ? labelW + 12 : 0;                       // where the bars start
  const iw = Math.max(10, width - bx - valW - 10);
  const sx = (v) => ((v - lo) / (hi - lo || 1)) * iw;
  // labels wrap onto a second line (at a space) instead of being cut; only a third line is ellipsised
  const maxCh = Math.max(12, Math.floor((wide ? labelW : width) / 6.8));
  const lines = styled.map((b, i) => {
    const t = `${b.label}${i === best ? ' · best' : ''}`;
    if (t.length <= maxCh) return [t];
    let cut = t.lastIndexOf(' ', maxCh);
    if (cut < maxCh * 0.5) cut = maxCh;
    return [t.slice(0, cut).trimEnd(), trim(t.slice(cut).trimStart(), maxCh)];
  });
  const rowY = [];
  let acc = 0;
  // narrow rows: the label (baselines 15 px apart), 6 px clear, the 12 px bar, then 12 px before the next label
  const NARROW_H = 42;
  lines.forEach((l) => { rowY.push(acc); acc += wide ? Math.max(30, 15 * l.length + 12) : NARROW_H + (l.length - 1) * 15; });
  const h = acc + 4;
  const sources = [...new Set(styled.map((b) => b.source))];

  return (
    <div className="chart" ref={ref}>
      {showLegend && <SourceKey sources={sources} kind="bar" labels={barKeyLabels(styled, sources)} />}
      {yLabel && <div className="chart-ylabel">{yLabel}</div>}
      {!styled.length && <div className="empty">No values yet</div>}
      {width > 0 && styled.length > 0 && (
        <svg width={width} height={h} role="img" aria-label={`Bar chart${yLabel ? ` of ${yLabel}` : ''}`}>
          {lo < 0 && <line x1={bx + sx(0)} x2={bx + sx(0)} y1={0} y2={h} className="axis" />}
          {styled.map((b, i) => {
            const n = lines[i].length;
            const rowH = wide ? Math.max(30, 15 * n + 12) : NARROW_H + (n - 1) * 15;
            // the bar's vertical centre: the middle of the row (wide), or under the label (narrow): last baseline + 3 px descender
            // + 6 px clearance + half the bar
            const cy = wide ? rowY[i] + rowH / 2 : rowY[i] + 12 + (n - 1) * 15 + 15;
            const ly = wide ? cy - ((n - 1) * 15) / 2 + 4 : rowY[i] + 12;
            const x0 = bx + sx(Math.min(0, b.value));
            const w = Math.max(2, Math.abs(sx(b.value) - sx(0)));
            const research = b.source === 'research';
            return (
              <g key={i}>
                <title>{`${b.label}: ${fmt(b.value)} (${SOURCE_KEY[b.source]})`}</title>
                <text x={0} y={ly} className="bar-label">
                  {lines[i].map((t, k) => <tspan key={k} x={0} dy={k ? 15 : 0}>{t}</tspan>)}
                </text>
                {/* a faint full-width track behind each bar, so the largest value (a budget) visibly fills it */}
                <rect x={bx} y={cy - 6} width={iw} height={12} rx="3" className="bar-track" />
                <rect x={x0 + 1} y={cy - 6} width={w - 1} height={12} rx="3" className={research ? 'bar-research' : undefined} style={research ? { color: b.color } : undefined}
                  fill={b.color} fillOpacity={research ? 0.22 : 0.9}
                  stroke={research ? b.color : 'none'} strokeWidth={research ? 1.5 : 0} strokeDasharray={research ? '4 3' : undefined} />
                <text x={width - 2} y={cy + 4} textAnchor="end" className="bar-val">{fmt(b.value)}</text>
              </g>
            );
          })}
        </svg>
      )}
    </div>
  );
});

// one layout for every comparison list (Results "Compared with published research" and the tab's "Our results
// next to prior research"). A value counts as a number only when it is finite and not empty (null, "", "72.3%", "pending" are not):
// numbers get a bar on one shared scale and can be "highest" / "lowest"; anything else is shown as written (or "—") with no bar and
// never enters the scale or the best pick.
// polish: a string counts only when it is a plain decimal number (optional sign, decimal point, exponent); blank or whitespace
// text, hex ("0x10"), "Infinity" and the like are text, so they never get a bar, enter min / max or become "lowest".
const CMP_DEC = /^[+-]?(\d+\.?\d*|\.\d+)(e[+-]?\d+)?$/i;
export const cmpNum = (v) => {
  if (typeof v === 'number') return Number.isFinite(v) ? v : null;
  if (typeof v !== 'string') return null;
  const t = v.trim();
  if (!CMP_DEC.test(t)) return null;
  const n = Number(t);
  return Number.isFinite(n) ? n : null;
};
export function cmpScale(values, metric) {
  const vals = values.map(cmpNum).filter((v) => v != null);
  const pct = /%|percent|acc|top-?\d/i.test(String(metric || '')) && vals.length > 0 && vals.every((v) => v >= 0 && v <= 100) && vals.some((v) => v > 1);
  const lo = Math.min(0, ...vals);
  const hi = pct ? 100 : Math.max(0, ...vals);
  return { lo, hi, pct, sx: (v) => ((v - lo) / (hi - lo || 1)) * 100 };
}
export function cmpValueText(v) {
  const n = cmpNum(v);
  if (n != null) return metricText(n);
  if (v == null || String(v).trim() === '') return null;
  return String(v);
}
export const CMP_WORD = { claude: 'ours, run here', user: 'your input', research: 'paper' };
// the small swatch on each row's meta line (solid = ours / yours, dashed = published research); the legend above names them
export function CmpSwatch({ s }) {
  return <span className={`cmp-sw cmp-sw-${s}`} aria-hidden="true" />;
}
// the thin axis under a comparison list: its real ends, so a list on another scale reads as such
export function CmpAxis({ lo, hi, pct }) {
  const t = (v) => `${metricText(v)}${pct ? ' %' : ''}`;
  return (
    <div className="cmp-axis" aria-hidden="true">
      <span className="cmp-axis-sp" />
      <span className="cmp-axis-line"><span className="cmp-axis-t cmp-axis-lo">{t(lo)}</span><span className="cmp-axis-t cmp-axis-hi">{t(hi)}</span></span>
      <span className="cmp-axis-sp" />
    </div>
  );
}
