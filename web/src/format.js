// Small formatting helpers. All server timestamps are unix seconds (float).

import { machine } from './platform.js';
export const arr = (x) => (Array.isArray(x) ? x : []);
export const obj = (x) => (x && typeof x === 'object' ? x : {});

export function ago(ts, now) {
  if (ts == null || !isFinite(ts)) return 'never';
  const s = Math.max(0, now / 1000 - ts);
  if (s < 10) return 'just now';
  if (s < 60) return `${Math.round(s)} s ago`;
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${(s / 3600).toFixed(s < 36000 ? 1 : 0)} h ago`;
  return `${Math.round(s / 86400)} d ago`;
}

export function ageSec(ts, now) {
  if (ts == null || !isFinite(ts)) return null;
  return Math.max(0, now / 1000 - ts);
}

export function duration(sec) {
  if (sec == null || !isFinite(sec)) return '–';
  sec = Math.max(0, sec);
  if (sec < 60) return `${Math.round(sec)} s`;
  if (sec < 3600) return `${Math.round(sec / 60)} min`;
  const h = Math.floor(sec / 3600);
  const m = Math.round((sec % 3600) / 60);
  return m ? `${h} h ${m} min` : `${h} h`;
}

export function mb(v) {
  if (v == null || !isFinite(v)) return '–';
  if (v < 1) return '0 B';
  if (v < 1024) return `${Math.round(v)} MB`;
  return `${(v / 1024).toFixed(v < 10240 ? 1 : 0)} GB`;
}

export const gb = (v) => (v == null || !isFinite(v) ? '–' : `${(+v).toFixed(v < 10 ? 1 : 0)} GB`);
export const pct = (v) => (v == null || !isFinite(v) ? '–' : `${Math.round(v)}%`);
// Job progress as a whole percent. One formatter everywhere (cards, drawer, tables): rounded down, so a
// job never shows 100% before it has finished and the same job never reads 59% in one place and 60% in another.
export const progressPct = (f) => (f == null || !isFinite(f) ? null : Math.floor(Math.max(0, Math.min(1, f)) * 100 + 1e-9));
// Metric values in chart end labels and result lines: 1 decimal for values >= 10 (accuracy %), 3 significant
// digits below that (losses), so "last 71.2" and "best 71.8" read the same way everywhere.
export function metricText(v) {
  if (v == null || !isFinite(v)) return '–';
  const a = Math.abs(v);
  if (a >= 10) return v.toLocaleString('en-US', { minimumFractionDigits: 1, maximumFractionDigits: 1 });
  if (a === 0) return '0';
  return String(+v.toPrecision(3));
}

// one source for a metric's numbers, so a value never reads one way on the curve and another in a table.
// latest = the last point (by step); best = the highest point (lowest for loss-like metrics), with its step.
export const lowerIsBetter = (name) => /loss|error|perplex|\bwer\b|\bcer\b/i.test(String(name ?? ''));
export function metricSummary(m, nameHint) {
  const fin = (x) => typeof x === 'number' && isFinite(x);
  const lower = lowerIsBetter(nameHint ?? (m && m.name));
  const pts = arr(m && m.points).filter((p) => Array.isArray(p) && p[0] != null && p[1] != null && isFinite(p[0]) && isFinite(p[1]))
    .map((p) => [+p[0], +p[1]]).sort((a, b) => a[0] - b[0]);
  if (!pts.length) return { latest: fin(m && m.last) ? m.last : null, latestStep: null, best: fin(m && m.best) ? m.best : null, bestStep: null, lower };
  let bi = 0;
  pts.forEach((p, i) => { if (lower ? p[1] < pts[bi][1] : p[1] > pts[bi][1]) bi = i; });
  return { latest: pts[pts.length - 1][1], latestStep: pts[pts.length - 1][0], best: pts[bi][1], bestStep: pts[bi][0], lower };
}

export function num(v) {
  if (v == null || v === '') return '–';
  if (typeof v !== 'number') return String(v);
  if (!isFinite(v)) return String(v);
  const a = Math.abs(v);
  if (a !== 0 && (a < 0.001 || a >= 1e6)) return v.toExponential(2);
  if (Number.isInteger(v)) return v.toLocaleString('en-US');
  return v.toLocaleString('en-US', { maximumFractionDigits: a < 1 ? 4 : a < 100 ? 3 : 1 });
}

export const PRIORITY = { 1: 'User waiting', 2: 'Normal', 3: 'Background' };
export const priorityLabel = (p) => PRIORITY[p] || `Priority ${p ?? '?'}`;
// One wording for priority everywhere: "Priority 1 · User waiting"; priorityLevel is the part after the word.
export const priorityLevel = (p) => `${p ?? '?'} · ${priorityLabel(p)}`;
export const priorityText = (p) => `Priority ${priorityLevel(p)}`;

export const SOURCE_LABEL = { claude: 'Agent', research: 'Research', user: 'You', system: 'System' };
export const srcOf = (x) => (x === 'research' || x === 'user' ? x : 'claude');
// events the coordinator itself writes (memory guard, sleep/wake, no session) are "System", not Claude
const SYSTEM_RE = /\b(memory guard|swap\/RAM guard|went to sleep|woke up)\b/i;
export function eventSrc(e) {
  const s = srcOf(e && e.source);
  if (s !== 'claude') return s;
  return e && (e.session_id == null || SYSTEM_RE.test(String(e.msg || ''))) ? 'system' : 'claude';
}
// Kaggle quota counts as low (amber) below 15% left, as in the baseline
export const QUOTA_LOW = 0.15;

export const sleepCloud = () => `(this job depends on the ${machine()})`;
export const PAUSE_REASON = {
  user: 'Paused by you',
  get sleep() { return `Paused because the ${machine()} went to sleep`; },
  guard: 'Paused by the swap/RAM guard',
  quota: 'Out of quota',   // the pill already says Paused
  get heat() { return `Paused for a while to let the ${machine()} cool down`; },
};

export const JOB_STATE_LABEL = {
  running: 'Running', pausing: 'Pausing…', paused: 'Paused', resuming: 'Resuming…',
  needs_relaunch: 'Needs relaunch', finished: 'Finished',
};

export const END_REASON = { done: 'Done', cancelled: 'Cancelled', failed: 'Failed', stopped: 'Stopped', refused: 'Refused' };

// tone: ok | watch | bad | neutral | info
export function jobTone(j) {
  switch (j.state) {
    case 'running': return 'ok';
    // amber means you must act; a pause (by you or by the system) is neutral slate, and no status is blue
    case 'pausing': case 'resuming': return 'neutral';
    case 'paused': return 'neutral';
    case 'needs_relaunch': return 'watch';
    case 'finished': return j.end_reason === 'failed' ? 'bad' : (!j.end_reason || j.end_reason === 'done') ? 'ok' : 'neutral';   // Done is green everywhere
    default: return 'neutral';
  }
}

export function jobStateText(j) {
  // one ending vocabulary everywhere: Done / Failed / Cancelled
  if (j.state === 'finished') return END_REASON[j.end_reason] || (typeof j.end_reason === 'string' && j.end_reason) || 'Done';
  return JOB_STATE_LABEL[j.state] || j.state || 'Unknown';
}

// Coordinator-worded holds (a job paused until the user presses Resume). Shown as "Held: <text>".
const HOLD_REASON = /^(resumed from an older checkpoint|no checkpoint found)/i;
export function holdText(reason) {
  if (typeof reason !== 'string') return null;
  const r = reason.trim();
  if (!HOLD_REASON.test(r)) return null;
  const body = (r.charAt(0).toLowerCase() + r.slice(1)).replace(/\s*[;.]\s*press\b/i, '. Press').replace(/\.*$/, '.');
  return `Held: ${body}`;
}

const cap1 = (t) => (t ? t.charAt(0).toUpperCase() + t.slice(1) : t);
// a reason shown under a state pill never repeats the pill's word as a prefix ("Needs relaunch: Relaunch asks…")
export function dropPrefix(text, word) {
  if (typeof text !== 'string' || !word) return text;
  const w = `${String(word).toLowerCase()}:`;
  return text.toLowerCase().startsWith(w) ? cap1(text.slice(w.length).trim()) : text;
}

export function whyPaused(j) {
  // a cloud job paused by Mac sleep says why this computer matters
  if ((j.state === 'paused' || j.state === 'pausing') && j.reason === 'sleep' && j.backend && j.backend !== 'mac') return `${PAUSE_REASON.sleep} ${sleepCloud()}`;
  if (j.state === 'paused' || j.state === 'pausing') return holdText(j.reason) || (typeof j.reason === 'string' && PAUSE_REASON[j.reason]) || (typeof j.reason === 'string' && j.reason ? `Paused (${j.reason})` : 'Paused');
  if (j.state === 'needs_relaunch') return j.backend === 'colab' ? 'An agent must reopen the Colab notebook' :
    j.backend === 'kaggle' ? 'The Kaggle notebook needs to restart' : 'The process stopped. Relaunch to continue.';
  // the real reason when the coordinator gives one ("Process exited with code 137 (out of memory)")
  if (j.state === 'finished' && j.end_reason === 'failed') {
    const r = typeof j.reason === 'string' ? j.reason.trim() : '';
    return r ? cap1(r) : 'The job stopped with an error';   // the pill already says Failed
  }
  return '';
}

// Checkpoint freshness for running jobs: Watch > 15 min, Unusual > 30 min.
export function checkpointTone(j, now) {
  const a = ageSec(j.last_checkpoint_at, now);
  if (j.state !== 'running') return null;
  if (a == null) return null;
  // the pill says what it is about ("Checkpoint: watch"), not a bare "Watch"
  // one wording everywhere (cards, tables, drawer, the "look off" alert): "Checkpoint overdue"; past 30 min it is red
  // and says "long overdue", so the two levels still differ in words, not only in colour
  if (a > 30 * 60) return { tone: 'bad', label: 'Checkpoint long overdue' };
  if (a > 15 * 60) return { tone: 'watch', label: 'Checkpoint overdue' };
  return null;
}

export const VERDICT = {
  normal: { tone: 'ok', label: 'Normal' },
  watch: { tone: 'watch', label: 'Watch' },
  unusual: { tone: 'bad', label: 'Unusual' },
  not_comparable: { tone: 'neutral', label: 'Not comparable' },
};

export function hostOf(url) {
  try { return new URL(url).hostname.replace(/^www\./, ''); } catch { return url; }
}

export function safeUrl(u) {
  return typeof u === 'string' && /^https?:\/\//i.test(u) ? u : null;
}
