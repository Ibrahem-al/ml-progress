// Data sources. LOCAL: SSE /stream?compact=1&delta=1 (events `state`, `patch`, `sys`; a server that sends no
// `rev` streams full `state` frames instead, which work the same way).
// PUBLIC: poll /api/snapshot at most every 60 s, and not at all while the tab is hidden.
// Each build references only one of these.
import { useEffect, useState } from 'react';

// `next`, with every part that equals its counterpart in `prev` replaced by that very object, so memoised work and
// components see unchanged data as unchanged. `next` is freshly parsed and may be written to.
function share(prev, next) {
  if (prev === next) return prev;
  if (!prev || !next || typeof prev !== 'object' || typeof next !== 'object') return next;
  if (Array.isArray(next)) {
    if (!Array.isArray(prev)) return next;
    // rows with an id are matched by it (new events are put in front)
    const byId = next.length && next[0]?.id != null ? new Map(prev.map((x) => [x?.id, x])) : null;
    let same = prev.length === next.length;
    for (let i = 0; i < next.length; i++) {
      next[i] = share(byId ? byId.get(next[i]?.id) : prev[i], next[i]);
      if (next[i] !== prev[i]) same = false;
    }
    return same ? prev : next;
  }
  if (Array.isArray(prev)) return next;
  let same = true, n = 0;
  for (const k in next) {
    n++;
    next[k] = share(prev[k], next[k]);
    if (next[k] !== prev[k] || !(k in prev)) same = false;
  }
  return same && n === Object.keys(prev).length ? prev : next;
}

// null: the patch does not fit what we have (a tab we never got), so the stream has to start over.
function applyPatch(s, p) {
  const next = { ...s };
  for (const k in p.set) next[k] = share(s[k], p.set[k]);
  if (p.tabs_ids) {
    const old = new Map((s.tabs || []).map((t) => [t.id, t]));
    const changed = new Map((p.tabs_set || []).map((t) => [t.id, share(old.get(t.id), t)]));
    const tabs = p.tabs_ids.map((id) => changed.get(id) || old.get(id));
    if (tabs.some((t) => !t)) return null;
    next.tabs = tabs;
  }
  if (p.metrics) {
    const metrics = { ...s.metrics };
    for (const k in p.metrics) {
      if (p.metrics[k] === null) delete metrics[k];
      else metrics[k] = share(metrics[k], p.metrics[k]);
    }
    next.metrics = metrics;
  }
  return next;
}

function applySys(s, d) {
  const mac = d.mac ?? s.mac;
  let history = Array.isArray(s.mac_history) ? s.mac_history : [];
  const ts = mac?.ts || d.ts, last = history[history.length-1]?.[0];
  if (last && ts-last>15) history=[];
  if (ts && (!last || ts>last)) {
    const rpm = mac?.fans?.length ? Math.max(...mac.fans.map(f=>f.rpm)) : null;
    history = [...history.slice(-59),[ts,mac?.cpu_pct,mac?.gpu_pct,mac?.ram_used_pct,rpm]];
  }
  return { ...s, mac, mac_history:history, guard:share(s.guard, d.guard ?? s.guard), heat:'heat' in d ? share(s.heat, d.heat) : s.heat,
    cpu_cap:'cpu_cap' in d ? share(s.cpu_cap, d.cpu_cap) : s.cpu_cap,
    gpu_cap:'gpu_cap' in d ? share(s.gpu_cap, d.gpu_cap) : s.gpu_cap, sys_ts:d.ts };
}

export function useLocalData() {
  const [state, setState] = useState(null);
  const [conn, setConn] = useState('connecting'); // connecting | connected | disconnected
  const [mock, setMock] = useState(false);

  useEffect(() => {
    let stopped = false;
    let es = null;
    let retryTimer = null;
    let watchdog = null;
    let delay = 1000;
    let lastMsg = Date.now();
    let data = null;       // the newest state; React gets it with setState
    let rev = null;        // the server's revision of it; null: it sends full frames only
    let unshown = false;   // `sys` frames arrived while the tab was hidden: they are in `data`, not on the screen

    // Dev fixture: ?mock=1 (never fetches anything from the coordinator).
    if (new URLSearchParams(window.location.search).get('mock')) {
      let tick = null;
      import('./mock.js').then((m) => {
        if (stopped) return;
        setMock(true);
        setState(m.makeMockState(new URLSearchParams(window.location.search).get('platform') || undefined));
        setConn('connected');
        // ?still=1 freezes the fixture (deterministic screenshots)
        if (!new URLSearchParams(window.location.search).get('still')) tick = setInterval(() => setState((s) => (s ? m.tickMock(s) : s)), 2000);
      });
      return () => { stopped = true; clearInterval(tick); };
    }

    const markMsg = () => { lastMsg = Date.now(); };
    const show = (next) => { data = next; unshown = false; setState(next); };
    const catchUp = () => {
      if (!document.hidden && unshown) show(data);
    };

    function open() {
      if (stopped) return;
      clearTimeout(retryTimer);
      if (es) es.close();
      es = new EventSource('/stream?compact=1&delta=1');
      rev = null;
      lastMsg = Date.now();
      es.onopen = () => { delay = 1000; markMsg(); setConn('connected'); };
      es.addEventListener('state', (e) => {
        markMsg();
        try {
          const s = JSON.parse(e.data);
          rev = typeof s.rev === 'number' ? s.rev : null;
          delete s.rev;
          show(share(data, s));
          setConn('connected');
        } catch { if (rev !== null) open(); /* a full-frame server sends the next one anyway */ }
      });
      es.addEventListener('patch', (e) => {
        markMsg();
        try {
          const p = JSON.parse(e.data);
          const next = rev !== null && p.rev === rev + 1 ? applyPatch(data, p) : null;
          if (!next) { open(); return; }
          rev = p.rev;
          show(next);
          setConn('connected');
        } catch { open(); }
      });
      es.addEventListener('sys', (e) => {
        markMsg();
        try {
          const d = JSON.parse(e.data);
          setConn('connected');
          if (!data) return;
          if (document.hidden) { data = applySys(data, d); unshown = true; }
          else show(applySys(data, d));
        } catch { /* ignore */ }
      });
      es.onerror = () => {
        setConn('disconnected');
        // The browser retries on its own unless the stream is CLOSED; then we do it.
        if (es.readyState === 2) reconnectLater();
      };
    }

    function reconnectLater() {
      clearTimeout(retryTimer);
      retryTimer = setTimeout(open, delay);
      delay = Math.min(delay * 2, 15000);
    }

    open();
    // `sys` arrives every 2 s; 10 s of silence (e.g. after the computer wakes) means the stream is dead.
    watchdog = setInterval(() => {
      if (Date.now() - lastMsg > 10000) { setConn('disconnected'); lastMsg = Date.now(); open(); }
    }, 3000);
    document.addEventListener('visibilitychange', catchUp);

    return () => {
      stopped = true;
      clearTimeout(retryTimer);
      clearInterval(watchdog);
      document.removeEventListener('visibilitychange', catchUp);
      if (es) es.close();
    };
  }, []);

  return { state, conn, mock };
}

export function usePublicData() {
  const [state, setState] = useState(null);
  const [conn, setConn] = useState('connecting'); // connecting | snapshot | stale
  useEffect(() => {
    let stopped = false;
    let last = 0;
    const load = () => {
      last = Date.now();
      return fetch('/api/snapshot', { cache: 'no-store' })
        .then((r) => (r.ok ? r.json() : Promise.reject(new Error(r.status))))
        .then((s) => { if (!stopped) { setState(s); setConn('snapshot'); } })
        .catch(() => { if (!stopped) setConn('stale'); });
    };
    // Due when visible and 60 s have passed since the last fetch (so hide/show flips never fetch more often).
    const maybeLoad = () => { if (!document.hidden && Date.now() - last >= 60000) load(); };
    load();
    const t = setInterval(maybeLoad, 5000);
    document.addEventListener('visibilitychange', maybeLoad);
    return () => { stopped = true; clearInterval(t); document.removeEventListener('visibilitychange', maybeLoad); };
  }, []);
  return { state, conn, mock: false };
}
