// Fails if any control endpoint string (or a fixed site address) leaked into the public bundle.
// Usage: npm run build:public && npm run check:public
import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join } from 'node:path';
const dir = process.argv[2] || new URL('../../public-site/dist/', import.meta.url).pathname;
const banned = ['/pause-all', '/resume-all', '/resume', '/pause', '/settings', '/notes', '/publish',
  '/cancel', '/priority', 'stop-after-epoch', '/stream', 'EventSource', 'makeMockState', 'Mock mode', 'Preview as friend', 'Your controls', 'Pause all', 'Only visible on this', 'Only on this', '.vercel.app', 'Session controls', 'Note to this session', 'Publish to public site',
  // local-only fan/heat/caps settings and job notes
  'fan_limit', 'fan_max_rpm', 'max_cpu_cores', 'max_ram_gb', 'max_mac_jobs', 'mac_gpu_slots', 'slowed (fans)', 'Fan limit', 'Thermal state', 'job at a time', 'jobs at a time',
  // local-only publish toggle, fan-readings state, jobs-at-once note
  'publish_unmarked', 'fan readings unavailable', 'keeps its place',
  // local-only job details, caps and queue wording on the running/queue board
  'Checkpoint folder', 'Resume command', 'Working folder', 'checkpoint_dir', 'resume_cmd', 'Process id', 'your setting', 'your cap',
  'fans over your limit', 'job slot', 'GPU slots', 'no job limit', 'Stop after epoch',
  // local-only stop-after-save action and live CPU-% cap
  'stop-after-save', 'Stop after next save', 'Live CPU cap', 'cpu_cap_pct', 'gpu_cap_pct', 'Apply limits',
  'CPU & GPU limits', 'throttle_reasons', 'limit percentage', 'usage target',
  '/jobs/cleanup', '/job-history', '/restore', '/explanation', '/details?before=', 'Check now', 'Ask agent', 'Ask for an explanation'];
const files = [];
const walk = (d) => readdirSync(d).forEach((f) => { const p = join(d, f); statSync(p).isDirectory() ? walk(p) : files.push(p); });
walk(dir);
let bad = 0;
for (const f of files) {
  const txt = readFileSync(f, 'utf8');
  for (const b of banned) if (txt.includes(b)) { console.error(`LEAK ${b} in ${f}`); bad++; }
}
console.log(bad ? `FAILED (${bad})` : `OK: ${files.length} files clean`);
process.exit(bad ? 1 : 0);
