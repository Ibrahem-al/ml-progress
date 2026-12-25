// A throwaway coordinator for browser tests and screenshots: its own temp MLP_HOME and a free port, never
// 7777. It reads no keychain, runs no sleep watcher and serves web/dist. Uses MLP_PYTHON, else the repo's venv.
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const net = require('node:net');
const os = require('node:os');
const path = require('node:path');

const ROOT = path.resolve(__dirname, '..');

function python() {
  const venv = path.join(ROOT, 'venv', ...(process.platform === 'win32' ? ['Scripts', 'python.exe'] : ['bin', 'python']));
  return process.env.MLP_PYTHON || (fs.existsSync(venv) ? venv : process.platform === 'win32' ? 'python' : 'python3');
}

const freePort = () => new Promise((resolve, reject) => {
  const s = net.createServer();
  s.on('error', reject);
  s.listen(0, '127.0.0.1', () => { const { port } = s.address(); s.close(() => resolve(port)); });
});

async function startCoordinator() {
  const port = await freePort();
  if (port === 7777) throw new Error('refusing to use the port of a real coordinator');
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'mlp-ui-'));
  const env = Object.fromEntries(Object.entries(process.env).filter(([k]) =>
    !/^MLP_(URL|JOB_ID|SESSION_ID|WHY|ALLOW_.*)$/.test(k)));
  Object.assign(env, { MLP_HOME: home, MLP_DB: path.join(home, 'test.db'), MLP_PORT: String(port), MLP_NO_SLEEPWATCH: '1' });
  const child = spawn(python(), ['-m', 'coordinator'], { cwd: ROOT, env, stdio: ['ignore', 'ignore', 'pipe'] });
  let log = '';
  child.stderr.on('data', (d) => { log = (log + d).slice(-4000); });
  child.on('error', (e) => { log += e.message; });
  const url = `http://127.0.0.1:${port}`;
  const stop = async () => {
    if (child.exitCode === null && child.signalCode === null) {
      const gone = new Promise((r) => child.once('exit', r));
      child.kill();
      await Promise.race([gone, new Promise((r) => setTimeout(() => { child.kill('SIGKILL'); r(); }, 8000).unref())]);
    }
    fs.rmSync(home, { recursive: true, force: true });
  };
  for (let i = 0; i < 80; i++) {
    try { if (await (await fetch(url + '/health')).text() === 'ok') return { url, home, stop }; } catch { /* not up yet */ }
    if (child.exitCode !== null) break;
    await new Promise((r) => setTimeout(r, 250));
  }
  await stop();
  throw new Error('the test coordinator did not start:\n' + log);
}

async function api(url, method, route, body) {
  const res = await fetch(url + route, { method, headers: { 'Content-Type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined });
  const out = await res.json();
  if (!res.ok) throw new Error(`${method} ${route}: ${res.status} ${JSON.stringify(out).slice(0, 200)}`);
  return out;
}

module.exports = { ROOT, startCoordinator, api };
