// Local-only history. Archived jobs have no active controls until explicitly restored.
import { useEffect, useRef, useState } from 'react';
import { useApi } from './controls.jsx';
import { useApp } from './ui.jsx';
import { ago, arr, num } from './format.js';
import { viewHref } from './nav.js';
import { Icon } from './Icon.jsx';
import { HistoryList, Search } from './Workspace.jsx';

export function RestoreJob({job,onRestored}) {
  const {call,toast} = useApi();
  const [busy,setBusy] = useState(false);
  const restore = async () => {
    setBusy(true);
    const result = await call('POST','/jobs/'+encodeURIComponent(job.id)+'/restore');
    setBusy(false);
    if (!result) return;
    toast(result.restored ? 'Restored to Live jobs. Nothing was started.' : 'This job is already out of the archive.', 'ok');
    onRestored?.(job.id);
  };
  return <button className="btn ml-restore" disabled={busy} onClick={restore}
    title="Move back to Live jobs without starting it">{busy?'Restoring…':'Restore'}</button>;
}

function Cleanup({after}) {
  const {call} = useApi();
  const {state,now}=useApp();
  const [busy,setBusy] = useState(false);
  const [message,setMessage] = useState('');
  const sweep = async () => {
    setBusy(true);
    setMessage('');
    try {
      const preview = await call('POST','/jobs/cleanup',{});
      if (!preview) return;
      if (preview.blocked) { setMessage('Cleanup is waiting because ' + preview.blocked + '.'); return; }
      if (!preview.count) { setMessage('No abandoned jobs are ready to archive.'); return; }
      const names = arr(preview.jobs).slice(0,5).map(j=>'• '+j.label).join('\n');
      if (!window.confirm('Archive '+preview.count+' abandoned job'+(preview.count===1?'':'s')+'? You can restore them later. No process will stop.\n\n'+names+(preview.count>5?'\n… and '+(preview.count-5)+' more':''))) return;
      const result = await call('POST','/jobs/cleanup',{apply:true});
      if (result) {
        setMessage(result.blocked ? 'Cleanup paused because '+result.blocked+'.' : 'Archived '+result.count+' job'+(result.count===1?'':'s')+'.');
        after();
      }
    } finally { setBusy(false); }
  };
  return <div className="ml-cleanup">
    <div><strong>Automatic cleanup</strong>
      <p>Restoring a job keeps it stopped. {state.history?.last_archive_at && 'Last archived '+ago(state.history.last_archive_at,now)+'.'}</p>
      <details><summary>Which jobs move here?</summary>
        <p>Cleanup skips active leases, live or unverified processes, and pending relaunches. Cloud jobs need evidence that their runtime ended.</p>
        <p>With an inactive agent, an unused registration can move here after 15 minutes, a stopped command after an hour, and training after a day. Connected agents get longer. Restored jobs stay visible for at least seven days unless they finish.</p>
      </details>
      {message && <p role="status">{message}</p>}
    </div>
    <button className="btn" type="button" onClick={sweep} disabled={busy}><Icon name="refresh" size={15}/>{busy ? 'Checking…' : 'Check now'}</button>
  </div>;
}

export function HistoryBrowser({archived,scope}) {
  const {state,mock,board,tabsById} = useApp();
  const [search,setSearch] = useState('');
  const [outcome,setOutcome] = useState('');
  const [cursor,setCursor] = useState('');
  const [data,setData] = useState({items:[],next:null});
  const [loading,setLoading] = useState(true);
  const [error,setError] = useState(false);
  const [revision,update] = useState(0);
  const [seen,setSeen] = useState(state.history?.finished);
  const count = state.history?.[archived?'archived':'finished'];
  const archiveCount = state.history?.archived;
  const scopeQuery = scope?'&experiment='+encodeURIComponent(scope):'';
  const reset = () => { setCursor(''); setLoading(true); setData({items:[],next:null}); };
  const reload = () => { reset(); update(n=>n+1); };
  const nav = useRef(null);
  useEffect(()=>{
    setCursor(''); setData({items:[],next:null});
  },[scope]);
  useEffect(()=>{
    if (mock) {
      const items = archived ? arr(state.mockArchive) : board.history;
      setData({items:items.filter(j=>(!outcome || j.end_reason===outcome) && (!scope || j.tab_id===scope) &&
        [j.label,j.id,j.backend,j.explanation,j.session_name].some(v=>String(v || '').toLowerCase().includes(search.trim().toLowerCase()))),next:null});
      setLoading(false);
      return;
    }
    const controller = new AbortController();
    const params = new URLSearchParams({kind:archived?'archived':'finished',q:search, outcome, cursor,tab_id:scope,limit:'30'});
    setLoading(true);
    setError(false);
    const id = setTimeout(async ()=>{
      try {
        const response = await fetch('/job-history?'+params,{cache:'no-store',signal:controller.signal});
        if (!response.ok) throw new Error(response.status);
        const page = await response.json();
        if (!Array.isArray(page.items)) throw new Error('Unexpected response');
        if (controller.signal.aborted) return;
        if (!cursor) setSeen(state.history?.finished);
        setData(prev=>({items:cursor?[...prev.items,...page.items]:page.items,next:page.next}));
      } catch {
        if (!controller.signal.aborted) setError(true);
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    },search && !cursor ? 180 : 0);
    return ()=>{ clearTimeout(id); controller.abort(); };
  },[archived, cursor, outcome, search, scope, mock, revision, mock ? board : null]);
  // Remove restored items promptly, including restores from the details drawer.
  const previousArchive = useRef(archiveCount);
  useEffect(()=>{
    if (archived && previousArchive.current !== archiveCount) {
      if (archiveCount > previousArchive.current) reload();
      else setData(prev=>({...prev,items:prev.items.filter(j=>!board.byId[j.id])}));
    }
    previousArchive.current=archiveCount;
  },[archiveCount,archived,board]);
  return <section className="ml-history">
    <div className="ml-toolbar" ref={nav}>
      <nav aria-label="History type" className="ml-switch">
        <a className="ml-filter" aria-current={!archived?'page':undefined} href={viewHref('history')+scopeQuery}>Finished{!scope && <span>{num(state.history?.finished ?? board.history.length)}</span>}</a>
        <a className="ml-filter" aria-current={archived?'page':undefined} href={viewHref('archive')+scopeQuery}>Archived{!scope && <span>{num(archiveCount ?? arr(state.mockArchive).length)}</span>}</a>
      </nav>
      <div className="ml-fields">
        {!archived && <select className="ml-select" aria-label="Filter outcomes" value={outcome} onChange={e=>{reset();setOutcome(e.target.value);}}>
          <option value="">All outcomes</option><option value="done">Done</option><option value="failed">Failed</option>
          <option value="cancelled">Cancelled</option><option value="stopped">Stopped</option>
        </select>}
        <Search value={search} onChange={v=>{reset();setSearch(v);}} placeholder="Search jobs or agents"/>
      </div>
    </div>
    {scope && <p className="ml-scope">{tabsById[scope]?.title || scope}
      <a href={viewHref(archived?'archive':'history')} className="ml-link">All experiments<Icon name="close" size={14}/></a></p>}
    {archived && <Cleanup after={reload}/>}
    {!archived && !scope && count>seen && <button className="ml-load" onClick={reload}>Show new results</button>}
    <div aria-busy={loading}>
      {(data.items.length>0 || (!loading && !error)) && <HistoryList items={data.items} archived={archived}
        onRestore={id=>setData(prev=>({...prev,items:prev.items.filter(j=>j.id!==id)}))} />}
      {loading && <p className="ml-history-message" role="status">Loading history…</p>}
      {error && <p className="ml-history-message" role="alert">Couldn’t load history. <button className="ml-link" onClick={()=>update(n=>n+1)}>Try again</button></p>}
      {!loading && !error && data.next && <button className="ml-load" onClick={()=>setCursor(data.next)}>Show older jobs</button>}
    </div>
  </section>;
}
