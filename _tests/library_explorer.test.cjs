const test = require('node:test');
const assert = require('node:assert/strict');

// SASA_TEST_URL points to _team/preview/serve.py, never the live library.
const base = process.env.SASA_TEST_URL;

const visible = loc => loc.evaluate(el => el.checkVisibility({opacityProperty:true, visibilityProperty:true}));

test('library explorer view: switcher, folder tree and leaf-to-play path', {skip: !base && 'requires fixture preview'}, async () => {
  const {chromium} = require('playwright');
  const browser = await chromium.launch({executablePath: process.env.SASA_BROWSER || 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'});
  try {
    const page = await browser.newPage({viewport:{width:1024, height:900}, reducedMotion:'reduce'});
    await page.route('**/*', r => {
      if (new URL(r.request().url()).origin !== new URL(base).origin) return r.abort();
      if (r.request().method() === 'POST') return r.fulfill({json:{ok:true}});
      return r.continue();
    });
    await page.goto(base + '/library?realm=core&shell=0', {waitUntil:'domcontentloaded'});
    await page.waitForFunction(() => document.body.dataset.libraryState === 'ready');

    // 1. Switcher exists with both labels; default is shelves (grid visible, explorer hidden).
    const sw = page.locator('#viewsw .vs');
    assert.equal(await sw.count(), 2, 'two view options');
    assert.deepEqual((await sw.allTextContents()).map(s => s.trim()), ['Shelves', 'Explorer']);
    assert.equal(await visible(page.locator('#grid')), true, 'grid is the default view');
    assert.equal(await visible(page.locator('#explorer')), false, 'explorer hidden by default');
    assert.equal(await page.evaluate(() => localStorage.getItem('sasa_lib_view')), null, 'no default saved preference');

    // 2. Switching to Explorer persists the choice and swaps the browse surface.
    const shelfCards=await page.locator('#continueRow .shelfcard').count();
    assert.ok(shelfCards>0,'fixture progress populates the Continue shelf');
    await page.locator('#viewsw .vs[data-view="explorer"]').click();
    await page.waitForFunction(() => document.getElementById('explorer').style.display !== 'none');
    assert.equal(await visible(page.locator('#explorer')), true, 'explorer becomes the active view');
    assert.equal(await page.evaluate(() => document.getElementById('grid').style.display), 'none', 'grid hidden in explorer');
    assert.equal(await page.evaluate(() => localStorage.getItem('sasa_lib_view')), 'explorer', 'view choice persisted');

    // 3. The tree renders the catalog-id directory structure: a DLsite root, its Audio child,
    //    and the room folders — collapsible, with works counted per subtree.
    const rootNames = await page.locator('#explorer > .xtree > .xnode > .xdir .xname').allTextContents();
    assert.ok(rootNames.includes('DLsite'), 'DLsite root folder present');
    assert.ok(rootNames.includes('Listening room B'), 'room folder present');
    assert.ok(rootNames.includes('Archive booth'), 'second room folder present');
    assert.equal(await page.locator('#explorer .xchildren .xdir .xname', {hasText:/^Audio$/}).count(), 0, 'Audio hidden until DLsite expands');

    await page.locator('#explorer .xdir', {hasText:'DLsite'}).first().click();
    assert.equal(await visible(page.locator('#explorer .xdir .xname', {hasText:/^Audio$/})), true, 'Audio child appears under DLsite');

    const booth = page.locator('#explorer .xdir', {hasText:'Archive booth'}).first();
    await booth.click();
    const boothLeaves = page.locator('#explorer .xleaf');
    assert.equal(await boothLeaves.count(), 7, 'Archive booth lists its seven works (hidden sibling excluded)');

    // 4. Leaf click runs the same select/play path a card click does (playWork).
    const leaf = boothLeaves.first();
    const leafTitle = (await leaf.locator('.xname').textContent()).trim();
    await leaf.click();
    await page.waitForFunction(() => (document.getElementById('au').getAttribute('src') || '').startsWith('/audio?id='));
    assert.match(await page.getAttribute('#au', 'src'), /^\/audio\?id=/, 'leaf click loads the audio source');
    assert.equal((await page.textContent('#pti')).trim(), leafTitle, 'leaf click selects the work like a card');
    assert.equal(await visible(leaf), true, 'the played leaf is still in view');

    // 5. Back to Shelves: the Continue shelf survives the round trip (cp3 QA: render() never
    //    refilled it, so the shelf vanished until reload).
    await page.locator('#viewsw .vs[data-view="shelves"]').click();
    await page.waitForFunction(()=>document.getElementById('explorer').style.display==='none');
    assert.equal(await visible(page.locator('#grid')),true,'grid returns with Shelves');
    assert.equal(await page.locator('#continueRow .shelfcard').count(),shelfCards,'Continue shelf survives the Explorer round trip');
  } finally { await browser.close(); }
});
