// Renders the panels that Claude sessions post (line, bar, table, stat, text, comparison).
import { useMemo, useLayoutEffect, useRef } from 'react';
import { BarChart, CMP_WORD, CmpAxis, cmpNum, cmpScale, CmpSwatch, cmpValueText, LineChart, SourceKey } from './charts.jsx';
import { arr, metricSummary, metricText, num, obj, safeUrl, hostOf, srcOf, ago } from './format.js';
import { Boundary, Card, Empty, Keep, SourceTag, TableWrap, useApp } from './ui.jsx';

export const DEFAULT_ZONE = { line: 'curves', comparison: 'research' };
export const zoneOf = (p) => p.zone || DEFAULT_ZONE[p.kind] || 'tiles';

function resolveSeries(series, metrics) {
  return arr(series).map((s) => {
    const m = s && s.run && s.metric ? obj(metrics)[`${s.run}|${s.metric}`] : null;
    return { ...s, name: s?.name || s?.metric || 'series', points: m && arr(m.points).length ? m.points : arr(s?.points) };
  });
}

function PanelBody({ panel, lone = false }) {
  const { state } = useApp();
  const spec = obj(panel.spec);
  const series = useMemo(() => (panel.kind === 'line' ? resolveSeries(spec.series, state.metrics) : null), [panel, state.metrics]);
  const bars = useMemo(() => (panel.kind === 'bar' ? arr(spec.bars) : null), [panel]);
  switch (panel.kind) {
    case 'line':
      // a lone chart spans the full width, its height following the width up to a 3:1 aspect
      // a lone chart fills its card's full width at a fixed plot height (320 px desktop, 240 px phone)
      return <LineChart series={series} xLabel={spec.x_label} yLabel={spec.y_label} solo={lone} />;
    case 'bar':
      return <BarChart bars={bars} yLabel={spec.y_label} />;
    case 'table':
      // tables with up to 4 columns stay real tables on a phone; wider ones still become cards
      return (
        <TableWrap>
          <table className={arr(spec.columns).length <= 4 ? 'compact keep-table' : 'stack'}>
            <thead><tr>{arr(spec.columns).map((c, i) => <th key={i}>{String(c)}</th>)}</tr></thead>
            <tbody>
              {arr(spec.rows).map((r, i) => (
                <tr key={i}>{arr(r).map((c, j) => (
                  <td key={j} data-label={String(arr(spec.columns)[j] ?? '')}>
                    {typeof c === 'number' ? num(c) : String(c ?? '')}
                  </td>
                ))}</tr>
              ))}
            </tbody>
          </table>
        </TableWrap>
      );
    case 'stat':
      return (
        <div className="stat">
          <div className="stat-value">{typeof spec.value === 'number' ? num(spec.value) : String(spec.value ?? '–')}</div>
          {spec.label && <div className="stat-label">{spec.label}</div>}
          {spec.sub && <div className="stat-sub">{spec.sub}</div>}
        </div>
      );
    case 'text':
      return <p className="panel-text">{String(spec.text ?? '')}</p>;
    case 'comparison':
      return <Comparison spec={spec} />;
    default:
      return <Empty>Unknown panel kind “{String(panel.kind)}”.</Empty>;
  }
}

// bars and the table were the same rows twice. One list now: name · bar · value · source link (desktop one row,
// phone two lines). Kind, note and the best marker stay; empty fields are left out.
// a row of ours that names its run and metric ({run, metric}) takes its value from that metric's best point, through
// metricSummary (the chart's "Latest" comes from the same helper), and says "best". Research / target rows are plain numbers.
function Comparison({ spec }) {
  const { state } = useApp();
  const hib = spec.higher_is_better !== false;
  // every row is listed; a value that is not a finite number is shown as written (or "—"), with no bar, outside the scale
  const rows = arr(spec.rows).filter((r) => r && typeof r === 'object').map((r) => {
    const m = r.run && r.metric ? obj(state.metrics)[`${r.run}|${r.metric}`] : null;
    const sm = m ? metricSummary(m, r.metric) : null;
    return sm && sm.best != null ? { ...r, value: sm.best, bestStep: sm.bestStep, isBest: true } : { ...r, isBest: srcOf(r.source) === 'claude' && cmpNum(r.value) != null };
  });
  let best = -1;
  rows.forEach((r, i) => {
    const v = cmpNum(r.value);
    if (v != null && (best < 0 || (hib ? v > cmpNum(rows[best].value) : v < cmpNum(rows[best].value)))) best = i;
  });
  const sc = cmpScale(rows.map((r) => r.value), spec.metric);
  const sources = [...new Set(rows.map((r) => srcOf(r.source)))];
  return (
    <div>
      <p className="panel-note">
        {spec.metric ? <b>{spec.metric}</b> : 'Value'} · {hib ? 'higher is better' : 'lower is better'}
      </p>
      <SourceKey sources={sources} kind="bar" />
      {!rows.length ? <Empty>No values yet</Empty> : (
        <>
        <ul className="cmp-list">
          {rows.map((r, i) => {
            const url = safeUrl(r.source_url);
            const s = srcOf(r.source);
            const v = cmpNum(r.value);
            const shown = cmpValueText(r.value);
            const x0 = v != null ? sc.sx(Math.min(0, v)) : 0, w = v != null ? Math.max(1, Math.abs(sc.sx(v) - sc.sx(0))) : 0;
            return (
              <li key={i} className={`cmp-row row-src-${s} ${i === best ? 'is-best' : ''} ${v == null ? 'no-num' : ''}`}>
                <div className="cmp-name">
                  <span className="cmp-label" title={typeof r.label === "string" ? r.label : undefined}>{r.label}</span>
                  {/* one meta line under every name: swatch + source word, then the link and note (the legend names the swatches) */}
                  <span className="cmp-meta"><CmpSwatch s={s} /><span className="cmp-meta-t">{CMP_WORD[s]}
                    {url && <> · <a href={url} target="_blank" rel="noreferrer noopener">{hostOf(url)}</a></>}{r.note ? <> · {r.note}</> : null}</span></span>
                </div>
                <div className={`cmp-bar ${v == null ? 'cmp-nobar' : ''}`} aria-hidden="true">{v != null && <i className={`cmp-fill fill-${s}`} style={{ left: `${x0}%`, width: `${w}%` }} />}</div>
                <div className="cmp-val num" title={r.isBest && r.bestStep != null ? `Best value, at step ${num(r.bestStep)}` : undefined}>{shown == null ? <><span aria-hidden="true">—</span><span className="sr-only">no value posted</span></> : r.isBest ? <><span className="cmp-k">best </span>{shown}</> : shown}
                  {/* "highest" / "lowest" marks the top row; a neutral muted tag glued to its value ("75.5 · highest"), never green */}
                  {i === best && <span className="cmp-best nw"> · {hib ? 'highest' : 'lowest'}</span>}</div>
              </li>
            );
          })}
        </ul>
        {sc.hi > sc.lo && rows.some((r) => cmpNum(r.value) != null) && <CmpAxis lo={sc.lo} hi={sc.hi} pct={sc.pct} />}
        </>
      )}
    </div>
  );
}

export function Panel({ panel, lone = false, span = false }) {
  const { now } = useApp();
  const wide = panel.kind === 'line' || panel.kind === 'comparison' || panel.kind === 'table';
  return (
    <Card
      className={`panel panel-${panel.kind} ${wide ? 'panel-wide' : ''} ${lone ? 'panel-lone' : ''} ${span ? 'tile-span' : ''}`}
      source={panel.source}
      title={<Keep>{String(panel.title || panel.panel_id || '')}</Keep>}
      right={<><SourceTag source={panel.source} />{panel.updated_at ? <span className="muted small">{ago(panel.updated_at, now)}</span> : null}</>}
    >
      <PanelBody panel={panel} lone={lone} />
    </Card>
  );
}

// `tiles` (Session tiles): a regular grid, 2 columns from 900 px (1 on a phone), equal heights per row with
// the content top-aligned; table tiles span both columns (and size to their content, at least half the width).
// A lone chart or comparison spans the full width (no centred 960 px box).
export function PanelGrid({ panels, empty, tiles: tileGrid = false }) {
  if (!panels.length) return <Empty>{empty}</Empty>;
  // tiles in an auto-fit grid (no hole at the end of a row); table tiles below it at full width, so a
  // full-width table never keeps empty grid columns open next to the tiles
  const tiles = panels.filter((p) => !(p && p.kind === 'table'));
  const tables = panels.filter((p) => p && p.kind === 'table');
  const item = (p, i) => (
    <Boundary key={typeof p.panel_id === 'string' ? p.panel_id : i} label={typeof p.title === 'string' ? p.title : ''}>
      <Panel panel={p} lone={tiles.length === 1 && p === tiles[0] && p.kind === 'line'} />
    </Boundary>
  );
  if (tileGrid) {
    // 2 columns (1 on a phone), content height. Stat tiles (one big number) come first and pair side by
    // side; the rest is packed into the two columns (masonry, by measured height) so that no gap between tiles in a column exceeds
    // 16 px and the columns end as evenly as possible. A big table (> 4 columns or > 8 rows) spans both columns at the end; the
    // last tile spans both columns when the tiles above it end level (within 16 px). Bar charts stay one column.
    const big = (p) => arr(obj(p.spec).columns).length > 4 || arr(obj(p.spec).rows).length > 8;
    const order = [...tiles];
    const small = tables.filter((p) => !big(p));
    const ti = order.findIndex((p) => p.kind === 'text');
    if (ti >= 0) order.splice(ti + 1, 0, ...small); else order.push(...small);
    const sorted = [...order.filter((p) => p.kind === 'stat'), ...order.filter((p) => p.kind !== 'stat')];
    const all = [...sorted, ...tables.filter(big)];
    const kinds = all.map((p) => (p.kind === 'table' && big(p) ? 'bigtable' : String(p.kind)));
    const tileItem = (p, i) => (
      <Boundary key={typeof p.panel_id === 'string' ? p.panel_id : i} label={typeof p.title === 'string' ? p.title : ''}>
        <Panel panel={p} />
      </Boundary>
    );
    return <TileGrid kinds={kinds}>{all.map(tileItem)}</TileGrid>;
  }
  return (
    <>
      {tiles.length > 0 && <div className={`panel-grid ${tiles.length === 1 ? 'is-lone' : ''}`}>{tiles.map(item)}</div>}
      {tables.length > 0 && <div className={`panel-grid panel-grid-tables ${tiles.length ? 'has-tiles' : ''}`}>{tables.map(item)}</div>}
    </>
  );
}

// plan the two columns from the tiles' heights at column width. Returns 'L' | 'R' | 'S' (spans both) per tile.
const GAP = 16;
function bestSplit(idx, hs, L0, R0) {
  const m = idx.length;
  if (m > 12) {            // greedy: each tile into the shorter column
    let l = L0, r = R0;
    const mask = idx.map((i) => { if (r < l) { r += hs[i] + GAP; return 1; } l += hs[i] + GAP; return 0; });
    return { bits: mask, diff: Math.abs(l - r) };
  }
  let best = null;
  for (let mask = 0; mask < (1 << m); mask++) {
    let l = L0, r = R0;
    idx.forEach((i, j) => { if ((mask >> j) & 1) r += hs[i] + GAP; else l += hs[i] + GAP; });
    const d = Math.abs(l - r);
    if (!best || d < best.diff - 0.5) best = { mask, diff: d };
  }
  return { bits: idx.map((_, j) => (best.mask >> j) & 1), diff: best.diff };
}
// the columns stack independently and end within 48 px of each other. The plan (stat tiles paired side by side first,
// the last tile spanning when the rest ends level) is kept when it ends within 48 px; otherwise every tile is placed by measured
// height (a short stat tile goes to the shorter column), keeping their order inside each column.
export function planTiles(kinds, hs) {
  const a = planPaired(kinds, hs);
  const ends = (plan) => {
    let L = 0, R = 0, S = 0;
    plan.forEach((c, i) => { if (c === 'L') L += hs[i] + GAP; else if (c === 'R') R += hs[i] + GAP; else S += 1; });
    return { L, R, spanLast: plan[plan.length - 1] === 'S' && kinds[plan.length - 1] !== 'bigtable' };
  };
  const e = ends(a);
  if (e.spanLast || Math.abs(e.L - e.R) <= 48) return a;
  const free = kinds.map((k, i) => i).filter((i) => kinds[i] !== 'bigtable');
  const fb = bestSplit(free, hs, 0, 0);
  const b = kinds.map((k) => (k === 'bigtable' ? 'S' : 'L'));
  free.forEach((i, j) => { b[i] = fb.bits[j] ? 'R' : 'L'; });
  return fb.diff < Math.abs(e.L - e.R) ? b : a;
}
function planPaired(kinds, hs) {
  const n = kinds.length;
  const a = new Array(n).fill('L');
  let L = 0, R = 0;
  const done = new Set();
  const stats = kinds.map((k, i) => (k === 'stat' ? i : -1)).filter((i) => i >= 0);
  if (stats.length >= 2) {
    a[stats[0]] = 'L'; a[stats[1]] = 'R'; L = hs[stats[0]] + GAP; R = hs[stats[1]] + GAP; done.add(stats[0]); done.add(stats[1]);
  }
  kinds.forEach((k, i) => { if (k === 'bigtable') { a[i] = 'S'; done.add(i); } });
  const rest = kinds.map((_, i) => i).filter((i) => !done.has(i));
  if (!rest.length) return a;
  const last = rest[rest.length - 1];
  const head = rest.slice(0, -1);
  const hb = bestSplit(head, hs, L, R);
  if (hb.diff <= GAP && kinds[last] !== 'bar') {
    head.forEach((i, j) => { a[i] = hb.bits[j] ? 'R' : 'L'; });
    a[last] = 'S';
    return a;
  }
  const fb = bestSplit(rest, hs, L, R);
  rest.forEach((i, j) => { a[i] = fb.bits[j] ? 'R' : 'L'; });
  return a;
}
function TileGrid({ kinds, children }) {
  const ref = useRef(null);
  const mem = useRef({ hCol: [], sig: '' });
  const sig = kinds.join(',');
  const run = () => {
    const el = ref.current;
    if (!el) return;
    const tiles = [...el.children];
    const two = getComputedStyle(el).gridTemplateColumns.split(' ').filter(Boolean).length >= 2;
    if (!two || tiles.length !== kinds.length) {
      el.classList.remove('is-masonry');
      tiles.forEach((t) => { t.style.gridColumn = ''; t.style.gridRowEnd = ''; t.classList.remove('tile-span'); });
      mem.current.hCol = [];
      return;
    }
    const st = mem.current;
    if (st.sig !== sig) { st.sig = sig; st.hCol = []; }
    // a tile's planning height is its height in one column; a spanning tile keeps the height it had in a column
    tiles.forEach((t, i) => { if (!t.classList.contains('tile-span') || st.hCol[i] == null) st.hCol[i] = t.getBoundingClientRect().height; });
    const plan = planTiles(kinds, st.hCol);
    el.classList.add('is-masonry');
    tiles.forEach((t, i) => {
      t.classList.toggle('tile-span', plan[i] === 'S');
      t.style.gridColumn = plan[i] === 'S' ? '1 / -1' : plan[i] === 'R' ? '2' : '1';
    });
    tiles.forEach((t) => { t.style.gridRowEnd = `span ${Math.max(1, Math.round(t.getBoundingClientRect().height) + GAP)}`; });
  };
  useLayoutEffect(run);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver === 'undefined') return undefined;
    let raf = 0;
    const ro = new ResizeObserver(() => { cancelAnimationFrame(raf); raf = requestAnimationFrame(run); });
    ro.observe(el);
    [...el.children].forEach((c) => ro.observe(c));
    return () => { cancelAnimationFrame(raf); ro.disconnect(); };
  }, [sig]);   // eslint-disable-line react-hooks/exhaustive-deps
  return <div className="panel-grid panel-tiles" ref={ref}>{children}</div>;
}
