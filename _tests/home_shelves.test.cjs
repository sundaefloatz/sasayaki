const test = require('node:test');
const assert = require('node:assert/strict');

// SASA_TEST_URL points to _team/preview/serve.py, never the live library.
const base = process.env.SASA_TEST_URL;
const EXE = process.env.SASA_BROWSER || 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';

// The exact client-side comparator home.html uses after `LIB=d||[]` (mirror of library.html's
// 'added' sort): `added` desc for dated rows, undated keep index position (stable).
const addedCmp = (a, b) => {
  const aa = a[0].added || 0, ba = b[0].added || 0;
  if (aa && ba) return ba - aa;
  if (aa !== ba) return aa ? -1 : 1;
  return a[1] - b[1];
};
const nonDlsite = w => String(w.id).indexOf('DLsite') < 0;

test('home shelves order newest arrivals first regardless of server order', {skip: !base && 'requires fixture preview'}, async () => {
  const {chromium} = require('playwright');
  const browser = await chromium.launch({executablePath: EXE});
  try {
    const context = await browser.newContext({viewport:{width:1024, height:900}});
    const page = await context.newPage();

    // Read the real fixture catalogue once (it serves added-desc = newest-first), then serve the
    // page a deliberately OLDEST-first copy so only the client-side sort can recover order.
    const res = await context.request.get(base + '/library.json?realm=core');
    const parsed = await res.json();
    const original = Array.isArray(parsed) ? parsed : parsed.works;
    const expected = [...original].map((w, i) => [w, i]).sort(addedCmp).map(x => x[0])
      .filter(nonDlsite).slice(0, 14).map(w => w.id);
    const newestId = original[0].id;   // fixture's first row is the newest work
    const reversed = [...original].reverse();

    await page.route('**/*', route => {
      const url = route.request().url();
      if (new URL(url).origin !== new URL(base).origin) return route.abort();
      if (url.includes('/library.json')) return route.fulfill({json: reversed});
      if (route.request().method() === 'POST') return route.fulfill({json: {ok: true}});
      return route.continue();
    });

    await page.goto(base + '/home?realm=core&shell=0');
    await page.locator('#row-recent .rcard').nth(13).waitFor();
    const ids = await page.locator('#row-recent .rcard').evaluateAll(cards => cards.map(c => c.dataset.id));
    assert.deepEqual(ids, expected, 'row-recent shows newest arrivals first (added desc)');

    // Order-only hero sanity: the first hero slide is the newest work, not a stale pick.
    await page.locator('#hero .hslide').first().waitFor();
    const heroPlay = new URL(await page.locator('#hero .hslide').first().getAttribute('href'), base).searchParams.get('play');
    assert.equal(heroPlay, newestId, 'hero leads with the newest work');
  } finally { await browser.close(); }
});