// Every control and every mutating endpoint lives in this module. It is imported
// only behind `import.meta.env.VITE_PUBLIC`, so the public build tree-shakes it away.
import { ANY_MACHINE, getPlatform, hasFans, isMac, Machine, machine } from './platform.js';
import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { ago, arr, gb, num, obj, priorityText } from './format.js';
import { Boundary, Card, HelpPopover, Meter, Pill, ThemeControl, useApp, useLive, usePhone } from './ui.jsx';
import { autoResumeWhen, macLease, plainQueueReason, shortNum, txt, WarnIcon } from './Board.jsx';
import { openHowTo } from './nav.js';
import { Icon } from './Icon.jsx';
import { LimitsEditor, UsageStatus } from './UsageLimits.jsx';
export { LimitsButton, usageLimit } from './UsageLimits.jsx';
export { HistoryBrowser, RestoreJob } from './HistoryBrowser.jsx';

// Shared modal behaviour for the drawers and the phone's "More actions" sheet: focus moves to the Close button,
// Tab stays inside, Escape closes, the page behind doesn't scroll, and focus goes back to the opener on close.
function useModal(ref, close, returnTo) {
  useEffect(() => {
    ref.current?.querySelector('.drawer-close')?.focus();
    const onKey = (e) => {
      if (e.key === 'Escape') { e.preventDefault(); close(); }
      if (e.key === 'Tab' && ref.current) {
        const f = [...ref.current.querySelectorAll('button, a[href], select, input, textarea, [tabindex]:not([tabindex="-1"])')].filter((x) => !x.disabled);
        if (!f.length) return;
        if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
        else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
      }
    };
    document.addEventListener('keydown', onKey);
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => {
      document.removeEventListener('keydown', onKey);
      document.body.style.overflow = prevOverflow;
      const el = returnTo && returnTo.current;
      if (el && el.focus && el.isConnected) el.focus();
    };
  }, [close, returnTo]);  // eslint-disable-line react-hooks/exhaustive-deps
}
// Backdrop: mousedown on the dimmed area closes; preventDefault keeps focus where it is (so focus return works).
const backdrop = (close) => (e) => { if (e.target === e.currentTarget) { e.preventDefault(); close(); } };

const ApiCtx = createContext(null);
export const useApi = () => useContext(ApiCtx);

export function ControlsRoot({ mock, children }) {
  const [toasts, setToasts] = useState([]);
  const [requests,setRequests] = useState({});
  const toast = useCallback((msg, tone = 'neutral') => {
    const id = Math.random();
    setToasts((t) => [...t.slice(-3), { id, msg, tone }]);
    setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), 4500);
  }, []);

  // opts.quiet: HTTP statuses returned as { quietStatus } without a toast (e.g. a route an older coordinator lacks)
  const call = useCallback(async (method, path, body, opts) => {
    if (mock) {
      toast(`Mock mode: would ${method} ${path}${body !== undefined ? ` ${JSON.stringify(body)}` : ''}`);
      return { ok: true, mock: true };
    }
    try {
      const r = await fetch(path, {
        method,
        headers: body !== undefined ? { 'Content-Type': 'application/json' } : undefined,
        body: body !== undefined ? JSON.stringify(body) : undefined,
      });
      const text = await r.text();
      let data = null;
      try { data = text ? JSON.parse(text) : null; } catch { data = text; }
      if (!r.ok) {
        if (opts && Array.isArray(opts.quiet) && opts.quiet.includes(r.status)) return { quietStatus: r.status };
        const detail = data && typeof data === 'object' ? data.detail || data.error : data;
        toast(`Didn't work (${r.status})${detail ? `: ${typeof detail === 'string' ? detail : JSON.stringify(detail)}` : ''}`, 'bad');
        return null;
      }
      return data ?? { ok: true, empty: true };
    } catch (e) {
      toast(`Couldn't reach the coordinator: ${e.message}`, 'bad');
      return null;
    }
  }, [mock, toast]);

  return (
    <ApiCtx.Provider value={{ call, toast, mock, requests, setRequests }}>
      {children}
      <div className="toasts" role="status" aria-live="polite">
        {toasts.map((t) => <div key={t.id} className={`toast toast-${t.tone}`}>{t.msg}</div>)}
      </div>
    </ApiCtx.Provider>
  );
}

// Brief "…" state after a click; cleared when the watched server value changes
// (the SSE state is the source of truth) or after a timeout.
function useBusy(watch) {
  const [busy, setBusy] = useState(null);
  const timer = useRef(null);
  useEffect(() => { setBusy(null); }, [watch]);
  useEffect(() => () => clearTimeout(timer.current), []);
  const run = async (name, fn) => {
    setBusy(name);
    clearTimeout(timer.current);
    timer.current = setTimeout(() => setBusy(null), 8000);
    const res = await fn();
    if (!res) { clearTimeout(timer.current); setBusy(null); }
  };
  return [busy, run];
}

function Btn({ busy, children, className = '', ...rest }) {
  return (
    <button type="button" className={`btn ${className}`} disabled={!!busy || rest.disabled} {...rest}>
      {busy ? '…' : children}
    </button>
  );
}

// parts: which buttons to show ('main' = Pause/Resume, 'stop' = Stop after next save, 'cancel').
// Always in the same order: [Pause|Resume] [Stop after next save] [⋯] | [Cancel]. Buttons are secondary in
// lists, cards and tables; `primary` makes the main action solid (the job drawer's one primary action).
// A requested stop-after-save shows as the "Stops after next save" pill next to the job's state.
// `quiet` = a second place for the same job on one screen (the Colab held-slot strip): Relaunch is secondary there
// / `grid` (the jobs tables): [primary][secondary][⋯] packed left with 8 px gaps (no placeholders), a
// flexible spacer, a 1 px divider, then Cancel pinned at the cell's right edge, so it sits at the same x on every row. `onDetails` adds "Details"
// to the ⋯ menu (tables and cards), so ⋯ is on every unfinished table row. `drawer`: the job's detail drawer / sheet.
// Phone (<= 640 px): each row shows at most [primary] [⋯]; Cancel is the ⋯ item "Cancel job…" (red, same confirm naming the
// job), and Stop after next save is in ⋯ too. Only the drawer keeps Cancel visible, as a full-width ghost button at the bottom.
export function JobControls({ job, parts = ['main', 'stop', 'cancel'], primary = false, quiet = false, onDetails = null, grid = false, drawer = false, compact = false }) {
  const { call } = useApi();
  const { state } = useApp();
  const phone = usePhone();
  const stopArmed = !!(job.stop_after_save || job.stop_after_epoch);   // (older coordinators send stop_after_epoch only)
  const [busy, run] = useBusy(`${job.state}|${job.reason}|${stopArmed}|${job.cancel_requested}|${job.frozen}`);
  const id = encodeURIComponent(job.id);
  if (job.state === 'finished' || job.archived_at) return null;

  let main = null;
  if (job.state === 'running') {
    main = <Btn className={`ctl-main ${primary ? 'btn-primary' : ''}`} busy={busy === 'pause'} onClick={() => run('pause', () => call('POST', `/jobs/${id}/pause`, { reason: 'user' }))}>Pause</Btn>;
  } else if (job.state === 'pausing') {
    main = <button type="button" className="btn ctl-main" disabled>Pausing…</button>;
  } else if (job.state === 'paused') {
    // a pause that ends by itself gets a quiet "Resume now" that says what it overrides; a guard pause a quiet Resume
    // (the guard protects the computer's memory; a Resume pressed while it is tripped waits until memory is free); yours a normal Resume
    // one secondary style for every Resume; the label tells them apart: "Resume" (you resume it) or "Resume now"
    // (overrides an automatic resume; its title says so)
    const when = autoResumeWhen(job, state);
    const guard = job.reason === 'guard';
    const title = when ? `It will resume by itself when ${when}; resuming now overrides that`
      : guard ? `The memory guard paused it to protect the ${machine()}. Resume once memory is free; while the guard is tripped, a Resume waits until it is.` : undefined;
    main = <Btn className={`ctl-main ctl-resume ${primary ? 'btn-primary' : ''}`} busy={busy === 'resume'} title={title}
      onClick={() => run('resume', () => call('POST', `/jobs/${id}/resume`))}>{when ? 'Resume now' : 'Resume'}</Btn>;
  } else if (job.state === 'resuming') {
    main = <button type="button" className="btn ctl-main" disabled>Resuming…</button>;
  } else if (job.state === 'needs_relaunch') {
    // the action is called what it does. Same endpoint as Resume (POST /jobs/{id}/resume).
    // Relaunch is the job's main action, so it is the filled primary wherever this job's actions appear
    main = (
      <Btn className={`ctl-main ${quiet ? '' : 'btn-primary'}`} busy={busy === 'resume'} title="Restart this job, using its checkpoint when available"
        onClick={() => run('resume', () => call('POST', `/jobs/${id}/resume`))}>Relaunch</Btn>
    );
  }
  // +: offered for every unfinished job, as in the baseline (the coordinator stores
  // the flag in any state). Running / pausing jobs: an inline secondary button. Any other unfinished job (paused, queued,
  // needs relaunch): one item in that job's "⋯" menu, "Stop after its next save (when it runs again)", never disabled.
  // Stop after next save: right after the job's next checkpoint lands it stops, frees its CPU and RAM, and waits paused (Resume relaunches it).
  const running = job.state === 'running' || job.state === 'pausing';
  const stopTitle = running ? 'Right after its next save it stops and frees its CPU and RAM; it waits paused, and Resume relaunches it from that save.'
    : 'Takes effect when it runs again: right after its next save it stops and frees its RAM.';
  const showMain = parts.includes('main') && main;
  const showStop = parts.includes('stop') && !stopArmed;
  const showCancel = parts.includes('cancel');
  const label = job.label || job.id;
  // (a coordinator still running the code from before stop-after-save has only /stop-after-epoch: that one is used then)
  const stop = () => run('stop', async () => {
    const r = await call('POST', `/jobs/${id}/stop-after-save`, undefined, { quiet: [404, 405] });
    return r && r.quietStatus ? call('POST', `/jobs/${id}/stop-after-epoch`) : r;
  });
  // Stop & free RAM (Mac): exits the job now (SIGTERM, then SIGCONT if frozen) and releases its RAM.
  // Shown for Mac jobs with a tracked process that is still running, pausing, or paused in memory (frozen or holding RAM).
  const canFree = job.backend === 'mac' && !!job.pid && (running || (job.state === 'paused' && !job.exited && !job.released));
  const freeRam = () => {
    if (window.confirm(`Stop “${label}” now and free its RAM? Work since its last save is lost; Resume relaunches it from that save.`)) run('free', () => call('POST', `/jobs/${id}/stop`));
  };
  const cancel = () => {
    if (window.confirm(`Cancel “${label}”? It stops now and won't resume.`)) run('cancel', () => call('POST', `/jobs/${id}/cancel`));
  };
  const moreLabel = `More actions for ${label}`;
  const stopInline = showStop && running && !phone && !compact;
  // phone: Cancel lives in ⋯, except in the drawer (a full-width ghost button at the bottom)
  // the phone drawer too: its footer is one row [primary][⋯] and "Cancel job…" is the ⋯ menu's last item
  const cancelInMenu = showCancel && (phone || compact) && !job.cancel_requested;
  const items = [
    onDetails ? { key: 'details', label: 'Details', onClick: () => { onDetails(); return true; } } : null,
    // a narrow card (container query) moves the inline "Stop after next save" into ⋯ so Cancel stays on the line
    showStop && running ? { key: 'stop', label: 'Stop after next save', title: stopTitle, onClick: () => { stop(); }, disabled: !!busy, cls: phone || compact ? '' : 'mi-narrow' } : null,
    showStop && !running ? { key: 'stop', label: 'Stop after its next save (when it runs again)', title: stopTitle, onClick: () => { stop(); } } : null,
    canFree ? { key: 'free', label: 'Stop & free RAM', title: 'Stops it now and frees its RAM (Pause keeps it in memory). Resume relaunches it from its last save.', onClick: () => { freeRam(); }, disabled: busy === 'free' } : null,
    cancelInMenu ? { key: 'cancel', label: 'Cancel job…', title: `Cancel “${label}” (asks first)`, onClick: () => { cancel(); }, cls: 'menu-danger', disabled: busy === 'cancel' } : null,
  ].filter(Boolean);
  const cancelEl = !showCancel || compact || (phone && !(drawer && job.cancel_requested)) ? null : job.cancel_requested
    ? <span className="muted small ctl-cancel">Cancel requested</span>
    : <Btn className="btn-danger ctl-cancel" busy={busy === 'cancel'} onClick={cancel}>Cancel</Btn>;
  const row = (
    <div className={`ctl-row job-ctl-row ${grid && !phone ? 'ctl-grid' : ''} ${drawer ? 'ctl-drawer' : ''} ${phone ? 'ctl-phone' : ''}`}>
      {/* packed left, no placeholders: [primary][secondary][⋯] with 8 px gaps, then a flexible spacer, the divider and
          Cancel pinned at the right edge (the same x on every row of a table) */}
      {showMain ? main : null}
      {stopInline ? <Btn className="ctl-stop-inline" busy={busy === 'stop'} title={stopTitle} onClick={stop}>Stop after next save</Btn> : null}
      {items.length ? <span className={`ctl-more ${items.every((it) => it.cls === 'mi-narrow') ? 'ctl-more-narrow' : ''}`}><OverflowMenu label={moreLabel} items={items} /></span> : null}
      {/* Cancel is always last, pushed to the far right; after a 1 px divider */}
      {cancelEl && (showMain || stopInline || items.length) ? <span className="ctl-gap" aria-hidden="true" /> : null}
      {cancelEl}
    </div>
  );
  return stopInline && !grid ? <div className="ctl-cq">{row}</div> : row;
}

const DotsIcon = () => (
  <svg width="18" height="18" viewBox="0 0 24 24" aria-hidden="true" className="btn-icon" fill="currentColor"><circle cx="5" cy="12" r="1.9" /><circle cx="12" cy="12" r="1.9" /><circle cx="19" cy="12" r="1.9" /></svg>
);

// A small popover of extra actions under a "⋯" button; closes on Escape, a click outside, or after an action.
// R3: the button says it opens a menu (aria-haspopup, aria-expanded, aria-controls); items are menuitems
// (arrow keys move between them); after an action focus goes back to the "⋯" button, unless the item takes focus
// itself (it returns true, e.g. "Note to this session" focuses the note box); Escape closes and refocuses "⋯".
let menuSeq = 0;
function OverflowMenu({ label, items }) {
  const [open, setOpen] = useState(false);
  const [pos, setPos] = useState(null);
  const wrap = useRef(null);
  const btn = useRef(null);
  const menu = useRef(null);
  const [menuId] = useState(() => `menu-${++menuSeq}`);
  // fixed position next to the button (so a scrolling or clipped parent never cuts it off); opens upward near the bottom
  // focus the first item once the menu is placed (it is invisible until then, and invisible elements can't take focus)
  useEffect(() => { if (open && pos) [...(menu.current ? menu.current.querySelectorAll('.menu-item:not(:disabled)') : [])].find((x) => x.getClientRects().length)?.focus({ preventScroll: true }); }, [open, pos]);
  useLayoutEffect(() => {
    if (!open) { setPos(null); return; }
    if (!btn.current) return;
    const r = btn.current.getBoundingClientRect();
    const h = menu.current ? menu.current.offsetHeight : 100;
    const below = r.bottom + 4 + h <= window.innerHeight - 8;
    setPos({ top: below ? r.bottom + 4 : Math.max(8, r.top - 4 - h), right: Math.max(8, window.innerWidth - r.right) });
  }, [open]);
  useEffect(() => {
    if (!open) return undefined;
    const onDown = (e) => { if (wrap.current && !wrap.current.contains(e.target)) setOpen(false); };
    const onKey = (e) => {
      if (e.key === 'Escape') { e.stopPropagation(); setOpen(false); btn.current && btn.current.focus(); return; }
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp' || e.key === 'Home' || e.key === 'End') {
        const its = [...(menu.current ? menu.current.querySelectorAll('.menu-item:not(:disabled)') : [])].filter((x) => x.getClientRects().length);
        if (!its.length) return;
        e.preventDefault();
        const i = its.indexOf(document.activeElement);
        const n = e.key === 'Home' ? 0 : e.key === 'End' ? its.length - 1 : (i + (e.key === 'ArrowDown' ? 1 : -1) + its.length) % its.length;
        its[n].focus();
      }
    };
    const onMove = () => setOpen(false);
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    window.addEventListener('scroll', onMove, { passive: true });
    window.addEventListener('resize', onMove);
    return () => { document.removeEventListener('mousedown', onDown); document.removeEventListener('keydown', onKey); window.removeEventListener('scroll', onMove); window.removeEventListener('resize', onMove); };
  }, [open]);
  return (
    <div className="menu-wrap" ref={wrap}>
      <button type="button" ref={btn} className="btn btn-icon-only btn-menu" aria-haspopup="menu" aria-expanded={open} aria-controls={open ? menuId : undefined}
        aria-label={label} title={label} onClick={() => setOpen((v) => !v)}><DotsIcon /></button>
      {open && (
        <div className="menu" role="menu" id={menuId} aria-label={label} ref={menu} style={pos ? { top: pos.top, right: pos.right } : { visibility: 'hidden' }}>
          {items.filter(Boolean).map((it) => (
            <button key={it.key} type="button" role="menuitem" className={`menu-item ${it.cls || ''}`} disabled={it.disabled} title={it.title}
              aria-expanded={it.expanded} aria-controls={it.controls}
              onClick={() => { setOpen(false); const took = it.onClick(); if (!took && btn.current) btn.current.focus(); }}>{it.label}</button>
          ))}
        </div>
      )}
    </div>
  );
}

// priority select inline, one secondary button (Pause its jobs while any of its jobs run, else Resume its
// jobs), and a "⋯" menu with the other one and "Note to this session". Every action is still one or two clicks away.
// the tab page's priority as a segmented control (the same look as Appearance): "1 · User waiting | 2 · Normal | 3 · Background";
// arrow keys move the choice, as in any radio group. The full words are each option's title.
const PRIO_SHORT = { 1: 'User waiting', 2: 'Normal', 3: 'Background' };
// ONE Priority control everywhere (tab header, the phone session row, Sessions): a segmented radio group "1 · User waiting |
// 2 · Normal | 3 · Background". A click sets it at once; the arrow keys move the choice and focus, and the server call waits 500 ms
// after the last press (or Enter, or focus leaving the group), so stepping across does not send a change per press.
// the segments read "1", "2", "3" (each one's full meaning is its accessible name and title) and a one-line caption under the
// control names the selected one ("User waiting"); "Priority" sits inline to the left, on the same row.
// requests are serialised (one in flight; the latest choice wins and is sent when it returns); a click cancels a pending
// arrow-key debounce; a server error puts the checked choice back to the confirmed value; the unmount flush compares with the current
// confirmed value (a ref, not the value of the first render).
export function PriorityControl({ session, compact = false }) {
  const { call } = useApi();
  const value = session.priority ?? 2;
  const [sel, setSel] = useState(value);
  const confirmed = useRef(value);
  useEffect(() => { confirmed.current = value; if (!inflight.current && queued.current == null) setSel(value); }, [value]);   // eslint-disable-line react-hooks/exhaustive-deps
  const timer = useRef(null);
  const pending = useRef(null);
  const inflight = useRef(false);
  const queued = useRef(null);
  const groupRef = useRef(null);
  const id = encodeURIComponent(session.id);
  const phone = usePhone('(max-width: 720px)');
  const [sheet, setSheet] = useState(false);
  const btnRef = useRef(null);
  const closeSheet = useCallback(() => setSheet(false), []);
  const send = async (p) => {
    if (inflight.current) { queued.current = p; return; }
    inflight.current = true;
    const r = await call('POST', `/sessions/${id}/priority`, { priority: p });
    inflight.current = false;
    if (r) confirmed.current = p;
    if (!r) { queued.current = null; setSel(confirmed.current); return; }       // failed: show the confirmed choice again
    const next = queued.current;
    queued.current = null;
    if (next != null && next !== p) send(next);
  };
  const commit = () => {
    clearTimeout(timer.current);
    const p = pending.current;
    pending.current = null;
    if (p != null && p !== confirmed.current) send(p);
  };
  useEffect(() => () => { clearTimeout(timer.current); if (pending.current != null && pending.current !== confirmed.current) send(pending.current); }, []);   // eslint-disable-line react-hooks/exhaustive-deps
  const pick = (p) => {
    clearTimeout(timer.current);         // a click replaces a pending arrow-key choice (latest wins)
    pending.current = null;
    setSel(p);
    if (p !== confirmed.current || inflight.current) send(p);
  };
  const onKey = (e) => {
    if (e.key === 'Enter') { e.preventDefault(); commit(); return; }
    const d = e.key === 'ArrowRight' || e.key === 'ArrowDown' ? 1 : e.key === 'ArrowLeft' || e.key === 'ArrowUp' ? -1 : 0;
    if (!d) return;
    e.preventDefault();
    const n = ((((sel - 1) + d) % 3) + 3) % 3 + 1;
    setSel(n);
    pending.current = n;
    clearTimeout(timer.current);
    timer.current = setTimeout(commit, 500);
    const g = groupRef.current;
    requestAnimationFrame(() => { const b = g && g.querySelector(`[data-v="${n}"]`); if (b) b.focus(); });
  };
  const onBlur = (e) => { if (!(groupRef.current && groupRef.current.contains(e.relatedTarget))) commit(); };
  const capId = `prio-cap-${session.id}`;
  // a phone gets one row "Priority [1 · User waiting ▾]" (44 px); the button opens a sheet with the three choices, a line on
  // what each one means and ✓ on the current one. Picking one goes through pick (the same serialised, reverting request as the segments)
  if (phone) {
    return (
      <div className={`prio-ctl prio-ctl-pick ${compact ? 'is-compact' : ''}`}>
        <span className="prio-ctl-k" aria-hidden="true">Priority</span>
        <button type="button" ref={btnRef} className="btn prio-picker" aria-expanded={sheet} aria-controls={sheet ? `prio-sheet-${id}` : undefined}
          aria-label={`Priority: ${sel} · ${PRIO_SHORT[sel]}. Change priority`} title={priorityText(sel)} onClick={() => setSheet(true)}>
          <span className="prio-picker-v"><b className="prio-n">{sel}</b><span className="prio-w"> · {PRIO_SHORT[sel]}</span></span><span className="chev" aria-hidden="true" />
        </button>
        {sheet && <PrioritySheet id={`prio-sheet-${id}`} sel={sel} name={session.name} onPick={(p) => { setSheet(false); pick(p); }} onClose={closeSheet} returnTo={btnRef} />}
      </div>
    );
  }
  return (
    <div className={`prio-ctl ${compact ? 'is-compact' : ''}`}>
      <span className="prio-ctl-k" aria-hidden="true">Priority</span>
      <div className="prio-ctl-c">
        <div className="theme-seg prio-seg" role="radiogroup" aria-label="Priority" aria-describedby={capId} ref={groupRef} onKeyDown={onKey} onBlur={onBlur}>
          {[1, 2, 3].map((p) => (
            <button key={p} type="button" role="radio" data-v={p} aria-checked={sel === p} tabIndex={sel === p ? 0 : -1}
              className={`theme-opt ${sel === p ? 'is-on' : ''}`} title={priorityText(p)} aria-label={priorityText(p)} onClick={() => pick(p)}>
              <b className="prio-n">{p}</b><span className="prio-w"> · {PRIO_SHORT[p]}</span>
            </button>
          ))}
        </div>
        <span className="prio-cap" id={capId}>{PRIO_SHORT[sel]}</span>
      </div>
    </div>
  );
}

// the phone Priority sheet: three choices as radios, each with a one-line meaning, ✓ on the current one
const PRIO_WHY = {
  1: 'Someone is waiting for the result: its jobs go first in line.',
  2: 'The usual place in line.',
  3: 'Waits behind priority 1 and 2 jobs.',
};
function PrioritySheet({ id, sel, name, onPick, onClose, returnTo }) {
  const ref = useRef(null);
  useModal(ref, onClose, returnTo);
  useEffect(() => { ref.current?.querySelector('[aria-checked="true"]')?.focus({ preventScroll: true }); }, []);
  return createPortal(
    <div className="drawer-wrap sheet-wrap" onMouseDown={backdrop(onClose)}>
      <div className="sheet view-sheet prio-sheet" id={id} role="dialog" aria-modal="true" aria-labelledby={`${id}-t`} ref={ref}>
        <header className="drawer-head">
          <div className="drawer-titles">
            <h2 id={`${id}-t`}>Priority</h2>
            {name && <p className="card-sub">For every job of {name}</p>}
          </div>
          <button type="button" className="btn drawer-close" onClick={onClose}>Close</button>
        </header>
        <div className="view-sheet-list" role="radiogroup" aria-label="Priority">
          {[1, 2, 3].map((p) => (
            <button key={p} type="button" role="radio" aria-checked={sel === p} className={`vs-item prio-opt ${sel === p ? 'is-active' : ''}`} onClick={() => onPick(p)}>
              <span className="vs-label"><b>{p} · {PRIO_SHORT[p]}</b><span className="prio-opt-why">{PRIO_WHY[p]}</span></span>
              {sel === p && <span className="vs-cur sheet-check"><span className="sr-only">Current</span></span>}
            </button>
          ))}
        </div>
      </div>
    </div>,
    document.body,
  );
}

export function SessionControls({ session, seg = false }) {
  const { call, toast } = useApi();
  const { state } = useApp();
  const mine = arr(state.jobs).filter((j) => j && j.session_id === session.id);
  const jobStates = mine.map((j) => j.state).join(',');
  const [busy, run] = useBusy(`${session.priority}|${jobStates}`);
  const [noteOpen, setNoteOpen] = useState(false);
  const [note, setNote] = useState('');
  const [sending, setSending] = useState(false);
  const noteRef = useRef(null);
  const focusNote = useRef(false);
  const [noteId] = useState(() => `note-${++menuSeq}`);
  // R3: opened from the "⋯" menu, the note box takes the focus
  useEffect(() => { if (noteOpen && focusNote.current && noteRef.current) { focusNote.current = false; noteRef.current.focus(); } }, [noteOpen]);
  const id = encodeURIComponent(session.id);
  if (session.status === 'ended') return null;
  const live = mine.some((j) => ['running', 'resuming', 'pausing'].includes(j.state));
  const held = mine.some((j) => j.state === 'paused' || j.state === 'needs_relaunch');
  const mainIsPause = live || !held;
  const pause = () => run('pause', () => call('POST', `/sessions/${id}/pause`));
  const resume = () => run('resume', () => call('POST', `/sessions/${id}/resume`));

  async function sendNote() {
    if (!note.trim()) return;
    setSending(true);
    const res = await call('POST', `/sessions/${id}/notes`, { text: note.trim() });
    setSending(false);
    if (res) { setNote(''); setNoteOpen(false); toast('Note sent. The session gets it on its next check-in.', 'ok'); }
  }

  return (
    <div className="session-ctl">
      <div className={`ctl-row session-ctl-row has-seg ${seg ? 'is-tab' : 'is-list'}`}>
        {/* the one segmented Priority control everywhere (was a select on Sessions); `seg` (tab pages) is the wide form */}
        <PriorityControl session={session} compact={!seg} />
        {(live || held) && (mainIsPause
          ? <Btn busy={busy === 'pause'} onClick={pause}>Pause its jobs</Btn>
          : <Btn busy={busy === 'resume'} onClick={resume}>Resume its jobs</Btn>)}
        <OverflowMenu label={`More for ${session.name || 'this session'}`} items={[
          ...(live && held ? [{ key: 'resume', label: 'Resume its jobs', onClick: resume, disabled: !!busy }] : []),
          { key: 'note', label: noteOpen ? 'Close note' : 'Note to this session', expanded: noteOpen, controls: noteOpen ? noteId : undefined,
            onClick: () => { if (noteOpen) { setNoteOpen(false); return false; } focusNote.current = true; setNoteOpen(true); return true; } },
        ]} />
      </div>
      {noteOpen && (
        <div className="note-box" id={noteId}>
          <textarea ref={noteRef} value={note} onChange={(e) => setNote(e.target.value)} rows={3} aria-label={`Note to ${session.name || 'this session'}`}
            placeholder="Send a private note for the agent’s next check-in." />
          <div className="ctl-row">
            <button type="button" className="btn" disabled={sending || !note.trim()} onClick={sendNote}>{sending ? 'Sending…' : 'Send note'}</button>
            <button type="button" className="btn btn-quiet" onClick={() => setNoteOpen(false)}>Close note</button>
          </div>
        </div>
      )}
    </div>
  );
}

export const GLOBAL_HELP = 'Pause all saves and pauses every job (it asks first). Resume all restarts every paused job, whatever paused it.';

// desktop: a small (i) next to Pause all / Resume all opens a popover with what they do (click, keyboard, touch).
// it says only that (2 short lines, max 320 px, under the header); the reading guide is "How to read this" alone.
// Focus moves into the popover; Escape or a click outside closes it and focus goes back to the (i).
function GlobalHelp() {
  const { state } = useApp();
  const [open, setOpen] = useState(false);
  const btn = useRef(null);
  const close = useCallback((refocus) => { setOpen(false); if (refocus && btn.current) btn.current.focus(); }, []);
  return (
    <>
      <button type="button" ref={btn} className="btn btn-quiet btn-global-help" aria-expanded={open} aria-controls={open ? 'allbtn-help' : undefined}
        aria-label="What the all-jobs buttons do" title="What Pause all and Resume all do" onClick={() => setOpen((v) => !v)}>
        <span className="info-i" aria-hidden="true">i</span>
      </button>
      {open && (
        <HelpPopover btn={btn} onClose={close} id="allbtn-help" label="What Pause all and Resume all do">
          <p><b>Pause all</b> saves and pauses every job (it asks first).</p>
          <p><b>Resume all</b> restarts every paused job, whatever paused it (you, the guard, sleep{hasFans(state) ? ', heat' : ''} or quota).</p>
        </HelpPopover>
      )}
    </>
  );
}

// Pause all / Resume all; Pause all asks first. two separate buttons 8 px apart, Pause all caution-styled.
export function GlobalButtons({ inSheet = false }) {
  const { call } = useApi();
  const { state } = useApp();
  const [busy, run] = useBusy(arr(state.jobs).map((j) => j && j.state).join(','));
  const n = arr(state.jobs).filter((j) => j && j.state === 'running').length;
  const pauseAll = () => {
    const q = n ? `Pause all ${n} running job${n === 1 ? '' : 's'}? Each one saves a checkpoint and pauses.` : 'Pause all jobs? Nothing is running right now.';
    if (window.confirm(q)) run('pa', () => call('POST', '/pause-all'));
  };
  return (
    <div className={`global-btns ${inSheet ? 'seg-sheet' : ''}`} role="group" aria-label="All jobs">
      <Btn busy={busy === 'pa'} title="Pause all saves and pauses every job (it asks first)." onClick={pauseAll}>Pause all</Btn>
      <Btn busy={busy === 'ra'} title="Resume all restarts every paused job, whatever paused it." onClick={() => run('ra', () => call('POST', '/resume-all'))}>Resume all</Btn>
      {!inSheet && <GlobalHelp />}
    </div>
  );
}

export function PreviewToggle({ previewing, onPreview, state }) {
  const { mock, toast } = useApi();
  const [loading, setLoading] = useState(false);
  async function toggle() {
    if (previewing) { onPreview(null); return; }
    if (mock) {
      // Mock: derive a snapshot locally the way the server's allowlist would.
      // (the real preview is the coordinator's public snapshot: no settings, heat, fan data, throttle or
      // local paths, and queue reasons reworded generically)
      // the same field allowlists as the coordinator's public snapshot (core.py _public_snapshot), so the mock preview shows
      // exactly what friends would see: e.g. no stop_after_save / stop_after_epoch, throttle, frozen or running_since on a job, no lease reasons, no settings
      // every section is picked the way core.py _public_snapshot picks it (server, mac, guard, cloud, sessions, tabs and
      // their parts, jobs, leases, queue, events, flags, versions, baselines, panels, metrics); anything else (settings, heat, …) is dropped
      const rest = typeof state === 'function' ? state() : state;
      const pick = (d, keys) => Object.fromEntries(keys.filter((k) => d && k in d).map((k) => [k, d[k]]));
      const list = (xs, keys) => arr(xs).filter((x) => x && typeof x === 'object').map((x) => pick(x, keys));
      const JOB = ['id', 'session_id', 'tab_id', 'backend', 'label', 'state', 'reason', 'end_reason', 'needs_mac', 'step', 'total_steps', 'epoch', 'progress',
        'last_checkpoint_at', 'last_progress_at', 'compute_s', 'vram_pct', 'created_at', 'updated_at'];
      const LEASE = ['id', 'session_id', 'job_id', 'backend', 'cpu_cores', 'ram_gb', 'gpu', 'vram_gb', 'est_minutes', 'status', 'created_at', 'granted_at'];
      const QUEUE = ['id', 'session_id', 'session_name', 'job_id', 'backend', 'cpu_cores', 'ram_gb', 'gpu', 'vram_gb', 'est_minutes', 'status', 'reason', 'position', 'priority', 'created_at'];
      const MAC = ['cpu_pct', 'cores', 'ram_total_gb', 'ram_available_gb', 'ram_used_pct', 'pressure', 'swap_used_mb', 'swap_total_mb', 'gpu_pct', 'ts'];
      const CLOUD = ['gpu', 'gpu_count', 'vram_total_gb', 'vram_used_gb', 'runtime_left_min', 'weekly_quota_left_h', 'weekly_quota_total_h', 'reported_at'];
      const SESSION = ['id', 'name', 'task', 'priority', 'status', 'last_heartbeat', 'created_at', 'holding', 'leases', 'jobs', 'tab_ids'];
      const BASE = ['id', 'tab_id', 'metric', 'value', 'source', 'source_url', 'title', 'authors', 'year', 'comparable', 'setup', 'note', 'run', 'created_at'];
      const seen = new Set();
      const queue = arr(rest.queue).map((l, i) => { const behind = seen.has(l.backend); seen.add(l.backend);
        return { ...pick(l, QUEUE), position: i + 1, reason: behind ? 'waiting behind an earlier request' : l.backend === 'kaggle' || l.backend === 'colab' ? `waiting for ${l.backend === 'kaggle' ? 'Kaggle' : 'Colab'} quota` : 'waiting' }; });
      const pubReason = (r) => (r === 'heat' ? null : typeof r === 'string' && /^waiting for resources/i.test(r) ? 'waiting for resources' : r);
      const jobs = arr(rest.jobs).map((j) => { const x = pick(obj(j), JOB); return 'reason' in x ? { ...x, reason: pubReason(x.reason) } : x; });
      const leases = list(rest.leases, LEASE);
      const mac = pick(obj(rest.mac), MAC);
      const guard = pick(obj(rest.guard), ['mode', 'status', 'reason', 'headroom_gb', 'free_gb']);
      const cloud = Object.fromEntries(Object.entries(obj(rest.cloud)).map(([b, c]) => [b, c && typeof c === 'object' ? pick(c, CLOUD) : null]));
      const sv = obj(rest.server);
      const server = { version: sv.version, public: true, mac_awake: sv.mac_awake, started_at: sv.started_at, publish: { last_at: obj(sv.publish).last_at ?? Date.now() / 1000 } };
      const tabs = arr(rest.tabs).filter((t) => t && typeof t === 'object').map((t) => ({
        id: t.id, session_id: t.session_id, title: t.title, source: t.source, created_at: t.created_at, updated_at: t.updated_at,
        idea: t.idea && typeof t.idea === 'object' ? pick(t.idea, ['idea', 'why', 'success', 'source']) : null,
        plan: list(t.plan, ['step', 'state', 'note', 'source']), health: list(t.health, ['metric', 'now', 'expected', 'verdict', 'why', 'checked_at', 'source']),
        health_checked_at: t.health_checked_at ?? null, recap: list(t.recap, ['msg', 'source', 'created_at']), decisions: list(t.decisions, ['id', 'what', 'why', 'source', 'created_at']),
        facts: list(t.facts, ['label', 'value', 'source']), baselines: list(t.baselines, BASE),
      }));
      const metrics = Object.fromEntries(Object.entries(obj(rest.metrics)).map(([k, m]) => [k, pick(obj(m), ['run', 'name', 'tab_id', 'source', 'points', 'last', 'best'])]));
      onPreview({
        generated_at: Date.now() / 1000, platform: getPlatform(), server, mac, guard, cloud, sessions: list(rest.sessions, SESSION), tabs, jobs, leases, queue,
        events: list(rest.events, ['id', 'session_id', 'tab_id', 'msg', 'level', 'source', 'created_at']),
        flags: list(rest.flags, ['id', 'session_id', 'job_id', 'tab_id', 'rule', 'msg', 'created_at']),
        versions: list(rest.versions, ['id', 'artifact', 'version', 'kind', 'session_id', 'tab_id', 'metric', 'change', 'source', 'created_at']),
        baselines: list(rest.baselines, BASE), panels: list(rest.panels, ['panel_id', 'tab_id', 'title', 'kind', 'spec', 'source', 'zone', 'updated_at']), metrics,
      });
      return;
    }
    setLoading(true);
    try {
      const r = await fetch('/publish/preview', { cache: 'no-store' });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      onPreview(await r.json());
    } catch (e) {
      toast(`Couldn't load the preview: ${e.message}`, 'bad');
    } finally { setLoading(false); }
  }
  return (
    <button type="button" className={`btn btn-toggle btn-preview ${previewing ? 'on' : ''}`} aria-pressed={!!previewing} onClick={toggle} disabled={loading}>
      {loading ? 'Loading…' : previewing ? 'Exit friend preview' : 'Preview as friend'}
    </button>
  );
}

const UploadIcon = () => (
  <svg width="16" height="16" viewBox="0 0 24 24" aria-hidden="true" className="btn-icon" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round">
    <path d="M12 15V4M7.5 8.5 12 4l4.5 4.5M5 15v3.5A1.5 1.5 0 0 0 6.5 20h11a1.5 1.5 0 0 0 1.5-1.5V15" />
  </svg>
);

export function PublishBox({ note = true }) {
  const { call, toast } = useApi();
  const { state, now } = useApp();
  const pub = obj(obj(state.server).publish);
  const [busy, setBusy] = useState(false);
  const siteUrl = pub.site_url || obj(state.settings).public_site_url;
  async function publish() {
    setBusy(true);
    const res = await call('POST', '/publish');
    setBusy(false);
    if (!res || res.mock) return;            // HTTP and network errors were already reported by call
    // success only for an explicit {ok: true}: a 200 carrying {ok: false, error} is a failed publish
    if (res && typeof res === 'object' && res.ok === true && !res.empty) {
      toast(res.changed === false || res.skipped ? 'Nothing changed since the last publish.' : 'Published.', 'ok');
    } else {
      const why = res && typeof res === 'object' ? res.error || res.detail : null;
      toast(`Publishing failed${why ? `: ${typeof why === 'string' ? why : JSON.stringify(why)}` : ' (unexpected reply from the coordinator)'}`, 'bad');
    }
  }
  return (
    <div className="publish">
      <div className="ctl-row">
        <button type="button" className="btn btn-primary btn-publish" onClick={publish} disabled={busy}><UploadIcon />{busy ? 'Publishing…' : 'Publish to public site'}</button>
        <span className="small publish-status">
          {pub.last_at ? <span>Last published {ago(pub.last_at, now)}</span> : 'Never published'}
          {pub.last_at != null && (pub.last_ok === false
            ? <span className="pill pill-bad"><span className="pill-dot" />Error</span>
            : <span className="pill pill-ok"><span className="pill-dot" />OK</span>)}
        </span>
      </div>
      {pub.last_ok === false && pub.last_error && <p className="small text-bad">Last error: {pub.last_error}</p>}
      {pub.configured === false && <p className="small muted">Publishing isn't set up yet (no site configured on the coordinator).</p>}
      {siteUrl && /^https?:\/\//.test(siteUrl) && <p className="small">Public site: <a href={siteUrl} target="_blank" rel="noreferrer noopener">{siteUrl}</a></p>}
      {note && <p className="small muted">The public page only changes when you press this, which keeps Vercel costs near zero. Private notes, paths and settings are never included.</p>}
    </div>
  );
}

function Switch({ checked, onChange, label, disabled }) {
  return (
    <label className="switch">
      <input type="checkbox" checked={!!checked} disabled={disabled} onChange={(e) => onChange(e.target.checked)} />
      <span className="switch-track" aria-hidden="true"><span className="switch-thumb" /></span>
      <span>{label}</span>
    </label>
  );
}

// `int` (whole numbers only) and `max` are checked on commit; a bad value is reported and not sent.
// `stepper`: a compact [−] value [+] control (44 pt buttons); each press saves the next value at once.
let fieldSeq = 0;
function NumberField({ label, value, onSave, min = 0, max, int = false, step = 1, help, stepper = false }) {
  const { toast } = useApi();
  const [v, setV] = useState(value ?? '');
  useEffect(() => { setV(value ?? ''); }, [value]);
  const commit = () => {
    const n = Number(v);
    if (v === '' || !isFinite(n) || n === value) { setV(value ?? ''); return; }
    if ((int && !Number.isInteger(n)) || n < min || (max != null && n > max)) {
      toast(`${label}: use ${int ? 'a whole number' : 'a number'} from ${min}${max != null ? ` to ${max}` : ' up'}.`, 'bad');
      setV(value ?? '');
      return;
    }
    onSave(n);
  };
  const [fid] = useState(() => `num-${++fieldSeq}`);
  if (stepper) {
    // the buttons' names leave out the unit in brackets, so a label lookup ("RAM headroom (GB)") finds only the input
    const short = label.replace(/\s*\([^)]*\)\s*$/, '');
    const cur = isFinite(Number(value)) ? Number(value) : min;
    const nudge = (d) => {
      const n = +(cur + d * step).toFixed(4);
      if (n < min || (max != null && n > max)) return;
      setV(n);
      onSave(n);
    };
    return (
      <div className="field field-stepper">
        <label className="field-label" htmlFor={fid}>{label}</label>
        <div className="stepper">
          <button type="button" className="btn step-btn" aria-label={`Decrease ${short} by ${step}`} disabled={cur - step < min} onClick={() => nudge(-1)}>−</button>
          <input id={fid} type="number" inputMode={int ? 'numeric' : 'decimal'} min={min} max={max} step={step} value={v}
            onChange={(e) => setV(e.target.value)} onBlur={commit} onKeyDown={(e) => { if (e.key === 'Enter') e.currentTarget.blur(); }} />
          <button type="button" className="btn step-btn" aria-label={`Increase ${short} by ${step}`} disabled={max != null && cur + step > max} onClick={() => nudge(1)}>+</button>
        </div>
        {help && <span className="field-help">{help}</span>}
      </div>
    );
  }
  return (
    <label className="field">
      <span className="field-label">{label}</span>
      <input type="number" inputMode={int ? 'numeric' : 'decimal'} min={min} max={max} step={step} value={v}
        onChange={(e) => setV(e.target.value)} onBlur={commit} onKeyDown={(e) => { if (e.key === 'Enter') e.currentTarget.blur(); }} />
      {help && <span className="field-help">{help}</span>}
    </label>
  );
}

// "Mac jobs at once": max_mac_jobs, 0 = no limit. 1 keeps the Mac quiet (one job at a time).
function MacJobsField({ value, save }) {
  const cur = Number.isInteger(value) && value >= 0 ? value : 0;
  const opts = [0, 1, 2, 3, 4];
  if (!opts.includes(cur)) opts.push(cur);
  return (
    <label className="field">
      <span className="field-label">{Machine()} jobs at once</span>
      <select value={cur} onChange={(e) => { const n = Number(e.target.value); if (n !== cur) save({ max_mac_jobs: n }); }}>
        {opts.map((n) => <option key={n} value={n}>{n === 0 ? 'No limit' : n === 1 ? '1 (quietest)' : n}</option>)}
      </select>
      <span className="field-help">Other {machine()} jobs wait in the queue until one finishes. A paused {machine()} job keeps its place.</span>
    </label>
  );
}

// A job whose resource request is still waiting in the queue, with the coordinator's reason
// (e.g. "one Mac job at a time (your setting)").
export function QueueNote({ job }) {
  const { state } = useApp();
  const l = arr(state.queue).find((x) => x && x.job_id === job.id && x.status !== 'granted')
    || arr(state.leases).find((x) => x && x.job_id === job.id && x.status === 'queued');
  if (!l) return null;
  return <div className="small muted">Queued{typeof l.reason === 'string' && l.reason ? `: ${l.reason}` : ''}</div>;
}

// ---- Fans and heat (local only: this module is not in the public build, and controls are off in friend preview)
const isNum = (x) => typeof x === 'number' && isFinite(x);
const rpmText = (x) => `${Math.round(x).toLocaleString('en-US')} RPM`;
const THERMAL = { nominal: ['ok', 'Normal'], fair: ['watch', 'Fair'], serious: ['bad', 'Serious'], critical: ['bad', 'Critical'] };
// one Heat line leads ("Heat: over the fan limit · slowing level 2 of 5"); macOS's thermal state is its muted detail
const HEAT = { ok: ['ok', 'under the fan limit'], over: ['bad', 'over the fan limit'], cooling: ['watch', 'cooling down'], no_readings: ['watch', 'fan readings unavailable'] };

// Fan speeds, macOS thermal state and the coordinator's heat status. Renders nothing when the
// coordinator sends none of it (older coordinator, or the fan monitor isn't running).
function MacHeatInner() {
  const { state, now } = useLive();
  const m = obj(state.mac);
  const fans = arr(m.fans).filter((f) => f && isNum(f.rpm));
  const thermal = isMac() && typeof m.thermal === 'string' && m.thermal ? m.thermal : null;
  const heat = hasFans(state) && state.heat && typeof state.heat === 'object' && !Array.isArray(state.heat) ? state.heat : null;
  const limited = ['cpu','gpu'].filter(chip=>state[chip+'_cap']?.limit_pct > 0);
  if (!fans.length && !thermal && !heat && !limited.length) return null;
  const limit = heat && isNum(heat.limit_rpm) && heat.limit_rpm > 0 ? heat.limit_rpm : null;
  const hs = heat && (HEAT[heat.status] || ['neutral', typeof heat.status === 'string' ? heat.status : 'unknown']);
  const level = heat && isNum(heat.level) ? Math.round(heat.level) : 0;
  const th = thermal && (THERMAL[thermal] || ['neutral', thermal]);
  return (
    <div className="mac-heat">
      {heat && (
        <div className="heat-head">
          {/* while it slows jobs, the heat state is the one warning chip (amber border and icon, normal text), as on the job cards;
              the fan meters keep their red over-limit segment */}
          {level > 0
            ? <p className="heat-line"><span className="heat-k">Heat:</span> <span className="pill pill-warning flag-warn heat-chip"><WarnIcon /><span className="heat-v">{hs[1]}<span className="heat-lvl"> · slowing level {level} of 5</span></span></span></p>
            : <p className={`heat-line tone-${hs[0]}`}><span className="heat-k">Heat:</span> <b className="heat-v">{hs[1]}</b></p>}
          {th && <p className="heat-detail small muted">macOS thermal state: {th[1]}</p>}
        </div>
      )}
      {!heat && th && <p className="heat-detail small muted">macOS thermal state: {th[1]}</p>}
      {fans.map((f, i) => {
        const max = isNum(f.max) && f.max > 0 ? f.max : null;
        return (
          // slate bar, the fan limit drawn as a tick, red only for the part above the limit
          <Meter key={i} label={fans.length > 1 ? `Fan ${i + 1}` : 'Fan'} value={max ? `${rpmText(f.rpm)} of ${rpmText(max)}` : rpmText(f.rpm)}
            frac={max ? f.rpm / max : null} tone={!max && limit && f.rpm > limit ? 'bad' : 'neutral'} limit={max && limit ? limit / max : null} limitLabel={max && limit ? `limit ${rpmText(limit)}` : null}
            /* "limit 3,500 RPM · 220 RPM over" on one line under the tick (the over part in the danger red) */
            limitNote={max && limit && f.rpm > limit ? `${rpmText(f.rpm - limit)} over` : null}
            note={!max && limit && f.rpm > limit ? <span className="text-bad">{rpmText(f.rpm - limit)} over your limit</span> : null} />
        );
      })}
      {limited.map(chip=><div key={chip} className="cpu-cap-live">
        <div className="kv"><span>{chip.toUpperCase()} limit</span><b>{state[chip+'_cap'].limit_pct}%</b></div>
        <UsageStatus chip={chip}/>
      </div>)}
      {heat && <>
        <div className="kv"><span>Fan limit</span><b>{limit ? rpmText(limit) : 'None (full speed)'}</b></div>
        {heat.status === 'no_readings' && <p className="small muted">No fan readings: the current level is kept; after 30 min the fan limit is suspended.</p>}
        {(typeof heat.action === 'string' && heat.action) || isNum(heat.since) ? (
          <p className="small muted">
            {typeof heat.action === 'string' ? heat.action : ''}
            {isNum(heat.since) && heat.status !== 'ok' ? `${typeof heat.action === 'string' && heat.action ? ' · ' : ''}since ${ago(heat.since, now)}` : ''}
          </p>
        ) : null}
      </>}
    </div>
  );
}

export function MacHeat() {
  return <Boundary label="Fans and heat" inline><MacHeatInner /></Boundary>;
}

// A Mac job slowed to respect CPU, GPU or fan settings (throttle 1-5).
// A paused job frozen in place (SIGSTOP: 0% CPU, its RAM still held; Resume continues it instantly).
export const FROZEN_TEXT = 'Frozen · 0% CPU';
export const FROZEN_TITLE = 'Paused in place: 0% CPU, its RAM is still held; Resume continues it instantly. "Stop & free RAM" (⋯) releases the RAM.';
export function heatText(job) {
  if (job && job.frozen === true && job.state === 'paused') return FROZEN_TEXT;
  const t = job && isNum(job.throttle) ? Math.round(job.throttle) : 0;
  const reasons = arr(job?.throttle_reasons).filter(x=>['CPU','GPU','fans'].includes(x));
  const cause = reasons.length ? ' ('+reasons.join(' + ')+')' : '';
  return t > 0 && job.state !== 'finished' ? 'Slowed'+cause+' · level '+t : null;
}
export function JobHeat({ job }) {
  if (job && job.frozen === true && job.state === 'paused') {
    return <div><Pill tone="neutral" title={FROZEN_TITLE}>{FROZEN_TEXT}</Pill></div>;
  }
  const t = job && isNum(job.throttle) ? Math.round(job.throttle) : 0;
  if (t <= 0 || job.state === 'finished') return null;
  return (
    <div><Pill tone="watch" title={`The coordinator is slowing this job to respect your ${machine()} limits`}>{heatText(job)}</Pill></div>
  );
}

// Human text for the local-only `heat` pause reason (null for anything else).
export function heatPauseText(j) {
  if (!j || j.reason !== 'heat' || (j.state !== 'paused' && j.state !== 'pausing')) return null;
  return `Fans over your limit (heat). Resumes by itself when the ${machine()} has cooled down.`;   // no "Paused:" (the pill says it)
}

const FAN_PRESETS = [
  ['quiet', 'Quiet', 'keeps the fans under 2,000 RPM.'],
  ['balanced', 'Balanced', 'keeps the fans under 3,500 RPM.'],
  ['full', 'Full', 'no fan limit (default).'],
];
const FAN_RPM_MIN = 1500;
const FAN_RPM_MAX = 7000;
const fanRpmOk = (v) => { const n = Number(v); return v !== '' && v != null && Number.isInteger(n) && n >= FAN_RPM_MIN && n <= FAN_RPM_MAX ? n : null; };

// Fan limit. Custom is sent only together with a valid RPM: {fan_limit: "custom", fan_max_rpm: N}.
function FanLimitField({ s, save }) {
  const { toast } = useApi();
  const saved = ['quiet', 'balanced', 'full', 'custom'].includes(s.fan_limit) ? s.fan_limit : 'full';
  const [mode, setMode] = useState(saved);
  useEffect(() => { setMode(saved); }, [saved]);
  const [rpm, setRpm] = useState(s.fan_max_rpm ?? '');
  useEffect(() => { setRpm(s.fan_max_rpm ?? ''); }, [s.fan_max_rpm]);
  const [err, setErr] = useState('');
  const commitCustom = (report) => {
    const n = fanRpmOk(rpm);
    if (n == null) {
      const msg = `Custom fan limit: use a whole number from ${FAN_RPM_MIN} to ${FAN_RPM_MAX} RPM.`;
      setErr(msg);
      if (report && rpm !== '') toast(msg, 'bad');
      return;
    }
    setErr('');
    if (saved === 'custom' && n === s.fan_max_rpm) return;
    save({ fan_limit: 'custom', fan_max_rpm: n }).then((r) => { if (!r) setMode(saved); });
  };
  const pick = (k) => {
    setMode(k);
    setErr('');
    if (k === 'custom') { if (fanRpmOk(rpm) != null) commitCustom(false); return; }
    if (k !== saved) save({ fan_limit: k }).then((r) => { if (!r) setMode(saved); });   // failed: show the saved choice again
  };
  return (
    <section className="set-sec" aria-label="Fan limit">
        <h3 className="set-head">Fan limit</h3>
      <p className="field-help">Above the limit for 6 s, tracked {machine()} jobs immediately drop to 50% duty and background priority, then step down every 12 s; unregistered heavy agent subprocesses move to background priority. If that isn't enough, the newest low-priority {machine()} job is paused until the {machine()} cools down. Jobs speed up again slowly once the fans are back under the limit.</p>
      <div className="radio-group" role="radiogroup" aria-label="Fan limit">
        {FAN_PRESETS.map(([k, name, text]) => (
          <label key={k} className="radio">
            <input type="radio" name="fan_limit" checked={mode === k} onChange={() => pick(k)} />
            <span><b>{name}</b> {text}</span>
          </label>
        ))}
        <label className="radio">
          <input type="radio" name="fan_limit" checked={mode === 'custom'} onChange={() => pick('custom')} />
          <span><b>Custom</b> your own limit in RPM ({FAN_RPM_MIN}–{FAN_RPM_MAX}).</span>
        </label>
      </div>
      {mode === 'custom' && (
        <label className="field">
          <span className="field-label">Custom fan limit (RPM)</span>
          <input type="number" inputMode="numeric" min={FAN_RPM_MIN} max={FAN_RPM_MAX} step={100} value={rpm}
            aria-invalid={!!err} onChange={(e) => { setRpm(e.target.value); setErr(''); }} onBlur={() => commitCustom(true)}
            onKeyDown={(e) => { if (e.key === 'Enter') e.currentTarget.blur(); }} />
          {err ? <span className="field-help text-bad">{err}</span>
            : saved !== 'custom' && <span className="field-help">Not saved yet: enter an RPM and press Enter.</span>}
        </label>
      )}
    </section>
  );
}

export function SettingsPanel() {
  const { call, toast } = useApi();
  const { state } = useApp();
  const s = obj(state.settings);
  const backends = obj(s.backends);
  const [url, setUrl] = useState(s.public_site_url || '');
  useEffect(() => { setUrl(s.public_site_url || ''); }, [s.public_site_url]);
  const save = async (partial) => { const r = await call('PUT', '/settings', partial); if (r && !r.mock) toast('Setting saved', 'ok'); return r; };

  return (
    <div className="settings">
      <section className="set-sec" aria-label="CPU & GPU limits">
        <h3 className="set-head">CPU &amp; GPU limits</h3>
        <LimitsEditor/>
      </section>
      <section className="set-sec set-appearance" aria-label="Appearance">
        <h3 className="set-head">Appearance</h3>
        <p className="field-help">Stored in this browser only. Match system follows your device's light or dark setting.</p>
        <ThemeControl label="Appearance" />
      </section>
      <section className="set-sec" aria-label="Where work may run">
        <h3 className="set-head">Where work may run</h3>
        <p className="field-help">Off = no new work is scheduled there. Jobs already running keep going until paused.</p>
        <div className="switch-row">
          {['mac', 'colab', 'kaggle'].map((b) => (
            <Switch key={b} label={b === 'mac' ? Machine() : b === 'colab' ? 'Colab' : 'Kaggle'} checked={backends[b] !== false}
              onChange={(v) => save({ backends: { ...backends, [b]: v } })} />
          ))}
        </div>
      </section>
      <section className="set-sec" aria-label="Memory guard">
        <h3 className="set-head">Memory guard</h3>
        <NumberField label="RAM headroom (GB)" value={s.ram_headroom_gb} step={0.5} stepper
          help={`Keep at least this much RAM free on the ${machine()} before giving a job more.`} onSave={(n) => save({ ram_headroom_gb: n })} />
        <div className="radio-group" role="radiogroup" aria-label="Guard mode">
          <label className="radio">
            <input type="radio" name="guard_mode" checked={s.guard_mode !== 'strict'} onChange={() => save({ guard_mode: 'growth' })} />
            <span><b>Growth</b> pauses {machine()} jobs when swap grows more than {s.swap_growth_mb ?? 64} MB above where it started (swap the {machine()} already had is tolerated).</span>
          </label>
          <label className="radio">
            <input type="radio" name="guard_mode" checked={s.guard_mode === 'strict'} onChange={() => save({ guard_mode: 'strict' })} />
            <span><b>Strict</b> pauses {machine()} jobs as soon as any new swap appears or free RAM drops below the headroom.</span>
          </label>
        </div>
      </section>
      {hasFans(state) && <FanLimitField s={s} save={save} />}
      <section className="set-sec" aria-label="Other agent processes">
        <h3 className="set-head">Other agent processes</h3>
        <p className="field-help">These options apply to CPU{hasFans(state) ? ' and fan' : ''} limits only.</p>
        <div className="switch-row switch-col">
          <Switch label="Lower the priority of unregistered agent processes" checked={s.throttle_agent_children !== false}
            onChange={(v) => save({ throttle_agent_children: v })} />
          <Switch label="Also slow processes using over two CPU cores for 30 seconds" checked={s.throttle_agent_duty === true}
            onChange={(v) => save({ throttle_agent_duty: v })} />
        </div>
      </section>
      <section className="set-sec" aria-label={`${Machine()} limits`}>
        <h3 className="set-head">Limits for new {machine()} jobs</h3>
        <p className="field-help">These limits control which jobs can start. They leave running jobs and cloud jobs alone.</p>
        <MacJobsField value={s.max_mac_jobs} save={save} />
        <NumberField label="Max CPU cores" value={s.max_cpu_cores ?? 0} int
          help={`0 = no cap.${s.max_cpu_cores > 0 ? '' : ' Now: no cap.'}`} onSave={(n) => save({ max_cpu_cores: n })} />
        <NumberField label="Max RAM (GB)" value={s.max_ram_gb ?? 0} step={0.5}
          help={`Total for ${machine()} jobs, on top of the RAM headroom. 0 = no cap.${s.max_ram_gb > 0 ? '' : ' Now: no cap.'}`}
          onSave={(n) => save({ max_ram_gb: n })} />
        <NumberField label={`${Machine()} GPU jobs at once`} value={s.mac_gpu_slots ?? 1} int
          help={`0 = no ${machine()} GPU jobs.${s.mac_gpu_slots === 0 ? ` Now: no ${machine()} GPU jobs.` : ''}`} onSave={(n) => save({ mac_gpu_slots: n })} />
      </section>
      <section className="set-sec" aria-label="Sleep and cloud">
        <h3 className="set-head">Sleep and cloud</h3>
        <Switch label={`Pause cloud jobs when the ${machine()} sleeps`} checked={!!s.pause_cloud_on_sleep}
          onChange={(v) => save({ pause_cloud_on_sleep: v })} />
        <p className="field-help">Off = Colab/Kaggle keep training while the {machine()} sleeps.</p>
        <NumberField label="Keep warm (minutes)" value={s.keep_warm_minutes}
          help="How long an idle cloud runtime is kept alive for the next job before it is let go." onSave={(n) => save({ keep_warm_minutes: n })} />
      </section>
      <section className="set-sec settings-public" aria-label="Public site">
        <h3 className="set-head">Public site</h3>
        <PublishBox />
        <label className="field field-wide">
          <span className="field-label">Public site URL</span>
          <input type="url" value={url} placeholder="https://…" onChange={(e) => setUrl(e.target.value)}
            onBlur={() => { if (url !== (s.public_site_url || '')) save({ public_site_url: url.trim() }); }}
            onKeyDown={(e) => { if (e.key === 'Enter') e.currentTarget.blur(); }} />
        </label>
      </section>
    </div>
  );
}

// the Computers view's "Your controls" card is gone: it repeated the header (desktop) and the ⋯ sheet (phone).
// Pause all / Resume all explain themselves in their tooltips and in the sheet; Publish lives in the header popover.

// desktop header: one "Share ▾" button (was [Preview as friend][Publish ▾]). Its popover holds both actions, one click
// each: "Preview as friend", then the public site (last published, the site link, "Publish to public site"). Escape or a click
// outside closes it and focus goes back to Share.
export function SharePopover({ previewing, onPreview, state }) {
  const [open, setOpen] = useState(false);
  const [pos, setPos] = useState(null);
  const btn = useRef(null);
  const pop = useRef(null);
  // portalled and fixed under the button: the sticky header clips anything that hangs below it
  useLayoutEffect(() => {
    if (!open || !btn.current) { setPos(null); return; }
    const r = btn.current.getBoundingClientRect();
    setPos({ top: r.bottom + 6, right: Math.max(8, window.innerWidth - r.right) });
  }, [open]);
  useEffect(() => {
    if (!open) return undefined;
    const onDown = (e) => { if (!(btn.current && btn.current.contains(e.target)) && !(pop.current && pop.current.contains(e.target))) setOpen(false); };
    const onKey = (e) => { if (e.key === 'Escape') { setOpen(false); btn.current && btn.current.focus(); } };
    const onResize = () => setOpen(false);
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    window.addEventListener('resize', onResize);
    return () => { document.removeEventListener('mousedown', onDown); document.removeEventListener('keydown', onKey); window.removeEventListener('resize', onResize); };
  }, [open]);
  return (
    <div className="pub-pop-wrap share-wrap">
      <button type="button" ref={btn} className="btn btn-share" aria-label="Share" aria-expanded={open} aria-controls={open ? 'share-pop' : undefined}
        title="Preview what friends see, or publish the public site" onClick={() => setOpen((v) => !v)}>
        <UploadIcon /><span>Share</span><span className="chev" aria-hidden="true" />
      </button>
      {open && createPortal(
        <div className="pub-pop share-pop" id="share-pop" role="group" aria-label="Share" ref={pop}
          style={pos ? { top: pos.top, right: pos.right } : { visibility: 'hidden' }}>
          <section className="share-sec">
            <h3>What friends see</h3>
            <PreviewToggle previewing={previewing} onPreview={(x) => { setOpen(false); onPreview(x); }} state={state} />
            <p className="small muted">The read-only page, exactly as the last snapshot shows it. No controls.</p>
          </section>
          <section className="share-sec">
            <h3>Public site</h3>
            <PublishBox />
          </section>
        </div>,
        document.body,
      )}
    </div>
  );
}

const GearIcon = () => (
  <svg width="16" height="16" viewBox="0 0 24 24" aria-hidden="true" className="btn-icon" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
    <circle cx="12" cy="12" r="3" />
    <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06A1.65 1.65 0 0 0 4.68 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.68a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06A1.65 1.65 0 0 0 19.4 9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" />
  </svg>
);

const MoreIcon = DotsIcon;

// Phone only: Pause all, Resume all, Preview as friend and Publish in a bottom sheet.
function MoreSheet({ onClose, returnTo, previewing, onPreview, state }) {
  const ref = useRef(null);
  useModal(ref, onClose, returnTo);
  return createPortal(
    <div className="drawer-wrap sheet-wrap" onMouseDown={backdrop(onClose)}>
      <div className="sheet" role="dialog" aria-modal="true" aria-labelledby="more-title" ref={ref}>
        <header className="drawer-head">
          <h2 id="more-title">More actions</h2>
          <button type="button" className="btn drawer-close" onClick={onClose}>Close</button>
        </header>
        <section className="sheet-sec">
          <h3>All jobs</h3>
          <GlobalButtons inSheet />
          <p className="small muted">{GLOBAL_HELP}</p>
        </section>
        <section className="sheet-sec sheet-appearance">
          <h3>Appearance</h3>
          <ThemeControl label="Appearance" />
        </section>
        <section className="sheet-sec">
          <h3>What friends see</h3>
          <PreviewToggle previewing={previewing} onPreview={onPreview} state={state} />
        </section>
        <section className="sheet-sec">
          <h3>Public site</h3>
          <PublishBox />
        </section>
        {/* on a phone "How to read this" lives here, not in the view row */}
        <section className="sheet-sec">
          <h3>Help</h3>
          <button type="button" className="btn btn-quiet sheet-how" onClick={() => { onClose(); openHowTo(); }}>
            <span className="info-i" aria-hidden="true">i</span>How to read this page
          </button>
        </section>
      </div>
    </div>,
    document.body,
  );
}

// Top-bar action group (local, preview off). Desktop: [All jobs: Pause all | Resume all] | Settings, Preview as
// friend. Phone: Settings (icon) and "⋯" More actions, which opens the sheet above.
export function HeaderActions({ settingsOpen, onSettings, settingsRef, previewing, onPreview, state }) {
  const [more, setMore] = useState(false);
  const moreRef = useRef(null);
  const closeMore = useCallback(() => setMore(false), []);
  return (
    <>
      <GlobalButtons />
      <span className="top-divider" aria-hidden="true" />
      <button type="button" ref={settingsRef} className="btn btn-settings" aria-expanded={!!settingsOpen} aria-label="Settings" title="Settings" onClick={onSettings}>
        <GearIcon /><span className="btn-text">Settings</span>
      </button>
      {/* what friends see, in one "Share ▾" popover: preview it, publish it */}
      <SharePopover previewing={previewing} onPreview={onPreview} state={state} />
      <button type="button" ref={moreRef} className="btn btn-icon-only btn-more-actions" aria-expanded={more} aria-label="More actions" onClick={() => setMore(true)}>
        <MoreIcon />
      </button>
      {more && <MoreSheet onClose={closeMore} returnTo={moreRef} previewing={previewing} onPreview={(x) => { setMore(false); onPreview(x); }} state={state} />}
    </>
  );
}

// Settings in a right-side drawer (full-screen sheet on a phone), like the job drawer: Escape or the
// backdrop closes it, focus moves in and goes back to the Settings button.
// R1: every close path first blurs the focused field inside, so a typed value (custom fan RPM, public site URL,
// a number field) is committed by its own on-blur save instead of being dropped with the drawer.
export function SettingsDrawer({ onClose, returnTo }) {
  const ref = useRef(null);
  const close = useCallback(() => {
    const a = document.activeElement;
    if (a && ref.current && ref.current.contains(a) && typeof a.blur === 'function') a.blur();
    onClose();
  }, [onClose]);
  useModal(ref, close, returnTo);
  // a bottom fade while more settings are below the fold (the drawer used to stop mid-line with no cue)
  const [more, setMore] = useState(false);
  useEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    const check = () => setMore(el.scrollTop + el.clientHeight < el.scrollHeight - 4);
    check();
    el.addEventListener('scroll', check, { passive: true });
    window.addEventListener('resize', check);
    const ro = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(check) : null;
    if (ro) { ro.observe(el); [...el.children].forEach((c) => ro.observe(c)); }
    return () => { el.removeEventListener('scroll', check); window.removeEventListener('resize', check); if (ro) ro.disconnect(); };
  }, []);
  return (
    <div className="drawer-wrap settings-wrap" onMouseDown={backdrop(close)}>
      <aside className={`drawer settings-drawer ${more ? 'has-more' : ''}`} role="dialog" aria-modal="true" aria-labelledby="settings-title" ref={ref}>
        <header className="drawer-head">
          <div className="drawer-titles">
            <h2 id="settings-title">Settings</h2>
            <p className="card-sub">Usage limits take effect when you apply them. Other settings save automatically.</p>
          </div>
          <button type="button" className="btn drawer-close" onClick={close}>Close</button>
        </header>
        <Boundary label="Settings"><SettingsPanel /></Boundary>
        {/* no floating chip. The last 48 px of the sheet is a gutter of its own (in the flow, sticky at the bottom), so the
            last setting always ends above it; while settings remain below, a 32 px fade runs over the top of the gutter and a static
            muted "Scroll for more" line sits in it. It takes no clicks (pointer-events: none) */}
        <div className={`settings-gutter ${more ? 'has-more' : ''}`} aria-hidden="true">
          <div className={`settings-fade ${more ? 'is-on' : ''}`} />
          <p className="settings-more-hint">{more ? 'Scroll for more' : ''}</p>
        </div>
      </aside>
    </div>
  );
}

export function SessionControlsCard({ session }) {
  if (!session || session.status === 'ended') return null;
  return (
    <Card title="Session controls" sub="Applies to every job of this session.">
      <SessionControls session={session} />
    </Card>
  );
}

// ---- the running/queue board's local-only parts (caps, local queue reasons, blockers named, local job details)
const intOr = (x, d) => (typeof x === 'number' && Number.isInteger(x) && x >= 0 ? x : d);
const nOf = (x) => (isNum(x) ? x : 0);
const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

// Lane header for the Mac with the user's caps: "1 of 1 job slot in use", cores/RAM/GPU against the caps.
export function laneCapacity(state, b, jobsN, granted) {
  if (b !== 'mac' || !state.settings) return null;
  const s = obj(state.settings);
  const g = arr(granted).filter((l) => l.backend === 'mac');
  const n = intOr(s.max_mac_jobs, 0);
  const gpus = g.filter((l) => l.gpu === true || l.gpu === 1).length;
  const slots = intOr(s.mac_gpu_slots, 1);
  // cores and RAM in the one shared format ("6 of 8 leasable cores", "12 of 24 GB leasable RAM"), the same helper the
  // read-only views use; the machine itself is the muted "(Mac has 12 cores · 36 GB)" detail in Computers
  const mr = macLease(state, g);
  return {
    line: n ? `${g.length} of ${plural(n, 'job slot')} in use` : `${plural(jobsN, 'job')} running · no job limit`,
    machine: mr.machine,
    meters: [
      { label: n ? 'Job slots' : 'Jobs', value: n ? `${g.length} of ${n}` : `${g.length} leased`, frac: n ? g.length / n : null, note: n ? 'your setting' : 'no limit set',
        short: n ? `${g.length} of ${n} slot${n === 1 ? '' : 's'}` : `${g.length} leased, no job limit` },
      ...mr.meters,
      { label: 'GPU slots leased', value: slots ? `${gpus} of ${slots}` : 'off', frac: slots ? gpus / slots : null, note: `${plural(slots, `${machine()} GPU job`)} at once`,
        short: slots ? `GPU ${gpus} of ${slots}` : `${machine()} GPU off` },
    ],
    note: null,
  };
}

const quote = (s) => `“${s}”`;
const STATE_WORD = { running: 'is running', pausing: 'is pausing but keeps its slot', paused: 'is paused but keeps its slot',
  resuming: 'is starting', needs_relaunch: 'is waiting for a relaunch but keeps its slot' };
function holders(ctx, backend, gpuOnly) {
  const out = arr(ctx.state.leases).filter((l) => l && l.status === 'granted' && l.backend === backend && (!gpuOnly || l.gpu))
    .map((l) => {
      const j = l.job_id != null ? ctx.jobsById[l.job_id] : null;
      const s = ctx.sessionsById[l.session_id];
      const who = txt(j && j.label) || `a lease of ${txt(s && s.name) || 'a session'}`;
      return `${quote(who)} ${j ? STATE_WORD[j.state] || 'holds it' : 'holds it'}`;
    });
  return out.length > 2 ? `${out.slice(0, 2).join('; ')} and ${out.length - 2} more` : out.join('; ');
}
const ONE_RE = new RegExp(`^(one ${ANY_MACHINE} job at a time|at most \\d+ ${ANY_MACHINE} jobs at a time) \\(your setting\\)`);

// Why the head of a queue waits, in plain words, naming what holds it up (local only).
export function queueWhy(row, idx, group, ctx) {
  const l = row.lease || {};
  const r = txt(l.reason).trim();
  const s = obj(ctx.state.settings);
  const by = (gpuOnly) => { const h = holders(ctx, row.backend, gpuOnly); return h ? `: ${h}` : ''; };
  let m;
  if (row.resume) {
    const n = intOr(s.max_mac_jobs, 0);
    const busy = arr(ctx.state.leases).filter((x) => x && x.status === 'granted' && x.backend === 'mac').length;
    if (row.backend === 'mac' && n && busy >= n) return `Only ${n === 1 ? `one ${machine()} job at a time (your setting)` : `${n} ${machine()} jobs at a time (your setting)`}${by(false)}`;
    if (row.backend === 'mac' && obj(ctx.state.guard).status === 'tripped') return `Swap/RAM guard active: ${txt(obj(ctx.state.guard).reason) || 'memory is short'}`;
    return 'Waiting for resources before it is started again (its old process has to exit, and memory and a lease have to be free)';
  }
  if (group.slice(0, idx).some(r => !r.held)) return null;
  if ((m = ONE_RE.exec(r))) return `Only ${m[1].replace(/^at most /, '')} (your setting)${by(false)}`;
  if (r === 'fans over your limit') return `Fans over your limit: new ${machine()} jobs wait until the ${machine()} has cooled down`;
  if ((m = /^waiting for CPU cores \(([\d.]+) of your cap of (\d+) in use\)/.exec(r))) return `Waiting for ${isNum(l.cpu_cores) ? plural(l.cpu_cores, 'CPU core') : 'CPU cores'}: ${m[1]} of your cap of ${m[2]} are leased${by(false)}`;
  if ((m = /^waiting for RAM \(([\d.]+) of your cap of ([\d.]+) GB leased\)/.exec(r))) return `Waiting for ${isNum(l.ram_gb) ? `${gb(l.ram_gb)} RAM` : 'RAM'}: ${m[1]} GB of your ${m[2]} GB cap is leased${by(false)}`;
  if (new RegExp(`^${ANY_MACHINE} GPU is in use by another session$`).test(r)) return `Waiting for the ${machine()} GPU${by(true)}`;
  if ((m = /^all reported (Colab|Kaggle) GPUs are leased$/.exec(r))) return `Waiting for a ${m[1]} GPU${by(true)}`;
  const generic = plainQueueReason(row, idx, group, ctx);
  if (generic === 'Waiting its turn' && r && r !== 'waiting') return r.charAt(0).toUpperCase() + r.slice(1);
  return generic;
}

// Who paused it, for the fan limit (the public build says only that it is cooling down).
export function pausedBy(j) {
  return j && j.reason === 'heat' ? 'fans over your limit (heat)' : null;
}

export async function loadJobDetails(id, before, signal) {
  const response = await fetch('/jobs/'+encodeURIComponent(id)+'/details'+(before ? '?before='+before : ''),
    {signal,cache:'no-store'});
  if (!response.ok) throw new Error(String(response.status));
  return response.json();
}

export function AskAgent({job,inline=false}) {
  const { sessionsById } = useApp();
  const { call, toast, requests, setRequests } = useApi();
  const asked = requests[job.id] === 'sent';
  const pending = requests[job.id] === 'sending';
  const mayAsk = !job.explanation && !job.archived_at && job.state !== 'finished' && sessionsById[job.session_id]?.status === 'active';
  if (!mayAsk) return inline ? <span className="ml-absent">No purpose provided</span> : null;
  const ask = async () => {
    setRequests(prev=>({...prev,[job.id]:'sending'}));
    const result = await call('POST','/sessions/'+encodeURIComponent(job.session_id)+'/notes',{
      text:'Please explain what job '+job.id+' is doing and why. Use mlp explain '+job.id+' "<purpose>" or PUT /jobs/'+job.id+'/explanation.'
    });
    setRequests(prev=>({...prev,[job.id]:result?'sent':null}));
    if (result) toast('Explanation requested for the agent’s next check-in.', 'ok');
  };
  if (inline) return <span className="ml-absent">{asked ? 'Explanation requested' : <>
    No purpose provided · <button type="button" className="ml-link" disabled={pending} onClick={ask}>{pending?'Sending…':'Ask agent'}</button>
  </>}</span>;
  return <div className="ml-request">
    <p>{asked ? 'Waiting for the agent to check in.' : 'The agent hasn’t explained this job yet.'}</p>
    {!asked && <button type="button" className="btn" disabled={pending} onClick={ask}>Ask for an explanation</button>}
  </div>;
}

export function JobLocalDetails({ job, technical }) {
  const info = technical || job;
  const rows = [
    ['Job ID', job.id],
    ['Checkpoint folder', txt(info.checkpoint_dir)],
    ['Resume command', txt(info.resume_cmd)],
    ['Working folder', txt(info.cwd)],
    ['Process id', isNum(job.pid) ? String(job.pid) : ''],
  ].filter(([, v]) => v);
  return (
    <>
    <AskAgent job={job}/>
    <details className="ml-technical"><summary>Technical details</summary>
    <dl className="drawer-kv drawer-local" aria-label={`Only on this ${machine()}`}>
      {rows.map(([k, v]) => <div key={k}><dt>{k}</dt><dd><code>{v}</code></dd></div>)}
    </dl></details>
    </>
  );
}

export function WorkActions({ counts }) {
  const { call } = useApi();
  const { state } = useApp();
  const [busy, run] = useBusy(arr(state.jobs).map(j=>j?.state).join(','));
  const canPause = counts.running || counts.queued;
  const canResume = arr(state.jobs).some(j=>j && !j.archived_at && ['paused','pausing','needs_relaunch'].includes(j.state));
  const execute = action => {
    const message = action === 'pause' ? 'Pause all active jobs and hold the queue? Jobs may keep their memory while paused.'
      : 'Resume all paused jobs and relaunch stopped work? This includes jobs you paused yourself.';
    if (window.confirm(message)) run(action,()=>call('POST','/'+action+'-all'));
  };
  if (!canPause && !canResume) return null;
  return <div className="ml-bulk">
    {!!canPause && <Btn busy={busy === 'pause'} onClick={()=>execute('pause')}><Icon name="pause" size={14}/>Pause all</Btn>}
    {canResume && (canPause ? <OverflowMenu label="More controls for all jobs" items={[{key:'resume', label:'Resume all', onClick:()=>execute('resume')}]} />
      : <Btn busy={busy === 'resume'} onClick={()=>execute('resume')}><Icon name="play" size={14}/>Resume all</Btn>)}
  </div>;
}
