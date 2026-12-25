// Overview tab: a fixed layout. Sessions can only fill the three panel zones.
import { Machine } from './platform.js';
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { PanelGrid, zoneOf } from './panels.jsx';
import {
  ago, ageSec, arr, duration, gb, jobStateText, jobTone, mb, num, obj, pct, priorityText,
  checkpointTone, eventSrc, QUOTA_LOW, whyPaused,
} from './format.js';
import { Boundary, Card, CollapsibleCard, Empty, FitText, Keep, MoreText, cutWords, Meter, PHONE_MQ, Pill, Progress, Seps, snapEnd, chipKeys, SourceTag, TableWrap, TOUCH, useApp, useLive, usePhone, Words } from './ui.jsx';

// "Process exited with code 137 (out of memory) · ended 5.3 h ago": the reason's last word, the "·" and "ended …" never
// break apart, so a wrapped line neither ends nor starts with the separator
function failEnded(why, when) {
  const k = why.lastIndexOf(' ');
  return <>{k > 0 ? why.slice(0, k + 1) : ''}<span className="nw">{k > 0 ? why.slice(k + 1) : why} · ended {when}</span></>;
}
import { SOURCE_KEY } from './charts.jsx';
import { AttentionList, barTone, buildBoard, DetailProvider, endingText, etaText, History, jobBucket, JobFlags, jobMetrics, LANES, LeaseMeters, metricLine, ownerWords, PausedPill, sessionHue, PausedList, resumeHow, ResumeLine, plainQueueReason, QueueBoard, relaunchedSet, RunningNow, SessionTag, useDetail, wasRelaunched } from './Board.jsx';
import { Blank, Search } from './Workspace.jsx';
import { Icon } from './Icon.jsx';

const BACKEND = { get mac() { return Machine(); }, colab: 'Colab', kaggle: 'Kaggle' };
export const backendName = (b) => BACKEND[b] || b || '–';

export function TabLink({ tabId, children }) {
  const { tabsById } = useApp();
  const t = tabsById[tabId];
  if (!t) return children ?? null;
  return <a className="tab-link" href={`#tab=${encodeURIComponent(tabId)}`}>{children ?? t.title}</a>;
}

function OffBadge({ backend }) {
  const { state } = useApp();
  const b = obj(obj(state.settings).backends);
  if (!state.settings || b[backend] !== false) return null;
  return <Pill tone="neutral">Switched off in settings</Pill>;
}

// the guard's reason when it says nothing but the swap growth the swap bar already shows
// ("Swap grew 48 MB since the start (limit 64 MB)"); anything joined to it (";", " and ", another clause) keeps the reason visible
const SWAP_ONLY_RE = /^swap grew (by )?[\d.,]+ ?[kmg]i?b( since (the )?start)?( \(limit [\d.,]+ ?[kmg]i?b\))?\.?$/i;
function MacCard({ board }) {
  const { state, controls } = useLive();
  const m = obj(state.mac);
  const usedGb = m.ram_total_gb != null && m.ram_available_gb != null ? m.ram_total_gb - m.ram_available_gb : null;
  const pressure = { normal: ['ok', 'Normal'], warn: ['watch', 'Tight'], critical: ['bad', 'Critical'] }[m.pressure] || ['neutral', m.pressure || 'unknown'];
  const guard = obj(state.guard);
  const swapTone = { ok: 'neutral', watch: 'watch', tripped: 'bad' }[guard.status] || 'neutral';
  const baseline = guard.swap_baseline_mb;
  // the swap bar is scaled to the guard's limit (baseline + allowed growth), with the limit drawn as a tick like the fan
  // bars: the limit sits at 80% of the bar. Colours: slate normally, amber while the guard watches, red when tripped.
  const growth = isFinite(obj(state.settings).swap_growth_mb) && obj(state.settings).swap_growth_mb > 0 ? +obj(state.settings).swap_growth_mb
    : (() => { const mm = /limit (\d+(?:\.\d+)?) ?MB/i.exec(typeof guard.reason === 'string' ? guard.reason : ''); return mm ? +mm[1] : null; })();
  const swapLimit = growth != null && (guard.mode === 'growth' || guard.mode == null) ? (baseline > 0 ? baseline : 0) + growth : null;
  // the swap bar is scaled to the guard limit itself (64 MB = 100%), its label "48 MB of 64 MB guard limit"
  const swapScale = swapLimit || null;
  const limit = chip => {
    const n = controls?.usageLimit(state,chip);
    return n ? {limit:n/100,limitLabel:'Limit '+n+'%'} : {};
  };
  return (
    <Card title={Machine()} className="computer computer-mac" sub={m.cores ? `${m.cores} CPU cores · this computer` : 'This computer'}
      right={<><OffBadge backend="mac" />{controls && <controls.LimitsButton/>}</>}>
      <div className="mac-meters">
      <Meter label="CPU" value={pct(m.cpu_pct)} frac={m.cpu_pct == null ? null : m.cpu_pct / 100} {...limit('cpu')} />
      <Meter label="GPU" value={pct(m.gpu_pct)} frac={m.gpu_pct == null ? null : m.gpu_pct / 100} {...limit('gpu')} />
      <Meter label="Memory (RAM)" value={usedGb != null ? `${gb(usedGb)} of ${gb(m.ram_total_gb)}` : '–'}
        frac={usedGb != null ? usedGb / m.ram_total_gb : null} tone={pressure[0] === 'ok' ? 'neutral' : pressure[0]}
        note={<>Memory pressure: <Pill tone={pressure[0]}>{pressure[1]}</Pill></>} />
      <Meter label="Swap in use" value={swapLimit ? `${mb(m.swap_used_mb)} of ${mb(swapLimit)} guard limit` : mb(m.swap_used_mb)}
        frac={swapScale ? m.swap_used_mb / swapScale : m.swap_total_mb ? m.swap_used_mb / m.swap_total_mb : null} tone={swapTone}
        note={<>Swap = memory spilled to disk. It slows everything down, so jobs pause before it grows.
          {baseline > 0 && ` ${mb(baseline)} was already there when the coordinator started; only growth above that counts.`}</>} />
      </div>
      {/* the memory guard's state, mode and reason are here too (the read-only header pill is not a button) */}
      {guard.status && (
        <div className="guard-row">
          <div className="kv"><span>Memory guard</span><b><Pill tone={{ ok: 'ok', watch: 'watch', tripped: 'bad' }[guard.status] || 'neutral'}>{{ ok: 'OK', watch: 'Watching', tripped: 'Tripped' }[guard.status] || String(guard.status)}</Pill>{guard.mode ? <span className="muted guard-mode"> · {String(guard.mode)} mode</span> : null}</b></div>
          {/* the guard's "Swap grew 48 MB since the start (limit 64 MB)" repeats the swap bar's label, so it is said once
              (the bar); any other reason is shown, and the header's Guard details still carry it */}
          {/* only the exact swap sentence is hidden; a joined reason ("swap grew by 80 MB; memory pressure critical") stays */}
          {typeof guard.reason === 'string' && guard.reason && !(swapLimit && SWAP_ONLY_RE.test(guard.reason.trim())) && <p className="small muted guard-why">{guard.reason}</p>}
        </div>
      )}
      <LeaseMeters b="mac" board={board} />
      {controls && <controls.MacHeat />}
    </Card>
  );
}

function CloudCard({ backend, board }) {
  const { state, now, sessionsById } = useApp();
  const c = obj(state.cloud)[backend];
  const name = backendName(backend);
  const sub = backend === 'colab' ? 'Google Colab (free cloud GPU)' : 'Kaggle notebooks (free cloud GPU)';
  if (!c) {
    return (
      <Card title={name} className={`computer computer-${backend}`} sub={sub} right={<OffBadge backend={backend} />}>
        <Empty>No session has reported {name} capacity yet.</Empty>
        <LeaseMeters b={backend} board={board} cloudGpuOnly />
      </Card>
    );
  }
  const vramFrac = c.vram_total_gb ? c.vram_used_gb / c.vram_total_gb : null;
  const heldLease = board.granted.find((l) => l.backend === backend && (l.gpu === true || l.gpu === 1));
  const heldIdle = heldLease && !(c.vram_used_gb > 0) ? (heldLease.vram_gb > 0 ? heldLease.vram_gb : c.vram_total_gb || null) : null;
  const reportedAt = c.ts ?? c.updated_at ?? c.created_at;
  const reporter = c.session_id && sessionsById[c.session_id];
  return (
    <Card title={name} className={`computer computer-${backend}`} sub={sub} right={<OffBadge backend={backend} />}>
      <div className="kv"><span>GPU</span><b>{c.gpu ? `${c.gpu_count > 1 ? `${c.gpu_count} × ` : ''}${c.gpu}` : 'None'}</b></div>
      {/* a slot held by a job that isn't running reads "15 GB held · idle" (was "0.0 GB of 15 GB", which read as free) */}
      <Meter label="GPU memory (VRAM)" value={heldIdle ? `${gb(heldIdle)} held · idle` : c.vram_total_gb ? `${gb(c.vram_used_gb ?? 0)} of ${gb(c.vram_total_gb)}` : '–'} frac={vramFrac} held={!!heldIdle} />
      {backend === 'colab' && (
        <div className="kv"><span>Runtime left</span><b>{c.runtime_left_min == null ? '–' : c.runtime_left_min <= 0 ? 'None (used up)' : duration(c.runtime_left_min * 60)}</b></div>
      )}
      {backend === 'kaggle' && (
        <Meter label="Weekly GPU quota left"
          value={c.weekly_quota_total_h ? `${num(c.weekly_quota_left_h)} h of ${num(c.weekly_quota_total_h)} h` : '–'}
          frac={c.weekly_quota_total_h ? c.weekly_quota_left_h / c.weekly_quota_total_h : null}
          tone={c.weekly_quota_total_h && c.weekly_quota_left_h / c.weekly_quota_total_h < QUOTA_LOW ? 'watch' : 'neutral'} />
      )}
      {(reporter || reportedAt) && (
        <p className="small muted">Reported{reporter ? ` by ${reporter.name}` : ''}{reportedAt ? ` ${ago(reportedAt, now)}` : ''}</p>
      )}
      <LeaseMeters b={backend} board={board} cloudGpuOnly />
    </Card>
  );
}

function Sessions() {
  const {state,board,now,controls} = useApp();
  const {open} = useDetail();
  const [query,setQuery] = useState('');
  const [showOld,setOld] = useState(false);
  const [limit,setLimit] = useState(20);
  const live = new Map();
  for (const j of Object.values(board.byId)) {
    if (!j.session_id || j.state==='finished') continue;
    if (!live.has(j.session_id)) live.set(j.session_id, []);
    live.get(j.session_id).push({job:j, bucket:jobBucket(board,j,controls,state)});
  }
  const active = s => s.status === 'active' && (ageSec(s.last_heartbeat,now) ?? 0) < 120;
  const hasJobs = s => live.has(s.id);
  const sessions = arr(state.sessions).filter(Boolean);
  const current = sessions.filter(s=>active(s) || hasJobs(s) || arr(s.leases).length);
  const inactive = sessions.filter(s=>!current.includes(s));
  const term = query.trim().toLowerCase();
  const list = (showOld ? inactive : current).filter(s=>[s.name,s.task,s.id,
    ...(live.get(s.id)||[]).flatMap(({job})=>[job.id,job.label,job.explanation])]
    .some(t=>String(t||'').toLowerCase().includes(term)))
    .sort((a,b)=> Number(hasJobs(b))-Number(hasJobs(a)) || (b.last_heartbeat||0)-(a.last_heartbeat||0));
  return <section id="sec-sessions">
    <div className="ml-toolbar">
      <div className="ml-switch" role="group" aria-label="Filter agents">
        <button className="ml-filter" aria-pressed={!showOld} onClick={()=>{setOld(false);setLimit(20);}}>Current <span>{current.length}</span></button>
        <button className="ml-filter" aria-pressed={showOld} onClick={()=>{setOld(true);setLimit(20);}}>Inactive <span>{inactive.length}</span></button>
      </div>
      <Search value={query} onChange={q=>{setQuery(q);setLimit(20);}} placeholder="Search agents"/>
    </div>
    {showOld && <p className="ml-scope">Recent sessions and owners of saved experiments. Find older work by agent name in History.</p>}
    <div className="ml-box">
      {list.length ? <ul className="ml-agents">
        {list.slice(0,limit).map(s=>{
          const jobs = live.get(s.id) || [];
          const duplicate = jobs.some(({job}) => job.label===s.task || job.explanation===s.task);
          const status = active(s) ? 'Connected' : s.status === 'ended' ? 'Ended' : 'Disconnected';
          const details = [status, jobs.length>1 && jobs.length+' jobs'].filter(Boolean);
          return <li key={s.id}>
            <div className="ml-agent-top">
              <h2>{s.name || s.id}</h2>
              <span className={'ml-status ' + (active(s) ? 'is-running':'is-paused')}><span className="ml-dot"/>{details.join(' · ')}</span>
              <time>Last contact {ago(s.last_heartbeat,now)}</time>
            </div>
            {s.task && !duplicate && <MoreText className="ml-purpose" lines={2}>{s.task}</MoreText>}
            {jobs.length>0 && <div className="ml-agent-work">{jobs.map(({job,bucket})=>
              <button key={job.id} className="ml-link" type="button" onClick={e=>open({job:job.id},e.currentTarget)} aria-haspopup="dialog">
                <span className={'ml-status is-'+bucket.key}><span className="ml-dot"/>{bucket.state || bucket.label}</span>
                <span>{job.label}</span><Icon name="next" size={14}/>
              </button>)}</div>}
            {arr(s.tab_ids).length>0 && <div className="ml-agent-tabs">{s.tab_ids.map(id=><TabLink key={id} tabId={id}/>)}</div>}
            {controls && !showOld && s.status !== 'ended' && <details className="ml-agent-controls">
              <summary>Agent controls</summary>
              <controls.SessionControls session={s}/>
            </details>}
          </li>;
        })}
      </ul> : <Blank icon="agent" title={query?'No matching agents':showOld?'No inactive agents':'No current agents'}/>}
      {limit<list.length && <button className="ml-load" onClick={()=>setLimit(n=>n+20)}>Show more</button>}
    </div>
  </section>;
}

const BUCKET_RANK = { needs: 0, running: 1, queued: 2, paused: 3, other: 3, finished: 4 };
export function sortByBucket(jobs, board, controls) {
  const key = (j) => {
    const b = jobBucket(board, j, controls);
    const lane = b.key === 'queued' ? Math.max(0, LANES.indexOf(b.row.backend)) : 0;
    // Paused in the board's order (a job that keeps a queue place first, #1 before #2; then the newest pause)
    if (b.key === 'paused') return [BUCKET_RANK.paused, 0, board.paused.findIndex((x) => x.id === j.id), 0];
    return [BUCKET_RANK[b.key] ?? 3, lane, b.key === 'queued' ? b.pos : 0, -(j.updated_at ?? 0)];
  };
  const keyed = jobs.map((j) => [key(j), j]);
  keyed.sort((x, y) => { for (let i = 0; i < 4; i++) if (x[0][i] !== y[0][i]) return x[0][i] - y[0][i]; return 0; });
  return keyed.map((x) => x[1]);
}

// the Controls cell is the fixed action grid [primary][secondary][⋯][Cancel]; ⋯ always holds "Details" (opens the job's
// drawer). phone All jobs card = line 1 the full-width title; line 2 the state pill + machine · session (muted) and the
// state's primary action on the right; line 3 the reason, up to 2 lines, cut only between words. Tapping the card opens it.
export function JobsTable({ jobs, showSession = true, showTab = true, compact = false }) {
  const ctx = useApp();
  const { now, controls, sessionsById, state } = ctx;
  const board = useMemo(() => buildBoard(state), [state]);
  const relaunched = useMemo(() => relaunchedSet(state.events), [state.events]);
  const { open: openDetail } = useDetail();
  const phone = usePhone();
  if (!jobs.length) return <Empty>No live or recently finished jobs.</Empty>;
  const finN = jobs.filter((j) => j.state === 'finished').length;
  const firstFin = jobs.find((j) => j.state === 'finished');
  return (
    <TableWrap>
      <table className={`jobs stack ${compact ? 'jobs-compact' : ''}`}>
        <thead>
          <tr>
            {/* no "Last saved" column: "saved 6 min ago" is in the progress line; Controls sized to content */}
            <th>Job</th><th>State and why</th>{controls && <th className="th-actions">Controls / result</th>}
            <th>Progress</th>
          </tr>
        </thead>
        <tbody>
          {jobs.map((j) => {
            const ck = checkpointTone(j, now);
            const b = jobBucket(board, j, controls, state);
            const why = b.key === 'queued'
              ? ((controls && controls.queueWhy && controls.queueWhy(b.row, b.idx, b.group, ctx)) || plainQueueReason(b.row, b.idx, b.group, ctx))
              : b.key === 'needs' ? null
                // a paused job's line is how it resumes and its queue rank; the pill carries the cause (never repeated)
                : b.key === 'paused' ? <ResumeLine how={resumeHow(j, controls, state)} rank={b.rank} />
                  : (controls && controls.heatPauseText(j)) || ownerWords(whyPaused(j), controls);
            const s = sessionsById[j.session_id];
            // a collapsed phone row keeps one muted line: where · session · the reason or the ETA
            const eta = j.state === 'running' ? etaText(j) : null;
            // a failed job's card names the failure (was only "ended … ago")
            const failWhy = b.key === 'finished' && j.end_reason === 'failed' ? whyPaused(j) : '';
            const reason = b.key === 'needs' ? b.blocker && b.blocker.text : b.key === 'running' ? (eta ? eta.text : null)
              : b.key === 'finished' ? (failWhy ? failEnded(failWhy, ago(j.updated_at, now)) : `ended ${ago(j.updated_at, now)}`) : why || (b.blocker && b.blocker.text) || b.place;
            // the pill row names the machine only; the session is its own line under the bar (one phone card anatomy:
            // title + pills / bar + % / session / reason or meta / actions). A finished job is a one-line row (name · ending · when).
            const line = backendName(j.backend);
            const fin = b.key === 'finished';
            // a finished job is the same one-line row in All jobs and tab Jobs (name, then ending pill · when, muted)
            const rc = compact || fin;
            // the desktop Controls cell of a finished job shows its result (best metric, else how it ended), not a dash
            const fml = fin ? metricLine(jobMetrics(state, j)) : null;
            const finResult = fin ? (fml ? fml.join(' · ') : endingText(j, wasRelaunched(relaunched, j), !!controls)) : null;
            // on a phone the whole card opens the job's drawer (it has every detail); no separate chevron
            return (
              <tr key={j.id} className={[rc ? 'is-compact' : '', fin ? 'is-finished fin-row' : '', j === firstFin ? 'fin-first' : '', b.key === 'paused' ? 'is-paused-row' : ''].filter(Boolean).join(' ') || undefined}
                onClick={rc ? (e) => { if (!e.target.closest('button, a, select, input, textarea, label, [role="menu"]') && window.matchMedia(PHONE_MQ).matches) openDetail({ job: j.id }, e.currentTarget.querySelector('.job-name-btn')); } : undefined}>
                <td className="job-label cell-title">
                  {/* phone: the finished group opens with its heading "Finished (n)" */}
                  {j === firstFin && <span className="fin-head" role="heading" aria-level={3}>Finished ({finN})</span>}
                  <span className="job-name">{rc
                    ? <button type="button" className="job-name-btn" aria-haspopup="dialog" onClick={(e) => { e.stopPropagation(); openDetail({ job: j.id }, e.currentTarget); }}><Words>{j.label || j.id}</Words></button>
                    : <Words>{j.label || j.id}</Words>}</span>
                  {j.explanation && <MoreText lines={2} className="ml-purpose">{j.explanation}</MoreText>}
                  {rc && (
                    <div className="job-line2">
                      {b.key === 'paused' ? <PausedPill job={j} /> : <Pill tone={b.tone}>{b.state || b.label}{b.key === 'finished' && wasRelaunched(relaunched, j) ? ' · relaunched' : ''}</Pill>}
                      <span className="job-line">{line}</span>
                    </div>
                  )}
                  {/* the phone card's JobFlags pills, under the title / state line (Slowed (fans), Checkpoint overdue,
                      Stops after next save); the saved time is in the meta line only */}
                  {compact && <JobFlags job={j} className="job-warns" />}
                  {/* the reason wraps in full (no ellipsis); past 3 lines it folds with the description's "more" */}
                  {rc && fin && typeof j.updated_at === 'number' && <span className="job-when-p">{ago(j.updated_at, now)}</span>}
                  {compact && !fin && s && <div className="job-sess-p"><SessionTag id={j.session_id} /></div>}
                  {compact && reason && <MoreText className="job-reason" lines={3} what="reason">{reason}</MoreText>}
                  {/* phone paused card: one muted line "session · how it resumes · #n" (replaces the session line and the
                      resume line there; both stay on a wide screen and in the drawer) */}
                  {compact && b.key === 'paused' && <p className="job-pline"><span className="seps"><Seps>
                    {s ? <SessionTag id={j.session_id} /> : null}<span>{resumeHow(j, controls, state)}</span>{b.rank ? <span>{b.rank}</span> : <span className="c-pline-where">on {backendName(j.backend)}</span>}
                  </Seps></span></p>}
                  {/* the collapsed phone card carries [primary] [⋯] for every unfinished job, so Details, Stop after
                      epoch and Cancel job… are one ⋯ away without opening the card */}
                  {compact && phone && controls && j.state !== 'finished' && <div className="job-line-act"><controls.JobControls job={j} onDetails={() => openDetail({ job: j.id })} /></div>}
                  <div className="job-sub">
                    <span>{backendName(j.backend)}</span>
                    {showSession && <span>{s ? <SessionTag id={j.session_id} /> : '–'}</span>}
                    {showTab && j.tab_id && <span><TabLink tabId={j.tab_id} /></span>}
                  </div>
                </td>
                <td className="cell-state">
                  <div className="st-badges">
                    {/* the job's own state label ("Needs relaunch"), as on Now and in the drawer.
                        a relaunched finished job says so, as in History ("Failed · relaunched") */}
                    {b.key === 'paused' ? <PausedPill job={j} /> : <Pill tone={b.tone}>{b.state || b.label}{b.key === 'finished' && wasRelaunched(relaunched, j) ? ' · relaunched' : ''}</Pill>}
                  </div>
                  {/* the modifiers as JobFlags pills right under the state pill (desktop rows, tab Jobs on a phone) */}
                  <JobFlags job={j} className="st-flags" />
                  <div className="st-why">
                    {b.blocker && <div className={`why-text held-why tone-${b.blocker.tone}`}>{b.blocker.text}</div>}
                    {why && <div className="why-text">{why}</div>}
                    {b.place && b.key !== 'paused' && <div className="why-text place-text">{b.place}</div>}
                  </div>
                </td>
                {/* a finished job has no actions: a muted dash that says so (not a blank cell) */}
                {controls && <td className="cell-actions">{j.state === 'finished'
                  ? <span className="no-actions fin-result" title="No actions (finished)"><span className="sr-only">No actions. Result: </span>{finResult}</span>
                  : compact && phone ? null   /* on the phone card these controls sit on the card's action line */
                    : <controls.JobControls job={j} grid onDetails={() => openDetail({ job: j.id })} />}</td>}
                <td className="cell-progress">
                  <Progress value={j.progress ?? (j.total_steps ? j.step / j.total_steps : null)}
                    tone={b.key === 'attention' || b.key === 'needs' ? 'needs' : barTone(j)} />
                  <div className="small muted step-line">
                    <span className="seps"><Seps>
                      {`${j.step != null ? `step ${num(j.step)}` : 'no steps yet'}${j.total_steps ? ` of ${num(j.total_steps)}` : ''}`}
                      {j.epoch != null ? `epoch ${num(j.epoch)}` : null}
                      <span className="saved-at">{j.last_checkpoint_at ? `saved ${ago(j.last_checkpoint_at, now)}` : 'not saved yet'}</span>
                    </Seps></span>
                  </div>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </TableWrap>
  );
}

const txtName = (s) => (typeof s.name === 'string' && s.name) || (typeof s.id === 'string' ? s.id : '');

const LEVEL = { info: ['neutral', 'Info'], warn: ['watch', 'Warning'], error: ['bad', 'Error'] };

export function Activity({ events, limit = 25 }) {
  // the overview passes limit 10; "Show all N" opens the rest
  const { now, sessionsById } = useApp();
  const [more, setMore] = useState(false);
  if (!events.length) return <Empty>Nothing has happened yet.</Empty>;
  const shown = more ? events : events.slice(0, limit);
  return (
    <>
      <ul className="feed act-feed">
        {shown.map((e) => {
          const lv = LEVEL[e.level] || LEVEL.info;
          return (
            // one fixed grid so every message starts at the same x. Desktop: [time 72][source chip 140][severity dot 16]
            // [message][tab link]. Phone: line 1 = source chip, dot, time; line 2 = the message; line 3 = the tab link.
            <li key={e.id ?? `${e.created_at}${e.msg}`} className={`feed-item act-row feed-src-${eventSrc(e)}`}>
              <time className="act-time">{ago(e.created_at, now)}</time>
              <span className="act-who">
                <SourceTag source={e.source} system={eventSrc(e) === 'system'} plain={!(e.session_id && sessionsById[e.session_id])} />
                {e.session_id && sessionsById[e.session_id] && <span className="act-src" title={String(sessionsById[e.session_id].name)}>{sessionsById[e.session_id].name}</span>}
              </span>
              {/* (R1, F293 restored): warnings and errors say so in words ("● Warning").
                  info rows have no dot and no reserved column; a level badge sits before the message, in its cell
                  (desktop), or on line 1 (phone) */}
              <span className="act-body">
                {lv[0] !== 'neutral' && <span className={`act-dot act-lvl tone-${lv[0]}`} aria-label={lv[1]} title={lv[1]}>{lv[1]}</span>}
                <span className="feed-msg act-msg">{e.msg}</span>
              </span>
              {e.tab_id ? <span className="act-sub"><TabLink tabId={e.tab_id} /></span> : <span className="act-sub is-empty" aria-hidden="true" />}
            </li>
          );
        })}
      </ul>
      {events.length > limit && (
        <button type="button" className="btn btn-quiet btn-more" aria-expanded={more} onClick={() => setMore((v) => !v)}>
          {more ? 'Show fewer' : `Show all ${events.length}`}<span className="chev" aria-hidden="true" />
        </button>
      )}
    </>
  );
}

// A result can describe a sample count or a comparison. Keep the author's
// wording instead of inferring a best score from the presence of digits.
export function resultText(t) {
  const s = typeof t === 'string' ? t.trim() : t == null ? '' : String(t);
  return s || '–';
}

// Versions can be long identifiers. Keep the outcome alongside each artifact and
// let the full name wrap, with change notes and provenance one disclosure away.
export function VersionsTable({ versions }) {
  const {now,sessionsById,tabsById} = useApp();
  const [query,setQuery] = useState('');
  const [limit,setLimit] = useState(15);
  if (!versions.length) return <Empty>No versions recorded yet.</Empty>;
  const needle = query.toLowerCase().trim();
  const list = versions.filter(v=>v && (!needle || [
    v.artifact, v.version, v.kind, v.metric, v.change, sessionsById[v.session_id]?.name, tabsById[v.tab_id]?.title,
  ].some(t=>String(t || '').toLowerCase().includes(needle))));
  return <div className="ml-versions">
    <div className="ml-toolbar">
      <span className="ml-matches" role="status">{list.length} {list.length===1?'version':'versions'} · Newest first</span>
      <Search value={query} placeholder="Search versions" onChange={v=>{setQuery(v);setLimit(15);}}/>
    </div>
    {list.length===0 ? <Blank icon="results" title="No matching versions"/> :
      <ul>{list.slice(0,limit).map(v=>{
        const agent = sessionsById[v.session_id]?.name;
        const experiment = tabsById[v.tab_id];
        return <li key={v.id || [v.artifact,v.version,v.created_at].join('-')}>
          <details>
            <summary>
              <span className="ml-version-title"><strong>{v.artifact || 'Untitled'}</strong>
                <span>Version <code>{v.version}</code></span></span>
              <span className="ml-version-result">{v.metric || v.metric===0 ? resultText(v.metric) : v.kind || 'No result'}</span>
              <time>{ago(v.created_at,now)}</time>
              <Icon name="next" size={15}/>
            </summary>
            <div className="ml-version-details">
              {v.change && <p>{v.change}</p>}
              <div><SourceTag source={v.source} plain/>
                {agent && <span>{agent}</span>}
                {v.kind && <span>{v.kind}</span>}
                {experiment && <TabLink tabId={v.tab_id}/>}
              </div>
            </div>
          </details>
        </li>;
      })}</ul>}
    {list.length>limit && <button type="button" className="ml-load" onClick={()=>setLimit(n=>n+20)}>Show more versions</button>}
  </div>;
}

function ActivityPage() {
  const {state,sessionsById}=useApp();
  const [mode,setMode] = useState('highlights');
  const [query,setQuery] = useState('');
  const list = arr(state.events).filter(e=>{
    if (!e) return false;
    if (mode==='alerts' && !['warn','error'].includes(e.level)) return false;
    if (mode==='highlights' && e.level==='info' && /^(Session '.+' (joined|finished)|Lease |Granted .*lease|Released .*lease)/i.test(e.msg || '')) return false;
    return [e.msg,sessionsById[e.session_id]?.name,e.job_id].some(t=>String(t||'').toLowerCase().includes(query.toLowerCase().trim()));
  });
  return <section>
    <div className="ml-toolbar">
      <div className="ml-switch" role="group" aria-label="Filter activity">
        {Object.entries({highlights:'Highlights',alerts:'Warnings & errors',all:'All events'}).map(([key,label])=>
          <button key={key} className="ml-filter" aria-pressed={mode===key} onClick={()=>setMode(key)}>{label}</button>)}
      </div>
      <Search value={query} onChange={setQuery} placeholder="Search recent events"/>
    </div>
    <Card id="sec-activity" className="flat-phone">
      {list.length ? <Activity key={mode} events={list} limit={25}/> : <Blank icon="activity" title="No matching recent activity"/>}
    </Card>
  </section>;
}

export default function Overview({ view }) {
  const { state, board } = useApp();
  const zonePanels = arr(state.panels).filter((p) => p && p.tab_id == null);
  const zone = (z) => zonePanels.filter((p) => zoneOf(p) === z);
  const versions = arr(state.versions);
  return (
    <div className={'overview view-' + view}>
      {view === 'computers' && <>
        <section className="section-group" id="sec-computers" aria-label="Computers">
          <div className="grid-3 computers-grid">
            <Boundary label={Machine()}><MacCard board={board} /></Boundary>
            <div className="cloud-col">
              <Boundary label="Colab"><CloudCard backend="colab" board={board} /></Boundary>
              <Boundary label="Kaggle"><CloudCard backend="kaggle" board={board} /></Boundary>
            </div>
          </div>
        </section>
      </>}
      {view === 'sessions' && <Boundary label="Agents"><Sessions /></Boundary>}
      {view === 'results' && <>
        {zone('curves').length>0 && <Card id="sec-results" className="flat-phone" title="Training curves">
          <PanelGrid panels={zone('curves')} />
        </Card>}
        {zone('research').length>0 && <Card className="flat-phone" title="Research comparisons" sub="Published results are included for reference.">
          <PanelGrid panels={zone('research')} />
        </Card>}
        {zone('tiles').length>0 && <Card className="flat-phone" title="Agent updates">
          <PanelGrid panels={zone('tiles')} tiles />
        </Card>}
        {versions.length>0 && <CollapsibleCard id="sec-versions" className="flat-phone" title="Versions" what="versions" defaultOpen>
          <VersionsTable versions={versions} />
        </CollapsibleCard>}
        {versions.length===0 && zonePanels.length===0 && <div className="ml-box">
          <Blank icon="results" title="No results yet">Training curves, comparisons and version history will appear here.</Blank>
        </div>}
      </>}
      {view === 'activity' && <ActivityPage/>}
    </div>
  );
}
