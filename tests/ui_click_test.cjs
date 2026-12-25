// Real browser test of the dashboard's Pause/Resume buttons (Playwright WebKit).
// Usage: node tests/ui_click_test.cjs [screenshot-folder]        (needs `playwright-core`, see dashboard_ui.cjs)
// It starts its own throwaway coordinator (tests/isolated.cjs) with one made-up job, so it never touches a
// real one. Screenshots go to the folder given, else to a temp folder it prints.
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { webkit } = require('playwright-core');
const { startCoordinator, api } = require('./isolated.cjs');

const ok = []; const check = (n, c, d = '') => { ok.push(!!c); console.log(`${c ? 'PASS' : 'FAIL'}  ${n} ${d}`); };
async function main(url, jobId, label, shots) {
  const state = async () => (await api(url, 'GET', `/jobs/${jobId}`)).state;
  const b = await webkit.launch();
  const page = await b.newPage({ viewport: { width: 1280, height: 900 } });
  await page.goto(url + '/');
  // Searching a job ID follows it between Running and Paused without
  // accidentally picking up another attempt that happens to share the title.
  await page.getByPlaceholder('Search all live jobs').fill(jobId);
  const row = page.locator('.ml-row', { hasText: label }).first();
  await row.waitFor({ timeout: 15000 });
  const btn = (name) => row.getByRole('button', { name, exact: true });
  // 1. click Pause on the website
  await btn('Pause').click();
  await btn('Resume').waitFor({ timeout: 30000 });
  check('clicked Pause in the browser -> button now says Resume', true, `(coordinator: ${await state()})`);
  check('coordinator state is paused', (await state()) === 'paused');
  await page.screenshot({ path: path.join(shots, 'ui-paused.png') });
  // 2. click Resume
  await btn('Resume').click();
  await btn('Pause').waitFor({ timeout: 30000 });
  check('clicked Resume -> button back to Pause', (await state()) === 'running', `(coordinator: ${await state()})`);
  // 3. an agent session pauses it (same endpoint the skill tells sessions to use); page must flip without reload
  await api(url, 'POST', `/jobs/${jobId}/pause`, { reason: 'user' });
  await btn('Resume').waitFor({ timeout: 30000 });
  check('session paused it -> website button flipped to Resume live (no reload)', true);
  await api(url, 'POST', `/jobs/${jobId}/resume`);
  await btn('Pause').waitFor({ timeout: 30000 });
  check('session resumed it -> website button flipped back to Pause', true);
  // 4. phone width renders without horizontal scroll
  await page.setViewportSize({ width: 390, height: 844 });
  await page.waitForTimeout(500);
  const sw = await page.evaluate(() => document.documentElement.scrollWidth);
  check('phone width (390px): no horizontal page scroll', sw <= 392, `scrollWidth=${sw}`);
  await page.screenshot({ path: path.join(shots, 'ui-phone.png'), fullPage: false });
  await b.close();
}

(async () => {
  const shots = path.resolve(process.argv[2] || fs.mkdtempSync(path.join(os.tmpdir(), 'mlp-ui-shots-')));
  fs.mkdirSync(shots, { recursive: true });
  const server = await startCoordinator();
  try {
    const { session_id } = await api(server.url, 'POST', '/sessions', { name: 'ui-test', task: 'Check the buttons' });
    const label = 'Button test job';
    const { job_id } = await api(server.url, 'POST', '/jobs', { session_id, label, explanation: 'Check that the dashboard buttons pause and resume a job.' });
    await main(server.url, job_id, label, shots);
  } finally { await server.stop(); }
  console.log('screenshots:', shots);
  process.exit(ok.length && ok.every(Boolean) ? 0 : 1);
})().catch((e) => { console.error('FAIL', e.message); process.exit(1); });
