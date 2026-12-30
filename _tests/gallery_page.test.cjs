const {describe, test} = require('node:test');
const assert = require('node:assert/strict');

// SASA_TEST_URL points to a fixture preview, never the live library. The gallery's own data is answered here.
const base = process.env.SASA_TEST_URL;
const EXE = process.env.SASA_BROWSER || 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';
const hex = n => n.toString(16).padStart(12, '0');
const set = (id, creator, kind, title, prefix, n, from) => ({id: hex(id), creator, kind, title, prefix, date: '2026-01-02', added: '2026-01-02',
  images: Array.from({length: n}, (_, i) => [hex(from + i), i % 2 ? 900 : 1600, i % 2 ? 1600 : 900])});
const INDEX = () => ({count: 111, sets: [
  set(1, "Ann's <b>Studio</b> 杏", 'work', '(17+) [ASMR] Album One', "Ann's <b>Studio</b> 杏/Album One", 3, 100),
  set(2, 'DLsite', 'dlsite', 'Product', 'DLsite/Audio/Circle/Product', 2, 200),
  set(3, 'Bea', 'art', 'イラスト', 'Bea/イラスト', 106, 300)]});
const ROWS = [
  {id: "Ann's <b>Studio</b> 杏\\Album One\\2.mp3", creator: "Ann's <b>Studio</b> 杏", title: 'two'},
  {id: "Ann's <b>Studio</b> 杏\\Album One\\1.mp3", creator: "Ann's <b>Studio</b> 杏", title: 'one'},
  {id: 'DLsite\\Audio\\Circle\\Product\\mp3\\a.mp3', creator: 'DLsite', title: 'a'}];
const PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==', 'base64');

async function open(answers, path, run, viewport = {width: 1200, height: 800}, options = {}) {
  const {chromium} = require('playwright');
  const browser = await chromium.launch({executablePath: EXE});
  try {
    const page = await (await browser.newContext({viewport, ...options})).newPage(), errors = [], asked = [];
    page.on('pageerror', e => errors.push(String(e)));
    await page.route('**/*', route => {
      const u = new URL(route.request().url());
      if (u.origin !== new URL(base).origin) return route.abort();
      if (u.pathname === '/gallery.json') { asked.push(u.search); return route.fulfill({json: answers.length > 1 ? answers.shift() : answers[0]}); }
      if (u.pathname === '/galimg') return route.fulfill({contentType: 'image/png', body: PNG});
      if (u.pathname === '/library.json') return route.fulfill({json: ROWS});
      if (u.pathname === '/library' && route.request().isNavigationRequest()) return route.fulfill({contentType: 'text/html', body: 'library'});
      if (u.pathname === '/pfp' || u.pathname === '/wikimg') return route.fulfill({status: 404});
      return route.continue();
    });
    await page.goto(base + path);
    await run(page, asked);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
}
const skip = !base && 'requires fixture preview';
const ready = {building: false, index: INDEX()};

describe('gallery page', {concurrency: 4}, () => {
test('the wall fills as you scroll, and creators and kinds filter it', {skip}, () => open([ready], '/gallery?shell=0', async page => {
  await page.locator('.gt').first().waitFor();
  assert.match(await page.locator('#count').textContent(), /111 pictures from 3 works/);
  assert.equal(await page.locator('.spine').count(), 3);
  assert.equal(await page.locator('.spine').first().getAttribute('title'), 'Bea · 106 pictures');
  assert.equal(await page.locator('.wsp').count(), 3, 'one spine at the start of each creator');
  assert.equal(await page.locator('b', {hasText: 'Studio'}).count(), 0, 'names are text, never markup');
  const first = await page.locator('.gt').count();
  assert.ok(first === 90 || first === 111);
  await page.mouse.wheel(0, 20000);
  await page.waitForFunction(() => document.querySelectorAll('.gt').length === 111);
  // rows end flush: nothing is wider than the wall, and one row has one height
  assert.ok(await page.evaluate(() => { const w = document.querySelector('.wall').getBoundingClientRect(), rows = {};
    document.querySelectorAll('.gt').forEach(e => { const r = e.getBoundingClientRect(); (rows[Math.round(r.top)] ||= []).push(r); });
    return Object.values(rows).every(r => r.every(x => x.right <= w.right + 1 && Math.abs(x.height - r[0].height) < 1.5)); }));
  await page.evaluate(() => scrollTo(0, 0));
  await page.locator('.spine', {hasText: 'DLsite'}).click();
  assert.match(await page.locator('#count').textContent(), /2 pictures from 1 work$/);
  assert.match(page.url(), /#creator=DLsite$/);
  await page.locator('.spine.on').click();
  await page.locator('[data-kind=art]').click();
  assert.match(await page.locator('#count').textContent(), /106 pictures from 1 work$/);
  await page.locator('[data-kind=""]').click();
  await page.locator('[data-view=works]').click();
  assert.deepEqual(await page.locator('.gcards .ctitle').allTextContents(), ['Album One', 'Product', 'Illustrations']);
}));

test('the viewer walks the pictures, plays the work, and Back closes it', {skip}, () => open([ready], '/gallery?shell=0', async page => {
  await page.locator('.gt').first().click();
  const at = () => page.locator('#gvs').textContent();
  assert.equal(await page.locator('#gvt').textContent(), 'Album One');
  assert.match(await at(), /1 of 3$/);
  assert.ok(await page.locator('#gvp').isDisabled());
  await page.keyboard.press('ArrowRight'); await page.keyboard.press('ArrowRight');
  assert.match(await at(), /3 of 3$/);
  assert.equal(await page.locator('#gvstrip .on').getAttribute('data-j'), '2');
  assert.equal(new URL(await page.locator('#gvplay').getAttribute('href'), base).searchParams.get('play'), ROWS[1].id, 'play starts at the first track');
  assert.equal(await page.locator('#gvq a').count(), 2, 'the whole album is offered to the queue');
  await page.keyboard.press('ArrowRight');
  assert.equal(await page.locator('#gvt').textContent(), 'Product');
  assert.match(page.url(), new RegExp('set=' + hex(2)));
  await page.evaluate(() => { document.querySelector('.gt').dataset.same = 'yes'; });
  await page.goBack(); await page.locator('#gv').waitFor({state: 'hidden'});
  assert.ok(!page.url().includes('set='));
  await page.waitForFunction(() => document.activeElement.dataset.k === '3');      // focus returns to the picture last seen
  await page.waitForTimeout(300);
  assert.equal(await page.locator('.gt[data-same=yes]').count(), 1, 'Back leaves the wall as it was');
  await page.keyboard.press('Enter'); await page.locator('#gv').waitFor();
  await page.keyboard.press('Escape'); await page.locator('#gv').waitFor({state: 'hidden'});
  // a set with no tracks has nothing to play
  await page.locator('[data-kind=art]').click(); await page.locator('.gt').first().click();
  assert.ok(await page.locator('#gvplay').isHidden());
  await page.locator('#gvstrip button').nth(40).click();
  assert.match(await at(), /41 of 106$/);
  await page.locator('#gvx').click(); await page.locator('#gv').waitFor({state: 'hidden'});
}));

test('a link to a set opens it, and closing stays in the gallery', {skip}, () => open([ready], '/gallery?shell=0#set=' + hex(2), async page => {
  await page.locator('#gv').waitFor();
  assert.equal(await page.locator('#gvt').textContent(), 'Product');
  await page.locator('#gvx').click(); await page.locator('#gv').waitFor({state: 'hidden'});
  assert.equal(new URL(page.url()).pathname, '/gallery');
  assert.equal(await page.locator('.gt').count() >= 90, true);
}));

test('pictures found while the page is open appear by themselves', {skip}, async () => {
  const one = INDEX(); one.sets.length = 1; const more = INDEX();
  await open([{building: true, index: null}, {building: true, index: one}, {building: false, index: more}], '/gallery?shell=0', async (page, asked) => {
    await page.locator('.empty', {hasText: 'Collecting the pictures'}).waitFor();
    await page.locator('.gt').nth(2).waitFor({timeout: 9000});
    assert.match(await page.locator('#state').textContent(), /Looking for new pictures/);
    await page.waitForFunction(() => /111/.test(document.querySelector('#count').textContent), null, {timeout: 9000});
    assert.equal(await page.locator('#state').textContent(), '');
    await page.waitForTimeout(4500);
    assert.equal(asked.length, 3, 'it stops asking once the search has ended');
  });
});

test('new pictures never move the wall under a reader', {skip}, async () => {
  const later = INDEX(); later.sets.unshift(set(9, 'Cee', 'work', 'Fresh', 'Cee/Fresh', 1, 900)); later.count++;
  await open([{building: true, index: INDEX()}, {building: false, index: later}], '/gallery?shell=0', async page => {
    await page.locator('.gt').first().waitFor(); await page.mouse.wheel(0, 1500);
    await page.locator('#fresh').waitFor({state: 'attached'});
    await page.waitForFunction(() => !document.querySelector('#fresh').hidden, null, {timeout: 9000});
    assert.equal(await page.locator('#fresh').textContent(), 'Show 1 new picture');
    assert.match(await page.locator('#count').textContent(), /111/);
    await page.evaluate(() => document.querySelector('#fresh').click());
    assert.match(await page.locator('#count').textContent(), /112/);
  });
});

test('on a phone: two pictures fit beside a spine, swiping turns the page, nothing overflows', {skip}, () => open([ready], '/gallery?shell=0', async page => {
  await page.locator('.gt').first().waitFor();
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  assert.ok(await page.evaluate(() => { const [a, b] = document.querySelectorAll('.gt'); return Math.abs(a.getBoundingClientRect().top - b.getBoundingClientRect().top) < 2; }));
  await page.locator('.gt').first().tap();
  await page.evaluate(() => { const f = document.querySelector('#gvfig'), t = x => new Touch({identifier: 1, target: f, clientX: x, clientY: 300});
    f.dispatchEvent(new TouchEvent('touchstart', {touches: [t(300)], changedTouches: [t(300)]}));
    f.dispatchEvent(new TouchEvent('touchend', {touches: [], changedTouches: [t(120)]})); });
  assert.match(await page.locator('#gvs').textContent(), /2 of 3$/);
  assert.ok(await page.evaluate(() => { const i = document.querySelector('#gvimg').getBoundingClientRect(), f = document.querySelector('.gvfoot').getBoundingClientRect(); return i.bottom <= f.top + 1 && f.bottom <= innerHeight + 1; }));
}, {width: 390, height: 800}, {hasTouch: true, isMobile: true}));

test('Sandbox explains itself instead of showing Core pictures', {skip}, () => open([ready], '/gallery?shell=0&realm=sandbox', async (page, asked) => {
  await page.locator('.empty', {hasText: 'Switch to Core'}).waitFor();
  assert.equal(asked.length, 0);
}));
});
