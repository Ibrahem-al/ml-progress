// Hash routing helpers: #tab=<id> picks the tab, and on the overview &view=<id> picks one of its views.
// "All jobs" is its own view, between History and Computers
export const VIEWS = ['now', 'history', 'archive', 'jobs', 'experiments', 'computers', 'sessions', 'results', 'activity'];

export function readTab(hash = window.location.hash) {
  return new URLSearchParams(hash.replace(/^#/, '')).get('tab') || 'overview';
}
export function readView(hash = window.location.hash) {
  const v = new URLSearchParams(hash.replace(/^#/, '')).get('view') || 'now';
  return VIEWS.includes(v) ? v : 'now';
}
export const viewHref = (view) => `#tab=overview&view=${view}`;

// Header counts jump to a block inside a view: switch the view (if needed), then scroll to the block once it
// is on the page. The overview takes the pending anchor after it renders the new view.
let pending = null;
export function takePendingAnchor() { const a = pending; pending = null; return a; }
export function scrollToAnchor(id) {
  let tries = 0;
  const go = () => {
    const el = document.getElementById(id);
    if (el) { el.scrollIntoView({ block: 'start', behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' }); return; }
    if (++tries < 20) requestAnimationFrame(go);
  };
  requestAnimationFrame(go);
}
export function goTo(view, anchor) {
  const same = readTab() === 'overview' && readView() === view;
  if (same) { if (anchor) scrollToAnchor(anchor); else window.scrollTo(0, 0); return; }
  pending = anchor || null;
  window.location.hash = viewHref(view);
}

// on a phone "How to read this" is in the More actions sheet. It opens the overview's help block: on the
// overview right away (an event), from an experiment tab after switching to the overview (a pending flag).
let pendingHow = false;
export function takePendingHow() { const h = pendingHow; pendingHow = false; return h; }
export function openHowTo() {
  if (readTab() === 'overview') { window.dispatchEvent(new Event('mlp:howto')); return; }
  pendingHow = true;
  window.location.hash = '#tab=overview';
}
