// Appearance. "system" (default) follows prefers-color-scheme live; "light" / "dark" are stored per browser
// in localStorage `mlp-theme`. The resolved theme is <html data-theme="light|dark">; index.html sets it before the first
// paint, this module keeps it up to date. `?theme=dark|light` in the URL forces a theme for screenshots and stores nothing.
import { useSyncExternalStore } from 'react';

export const THEME_KEY = 'mlp-theme';
export const THEME_CHOICES = [['system', 'Match system'], ['light', 'Light'], ['dark', 'Dark']];

const hasWin = typeof window !== 'undefined';
const mq = hasWin && window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
const urlForced = () => {
  if (!hasWin) return null;
  const m = /[?&]theme=(dark|light)(?:&|$)/.exec(window.location.search);
  return m ? m[1] : null;
};
let forced = urlForced();

function readPref() {
  try { const v = window.localStorage.getItem(THEME_KEY); return v === 'light' || v === 'dark' ? v : 'system'; } catch { return 'system'; }
}
let pref = hasWin ? readPref() : 'system';
const subs = new Set();

export const resolveTheme = (p = pref) => (forced || (p === 'light' || p === 'dark' ? p : (mq && mq.matches ? 'dark' : 'light')));

function apply() {
  if (!hasWin) return;
  const t = resolveTheme();
  const root = document.documentElement;
  if (root.dataset.theme !== t) root.dataset.theme = t;
  root.dataset.themePref = pref;
  subs.forEach((f) => f());
}

export function setThemePref(p) {
  pref = p === 'light' || p === 'dark' ? p : 'system';
  forced = null;   // an explicit choice wins over a screenshot ?theme= for the rest of this page's life
  try {
    if (pref === 'system') window.localStorage.removeItem(THEME_KEY);
    else window.localStorage.setItem(THEME_KEY, pref);
  } catch { /* private mode: the choice lasts for this page only */ }
  apply();
}

if (hasWin) {
  apply();
  if (mq) {
    const on = () => { if (pref === 'system') apply(); };
    if (mq.addEventListener) mq.addEventListener('change', on); else if (mq.addListener) mq.addListener(on);
  }
  // another tab changed the choice
  window.addEventListener('storage', (e) => { if (e.key === THEME_KEY || e.key === null) { pref = readPref(); apply(); } });
}

const subscribe = (f) => { subs.add(f); return () => subs.delete(f); };
const snap = () => `${pref}|${resolveTheme()}`;
export function useTheme() {
  const s = useSyncExternalStore(subscribe, snap, snap);
  const [p, t] = s.split('|');
  return { pref: p, theme: t, setPref: setThemePref };
}
