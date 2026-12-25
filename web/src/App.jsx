import { machine, setPlatform } from './platform.js';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import * as C from './controls.jsx';
import { useLocalData, usePublicData } from './data.js';
import { ago, arr } from './format.js';
import { Boundary, Ctx, LiveCtx, ThemeControl, usePhone } from './ui.jsx';
import { buildBoard, bucketCounts, DetailProvider } from './Board.jsx';
import SessionTab from './SessionTab.jsx';
import Overview from './Overview.jsx';
import { LiveJobs, Experiments, HistoryList } from './Workspace.jsx';
import { Brand, Icon } from './Icon.jsx';
import { readTab, readView, viewHref } from './nav.js';

const CONTROLS = import.meta.env.VITE_PUBLIC ? null : C;
const useData = import.meta.env.VITE_PUBLIC ? usePublicData : useLocalData;
const PUBLIC = !!import.meta.env.VITE_PUBLIC;
const navGroups = [
  ['Monitor', [['now', 'Live jobs', 'jobs'], ['history', 'History', 'history'], ['sessions', 'Agents', 'agent'], ['activity', 'Activity', 'activity']]],
  ['Workspace', [['experiments', 'Experiments', 'experiments'], ['results', 'Results', 'results'], ['computers', 'Resources', 'computer']]],
];
const names = Object.fromEntries(navGroups.flatMap(([, group]) => group.map(([key, name]) => [key, name])));
function route() {
  const params = new URLSearchParams(location.hash.slice(1));
  return { tab: readTab(), view: readView(), scope: params.get('experiment') || '' };
}
function useRoute() {
  const [value, set] = useState(route);
  useEffect(() => {
    const change = () => { set(route()); window.scrollTo(0, 0); };
    window.addEventListener('hashchange', change);
    return () => window.removeEventListener('hashchange', change);
  }, []);
  return value;
}

// What a `sys` frame replaces. The page as a whole takes a new state only when something else changes, or one of the few
// values among these that are read outside useLive.
const LIVE = new Set(['mac', 'guard', 'heat', 'mac_history', 'cpu_cap', 'gpu_cap', 'sys_ts']);
const fixedPart = s => JSON.stringify([s.guard?.status, s.guard?.reason, s.guard?.mode, s.mac?.cores, s.mac?.ram_total_gb,
  s.cpu_cap?.limit_pct, s.gpu_cap?.limit_pct]);
function useStable(next) {
  const ref = useRef(next);
  const prev = ref.current;
  if (prev !== next && !(prev && next && Object.keys(next).length === Object.keys(prev).length &&
      Object.keys(next).every(k => LIVE.has(k) || prev[k] === next[k]) && fixedPart(prev) === fixedPart(next))) ref.current = next;
  return ref.current;
}

function Connection({ conn, mock, readOnly, preview, view, now }) {
  const live = !readOnly && conn === 'connected' && !mock;
  const title = mock ? 'Demo data' : readOnly ? (preview ? 'Friend preview' : 'Read only') :
    live ? 'Connected' : conn === 'connecting' ? 'Connecting…' : 'Reconnecting…';
  const detail = readOnly ? 'Snapshot ' + ago(view.generated_at || view.server?.publish?.last_at, now) :
    mock ? 'Simulated jobs' : 'Local coordinator';
  return <div className={'ml-connection ' + (live ? 'online' : readOnly || mock ? 'snapshot' : 'offline')} role="status">
    <span className="ml-dot" /><span>{title}<small>{detail}</small></span>
  </div>;
}

function Navigation({ current, close, settings, controls, connection, running }) {
  return <>
    <div className="ml-rail-head"><a href={viewHref('now')} onClick={close}><Brand /></a>
      {close && <button type="button" className="ml-icon-button" onClick={close} aria-label="Close navigation"><Icon name="close" /></button>}
    </div>
    <nav aria-label="Main navigation" className="ml-navigation">
      {navGroups.map(([name, items]) => <div key={name}>
        <p>{name}</p>
        {items.map(([key, label, icon]) =>
          <a href={viewHref(key)} key={key} onClick={close} aria-current={current === key ? 'page' : undefined}>
            <Icon name={icon} />{label}
            {key === 'now' && running > 0 && <span className="ml-running-n" aria-label={running+' running'}>{running}</span>}
          </a>)}
      </div>)}
    </nav>
    <div className="ml-rail-bottom">
      {controls ? <button type="button" className="ml-settings" onClick={settings}><Icon name="settings" />Settings</button>
        : <ThemeControl label="Theme" compact />}
      {connection}
    </div>
  </>;
}

function Shell({ view, getLive, controls, conn, mock, preview, setPreview, now, readOnly, ctx, tab, page, scope }) {
  const [settingsOpen, setSettingsOpen] = useState(false);
  const settingsRef = useRef(null);
  const dialog = useRef(null);
  const menuButton = useRef(null);
  const mobile = usePhone('(max-width: 860px)');
  const closeSettings = useCallback(() => setSettingsOpen(false), []);
  const current = tab ? 'experiments' : page === 'archive' ? 'history' : page;
  const settings = (e) => {
    settingsRef.current = mobile ? menuButton.current : e.currentTarget;
    dialog.current?.close();
    setSettingsOpen(true);
  };
  const counts = bucketCounts(ctx.board);
  const connection = <Connection {...{ conn, mock, readOnly, preview, view, now }} />;
  const nav = { current, settings, controls, connection, running: counts.running };
  useEffect(() => {
    if (readOnly) setSettingsOpen(false);
    dialog.current?.close();
    document.title = (tab?.title || names[current] || 'Live jobs') + ' · ML Progress';
  }, [tab?.id, current, readOnly]);
  const entering = useRef(false);
  useEffect(() => {
    if (entering.current === !!preview) return;
    entering.current = !!preview;
    requestAnimationFrame(() => document.querySelector(preview ? '.ml-exit' : '.btn-share')?.focus());
  }, [preview]);
  const history = page === 'archive' || page === 'history';
  return <div className={'ml-shell' + (readOnly ? ' is-readonly' : '')}>
    <a href="#content" className="ml-skip" onClick={e=>{e.preventDefault();document.getElementById('content')?.focus();}}>Skip to content</a>
    {!mobile && <aside className="ml-rail"><Navigation {...nav} /></aside>}
    {mobile && <>
      <header className="ml-mobile">
        <button type="button" className="ml-icon-button" ref={menuButton} aria-label="Open navigation" aria-haspopup="dialog" onClick={()=>dialog.current.showModal()}><Icon name="menu" size={21} /></button>
        <a href={viewHref('now')}><Brand /></a>
        {connection}
        {controls && <button className="ml-icon-button" aria-label="Settings" onClick={settings}><Icon name="settings" size={20}/></button>}
      </header>
      <dialog aria-label="Navigation" className="ml-mobile-nav" ref={dialog} onClick={e=>{ if(e.target === dialog.current) dialog.current.close(); }}>
        <div className="ml-rail"><Navigation {...nav} close={()=>dialog.current?.close()} /></div>
      </dialog>
    </>}
    <main id="content" tabIndex={-1} className="ml-main">
      {((conn === 'disconnected' && !preview) || conn === 'stale') && <div className="ml-banner is-error" role="alert">
        <Icon name="warning"/>{readOnly ? 'Could not refresh the snapshot. Showing the last saved copy.' : 'Connection lost. Showing the last update while the coordinator reconnects.'}
      </div>}
      {readOnly && <div className="ml-banner" role="status"><Icon name="clock"/>{preview ? 'Friend preview' : 'Read-only snapshot'} · {ago(view.generated_at || view.server?.publish?.last_at, now)}
        {preview && <button type="button" className="btn ml-exit" onClick={()=>setPreview(null)}>Exit preview</button>}</div>}
      <div className="ml-page-head">
        {tab ? <a className="ml-back" href={viewHref('experiments')}><Icon name="back" size={16}/>Experiments</a> :
          <h1>{names[current]}</h1>}
        {controls && <div className="ml-page-tools">
          {current === 'now' && <controls.WorkActions counts={counts} />}
          <controls.SharePopover previewing={false} state={getLive} onPreview={setPreview}/>
        </div>}
      </div>
      <Boundary key={(tab?.id || page) + String(readOnly)} label={tab?.title || names[current]}>
        {tab ? <SessionTab tab={tab} /> :
          <DetailProvider>
            {page === 'now' ? <LiveJobs /> : page === 'experiments' ? <Experiments /> :
              history ? (controls ? <controls.HistoryBrowser archived={page === 'archive'} scope={scope} /> :
                <HistoryList items={ctx.board.history} />) : <Overview view={page} />}
          </DetailProvider>}
      </Boundary>
    </main>
    {controls && settingsOpen && <Boundary label="Settings"><controls.SettingsDrawer onClose={closeSettings} returnTo={settingsRef}/></Boundary>}
  </div>;
}

export default function App() {
  const { state, conn, mock } = useData();
  const [preview, setPreview] = useState(null);
  const [now, setNow] = useState(Date.now);
  const { tab: tabId, view: requested, scope } = useRoute();
  // The clock behind "3 min ago". It stands still while nobody is looking and catches up on return.
  useEffect(() => {
    const tick = () => { if (!document.hidden) setNow(Date.now()); };
    const id = setInterval(tick, 5000);
    document.addEventListener('visibilitychange', tick);
    return ()=>{ clearInterval(id); document.removeEventListener('visibilitychange', tick); };
  }, []);
  const latest = useRef(state);
  latest.current = state;
  const getLive = useCallback(() => latest.current, []);
  const live = preview || state;
  // before anything below words itself
  setPlatform(live?.platform);
  const view = useStable(live);
  const readOnly = PUBLIC || !!preview;
  const controls = readOnly ? null : CONTROLS;
  const page = requested === 'jobs' ? 'now' : requested;
  const board = useMemo(() => view ? buildBoard(view) : null, [view?.jobs, view?.leases, view?.queue, view?.flags, view?.sessions]);
  const ctx = useMemo(() => {
    if (!view) return null;
    const by = list => Object.fromEntries(arr(list).filter(Boolean).map(x=>[x.id,x]));
    return { state: view, now, controls, mock, board, sessionsById: by(view.sessions), tabsById: by(view.tabs),
      jobsById: by(view.jobs), leasesById: by(view.leases), openTabs: ()=>{ location.hash = viewHref('experiments'); } };
  }, [view, now, controls, mock, board]);
  const tree = useMemo(() => {
    if (!ctx) return null;
    const content = <Ctx.Provider value={ctx}>
      <Shell {...{ view: ctx.state, controls, conn, mock, preview, setPreview, getLive, now, readOnly, ctx, page, scope }} tab={ctx.tabsById[tabId]}/>
    </Ctx.Provider>;
    return CONTROLS ? <CONTROLS.ControlsRoot mock={mock}>{content}</CONTROLS.ControlsRoot> : content;
  }, [ctx, controls, conn, mock, preview, getLive, now, readOnly, page, scope, tabId]);
  if (!ctx) return <div className="ml-loading" role="status"><Brand/>
    {PUBLIC ? (conn === 'stale' ? 'No snapshot available. Retrying…' : 'Loading snapshot…') :
      conn === 'disconnected' ? 'Waiting for the local coordinator. Retrying…' : `Connecting to this ${machine()}…`}
  </div>;
  return <LiveCtx.Provider value={live}>{tree}</LiveCtx.Provider>;
}
