// Usage: node tests/dashboard_ui.cjs [dist] [screenshots] [public-dist]      (dist defaults to web/dist)
// Needs playwright-core and its WebKit (`npm i playwright-core && npx playwright-core install webkit` in any
// folder, then NODE_PATH=<that folder>/node_modules). Runs offline on the built demo data: no coordinator,
// no external sites.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { webkit } = require('playwright-core');

async function checkPublic(browser, folder, errors) {
  const {makeMockState}=await import('../web/src/mock.js');
  const fixture=makeMockState();
  fixture.generated_at=Date.now()/1000;
  fixture.server={public:true};
  for(const key of ['settings','heat','cpu_cap','gpu_cap','mockArchive','history','mac_history']) delete fixture[key];
  for(const j of fixture.jobs) {
    for(const key of ['explanation','resume_cmd','checkpoint_dir','cwd','pid']) delete j[key];
  }
  const page=await browser.newPage({reducedMotion:'reduce'});
  page.setDefaultTimeout(5000);
  page.on('pageerror',e=>errors.push(e.message));
  await page.route('**/*',route=>{
    const req=route.request(), url=new URL(req.url());
    if(url.hostname==='shared.test' && req.method()==='GET'){
      if(url.pathname==='/api/snapshot') return route.fulfill({json:fixture});
      if(url.pathname==='/favicon.svg') return route.fulfill({status:204});
      if(url.pathname==='/' || /^\/assets\/[^/]+$/.test(url.pathname))
        return route.fulfill({path:path.join(folder,url.pathname==='/'?'index.html':url.pathname)});
    }
    errors.push(['unexpected public request',req.method(),url.pathname]);
    return route.abort();
  });
  for(const width of [1280,375]){
    await page.setViewportSize({width,height:900});
    await page.goto('https://shared.test/?limits=1');
    await page.locator('.ml-row').first().waitFor();
    await page.getByText(/Read-only snapshot/).first().waitFor();
    await page.locator('.ml-job-open').first().click();
    await page.locator('.drawer').waitFor();
    assert.equal(await page.locator('.drawer-ctl,.ml-technical,.ml-request').count(),0);
    await page.keyboard.press('Escape');
    for(const key of ['now','sessions','history','archive','results','computers']){
      await page.evaluate(k=>{location.hash='#tab=overview&view='+k},key);
      await check(page,width,'public '+key,errors);
      assert.equal(await page.locator('.ml-cleanup,.ml-restore,.ml-agent-controls,.ml-page-tools,.ml-settings,.ml-limit-open,.limit-form,button.ml-stat').count(),0);
      assert.equal(await page.getByRole('button',{name:/^(Pause|Relaunch|Resume|Share|Stop|Ask agent|Restore|Settings)$/}).count(),0);
    }
  }
  await page.close();
  console.log('Read-only dashboard verified on phone and desktop');
}

async function check(page, width, tag, errors) {
  await page.waitForTimeout(100);
  const result = await page.evaluate(() => ({
    excess: document.documentElement.scrollWidth - window.innerWidth,
    fail: /couldn.t display|couldn.t show|something went wrong|couldn.t load|could not render/i.test(document.body.innerText),
    overflow: [...document.querySelectorAll('main *')].filter(n => n.offsetWidth && n.getBoundingClientRect().right > window.innerWidth + 3).slice(0,3).map(n=>n.className)
  }));
  if (result.excess > 1 || result.fail) errors.push([width,tag,result]);
}
// The words follow state.platform: "Mac" on macOS, "PC" on Windows, "computer" on Linux, and no fan
// controls where there are no fan readings.
async function checkWording(page, errors) {
  await page.setViewportSize({width:1440,height:950});
  for(const [platform,word] of [['macos','Mac'],['windows','PC'],['linux','computer']]) {
    await page.goto('about:blank');
    await page.goto('https://dashboard.test/?mock=1&still=1&theme=light&platform='+platform);
    await page.locator('.ml-row').first().waitFor();
    const seen = [];
    // everything a person can read, hover or have read out
    const read = async () => seen.push(await page.evaluate(() => [document.title, document.body.innerText,
      ...[...document.querySelectorAll('[title],[aria-label],[placeholder]')].flatMap(n =>
        ['title','aria-label','placeholder'].map(a => n.getAttribute(a) || ''))].join('\n')));
    await read();
    assert.equal(await page.locator('.ml-stat.s-fan').count(), platform === 'macos' ? 1 : 0, platform+' fan reading');
    for(const view of ['computers','sessions','activity','history']) {
      await page.evaluate(k=>{location.hash='#tab=overview&view='+k},view);
      await page.waitForTimeout(100);
      await read();
    }
    await page.getByRole('button',{name:'Settings',exact:true}).click();
    await page.getByRole('dialog').first().waitFor();
    await read();
    assert.equal(await page.locator('[aria-label="Fan limit"]').count() > 0, platform === 'macos', platform+' fan limit');
    const text = seen.join('\n');
    assert(text.includes('This '+word) || text.includes(word+' sleeps'), platform+' wording');
    const wrong = platform === 'macos' ? /\bPC\b/ : /\bMacs?\b|\bmacOS\b/;
    assert.equal(wrong.exec(text)?.input.split('\n').find(line => wrong.test(line)), undefined, platform+' wording');
    await page.keyboard.press('Escape');
  }
  console.log('Wording follows the platform (macos, windows, linux)');
}
async function main() {
  const root = path.resolve(process.argv[2] || path.join(__dirname,'..','web','dist'));
  const screenshots = process.argv[3] && path.resolve(process.argv[3]);
  if (screenshots) fs.mkdirSync(screenshots,{recursive:true});
  const errors = [];
  const browser = await webkit.launch({headless:true});
  try {
    const page = await browser.newPage({reducedMotion:'reduce'});
    page.setDefaultTimeout(4500);
    page.on('pageerror', err=>errors.push(err.stack));
    page.on('console', msg=>{ if (msg.type()==='error') errors.push(msg.text().slice(0,200)); });
    await page.route('**/*', async route=>{
      const url = new URL(route.request().url());
      if(url.hostname!=='dashboard.test' || !/^\/(?:assets\/[^/]+|favicon\.svg)?$/.test(url.pathname)) {
        errors.push('Unexpected request to '+url.pathname);
        return route.abort();
      }
      const file = path.join(root,url.pathname==='/'?'index.html':url.pathname);
      if(!fs.existsSync(file)) return route.fulfill({status:204});
      return route.fulfill({path:file});
    });
    for(const width of [1440,390,320,720,1024]) {
      const shot = async(name,force=false) => {
        if(screenshots && (force || width===1440 || width===390)) await page.screenshot({path:path.join(screenshots,width+'-'+name+'.png')});
      };
      const hash = view => page.evaluate(x=>{location.hash='#tab=overview&view='+x},view);
      await page.setViewportSize({width,height:width<600?844:950});
      await page.goto('https://dashboard.test/?mock=1&still=1&theme=light');
      await page.locator('.ml-row').first().waitFor();
      await check(page,width,'home',errors);
      await shot('live',true);
      await page.getByRole('button',{name:'CPU & GPU limits'}).click();
      const editor = page.getByRole('dialog',{name:'CPU & GPU limits'});
      await editor.waitFor();
      await editor.locator('.limit-cpu').getByText('30%',{exact:true}).click();
      await editor.getByLabel('GPU limit percentage').fill('65');
      await editor.getByLabel('GPU limit percentage').blur();
      await check(page,width,'limits',errors);
      assert(await editor.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
      assert.equal(await editor.getByRole('button',{name:'Apply limits'}).isEnabled(),true);
      await shot('limits',true);
      await page.keyboard.press('Escape');
      await editor.waitFor({state:'hidden'});
      await page.locator('.ml-job-open').first().click();
      await page.getByRole('dialog').waitFor();
      await check(page,width,'details',errors);
      await shot('details');
      await page.keyboard.press('Escape');
      await page.locator('.drawer').waitFor({state:'hidden'});
      for(const name of ['queued','paused','needs','running']) {
        await page.locator('.filter-'+name).click();
        if(name==='queued') {
          await page.getByText('Compare model outputs',{exact:true}).waitFor();
          assert.equal(await page.locator('.ml-row').count(),1);
          assert.equal(await page.locator('.ml-row .ml-status').innerText(),'Queued #3');
          assert.match(await page.locator('.ml-row .ml-blocker').innerText(), /7 of the Mac's 8 are leased/);
          assert.match(await page.locator('.ml-matches').innerText(), /2 queue positions/);
        }
        await check(page,width,name,errors);
        await shot(name);
      }
      const search = page.getByPlaceholder('Search all live jobs');
      await search.fill('DoesNotExist339121');
      await page.getByText('No matching live jobs').waitFor();
      await search.fill('');
      if(width<=860) {
        await page.getByRole('button',{name:'Open navigation'}).click();
        await page.getByRole('navigation',{name:'Main navigation'}).waitFor();
        await shot('nav');
        await page.getByRole('link',{name:'History',exact:true}).click();
      }
      for(const view of ['history','archive','sessions','activity','experiments','results','computers']) {
        await hash(view);
        await check(page,width,view,errors);
        await shot(view);
        if(view==='archive') await page.locator('.ml-archived').first().waitFor();
        if(view==='sessions') {
          await page.locator('.ml-agent-work button').first().click();
          await page.locator('.drawer').waitFor();
          await page.keyboard.press('Escape');
          await page.locator('.ml-agent-controls summary').first().click();
          await page.locator('.ml-agent-controls[open] .session-ctl').first().waitFor();
          await check(page,width,'agent controls',errors);
        }
        if(view==='results') {
          const input = page.getByPlaceholder('Search versions');
          await input.fill('temperature 4');
          await page.locator('.ml-versions li').first().waitFor();
          assert.equal(await page.locator('.ml-versions li').count(),1);
          assert.equal(await page.locator('.ml-version-result').innerText(),'68.1% top-1');
          await page.locator('.ml-versions summary').first().click();
          await page.getByText('temperature 4 KD',{exact:true}).waitFor();
          await check(page,width,'version details',errors);
        }
        if(view==='experiments') {
          const link = page.locator('main a[href^="#tab="]:not([href^="#tab=overview"])').first();
          if(await link.count()) {
            await link.click();
            await check(page,width,'tab',errors);
            await shot('tab');
          }
        }
      }
      await hash('now');
      await page.getByRole('button',{name:'Settings',exact:true}).click();
      await page.getByRole('dialog').first().waitFor();
      await check(page,width,'settings',errors);
      await shot('settings');
      await page.keyboard.press('Escape');
      console.log(width+'px tested');
    }
    await page.goto('https://dashboard.test/?mock=1&still=1&theme=dark');
    await page.locator('.ml-row').first().waitFor();
    if (screenshots) await page.screenshot({path:path.join(screenshots,'dark.png')});
    await page.locator('button.s-cpu').click();
    await page.locator('.limit-cpu').getByText('50%',{exact:true}).click();
    if (screenshots) await page.screenshot({path:path.join(screenshots,'limits-dark.png')});
    await checkWording(page,errors);
    if (process.argv[4]) await checkPublic(browser,path.resolve(process.argv[4]),errors);
    assert.deepEqual(errors,[]);
  } catch(err) { console.error('Test errors',errors); throw err; }
  finally {await browser.close();}
}
main().catch(e=>{console.error(e);process.exitCode=1});
