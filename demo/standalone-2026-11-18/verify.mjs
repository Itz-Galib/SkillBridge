import fs from 'node:fs';
import path from 'node:path';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';
const here = path.dirname(fileURLToPath(import.meta.url));
const require = createRequire(path.resolve(here, '../../frontend/package.json'));
const { chromium } = require('@playwright/test');
const live = process.argv.includes('--live');
const browser = await chromium.launch({ headless: true });
const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, offline: true });
const page = await context.newPage();
const errors = [], requests = [], shots = [];
page.on('pageerror', e => errors.push(e.message));
page.on('console', m => { if(m.type() === 'error') errors.push(m.text()); });
page.on('request', r => { if(/^https?:/.test(r.url()))requests.push(r.url()); });
if (!live) await page.clock.install();
try {
  await page.goto(pathToFileURL(path.join(here, 'skillbridge-60s-demo.html')).href);
  if (!live) await page.clock.pauseAt(new Date(Date.now() + 10000));
  await page.locator('#play').click();
  assert((await page.locator('#scene-dashboard .candidate-main').boundingBox()).width > 1000, 'Application workspace must occupy the main screen');
  if (live) {
    await page.waitForFunction(() => ['complete','error'].includes(window.__demo?.state), null, { timeout: 65000 });
  } else {
    fs.mkdirSync(path.join(here, 'verification'), { recursive: true });
    const capture = new Set([6,12,18,22,25,27,31,34,38,43,47,51,54,56,59,60]);
    for(let second=1;second<=60;second++) {
      await page.clock.runFor(1000);
      const status = await page.evaluate(() => window.__demo);
      if(status.state === 'error')throw Error(status.errors.join('; '));
      if(capture.has(second)) {
        const filename=`${String(second).padStart(2,'0')}-${status.scene}.png`;
        await page.screenshot({path:path.join(here,'verification',filename)});shots.push(filename);
      }
    }
    await page.clock.runFor(32); // Deliver the animation frame crossing 60,000 ms.
  }
  let state = await page.evaluate(() => ({...window.__demo, fixture:window.mockFixtureState(), calls:window.__apiCalls}));
  assert.equal(state.state, 'complete', JSON.stringify(state.errors));
  assert.equal(state.elapsed, 60000);
  assert.equal(state.playbackMs, 60000);
  assert.equal(state.scene, 'company');
  assert.equal(state.fixture.progress, 'started');
  assert.equal(state.fixture.approved, true);
  assert.equal(state.fixture.applied, true);
  assert.equal(state.fixture.shared, true);
  assert.equal(state.academic, true);assert.equal(state.honesty, true);
  assert.equal(await page.locator('#company-drawer').isVisible(), true);
  assert.equal(await page.locator('#replay').isVisible(), true);
  assert.equal(await page.locator('audio,video,iframe').count(), 0);
  assert.deepEqual(errors, []);assert.deepEqual(requests, []);
  if(live)assert(state.actions.filter(a=>a.kind==='click').every(a=>a.cursorError<12),'Cursor must settle over every clicked control');
  if (!live) {
    await page.locator('#replay').click();
    await page.clock.runFor(1000);
    const reset = await page.evaluate(() => ({ ...window.__demo, fixture: window.mockFixtureState() }));
    assert.equal(reset.state, 'playing');assert.equal(reset.scene, 'dashboard');
    assert.equal(reset.fixture.approved, false);assert.equal(reset.fixture.shared, false);
    await page.clock.runFor(59000);
    await page.clock.runFor(32);
    state = await page.evaluate(() => ({ ...window.__demo, fixture: window.mockFixtureState() }));
    assert.equal(state.state, 'complete', JSON.stringify(state.errors));
    assert.equal(state.fixture.shared, true);assert.deepEqual(errors, []);
    await page.setViewportSize({ width: 1280, height: 720 });
    await page.evaluate(() => dispatchEvent(new Event('resize')));
    const stageBounds = await page.locator('#stage').boundingBox();
    assert(stageBounds.x >= -1 && stageBounds.y >= -1 && stageBounds.x + stageBounds.width <= 1281 && stageBounds.y + stageBounds.height <= 721);
    await page.screenshot({ path: path.join(here, 'verification', 'scaled-1280x720.png') });
  }
  const summary = { mode: live?'real-time':'virtual-clock + full replay', state:state.state, duration_ms:state.elapsed, scenes:[...new Set(state.actions.filter(a=>a.kind==='scene').map(a=>a.name))], clicks:state.actions.filter(a=>a.kind==='click').length, external_requests:requests, errors, screenshots:shots };
  fs.writeFileSync(path.join(here, live?'verification-live.json':'verification.json'), JSON.stringify(summary,null,2));
  console.log(JSON.stringify(summary,null,2));
} finally { await browser.close(); }
