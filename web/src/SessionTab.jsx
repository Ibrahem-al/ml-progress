// One tab per research thread a session opened.
import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { PanelGrid } from './panels.jsx';
import { CMP_WORD, CmpAxis, cmpNum, cmpScale, CmpSwatch, cmpValueText, SourceKey } from './charts.jsx';
import { ago, arr, eventSrc, hostOf, jobStateText, metricSummary, metricText, num, obj, priorityLevel, safeUrl, srcOf, VERDICT } from './format.js';
import { Boundary, Card, ClampWords, Empty, FitText, Keep, Pill, Seps, snapEnd, chipKeys, SourceTag, TableWrap, useApp, usePhone, Words } from './ui.jsx';
import { backendName, JobsTable, sortByBucket } from './Overview.jsx';
import { buildBoard, DetailProvider } from './Board.jsx';

const LS_KEY = (id) => `mlp.lastRead.${id}`;
function readLast(id) {
  try { const v = window.localStorage.getItem(LS_KEY(id)); return v ? Number(v) : null; } catch { return null; }
}
function writeLast(id, ts) {
  try { window.localStorage.setItem(LS_KEY(id), String(ts)); } catch { /* storage blocked: ignore */ }
}

function SinceLastLooked({ tab, events }) {
  const { now } = useApp();
  const [last, setLast] = useState(() => readLast(tab.id));
  const [all, setAll] = useState(false);
  useEffect(() => { setLast(readLast(tab.id)); setAll(false); }, [tab.id]);
  const items = [
    ...arr(tab.recap).map((r) => ({ kind: 'recap', msg: r.msg, source: r.source, ts: r.created_at })),
    ...events.map((e) => ({ kind: 'event', msg: e.msg, source: e.source, system: eventSrc(e) === 'system', ts: e.created_at, level: e.level })),
  ].filter((x) => last == null || (x.ts ?? 0) > last).sort((a, b) => (b.ts ?? 0) - (a.ts ?? 0));
  const shown = all ? items : items.slice(0, 3);
  function markRead() {
    const newest = Math.max(Date.now() / 1000, ...items.map((x) => x.ts ?? 0));
    writeLast(tab.id, newest);
    setLast(newest);
  }
  return (
    <Card id="jump-updates" className="since" title="Updates since you last looked"
      sub={last == null ? 'First visit from this browser, so everything is new.' : `Last marked as read ${ago(last, now)} (remembered in this browser only).`}
      right={items.length > 0 && <button type="button" className="btn" onClick={markRead}>Mark as read</button>}>
      {!items.length ? <Empty>Nothing new since you last looked.</Empty> : (
        <ul className="since-list">
          {shown.map((x, i) => (
            <li key={i} className={`feed-item feed-src-${srcOf(x.source)}`}>
              <div className="feed-meta">
                <SourceTag source={x.source} system={x.system} />
                <span className="muted">{x.kind === 'recap' ? 'Summary' : 'Event'}</span>
                {x.level === 'warn' && <Pill tone="watch">Warning</Pill>}
                {x.level === 'error' && <Pill tone="bad">Error</Pill>}
                <span className="muted">{ago(x.ts, now)}</span>
              </div>
              <div className="feed-msg">{x.msg}</div>
            </li>
          ))}
        </ul>
      )}
      {items.length > 3 && (
        <button type="button" className="btn btn-quiet btn-more" aria-expanded={all} onClick={() => setAll((v) => !v)}>
          {all ? 'Show fewer' : `Show all ${items.length}`}<span className="chev" aria-hidden="true" />
        </button>
      )}
    </Card>
  );
}

// on a phone, long sections start collapsed with their count in the header; a jump-bar item (or "Show") opens them.
// Desktop: always open, no toggle. The body is not rendered while collapsed.
const PHONE_Q = '(max-width: 720px)';
const isPhone = () => typeof window !== 'undefined' && !!window.matchMedia && window.matchMedia(PHONE_Q).matches;
export function useFold(id) {
  const [phone, setPhone] = useState(isPhone);
  const [open, setOpen] = useState(false);
  useEffect(() => {
    const mq = window.matchMedia ? window.matchMedia(PHONE_Q) : null;
    const on = () => setPhone(!!mq && mq.matches);
    if (mq) mq.addEventListener('change', on);
    const want = (e) => { if (e.detail === id) setOpen(true); };
    window.addEventListener('mlp:open-section', want);
    return () => { if (mq) mq.removeEventListener('change', on); window.removeEventListener('mlp:open-section', want); };
  }, [id]);
  const folded = phone && !open;
  return { folded, toggle: phone ? (what) => (
    <button type="button" className="btn btn-quiet btn-disclose fold-btn" aria-expanded={!folded} aria-label={`${folded ? 'Show' : 'Hide'} ${what}`}
      onClick={() => setOpen((v) => !v)}>{folded ? 'Show' : 'Hide'}<span className="chev" aria-hidden="true" /></button>
  ) : () => null };
}

function Idea({ idea }) {
  if (!idea) return <Card id="jump-idea" title="The idea"><Empty>The session hasn't written down its idea yet.</Empty></Card>;
  return (
    <Card id="jump-idea" title="The idea" source={idea.source} right={<SourceTag source={idea.source} />}>
      <dl className="idea">
        {/* hyphenated tokens ("CIFAR-100", "ViT-B") never split across lines */}
        <dt>What we're trying</dt><dd><Keep>{idea.idea || '–'}</Keep></dd>
        <dt>Why try it</dt><dd><Keep>{idea.why || '–'}</Keep></dd>
        <dt>What counts as success</dt><dd><Keep>{idea.success || '–'}</Keep></dd>
      </dl>
    </Card>
  );
}

const STEP = {
  done: { tone: 'ok', label: 'Done', icon: '✓' },
  running: { tone: 'ok', label: 'Running', icon: '▶' },      // the same green "Running" as a job's state
  next: { tone: 'neutral', label: 'Next', icon: '○' },
  skipped: { tone: 'neutral', label: 'Skipped', icon: '–' },
};

function Plan({ plan }) {
  return (
    <Card id="jump-plan" title="The plan" sub="Steps the session intends to take, in order.">
      {!plan.length ? <Empty>No plan yet.</Empty> : (
        <ol className="plan">
          {plan.map((p, i) => {
            const st = STEP[p.state] || STEP.next;
            return (
              <li key={i} className={`plan-step step-${p.state}`}>
                <span className={`step-icon tone-${st.tone}`} aria-hidden="true">{st.icon}</span>
                <div className="step-body">
                  <div className="step-top"><span className="step-text"><Keep>{p.step}</Keep></span><span className="step-pill"><Pill tone={st.tone}>{st.label}</Pill></span></div>
                  {p.note && <div className="step-note">{p.state === 'skipped' ? 'Why skipped: ' : ''}{p.note}</div>}
                </div>
              </li>
            );
          })}
        </ol>
      )}
    </Card>
  );
}

function Health({ tab }) {
  const { now } = useApp();
  const rows = arr(tab.health);
  const { folded, toggle } = useFold('checks');
  const nUnusual = rows.filter((h) => h && h.verdict === 'unusual').length;
  const nWatch = rows.filter((h) => h && h.verdict === 'watch').length;
  // the collapsed header shows its alerts as status pills ("1 Unusual" red, "1 Watch" amber) next to the count
  const alerts = nUnusual || nWatch ? (
    <span className="fold-pills">
      {nUnusual > 0 && <Pill tone="bad">{nUnusual} Unusual</Pill>}
      {nWatch > 0 && <Pill tone="watch">{nWatch} Watch</Pill>}
    </span>
  ) : null;
  return (
    <Card id="jump-checks" title={`Checks: are the numbers normal? (${rows.length})`} className={folded ? 'is-folded' : ''}
      sub={folded ? <>{alerts}<span className="fold-sum">{rows.length} check{rows.length === 1 ? '' : 's'}.{tab.health_checked_at ? ` Last checked ${ago(tab.health_checked_at, now)}.` : ''}</span></>
        : `Sanity checks: what we see now vs what we'd expect.${tab.health_checked_at ? ` Last checked ${ago(tab.health_checked_at, now)}.` : ''}`}
      right={rows.length ? toggle('the checks') : null}>
      {folded ? null : !rows.length ? <Empty>No checks yet.</Empty> : (
        <TableWrap>
          <table className="stack">
            <thead><tr><th>Metric</th><th>Verdict</th><th className="num">Now</th><th>Expected</th><th>What it means</th><th>Checked</th></tr></thead>
            <tbody>
              {rows.map((h, i) => {
                const v = VERDICT[h.verdict] || { tone: 'neutral', label: h.verdict || '–' };
                return (
                  <tr key={i}>
                    <td className="cell-title"><Words>{h.metric}</Words></td>
                    <td className="cell-state"><Pill tone={v.tone}>{v.label}</Pill></td>
                    <td className="num" data-label="Now">{num(h.now)}</td>
                    <td data-label="Expected">{typeof h.expected === 'number' ? num(h.expected) : h.expected ?? '–'}</td>
                    <td className="why" data-label="What it means">{h.why || '–'}</td>
                    <td className="nowrap" data-label="Checked">{ago(h.checked_at ?? tab.health_checked_at, now)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </TableWrap>
      )}
    </Card>
  );
}

// results are shown once. Each metric is one list of bar rows on one shared scale (ours solid, papers dashed); a row of
// ours opens in place to show who posted it, its setup and its note (the old "Our results" table). The papers themselves (title link,
// authors, year, setup, comparable?, note) are one collapsed disclosure "Sources (n)" (the old "Prior research" table).
function ResultRows({ metric, rows }) {
  const [open, setOpen] = useState({});
  const uid = useId().replace(/[^a-zA-Z0-9_-]/g, '');
  const lower = /loss|error|perplex/i.test(String(metric || ''));
  // every result is listed. Only a finite value (null, "", "72.3%", "pending" are not) gets a bar, enters the scale and can
  // be the best; any other value is shown as written (or "—") with its run, setup and note still one tap away.
  const sc = cmpScale(rows.map((b) => b.value), metric);
  let best = -1;
  rows.forEach((b, i) => { const v = cmpNum(b.value); if (v != null && (best < 0 || (lower ? v < cmpNum(rows[best].value) : v > cmpNum(rows[best].value)))) best = i; });
  return (
    <div className="res-metric">
      <h3 className="res-metric-t">{metric} <span className="muted">· {lower ? 'lower' : 'higher'} is better</span></h3>
      <ul className="cmp-list res-list">
        {rows.map((b, i) => {
          const s = srcOf(b.source);
          const ours = s !== 'research';
          const label = ours ? (b.run || 'Ours') : `${b.title || 'Paper'}${b.year ? ` (${b.year})` : ''}`;
          const v = cmpNum(b.value);
          const shown = cmpValueText(b.value);
          const x0 = v != null ? sc.sx(Math.min(0, v)) : 0, w = v != null ? Math.max(1, Math.abs(sc.sx(v) - sc.sx(0))) : 0;
          const k = `${uid}-${i}`;
          const sn = [b.setup, b.note].filter(Boolean);
          const isOpen = !!open[k];
          const url = !ours ? safeUrl(b.source_url) : null;
          return (
            <li key={b.id ?? k} className={`cmp-row res-row row-src-${s} ${i === best ? 'is-best' : ''} ${isOpen ? 'is-open' : ''} ${v == null ? 'no-num' : ''}`}>
              <div className="cmp-name">
                {ours ? (
                  <button type="button" className="res-open" aria-expanded={isOpen} aria-controls={isOpen ? `res-d-${k}` : undefined}
                    onClick={() => setOpen((o) => ({ ...o, [k]: !o[k] }))}>
                    <span className="chev" aria-hidden="true" /><span className="cmp-label"><Words>{label}</Words></span>
                    <span className="sr-only">{isOpen ? ', hide' : ', show'} setup and note</span>
                  </button>
                ) : <span className="cmp-label" title={label}><Words>{label}</Words></span>}
                {/* provenance on one meta line under every name: a small swatch (the legend above names it) and a plain word */}
                <span className="cmp-meta"><CmpSwatch s={s} /><span className="cmp-meta-t">{CMP_WORD[s]}{url ? <> · {hostOf(url)}</> : null}</span></span>
              </div>
              <div className={`cmp-bar ${v == null ? 'cmp-nobar' : ''}`} aria-hidden="true">{v != null && <i className={`cmp-fill fill-${s}`} style={{ left: `${x0}%`, width: `${w}%` }} />}</div>
              <div className="cmp-val num">{shown != null ? shown : <><span aria-hidden="true">—</span><span className="sr-only">no value posted</span></>}{i === best && <span className="cmp-best nw"> · {lower ? 'lowest' : 'highest'}</span>}</div>
              {ours && isOpen && (
                <dl className="res-detail" id={`res-d-${k}`}>
                  <div><dt>Run</dt><dd>{b.run || <span className="muted">Run not named</span>}</dd></div>
                  <div><dt>By</dt><dd><SourceTag source={b.source} plain /></dd></div>
                  <div><dt>Setup / note</dt><dd>{sn.length ? sn.join(' · ') : '–'}</dd></div>
                </dl>
              )}
            </li>
          );
        })}
      </ul>
      {sc.hi > sc.lo && rows.some((b) => cmpNum(b.value) != null) && <CmpAxis lo={sc.lo} hi={sc.hi} pct={sc.pct} />}
    </div>
  );
}

function Baselines({ baselines }) {
  const ours = baselines.filter((b) => srcOf(b.source) !== 'research');
  const research = baselines.filter((b) => srcOf(b.source) === 'research');
  const metrics = [...new Set([...ours, ...research].map((b) => b.metric))];
  const [srcOpen, setSrcOpen] = useState(false);
  return (
    <Card id="jump-results" className="flat-phone" title="Our results next to prior research" sub="Ours were run here; published numbers come from papers and were not re-run. Open one of ours for its setup and note.">
      {!ours.length && <Empty>No results of our own yet.</Empty>}
      {/* the source key once, at the top of the comparison (rows keep only a small swatch) */}
      {metrics.length > 0 && <SourceKey sources={[...new Set(baselines.map((b) => srcOf(b.source)))]} kind="bar" labels={{ claude: 'Ours (run here)' }} />}
      {metrics.map((m) => (
        <ResultRows key={m} metric={m} rows={[...ours.filter((b) => b.metric === m), ...research.filter((b) => b.metric === m)]} />
      ))}
      <section className="res-sources">
        <button type="button" className="btn btn-quiet btn-disclose res-src-toggle" aria-expanded={srcOpen} aria-controls="res-sources-list"
          disabled={!research.length} onClick={() => setSrcOpen((v) => !v)}>
          <span className="res-src-lab"><CmpSwatch s="research" /><span className="muted">Published research</span> Sources ({research.length})</span><span className="chev" aria-hidden="true" />
        </button>
        {!research.length && <p className="small muted">No published numbers collected yet.</p>}
        {srcOpen && research.length > 0 && (
          <ul className="res-src-list" id="res-sources-list">
            {research.map((b, i) => {
              const url = safeUrl(b.source_url);
              return (
                <li key={b.id ?? i} className="res-src">
                  <p className="res-src-t">{url ? <a href={url} target="_blank" rel="noreferrer noopener">{b.title || hostOf(url)}</a> : (b.title || '–')}
                    {(b.authors || b.year) && <span className="muted"> · {[b.authors, b.year].filter(Boolean).join(', ')}</span>}</p>
                  <p className="res-src-m"><span className="seps"><Seps>
                    <span><Words>{b.metric}</Words> {metricText(b.value)}</span>
                    <span>Setup comparable? {b.comparable == null ? <span className="muted">unknown</span> : b.comparable ? <Pill tone="ok">Yes</Pill> : <Pill tone="neutral">No</Pill>}</span>
                    {b.setup ? <span className="muted">{b.setup}</span> : null}
                    {b.note ? <span className="muted">{b.note}</span> : null}
                  </Seps></span></p>
                </li>
              );
            })}
          </ul>
        )}
      </section>
    </Card>
  );
}

function Decisions({ decisions }) {
  const { now } = useApp();
  const { folded, toggle } = useFold('decisions');
  const newest = decisions.reduce((a, d) => Math.max(a, d && typeof d.created_at === 'number' ? d.created_at : 0), 0);
  return (
    <Card id="jump-decisions" title={`Decisions and why (${decisions.length})`} className={folded ? 'is-folded' : ''}
      sub={folded && decisions.length ? `${decisions.length} decision${decisions.length === 1 ? '' : 's'}, newest ${ago(newest, now)}.` : null}
      right={decisions.length ? toggle('the decisions') : null}>
      {folded ? null : !decisions.length ? <Empty>No decisions recorded yet.</Empty> : (
        <ul className="decisions">
          {[...decisions].sort((a, b) => (b.created_at ?? 0) - (a.created_at ?? 0)).map((d, i) => (
            <li key={d.id ?? i} className={`feed-item feed-src-${srcOf(d.source)}`}>
              <div className="feed-meta"><SourceTag source={d.source} always /><span className="muted">{ago(d.created_at, now)}</span></div>
              <div className="decision-what"><Keep>{typeof d.what === 'string' ? d.what : String(d.what ?? '')}</Keep></div>
              {d.why && <div className="decision-why"><span className="muted">Why: </span><Keep>{typeof d.why === 'string' ? d.why : String(d.why)}</Keep></div>}
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

// desktop: Facts + Session controls are a compact band under the summary (Facts in 2-3 columns), so every
// section below is full width. Phone: one collapsed row with a summary line.
function Facts({ tab, session, jobs, versions, withControls = true, ctlInline = false }) {
  const { now, controls } = useApp();
  const [open, setOpen] = useState(false);     // phone only: the aside starts collapsed under the summary
  const railRef = useRef(null);
  const counts = {};
  jobs.forEach((j) => { const k = jobStateText(j); counts[k] = (counts[k] || 0) + 1; });
  const backends = [...new Set(jobs.map((j) => backendName(j.backend)))];
  const liveJobs = jobs.some((j) => ['running', 'resuming', 'pausing'].includes(j.state));
  const heldJobs = jobs.some((j) => j.state === 'paused' || j.state === 'needs_relaunch');
  const factsSummary = [
    session && session.priority != null ? `Priority ${session.priority}` : null,
    `${jobs.length} job${jobs.length === 1 ? '' : 's'}`,
    !ctlInline && controls && session && session.status !== 'ended' ? (liveJobs || !heldJobs ? 'Pause its jobs' : 'Resume its jobs') : null,
  ].filter(Boolean).join(' · ');
  const derived = [
    ['Session', session ? `${session.name}${session.status && session.status !== 'active' ? ` (${session.status})` : ''}` : 'Unknown'],
    ['Priority', session ? priorityLevel(session.priority) : '–'],
    ['Runs on', backends.length ? backends.join(', ') : 'No jobs yet'],
    ['Jobs', jobs.length ? Object.entries(counts).map(([k, v]) => `${v} ${k.toLowerCase()}`).join(', ') : 'None'],
    ['Versions recorded', String(versions.length)],
    ['Started', ago(tab.created_at, now)],
    ['Last update', ago(tab.updated_at, now)],
  ];
  const nFacts = arr(tab.facts).length + derived.length;
  const lastSpan = nFacts % 4 === 0 ? 1 : 4 - ((nFacts - 1) % 4);
  return (
    <aside className={`facts ${open ? 'is-open' : ''} ${withControls ? '' : 'facts-below'}`} ref={railRef} id={withControls ? undefined : 'jump-facts'}>
      <button type="button" className="btn facts-toggle" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
        <span className="facts-toggle-t">
          <span>Facts{withControls && !ctlInline && controls && session && session.status !== 'ended' ? ' and session controls' : ''}</span>
          <span className="facts-toggle-sum">{factsSummary}</span>
        </span>
        {/* the one "Show ▾" disclosure look (bordered, 44 px on a phone), as Decisions, Checks and Prior research */}
        <span className="facts-toggle-state btn-disclose-look">{open ? 'Hide' : 'Show'}<span className="chev" aria-hidden="true" /></span>
      </button>
      <div className="facts-inner">
      <Card title="Facts" sub="Posted by the session unless marked Research or You.">
        {/* desktop: a clean 4-column grid; the last cell spans what is left of its row (no orphan cell) */}
        <dl className="facts-list facts-grid4">
          {arr(tab.facts).map((f, i) => (
            <div key={`f${i}`} className={`fact fact-src-${srcOf(f.source)}`}>
              <dt>{f.label}{srcOf(f.source) !== 'claude' && <> <SourceTag source={f.source} /></>}</dt><dd>{typeof f.value === 'number' ? num(f.value) : <Keep>{String(f.value ?? '–')}</Keep>}</dd>
            </div>
          ))}
          {derived.map(([k, v], i) => <div key={k} className="fact" style={!withControls && i === derived.length - 1 && lastSpan > 1 ? { gridColumn: `span ${lastSpan}` } : undefined}><dt>{k}</dt><dd>{v}</dd></div>)}
        </dl>
      </Card>
      {withControls && !ctlInline && controls && <controls.SessionControlsCard session={session} />}
      </div>
    </aside>
  );
}

// the best-result tile says "best" with its step, from the run's metric series through metricSummary when the session
// posted one (the same helper as the charts' "Latest" and the comparison's "best"); otherwise the baseline value as posted.
function bestTile(best, state, tab) {
  const ms = Object.values(obj(state.metrics)).filter((m) => m && m.run === best.run && (m.tab_id == null || m.tab_id === tab.id)
    && /acc|score|f1|bleu|auc|top/i.test(String(m.name)) === !/loss|error|perplex/i.test(String(best.metric)));
  const sm = ms.length ? metricSummary(ms[0]) : null;
  const v = sm && sm.best != null ? sm.best : best.value;
  // a percentage metric shows its unit on the hero number (71.8%); the "(%)" then leaves the metric's name
  const mname = String(best.metric ?? '');
  const pctLike = /%|percent/i.test(mname) || (/acc/i.test(mname) && typeof v === 'number' && v > 1 && v <= 100);
  const shown = pctLike ? mname.replace(/\s*\((%|percent)\)\s*/i, ' ').trim() : mname;
  return { k: 'Best result so far', v: `${metricText(v)}${pctLike ? '%' : ''}`, sub: [`best ${shown}`, best.run || null, sm && sm.bestStep != null ? `step ${num(sm.bestStep)}` : null].filter(Boolean), tone: 'claude' };
}

// Under the tab title: where this experiment stands, from data the tab already has.
function Summary({ tab, baselines }) {
  const { state } = useApp();
  const phone = usePhone('(max-width: 720px)');
  const ours = baselines.filter((b) => srcOf(b.source) !== 'research' && typeof b.value === 'number' && isFinite(b.value));
  const metric = ours.length ? ours[0].metric : null;
  const lower = /loss|error|perplex/i.test(String(metric || ''));
  const best = ours.filter((b) => b.metric === metric).reduce((a, b) => (!a || (lower ? b.value < a.value : b.value > a.value) ? b : a), null);
  const plan = arr(tab.plan);
  const nowStep = plan.find((p) => p && p.state === 'running');
  const nextStep = plan.find((p) => p && p.state === 'next');
  const target = tab.idea && typeof tab.idea === 'object' && typeof tab.idea.success === 'string' ? tab.idea.success : null;
  const tiles = [
    best && bestTile(best, state, tab),
    target && { k: 'Target', v: null, sub: target, tone: 'user', wide: true },
    nowStep && { k: 'Working on now', v: null, sub: nowStep.step, tone: 'info', wide: true },
    nextStep && { k: 'Next step', v: null, sub: nextStep.step, tone: 'neutral' },
  ].filter(Boolean);
  if (!tiles.length) return null;
  return (
    <section className="tab-summary" aria-label="Where this stands">
      {/* prose tiles (Target, Working on now) span the row on a phone and show up to 4 lines, then cut between words with
          "more" (opens in place); a tile's text never ends in a partial word. Number tiles stay 2-up. */}
      {tiles.map((t) => (
        <div key={t.k} className={`sum-tile sum-${t.tone} ${t.v ? 'sum-num' : 'sum-prose'} ${t.wide ? 'sum-wide' : ''}`}>
          <div className="sum-k">{t.k}</div>
          {t.v && <div className="sum-v">{t.v}</div>}
          {t.v ? <div className="sum-sub"><Seps>{t.sub}</Seps></div> : <ClampWords className="sum-text" text={t.sub} lines={phone ? 3 : 2} what={t.k.toLowerCase()} />}
        </div>
      ))}
    </section>
  );
}

// the experiment name cut at a word boundary (the full title goes in `title`)
export function shortTitle(t, max = 40) {
  const s = typeof t === 'string' ? t.trim() : '';
  if (s.length <= max) return s;
  const cut = s.slice(0, max + 1);
  const i = cut.lastIndexOf(' ');
  return `${(i > 8 ? cut.slice(0, i) : s.slice(0, max)).replace(/[\s,.;:–-]+$/, '')}…`;
}

// desktop: the same tabs as the tab row, as a small menu under the sticky bar's name button
function TabMenu({ tabs, current, btn, onClose }) {
  const ref = useRef(null);
  const [pos, setPos] = useState(null);
  useLayoutEffect(() => {
    const r = btn.current && btn.current.getBoundingClientRect();
    if (r) setPos({ top: r.bottom + 6, left: Math.max(8, r.left) });
  }, [btn]);
  useEffect(() => { if (pos) ref.current?.querySelector('[aria-current]')?.focus({ preventScroll: true }); }, [pos]);
  useEffect(() => {
    const onDown = (e) => { if (!(ref.current && ref.current.contains(e.target)) && !(btn.current && btn.current.contains(e.target))) onClose(false); };
    const onKey = (e) => {
      if (e.key === 'Escape') { e.preventDefault(); onClose(true); return; }
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        const its = [...(ref.current ? ref.current.querySelectorAll('a') : [])];
        if (!its.length) return;
        e.preventDefault();
        const i = its.indexOf(document.activeElement);
        its[(i + (e.key === 'ArrowDown' ? 1 : -1) + its.length) % its.length].focus();
      }
    };
    const onMove = () => onClose(false);
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    window.addEventListener('resize', onMove);
    return () => { document.removeEventListener('mousedown', onDown); document.removeEventListener('keydown', onKey); window.removeEventListener('resize', onMove); };
  }, [btn, onClose]);
  return createPortal(
    <div className="tab-menu" role="menu" id="tab-menu" aria-label="Switch tab" ref={ref} style={pos ? { top: pos.top, left: pos.left } : { visibility: 'hidden' }}>
      <a role="menuitem" href="#tab=overview" onClick={() => onClose(false)}>Overview</a>
      {tabs.map((t) => (
        <a key={t.id} role="menuitem" href={`#tab=${encodeURIComponent(t.id)}`} aria-current={t.id === current ? 'page' : undefined} onClick={() => onClose(false)}>{t.title || t.id}</a>
      ))}
    </div>,
    document.body,
  );
}

// an in-page jump bar under the summary (sticky; on a phone it scrolls sideways with edge fades and keeps
// the current item in view). Buttons, not hash links: the hash belongs to the tab route.
// once it sticks, it also says which experiment this is, with a switcher (desktop: a menu of the tabs; phone: a slim
// 44 px row above the items that opens the same tab sheet as the header). Scroll-spy: an item is current once its
// heading has crossed the bar's bottom edge. The current item looks like the current overview view.
function JumpBar({ items, tab }) {
  const { state, openTabs } = useApp();
  const tabs = arr(state.tabs).filter((t) => t && t.id != null);
  const barRef = useRef(null);
  const listRef = useRef(null);
  const menuBtn = useRef(null);
  const [cur, setCur] = useState(items[0] && items[0][0]);
  const [edge, setEdge] = useState({ l: false, r: false });
  const [stuck, setStuck] = useState(false);
  const [menu, setMenu] = useState(false);
  const checkEdges = () => {
    const el = listRef.current;
    if (el) setEdge({ l: el.scrollLeft > 2, r: el.scrollLeft + el.clientWidth < el.scrollWidth - 2 });
  };
  useEffect(() => {
    const onScroll = () => {
      const bar = barRef.current;
      if (!bar) return;
      const r = bar.getBoundingClientRect();
      const stickAt = parseFloat(getComputedStyle(bar).top) || 0;
      setStuck(window.scrollY > 0 && r.top <= stickAt + 0.5);
      // the bar's bottom edge plus the band a jump lands a heading in (card scroll-margin + card padding, ~31-37 px),
      // so the item you jumped to is the current one, and scrolling by hand switches as the heading reaches the bar
      const line = r.bottom + 44;
      let best = items[0] && items[0][0];
      for (const [id] of items) {
        const el = document.getElementById(`jump-${id}`);
        const h = el && (el.querySelector('h2') || el);
        if (h && h.getBoundingClientRect().top <= line) best = id;
      }
      const atEnd = window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 4;
      setCur(atEnd && items.length ? items[items.length - 1][0] : best);
    };
    onScroll();
    window.addEventListener('scroll', onScroll, { passive: true });
    window.addEventListener('resize', onScroll);
    const onResize = () => { snapEnd(listRef.current); checkEdges(); };
    window.addEventListener('resize', onResize);
    return () => { window.removeEventListener('scroll', onScroll); window.removeEventListener('resize', onScroll); window.removeEventListener('resize', onResize); };
  }, [items.map((x) => x[0]).join()]);   // eslint-disable-line react-hooks/exhaustive-deps
  useLayoutEffect(() => {                   // keep the current item fully visible in the scrolling row (horizontally only)
    const el = listRef.current;
    snapEnd(el);                            // the far end of the row is a snap point too
    const a = el && el.querySelector('[aria-current]');
    if (a) {
      const l = a.offsetLeft - el.offsetLeft, r = l + a.offsetWidth;
      // rest on a snap point (item start - 16 px scroll-padding), so no part of a label shows at the left edge
      if (l < el.scrollLeft + 16) el.scrollLeft = Math.max(0, l - 16);
      else if (r > el.scrollLeft + el.clientWidth - 16) el.scrollLeft = Math.max(0, l - 16);
    }
    checkEdges();
  }, [cur, stuck]);
  useEffect(() => { if (!stuck) setMenu(false); }, [stuck]);
  const go = (id) => {
    if (!document.getElementById(`jump-${id}`)) return;
    setCur(id);
    window.dispatchEvent(new CustomEvent('mlp:open-section', { detail: id }));      // a folded phone section opens first
    requestAnimationFrame(() => requestAnimationFrame(() => {
      const el = document.getElementById(`jump-${id}`);
      if (!el) return;
      el.scrollIntoView({ block: 'start', behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
      const h = el.querySelector('h2');
      if (h) { h.setAttribute('tabindex', '-1'); h.focus({ preventScroll: true }); }
    }));
  };
  const title = (tab && tab.title) || '';
  const closeMenu = (refocus) => { setMenu(false); if (refocus && menuBtn.current) menuBtn.current.focus(); };
  const phone = typeof window !== 'undefined' && window.matchMedia && window.matchMedia('(max-width: 720px)').matches;
  return (
    <nav className={`jumpbar chipnav ${stuck ? "is-stuck" : ""}`} aria-label="On this page" ref={barRef}>
      {!phone && <div className="jump-ctx" aria-hidden={stuck ? undefined : 'true'}>
        {/* the way back to the overview comes first */}
        {/* on a phone the arrow alone (aria-label "Back to Live jobs"), so the experiment name has room */}
        <a className="jump-back" href="#tab=overview" aria-label="Back to Live jobs" title="Back to Live jobs" tabIndex={stuck ? undefined : -1}><span className="jump-back-i" aria-hidden="true">←</span><span className="jump-back-t" aria-hidden="true">Live jobs</span></a>
        <button type="button" ref={menuBtn} className="jump-tab-btn" title={title} tabIndex={stuck ? undefined : -1}
          aria-expanded={phone ? undefined : menu} aria-controls={!phone && menu ? 'tab-menu' : undefined}
          aria-label={`Switch tab. Now showing ${title}, ${tabs.length + 1} tabs`}
          onClick={() => { if (phone) { if (openTabs) openTabs(); } else setMenu((v) => !v); }}>
          <FitText as="span" className="jump-tab-v" text={shortTitle(title)} />
          <span className="chev" aria-hidden="true" />
        </button>
      </div>}
      {/* jump links, not tabs: a muted "Jump to" label (desktop), then the items */}
      <span className="jump-label" aria-hidden="true">Jump to</span>
      {/* the same chip row as the Overview views, on desktop and phone (the phone picker and its
          sheet are gone): label + count badge, the section in view filled (scroll-spy), Jobs outlined in amber while one of this tab's
          jobs needs you; a click scrolls there. Buttons with aria-current="location" (they move within the page, not tabs);
          Left / Right / Home / End move between chips. Phone: one sideways-scrolling row, sticky as header row 2 */}
      <div className={`jump-scroll ${edge.l ? 'fade-l' : ''} ${edge.r ? 'fade-r' : ''}`}>
        <div className="jump-list chip-row" ref={listRef} onScroll={checkEdges} onKeyDown={chipKeys}>
          {items.map(([id, label, count, tone]) => (
            <button key={id} type="button" data-chip="" className={`jump-item chip ${cur === id ? 'is-active' : ''} ${tone ? `tone-${tone}` : ''}`}
              aria-current={cur === id ? 'location' : undefined} onClick={() => go(id)}
              title={tone === 'watch' ? `${label}: holds a job that needs attention` : undefined}>
              {label}{count != null && <>{' '}<span className="secnav-count chip-n">{count}</span></>}
            </button>
          ))}
        </div>
      </div>
      {menu && !phone && <TabMenu tabs={tabs} current={tab && tab.id} btn={menuBtn} onClose={closeMenu} />}
    </nav>
  );
}

// on a phone the header's page switcher names the tab ("<tab> ▾", with [←]), so the title is not repeated on the page:
// the H1 is the tab title itself, for screen readers only. Desktop: a plain H1.
function TabTitle({ tab, phone }) {
  if (!phone) return <h1>{tab.title}</h1>;
  return <h1 className="tab-h1">{tab.title}</h1>;
}

export default function SessionTab({ tab }) {
  const { state, sessionsById, controls } = useApp();
  const phone = usePhone('(max-width: 720px)');
  const session = sessionsById[tab.session_id];
  const events = arr(state.events).filter((e) => e.tab_id === tab.id);
  // the tab's jobs in the same bucket order as All jobs (Needs you, Running, Queued, Paused, Finished)
  const board = useMemo(() => buildBoard(state), [state]);
  const jobs = sortByBucket(arr(state.jobs).filter((j) => j && j.id != null && j.tab_id === tab.id), board, controls);
  const versions = arr(state.versions).filter((v) => v.tab_id === tab.id);
  const panels = arr(state.panels).filter((p) => p && p.tab_id === tab.id);
  const baselines = arr(tab.baselines).length ? arr(tab.baselines) : arr(state.baselines).filter((b) => b.tab_id === tab.id);

  // desktop: the session controls (priority + pause its jobs) sit in the title row on the right (no separate card);
  // Jobs come right after the summary, and Facts (a 4-column grid) below Jobs. Phone: unchanged (one collapsed Facts row
  // with the controls inside, above the section picker).
  const headCtl = !phone && controls && session && session.status !== 'ended';
  // phone: Priority (segmented) and "Pause its jobs" sit inline in a compact session row above Facts; only Facts folds
  const facts = <Boundary label="Facts"><Facts tab={tab} session={session} jobs={jobs} versions={versions} withControls={phone} ctlInline={phone} /></Boundary>;
  const phoneCtl = phone && controls && session && session.status !== 'ended';
  // on a phone the jump bar is row 2 of the sticky header ("Jobs · 5 ▾"), right under row 1 from the first view on
  const jumpBar = (
    <Boundary label="Jump bar"><JumpBar tab={tab} items={[
      ['jobs', 'Jobs', jobs.length || null, jobs.some((j) => board.attention.some((a) => a.job.id === j.id)) ? 'watch' : null], ...(phone ? [] : [['facts', 'Facts']]), ['updates', 'Updates'], ['idea', 'Idea'], ['plan', 'Plan'], ['decisions', 'Decisions', arr(tab.decisions).length || null],
      ['checks', 'Checks', arr(tab.health).length || null], ['results', 'Results'], ...(panels.length ? [['charts', 'Charts']] : []),
    ]} /></Boundary>
  );
  return (
    <DetailProvider>
    <div className="tab-page">
      {phone && <TabTitle tab={tab} phone />}
      {phone && jumpBar}
      <Boundary label="Tab heading">
        <div className={`tab-head ${headCtl ? 'has-ctl' : ''}`}>
          <div className="tab-head-t">
            {!phone && <TabTitle tab={tab} phone={false} />}
            <p className="muted">{session ? <>Run by <b>{session.name}</b>{session.task ? <> · <Keep>{session.task}</Keep></> : ''}</> : 'Session no longer listed'}</p>
          </div>
          {!import.meta.env.VITE_PUBLIC && headCtl && <div className="tab-head-ctl" aria-label="Session controls (apply to every job of this session)" role="group"><controls.SessionControls session={session} seg /></div>}
        </div>
      </Boundary>
      <Boundary label="Summary"><Summary tab={tab} baselines={baselines} /></Boundary>
      {!import.meta.env.VITE_PUBLIC && phoneCtl && (
        <section className="tab-session-row" aria-label="Session controls (apply to every job of this session)">
          <controls.SessionControls session={session} seg />
        </section>
      )}
      {phone && facts}
      {!phone && jumpBar}
      {/* the tab's jobs come right after the summary, at full width */}
      <Card id="jump-jobs" className="flat-phone" title="Live and recent jobs"
        right={controls && <a className="ml-link" href={'#tab=overview&view=history&experiment='+encodeURIComponent(tab.id)}>Full job history →</a>}>
        <JobsTable jobs={jobs} showSession={false} showTab={false} />
      </Card>
      {!phone && facts}
      {/* the story (new items, idea, plan, decisions) next to a sticky Facts / Session controls rail;
          the wide parts (checks, results, charts) below it at full width */}
      <div className="tab-layout tab-layout-full">
        <div className="tab-main">
          <Boundary label="Since you last looked"><SinceLastLooked tab={tab} events={events} /></Boundary>
          <Boundary label="The idea"><Idea idea={tab.idea} /></Boundary>
          <Boundary label="The plan"><Plan plan={arr(tab.plan)} /></Boundary>
          <Boundary label="Decisions and why"><Decisions decisions={arr(tab.decisions)} /></Boundary>
        </div>
      </div>
      <div className="tab-full">
        <Boundary label="Are the numbers normal?"><Health tab={tab} /></Boundary>
        <Boundary label="Our results next to prior research"><Baselines baselines={baselines} /></Boundary>
        {panels.length > 0 && (
          <Card id="jump-charts" className="flat-phone" title="Charts and tiles from this session">
            <PanelGrid panels={panels} empty="" />
          </Card>
        )}
      </div>
    </div>
    </DetailProvider>
  );
}
