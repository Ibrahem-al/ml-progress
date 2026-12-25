// Shared presentational pieces. No network code lives here.
import { Children, Component, createContext, useContext, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { progressPct, SOURCE_LABEL, srcOf } from './format.js';
import { THEME_CHOICES, useTheme } from './theme.js';
import { createPortal } from 'react-dom';

export const Ctx = createContext(null);
// Touch screens say "Tap", mouse screens "Click"
export const TOUCH = typeof window !== 'undefined' && !!window.matchMedia
  && (window.matchMedia('(hover: none)').matches || window.matchMedia('(pointer: coarse)').matches);
export const useApp = () => useContext(Ctx);
// `useApp.state` keeps the same object across the 2 s `sys` frames, so its mac / heat / history numbers can be old there.
// What shows those reads them with useLive, and only that re-renders with every frame.
export const LiveCtx = createContext(null);
export function useLive() {
  const app = useApp(), live = useContext(LiveCtx);
  return live ? { ...app, state: live } : app;
}

// true at phone width (<= 640 px, where tables become stacked cards). Re-renders when the width crosses it.
export const PHONE_MQ = '(max-width: 640px)';
const phoneNow = () => typeof window !== 'undefined' && !!window.matchMedia && window.matchMedia(PHONE_MQ).matches;
export function usePhone(q = PHONE_MQ) {
  const [m, setM] = useState(() => (q === PHONE_MQ ? phoneNow() : typeof window !== 'undefined' && !!window.matchMedia && window.matchMedia(q).matches));
  useEffect(() => {
    if (typeof window === 'undefined' || !window.matchMedia) return undefined;
    const mq = window.matchMedia(q);
    const on = () => setM(mq.matches);
    on();
    if (mq.addEventListener) mq.addEventListener('change', on); else mq.addListener(on);
    return () => { if (mq.removeEventListener) mq.removeEventListener('change', on); else mq.removeListener(on); };
  }, [q]);
  return m;
}

// Status pill: colour + always a text label.
export function Pill({ tone = 'neutral', children, title }) {
  return (
    <span className={`pill pill-${tone}`} title={title}>
      <span className="pill-dot" aria-hidden="true" />
      {children}
    </span>
  );
}

// The legacy "claude" source value is shared by all agent integrations.
export function SourceTag({ source, plain = false, system = false, always = false }) {
  const s = system ? 'system' : srcOf(source);
  if (s === 'claude' && !always) return plain ? <span className="src-plain">{SOURCE_LABEL[s]}</span> : null;
  return <span className={`src src-${s}`}>{SOURCE_LABEL[s]}</span>;
}

// Error boundary: one malformed record breaks only the part that renders it, never the whole page.
// It tries again when the records change (the bad one may have been fixed or dropped), but not on the
// 2-second `sys` frames, which only replace mac/guard/heat and would otherwise make it re-throw constantly.
const recordsOf = (s) => (s && typeof s === 'object'
  ? Object.keys(s).filter((k) => k !== 'mac' && k !== 'guard' && k !== 'heat' && k !== 'sys_ts').map((k) => s[k]) : [s]);
const sameRecords = (a, b) => a.length === b.length && a.every((x, i) => x === b[i]);

export class Boundary extends Component {
  static contextType = Ctx;
  constructor(props) {
    super(props);
    this.state = { error: null };
    this.failedOn = null;
  }
  static getDerivedStateFromError(error) { return { error }; }
  componentDidCatch(error) {
    console.error('Part of the page could not be shown:', error);
  }
  componentDidUpdate() {
    if (this.state.error && this.failedOn && !sameRecords(this.failedOn, recordsOf(this.context && this.context.state))) {
      this.failedOn = null;
      this.setState({ error: null });
    }
  }
  render() {
    if (!this.state.error) return this.props.children;
    // remember the records this failed on (render runs right after the error, with the same context)
    if (!this.failedOn) this.failedOn = recordsOf(this.context && this.context.state);
    const label = typeof this.props.label === 'string' && this.props.label ? `"${this.props.label}"` : 'This part';
    return (
      <div className={`card card-broken ${this.props.inline ? 'is-inline' : ''}`} role="alert">
        <p className="small muted">{label} couldn't be shown because some of its data is malformed. The rest of the page is unaffected.</p>
      </div>
    );
  }
}

export function Card(props) {
  return (
    <Boundary label={typeof props.title === 'string' ? props.title : ''}>
      <CardInner {...props} />
    </Boundary>
  );
}

function CardInner({ title, sub, right, children, className = '', source, id, label }) {
  return (
    <section className={`card ${source ? `card-src-${srcOf(source)}` : ''} ${className}`} id={id} aria-label={label}>
      {(title || right) && (
        <header className="card-head">
          <div className="card-titles">
            {/* no eyebrows: one heading style everywhere (15 px semibold title + muted subtitle); a section's jump-bar
                name is part of its title ("Checks: are the numbers normal?") */}
            {title && <h2>{title}</h2>}
            {sub && <p className="card-sub">{sub}</p>}
          </div>
          {right && <div className="card-right">{right}</div>}
        </header>
      )}
      {children}
    </section>
  );
}

export function TableWrap({ children }) {
  return <div className="table-wrap">{children}</div>;
}

// Workbench the fill is slate for normal use, including full at the cap (the text says "full");
// amber only for real caution, red only beyond a limit. `limit` (0-1) draws the limit as a tick, and only the
// part of the bar above it is red.
export function Meter({ label, value, frac, tone = 'neutral', note, limit = null, limitLabel = null, limitNote = null, full = false, waiting = 0, held = false }) {
  const f = frac == null || !isFinite(frac) ? null : Math.max(0, Math.min(1, frac));
  const lim = limit == null || !isFinite(limit) ? null : Math.max(0, Math.min(1, limit));
  const over = f != null && lim != null && f > lim;
  return (
    <div className={`meter ${full ? 'is-full' : ''} ${over ? 'is-over' : ''} ${held ? 'is-held' : ''}`}>
      <div className="meter-top">
        <span className="meter-label">{label}</span>
        <span className="meter-value">{value}{full && <span className="meter-full"> · full</span>}{waiting > 0 && <span className="meter-wait"> · {waiting} waiting</span>}</span>
      </div>
      <div className="meter-bar" aria-hidden="true">
        {/* a resource that is held but idle is a striped, muted fill at 100% ("held · idle"), not an empty bar */}
        {held && <div className="meter-fill is-held" style={{ width: '100%' }} />}
        {!held && f != null && !over && <div className={`meter-fill tone-${tone}`} style={{ width: `${f * 100}%` }} />}
        {over && <>
          <div className="meter-fill tone-neutral" style={{ width: `${lim * 100}%` }} />
          <div className="meter-over tone-bad" style={{ left: `${lim * 100}%`, width: `${(f - lim) * 100}%` }} />
        </>}
        {lim != null && <i className="meter-limit" style={{ left: `${lim * 100}%` }} />}
      </div>
      {/* the limit tick says what it is, right under it on the bar ("limit 64 MB", "limit 3,500 RPM") */}
      {lim != null && limitLabel && (
        <div className="meter-scale">
          <span className={`meter-limit-label ${lim > 0.85 ? 'at-end' : lim < 0.15 ? 'at-start' : ''}`} style={{ left: `${lim * 100}%` }}>{limitLabel}{limitNote ? <span className="meter-over-t"> · {limitNote}</span> : null}</span>
        </div>
      )}
      {note && <div className="meter-note">{note}</div>}
    </div>
  );
}

// tone: '' (cyan, live work) | 'bad' (muted red: a failed job) | 'neutral' (grey: cancelled)
export function Progress({ value, tone = '' }) {
  if (value == null || !isFinite(value)) return <span className="muted">–</span>;
  const f = Math.max(0, Math.min(1, value));
  const p = progressPct(f);
  return (
    <div className={`progress ${tone ? `progress-${tone}` : ''}`} title={`${p}%`}>
      <div className="progress-bar"><div className="progress-fill" style={{ width: `${f * 100}%` }} /></div>
      <span className="progress-num">{p}%</span>
    </div>
  );
}

// one shared rule for display text: hyphenated and range tokens ("CIFAR-100", "1–5", "re-run") never break
// at the hyphen/dash on a phone. Only those tokens are wrapped in a nowrap span; other words wrap normally.
const JOINED = /(\S+[-\u2013]\S+)/;
// shorten text for a 2-line slot: cut at a word boundary (never inside a number or range), drop trailing
// punctuation, then "…". Text that fits comes back unchanged.
export function cutWords(t, max) {
  const s = String(t ?? '').replace(/\s+/g, ' ').trim();
  if (s.length <= max) return s;
  let cut = s.slice(0, max + 1);
  const sp = cut.lastIndexOf(' ');
  cut = sp > max * 0.5 ? cut.slice(0, sp) : s.slice(0, max);
  cut = cut.replace(/[\s.,;:!?·\-\u2013\u2014(\[]+$/u, '');
  // and no dangling little word before the "…" ("Needs relaunch: A…", "went to…")
  for (let k = 0; k < 3 && /\s(a|an|the|to|of|by|for|and|in|on|at|with)$/i.test(cut); k++) cut = cut.replace(/\s\S+$/, '').replace(/[\s.,;:!?·\-\u2013\u2014(\[]+$/u, '');
  return `${cut}…`;
}
// a line clamped by CSS (e.g. 2 lines) whose text is shortened word by word until it fits, so a cut never lands
// inside a word or number; numbers stay with their unit. The full text goes in title.
export function FitText({ text, className, max = 120, as: Tag = 'div' }) {
  const ref = useRef(null);
  const full = String(text ?? '');
  const glue = (t) => t.replace(/(\d) (?=(h|min|s|GB|ago)\b)/g, '$1\u00a0');
  const fit = () => {
    const el = ref.current; if (!el) return;
    let n = Math.min(max, full.length);
    el.textContent = glue(cutWords(full, n));
    while (el.scrollHeight > el.clientHeight + 1 && n > 8) {
      const cur = cutWords(full, n); const sp = cur.replace(/…$/, '').lastIndexOf(' ');
      n = sp > 0 ? sp : n - 4;
      el.textContent = glue(cutWords(full, n));
    }
  };
  useLayoutEffect(() => { fit(); window.addEventListener('resize', fit); return () => window.removeEventListener('resize', fit); });
  return <Tag ref={ref} className={className} title={full} />;   // text is set (and re-fitted) in the layout effect
}
export function Keep({ children }) {
  if (typeof children !== 'string') return children ?? null;
  const parts = children.split(JOINED);
  if (parts.length === 1) return children;
  return <>{parts.map((x, i) => (i % 2 ? <span key={i} className="nw">{x}</span> : x))}</>;
}

// Text whose words never break inside (no "(ViT-" / "B)" splits at a hyphen): lines wrap only at spaces.
export function Words({ children }) {
  const t = typeof children === 'string' ? children : typeof children === 'number' ? String(children) : null;
  if (t == null) return children ?? null;
  const w = t.split(/(\s+)/);
  return <>{w.map((x, i) => (/^\s+$/.test(x) ? x : x ? <span key={i} className="nw">{x}</span> : null))}</>;
}

// "a · b · c". a wrapped line never starts or ends with the dot. Each item carries its separator in front
// (" · ", a fixed-width inline-block), the first item a blank of the same width; the line breaks only between items. The
// .seps box is pulled left by that width and clipped there (clip-path), so the separator in front of whichever item
// starts a line falls in the clipped strip. The dots stay in the text (" · " in innerText / for screen readers).
export function Seps({ children, sep = '·' }) {
  const items = Children.toArray(children).filter((x) => x != null && x !== false && x !== '');
  return <span className="seps-in">{items.map((x, i) => (
    <span key={i} className={`sep-i ${i ? '' : 'sep-0'}`}>{i ? <wbr /> : null}<span className="nw">{i ? <span className="sep">{` ${sep} `}</span> : null}{x}</span></span>
  ))}</span>;
}

// a scroll row that snaps item starts to a 16 px inset can also rest at its far end, where the first visible
// item may be cut at the left edge. A trailing spacer (the list's ::after, width --snap-end) makes that end a snap point
// too: the shortest extra width that puts an item start exactly at the inset when the row is scrolled all the way.
export function snapEnd(el, pad = 16) {
  if (!el) return;
  el.style.setProperty('--snap-end', '0px');
  const max0 = el.scrollWidth - el.clientWidth;
  if (max0 <= 0) return;
  const base = el.getBoundingClientRect().left - el.scrollLeft;
  const pts = [...el.children].map((c) => c.getBoundingClientRect().left - base - pad).filter((s) => s >= max0 - 0.5);
  if (!pts.length) return;
  const add = Math.min(...pts) - max0;
  if (add > 0.5) el.style.setProperty('--snap-end', `${Math.ceil(add)}px`);
}

// the section chip rows (Overview views, tab-page sections). Left / Right move focus to the previous / next chip
// (wrapping), Home / End to the first / last; the row scrolls sideways (never the page) so the focused chip clears the
// 16 px inset. Space activates a link chip like Enter does. Focus moves only; Enter / Space / click activates (manual activation).
export function chipKeys(e) {
  const list = e.currentTarget;
  const items = [...list.querySelectorAll('[data-chip]')];
  const i = items.indexOf(document.activeElement);
  if (i < 0) return;
  if (e.key === ' ' && items[i].tagName === 'A') { e.preventDefault(); items[i].click(); return; }
  if (!['ArrowRight', 'ArrowLeft', 'Home', 'End'].includes(e.key) || e.altKey || e.ctrlKey || e.metaKey) return;
  e.preventDefault();
  const n = e.key === 'Home' ? 0 : e.key === 'End' ? items.length - 1 : (i + (e.key === 'ArrowRight' ? 1 : -1) + items.length) % items.length;
  const el = items[n];
  el.focus({ preventScroll: true });
  const r = el.getBoundingClientRect(), s = list.getBoundingClientRect(), pad = 16;
  if (r.left < s.left + pad) list.scrollLeft -= s.left + pad - r.left;
  else if (r.right > s.right - pad) list.scrollLeft += r.right - (s.right - pad);
}

// A card that starts collapsed: header row with title + count + Show/Hide. The body is rendered only when
// open (not just hidden), so collapsed content is out of the page text, the tab order and the a11y tree.
export function CollapsibleCard({ title, sub, what, children, id, defaultOpen = false, className = '' }) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <Card id={id} className={`collapsible ${open ? 'is-open' : 'is-closed'} ${className}`} title={title} sub={sub}
      right={(
        <button type="button" className="btn btn-quiet btn-disclose" aria-expanded={open} aria-label={`${open ? 'Hide' : 'Show'} ${what}`}
          onClick={() => setOpen((v) => !v)}>
          {open ? 'Hide' : 'Show'}<span className="chev" aria-hidden="true" />
        </button>
      )}>
      {open ? children : null}
    </Card>
  );
}

export function Empty({ children }) {
  return <p className="empty">{children}</p>;
}

// meaningful text is never cut off for good. It wraps to at most `lines` lines; when that hides some of
// it, a "more" button (keyboard reachable, aria-expanded) shows the rest inline, and "less" folds it again.
// clamped, "more" sits at the end of the last line (over a short fade); open, "less" follows the text.
export function MoreText({ as: Tag = 'p', className = '', lines = 2, children, what = 'text' }) {
  const ref = useRef(null);
  const [open, setOpen] = useState(false);
  const [over, setOver] = useState(false);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || open) return undefined;
    const check = () => setOver(el.scrollHeight > el.clientHeight + 1);
    check();
    const ro = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(check) : null;
    if (ro) ro.observe(el);
    return () => { if (ro) ro.disconnect(); };
  });
  return (
    <div className={`more-text ${className} ${open ? 'is-open' : 'is-clamped'}`}>
      <Tag ref={ref} className="more-body" style={open ? undefined : { WebkitLineClamp: lines }}>{children}</Tag>
      {(over || open) && (
        // an inline text toggle "more" / "less" (no pill, no border; on a phone a 44 px invisible hit area)
        <button type="button" className="more-btn" aria-expanded={open} title={open ? `Show less of the ${what}` : `Show the full ${what}`}
          onClick={(e) => { e.stopPropagation(); setOpen((v) => !v); }}>{open ? 'less' : 'more'}</button>
      )}
    </div>
  );
}

// text clamped to `lines` lines, cut only between words (never "featur…"): when it does not fit, words are dropped from the
// end until "… more" fits on the last line; "more" opens the full text in place and "less" folds it again. Hyphenated tokens
// ("CIFAR-100") never break (Keep).
export function ClampWords({ text, lines = 4, className = '', what = 'text' }) {
  const full = String(text ?? '').replace(/\s+/g, ' ').trim();
  const ref = useRef(null);
  const [open, setOpen] = useState(false);
  const [cut, setCut] = useState(null);         // null = fits in full; a number = how many words are shown
  const words = full ? full.split(' ') : [];
  // measured in a hidden twin of the same width (React renders it empty, so its text can be set here)
  const fit = () => {
    const el = ref.current;
    if (!el || open) return;
    const m = el.querySelector('.cw-measure');
    if (!m) return;
    const lh = parseFloat(getComputedStyle(el).lineHeight) || 20;
    const max = lh * lines + 2;
    m.textContent = full.replace(/-/g, '‑');
    if (m.getBoundingClientRect().height <= max) { if (cut !== null) setCut(null); return; }
    let n = words.length;
    while (n > 1) {
      n -= 1;
      m.textContent = `${words.slice(0, n).join(' ').replace(/[\s,.;:–-]+$/, '').replace(/-/g, '‑')}… more`;
      if (m.getBoundingClientRect().height <= max) break;
    }
    if (cut !== n) setCut(n);
  };
  useLayoutEffect(() => {
    fit();
    const ro = typeof ResizeObserver !== 'undefined' && ref.current ? new ResizeObserver(() => fit()) : null;
    if (ro) ro.observe(ref.current.parentElement || ref.current);
    return () => { if (ro) ro.disconnect(); };
  });
  const shown = open || cut == null ? full : `${words.slice(0, cut).join(' ').replace(/[\s,.;:–-]+$/, '')}`;
  return (
    <div ref={ref} className={`clampw ${className} ${open ? 'is-open' : cut != null ? 'is-cut' : ''}`} title={cut != null && !open ? full : undefined}>
      <span className="cw-body"><Keep>{shown}</Keep>{!open && cut != null ? '…' : ''}</span>
      {(open || cut != null) && (
        <>{' '}<button type="button" className="more-btn cw-more" aria-expanded={open} title={open ? `Show less of the ${what}` : `Show the full ${what}`}
          onClick={(e) => { e.stopPropagation(); setOpen((v) => !v); }}>{open ? 'less' : 'more'}</button></>
      )}
      <span className="cw-measure" aria-hidden="true" />
    </div>
  );
}

// a small help popover for one control (the (i) next to Resume all). It opens under the header,
// right-aligned to its button (it flips left, never past the viewport), at most 320 px wide; focus moves into it on open and back to
// the button on close (Escape, a click outside). The reading guide is not here: "How to read this" opens it on its own.
export function HelpPopover({ btn, onClose, id, label, children }) {
  const pop = useRef(null);
  const [pos, setPos] = useState(null);
  useLayoutEffect(() => {
    const b = btn && btn.current;
    if (!b) return;
    const r = b.getBoundingClientRect();
    const head = document.querySelector('header.top');
    const top = Math.max(r.bottom, head ? head.getBoundingClientRect().bottom : 0) + 6;
    const w = Math.min(320, window.innerWidth - 16);
    setPos({ top, left: Math.max(8, Math.min(window.innerWidth - w - 8, r.right - w)), w });
  }, [btn]);
  useEffect(() => { if (pos && pop.current) pop.current.focus({ preventScroll: true }); }, [pos]);
  useEffect(() => {
    const onDown = (e) => { if (!(btn.current && btn.current.contains(e.target)) && !(pop.current && pop.current.contains(e.target))) onClose(false); };
    const onKey = (e) => { if (e.key === 'Escape') { e.preventDefault(); onClose(true); } };
    const onResize = () => onClose(false);
    document.addEventListener('mousedown', onDown);
    document.addEventListener('touchstart', onDown, { passive: true });
    document.addEventListener('keydown', onKey);
    window.addEventListener('resize', onResize);
    return () => { document.removeEventListener('mousedown', onDown); document.removeEventListener('touchstart', onDown); document.removeEventListener('keydown', onKey); window.removeEventListener('resize', onResize); };
  }, [btn, onClose]);
  return createPortal(
    <div className="pub-pop help-pop" id={id} role="dialog" aria-label={label} tabIndex={-1} ref={pop}
      style={pos ? { top: pos.top, left: pos.left, width: pos.w } : { visibility: 'hidden' }}>
      {children}
    </div>,
    document.body,
  );
}

// Appearance, a segmented control: Match system / Light / Dark (a viewer preference, stored in this browser only).
// Arrow keys move the choice, as in any radio group.
export function ThemeControl({ label = 'Appearance', compact = false, id }) {
  const { pref, theme, setPref } = useTheme();
  const onKey = (e) => {
    const i = THEME_CHOICES.findIndex(([k]) => k === pref);
    const d = e.key === 'ArrowRight' || e.key === 'ArrowDown' ? 1 : e.key === 'ArrowLeft' || e.key === 'ArrowUp' ? -1 : 0;
    if (!d) return;
    e.preventDefault();
    const n = THEME_CHOICES[(i + d + THEME_CHOICES.length) % THEME_CHOICES.length][0];
    setPref(n);
    requestAnimationFrame(() => { const b = e.currentTarget && e.currentTarget.querySelector(`[data-v="${n}"]`); if (b) b.focus(); });
  };
  return (
    <div className={`theme-seg ${compact ? 'is-compact' : ''}`} role="radiogroup" aria-label={label} id={id} onKeyDown={onKey}
      title={pref === 'system' ? `Following your system setting (now ${theme})` : undefined}>
      {THEME_CHOICES.map(([k, name]) => (
        <button key={k} type="button" role="radio" data-v={k} aria-checked={pref === k} tabIndex={pref === k ? 0 : -1}
          className={`theme-opt ${pref === k ? 'is-on' : ''}`} onClick={() => setPref(k)}>
          {name}
        </button>
      ))}
    </div>
  );
}
