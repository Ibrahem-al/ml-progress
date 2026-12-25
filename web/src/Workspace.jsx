import { hasFans, Machine, machine as computer } from './platform.js';
import { useId, useMemo, useRef, useState } from 'react';
import { ageSec, ago, arr, duration, jobStateText, num, obj, pct, progressPct, whyPaused } from './format.js';
import { describe, etaText, jobBucket, jobMetrics, metricLine, modifierTexts, ownerWords, plainQueueReason, txt, useDetail } from './Board.jsx';
import { Icon } from './Icon.jsx';
import { MoreText, useApp, useLive } from './ui.jsx';
import { viewHref } from './nav.js';

const machine = value => ({ mac: Machine(), colab: 'Colab', kaggle: 'Kaggle' }[value] || txt(value) || 'Unknown');
const running = b => Object.values(b.running).flat();
const matches = (values, q) => !q || values.some(v=>txt(v).toLowerCase().includes(q.toLowerCase().trim()));
const jobTime = j => j.archived_at || j.ended_at || j.updated_at || j.created_at;

export function Search({ value, onChange, placeholder, label, ...rest }) {
  return <label className="ml-search">
    <Icon name="search" size={16}/>
    <input type="search" maxLength="200" aria-label={label || placeholder} placeholder={placeholder} value={value}
      onChange={e=>onChange(e.target.value)} {...rest}/>
  </label>;
}

export function Blank({ icon = 'jobs', title, children }) {
  return <div className="ml-blank"><Icon name={icon} size={24}/><strong>{title}</strong>{children && <p>{children}</p>}</div>;
}

// Only plot measured samples. Keep a fixed scale so a tiny change in memory
// doesn't look like a spike. Gaps and missing sensors never produce zeroes.
function Trend({ points, index, ceiling, unit, name, limit }) {
  const id = 'plot-' + useId().replace(/:/g,'');
  const series = points.filter(p=>Array.isArray(p) && Number.isFinite(p[index]) && Number.isFinite(p[0]));
  if (series.length < 2 || !ceiling) return null;
  const first = series[0][0], span = series[series.length-1][0] - first;
  if (span <= 0) return null;
  const poly = series.map(p => (1 + (p[0]-first)/span*96).toFixed(2) + ',' + (31-29*Math.min(1, Math.max(0,p[index]/ceiling))).toFixed(2));
  const values = series.map(p=>p[index]);
  const summary = name + ' over ' + duration(span) + ' · ' + num(Math.min(...values)) + '–' + num(Math.max(...values)) + unit;
  return <svg className="ml-trend" viewBox="0 0 100 34" preserveAspectRatio="none" role="img" aria-label={summary}>
    <title>{summary}</title>
    <defs><linearGradient id={id} x1="0" x2="0" y1="0" y2="1"><stop offset="0" stopColor="currentColor" stopOpacity=".18"/><stop offset="1" stopColor="currentColor" stopOpacity="0"/></linearGradient></defs>
    <polygon points={'1,34 '+poly.join(' ')+' 97,34'} fill={'url(#'+id+')'}/>
    {!!limit && <path d={'M1 '+(31-29*limit/100)+'H97'} stroke="currentColor" strokeDasharray="3 3" opacity=".7" vectorEffect="non-scaling-stroke"/>}
    <polyline points={poly.join(' ')} stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" strokeLinecap="round" fill="none" vectorEffect="non-scaling-stroke" />
  </svg>;
}

function Resources() {
  const {state, controls} = useLive();
  const mac = obj(state.mac), guard = obj(state.guard);
  const fans = arr(mac.fans).filter(f=>Number.isFinite(f?.rpm));
  const rpm = fans.length ? Math.max(...fans.map(f=>f.rpm)) : null;
  const ram = Number.isFinite(mac.ram_available_gb) && mac.ram_total_gb ? mac.ram_total_gb - mac.ram_available_gb : null;
  const stats = [
    ['cpu', 'CPU', pct(mac.cpu_pct), mac.cores ? mac.cores + ' cores' : '', 1, 100, '%'],
    ['memory','Memory',ram == null ? '–' : ram.toFixed(1),ram != null && 'of ' + num(mac.ram_total_gb) + ' GB',3,100,'%'],
    ['gpu','GPU',pct(mac.gpu_pct),mac.gpu_pct == null ? 'No reading' : '',2,100,'%'],
    ...(controls && hasFans(state) ? [['fan','Fans',rpm == null ? '–' : num(Math.round(rpm)),rpm == null ? 'No reading' : 'RPM',4, Math.max(1,...fans.map(f=>f.max || f.rpm)),' RPM']] : []),
  ];
  const heat = state.heat;
  const hot = controls && hasFans(state) && (heat?.status === 'over' || heat?.status === 'cooling');
  return <section className="ml-resources" aria-label={Machine()+' resources'}>
    <header className="ml-section-head">
      <h2>This {computer()}</h2>
      {guard.status && <span className={'ml-guard ' + guard.status}><Icon name="shield" size={15}/>{({ok:'Memory guard OK',watch:'Watching memory',tripped:'Memory guard active'})[guard.status] || guard.status}</span>}
      {controls && <controls.LimitsButton entry/>}
      <a href={viewHref('computers')} className="ml-link">Resources<Icon name="go" size={15}/></a>
    </header>
    <div className={'ml-stats' + (!controls ? ' public' : '')}>
      {stats.map(([key,title,reading,sub,index,max,unit])=>{
        const editable = controls && (key==='cpu' || key==='gpu');
        const limit = editable && controls.usageLimit(state,key);
        const label = editable ? (limit ? 'Limit '+limit+'%' : 'Set limit') : sub;
        const className = 'ml-stat s-'+key;
        const content = <>
          <span className="ml-stat-label"><Icon name={key} size={16}/>{title}</span>
          <span className="ml-reading"><strong>{reading}</strong>{label && <span>{label}</span>}</span>
          {reading !== '–' && <Trend points={arr(state.mac_history)} index={index} ceiling={max} unit={unit} name={title} limit={limit}/>}
        </>;
        return editable ? <controls.LimitsButton key={key} chip={key} className={className}
          aria-label={title+' '+(reading==='–'?'reading unavailable':reading)+' · '+label}>{content}</controls.LimitsButton> :
          <a key={key} className={className} href={viewHref('computers')}
            title={key==='fan' && fans.length ? 'Highest fan speed. ' + fans.map(f=>num(f.rpm)+' RPM').join(' · ') : undefined}>{content}</a>;
      })}
    </div>
    {(hot || guard.status === 'tripped' || guard.status === 'watch') && <div className={'ml-banner ' + (guard.status === 'tripped' ? 'is-error' : '')}>
      <Icon name="warning"/><div>{guard.status !== 'ok' && <p>{txt(guard.reason) || 'The coordinator is protecting available memory.'}</p>}
        {hot && <p>{txt(heat.action) || `The ${computer()} is cooling down. New work may wait.`}</p>}</div>
    </div>}
  </section>;
}

function StatusMark({ state, children }) {
  return <span className={'ml-status is-' + state}><span className="ml-dot"/>{children}</span>;
}

function Timing({ job, row, group }) {
  const {now} = useApp();
  const pctDone = job && progressPct(job.progress);
  const show = pctDone != null && !!job.total_steps && job.step != null;
  const time = group === 'queued' ? row?.since : group === 'paused' ? job?.paused_at || job?.updated_at :
    group === 'needs' ? job?.last_progress_at || job?.updated_at : job?.running_since || row?.lease?.granted_at || job?.created_at;
  const stamp = time && (group === 'needs' || group === 'paused' ? ago(time,now) : duration(ageSec(time,now)));
  const eta = job && group === 'running' && etaText(job);
  return <div className="ml-timing">
    {show ? <>
      <span className="ml-time-v">{pctDone}% <small>{num(job.step)} / {num(job.total_steps)}</small></span>
      <div className="ml-progress-track" role="progressbar" aria-label="Steps completed" aria-valuenow={pctDone}>
        <span style={{width:pctDone+'%'}}/>
      </div>
      {eta ? <small title={eta.title}>{eta.text}</small> : stamp && <small>{stamp}{group === 'running' ? ' elapsed' : ''}</small>}
    </> : <>
      <span className="ml-time-v">{stamp || '–'}</span>
      <small>{{running:'Elapsed',queued:'Waiting',paused:'Paused',needs:'Last report'}[group]}</small>
    </>}
  </div>;
}

function LiveRow({ record }) {
  const ctx = useApp();
  const {board,controls,state} = ctx;
  const {open} = useDetail();
  const title = useRef(null);
  const { job:j, lease:l, group, row, d } = record;
  const data = {job:j?.id,lease:l?.id};
  const bk = j && jobBucket(board,j,controls,state);
  const starting = group==='running' && j?.managed_command && l?.claim_required && !j.reported && !j.pid;
  const primary = group === 'queued' ? 'Queued #' + row.pos : group === 'needs' ? bk?.state :
    starting ? 'Starting' : j ? jobStateText(j) : 'Reserved';
  const status = group === 'running' && j && j.state !== 'running' ? 'paused' : group;
  const queue = row && (board.queue[row.backend] || board.other);
  const why = group === 'queued' ? (controls?.queueWhy(row,row.pos-1,queue,ctx) || plainQueueReason(row,row.pos-1,queue,ctx)) :
    group === 'needs' ? bk?.blocker?.text : group === 'paused' ? ownerWords(whyPaused(j),controls) : null;
  const facts = [
    why, bk?.rank, ...(j ? modifierTexts(j,controls) : []),
    j?.cancel_requested ? 'Cancellation requested' : null,
  ].filter(Boolean);
  const backend = j?.backend || l?.backend;
  const resources = [l?.cpu_cores > 0 && (num(l.cpu_cores) + (l.cpu_cores === 1 ? ' core' : ' cores')),
    l?.ram_gb > 0 && (num(l.ram_gb) + ' GB'), l?.gpu && 'GPU'].filter(Boolean);
  const show = () => open(data, title.current);
  return <li className={'ml-row ml-group-' + group} onClick={e=>{if (!e.target.closest('a,button,input,select,textarea,label,.menu') && !window.getSelection()?.toString()) show();}}>
    <div className="ml-description">
      <div className="ml-byline">
        <StatusMark state={status}>{primary}</StatusMark>
        {d.session && <span className="ml-owner" title={d.session}>{d.session}</span>}
        {d.tabId && <a className="ml-experiment-link" href={'#tab='+encodeURIComponent(d.tabId)} title={d.tab}>{d.tab}</a>}
      </div>
      <button type="button" ref={title} className="ml-job-open" onClick={show} aria-haspopup="dialog">{d.label}</button>
      {d.task ? <MoreText lines={2} className="ml-purpose" what="purpose">{!d.hasExplanation && <span>Session goal · </span>}{d.task}</MoreText>
        : controls && j && !d.hasExplanation && <controls.AskAgent job={j} inline/>}
      {!!facts.length && <p className="ml-blocker">{facts.join(' · ')}</p>}
    </div>
    <div className="ml-machine">
      <span>{machine(backend)}</span>
      {resources.length > 0 && <small title={group === 'queued' ? 'Requested' : 'Reserved'}>{resources.join(' · ')}</small>}
    </div>
    <Timing job={j} row={row || record} group={group}/>
    <div className="ml-buttons">
      {j && controls ? <controls.JobControls job={j} compact onDetails={show} /> :
        <button type="button" className="ml-icon-button" onClick={show} aria-label={'Details for ' + d.label}><Icon name="next" size={16}/></button>}
    </div>
  </li>;
}

function recordsOf(ctx) {
  const {board:b} = ctx;
  const granted = new Map(b.granted.filter(l=>l.job_id).map(l=>[l.job_id,l]));
  const item = (group,job,row=null,lease=granted.get(job?.id) || row?.lease) =>
    ({ group,job,lease,row,d:describe(ctx,job,lease),key:row?.key || job?.id || lease?.id });
  const current = running(b).map(j=>item('running',j));
  const held = b.granted.filter(l=>!l.job_id || !b.byId[l.job_id] || b.byId[l.job_id].state === 'finished')
    .map(l=>item('held',null,null,l));
  return {
    running:current,
    queued:[...Object.values(b.queue),b.other].flat().filter(r=>!r.held).map(r=>item('queued',r.job,r)),
    paused:b.paused.map(j=>item('paused',j)),
    needs:b.attention.map(a=>item('needs',a.job)),
    held,
  };
}

const groups = { running:'Running',queued:'Queued',paused:'Paused',needs:'Review',held:'Reserved' };
const empty = { running:'Nothing is running', queued:'The queue is empty', paused:'No paused jobs', needs:'No jobs need review', held:'No separate reservations' };
function WorkList() {
  const ctx = useApp();
  const {board} = ctx;
  const {open} = useDetail();
  const records = useMemo(()=>recordsOf(ctx),[board,ctx.state.tabs]);
  const [filter,setFilter] = useState(()=>records.running.length ? 'running' : records.queued.length ? 'queued' : 'running');
  const [query,setQuery] = useState('');
  const [limit,setLimit] = useState(12);
  const rows = query.trim() ? Object.values(records).flat().filter(({job, d,lease})=>
    matches([d.label,d.session,d.task,d.tab,job?.id,job?.backend,lease?.backend],query)) : records[filter];
  const other = Object.keys(groups).find(key=>key!==filter && records[key].length);
  const flags = arr(ctx.state.flags).filter(f=>f && (!f.job_id || (board.byId[f.job_id] && board.byId[f.job_id].state !== 'finished')));
  const pick = key => { setQuery(''); setFilter(key); setLimit(12); };
  return <section className="ml-work" aria-label="Current jobs">
    <div className="ml-toolbar">
      <div className="ml-switch" role="group" aria-label="Filter jobs">
        {Object.entries(groups).map(([key,name])=>key === 'held' && !records.held.length && filter !== key ? null :
          <button type="button" className={'ml-filter filter-'+key} key={key} aria-pressed={key===filter && !query.trim()}
            onClick={()=>pick(key)}>{name}<span>{records[key].length}</span></button>)}
      </div>
      <Search value={query} placeholder="Search all live jobs" onChange={v=>{setQuery(v); setLimit(12);}}/>
    </div>
    {query.trim() && <p className="ml-matches" role="status">{num(rows.length)} {rows.length===1?'match':'matches'} across all states</p>}
    {!query.trim() && filter==='queued' && board.heldN>0 &&
      <p className="ml-matches">{board.heldN===1 ? 'One queue position is' : `${board.heldN} queue positions are`} held for jobs that need attention or a resume. Other jobs can still start.</p>}
    {flags.length > 0 && <details className="ml-flags"><summary><Icon name="warning" size={16}/>{flags.length} {flags.length===1?'alert':'alerts'} to check<Icon name="next" size={15}/></summary>
      <ul>{flags.map(f=><li key={f.id}>{txt(f.msg)} <span>· {ago(f.created_at,ctx.now)}</span>
        {f.job_id && <button type="button" className="ml-link" onClick={e=>open({job:f.job_id},e.currentTarget)}
          aria-haspopup="dialog">View job<Icon name="go" size={14}/></button>}</li>)}</ul>
    </details>}
    {rows.length ? <div className="ml-box">
      <ul className="ml-rows">{rows.slice(0,limit).map(record=><LiveRow record={record} key={record.key}/>)}</ul>
      {rows.length>limit && <button className="ml-load" onClick={()=>setLimit(n=>n+20)}>Show more · {rows.length-limit} left</button>}
    </div> : <div className="ml-box">
      <Blank icon={query.trim() ? 'search' : filter==='running'?'activity':'done'} title={query.trim() ? 'No matching live jobs' : empty[filter]}>
        {query.trim() ? <button type="button" className="ml-link" onClick={()=>pick(filter)}>Clear search</button> :
          other ? <button type="button" className="ml-link" onClick={()=>pick(other)}>View {groups[other]} ({records[other].length})<Icon name="go" size={14}/></button>
            : filter==='running' ? 'New jobs appear here as agents start work.' : null}
      </Blank>
    </div>}
  </section>;
}

export function HistoryList({ items, recent=false, archived=false, onRestore }) {
  const ctx = useApp();
  const { now, controls, state } = ctx;
  const {open} = useDetail();
  const [n,setN] = useState(30);
  if (!items.length) return <div className="ml-box"><Blank icon={archived?'archive':'history'} title={archived ? 'No archived jobs here' : 'No completed jobs here'}/></div>;
  return <div className={'ml-box ml-records' + (recent?' recent':'')}>
    <ul>{items.slice(0,controls ? items.length : n).map(j=>{
      const d = describe(ctx,j);
      const outcome = j.archived_at ? 'archived' : j.end_reason || 'done';
      const stamp = jobTime(j);
      const metric = !recent && metricLine(jobMetrics(state,j));
      const note = archived ? txt(j.archive_reason).replace(/^orphaned after (.+?) without activity\./i,'No activity for $1.') :
        j.end_reason === 'failed' && j.reason ? txt(j.reason) :
        metric ? metric.join(' · ') : d.task;
      const outcomeText = archived ? 'Archived' : jobStateText(j);
      return <li key={j.id} className={'ml-record' + (archived ? ' ml-archived' : '')}>
        <button type="button" className="ml-record-open" aria-haspopup="dialog"
          onClick={e=>open({job:j.id,record:j},e.currentTarget)}>
          <span className={'ml-outcome is-' + outcome}><Icon name={({done:'done',failed:'warning',archived:'archive',cancelled:'close',stopped:'pause'})[outcome] || 'clock'} size={15}/>{outcomeText}</span>
          <span className="ml-record-caption">
            <strong title={d.label}>{d.label}</strong>
            {!recent && note && <span>{txt(note)}</span>}
            {!recent && d.session && <small>{d.session}</small>}
          </span>
          <span className="ml-record-host">{machine(j.backend)}</span>
          <time title={Number.isFinite(stamp) ? new Date(stamp*1000).toLocaleString() : ''}>{ago(stamp,now)}</time>
          <Icon name="next" size={15}/>
        </button>
        {archived && controls && <controls.RestoreJob job={j} onRestored={onRestore}/>}
      </li>;
    })}</ul>
    {!controls && n<items.length && <button className="ml-load" onClick={()=>setN(x=>x+30)}>Show more</button>}
  </div>;
}

export function LiveJobs() {
  const {board} = useApp();
  return <div className="ml-live">
    <Resources/>
    <WorkList/>
    {board.history.length>0 && <section>
      <header className="ml-section-head"><h2>Recently finished</h2>
        <a href={viewHref('history')} className="ml-link">View history<Icon name="go" size={15}/></a>
      </header>
      <HistoryList items={board.history.slice(0,4)} recent/>
    </section>}
  </div>;
}

export function Experiments() {
  const {state,now,sessionsById} = useApp();
  const [query,setQuery] = useState('');
  const tabs = arr(state.tabs).filter(t=>t && matches([t.title,t.idea?.idea,sessionsById[t.session_id]?.name],query))
    .sort((a,b)=>(b.updated_at || b.created_at)-(a.updated_at || a.created_at));
  return <>
    <div className="ml-toolbar">
      <p className="ml-matches">{tabs.length} {tabs.length===1?'experiment':'experiments'} · Recently updated first</p>
      <Search value={query} onChange={setQuery} placeholder="Search experiments"/>
    </div>
    <div className="ml-box">
      {tabs.length ? <ul className="ml-experiments">{tabs.map(t=>{
        const step = arr(t.plan).find(p=>p?.state==='running');
        const sentence = txt(t.idea?.idea || step?.step || sessionsById[t.session_id]?.task);
        return <li key={t.id}><a href={'#tab='+encodeURIComponent(t.id)}>
          <div><strong>{txt(t.title) || t.id}</strong>{sentence && <span>{sentence}</span>}</div>
          <time>{ago(t.updated_at || t.created_at,now)}</time><Icon name="next" size={16}/>
        </a></li>;
      })}</ul> : <Blank icon="experiments" title={query?'No matching experiments':'No experiments yet'}/>}
    </div>
  </>;
}
