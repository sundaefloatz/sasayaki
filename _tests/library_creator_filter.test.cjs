const test = require('node:test');
const assert = require('node:assert/strict');

// SASA_TEST_URL points to _team/preview/serve.py, never the live library. The catalog
// is rewritten on the wire so the shared fixture isn't touched and the creator names
// (one with a space, one CJK, one "Aki*" ambiguity trio) are deterministic.
const base = process.env.SASA_TEST_URL;

function makeWorks(specs) {
  const works = [];
  for (const [creator, n] of specs) {
    for (let i = 0; i < n; i++) {
      works.push({
        id: `${creator}/${i}.m4a`,
        base: `${creator} piece ${i + 1}`,
        title: `${creator} piece ${i + 1}`,
        creator,
        kind: 'audio',
        dur: 600 + i,
        date: `2026-11-${String(28 - i).padStart(2, '0')}`,
        added: 1795824000 - i * 86400,
        platform: 'youtube',
        tags: ['field-recording'],
        subs: ['ja'],
      });
    }
  }
  return works;
}

async function newPage(browser, base, works, url) {
  const page = await browser.newPage({ viewport: { width: 1024, height: 900 }, reducedMotion: 'reduce' });
  await page.route('**/*', r => {
    const u = new URL(r.request().url());
    if (u.origin !== new URL(base).origin) return r.abort();
    if (r.request().method() === 'POST') return r.fulfill({ json: { ok: true } });
    if (u.pathname === '/library.json') return r.fulfill({ json: works });
    return r.continue();
  });
  await page.goto(base + url);
  return page;
}

test('creator byline filters to that creator, one-chip clear, back restores, no playback', { skip: !base && 'requires fixture preview' }, async () => {
  const { chromium } = require('playwright');
  const browser = await chromium.launch({ executablePath: process.env.SASA_BROWSER || 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe' });
  try {
    const works = makeWorks([['Aki Test', 4], ['例の声', 4], ['Quiet Room', 3]]);
    const page = await newPage(browser, base, works, '/library?realm=core&shell=0');

    const grid = page.locator('#grid .card');
    const chip = page.locator('#activefilter .afpill');
    const gridCreators = () => grid.locator('.ccreator .creator-name').allTextContents();
    await page.waitForFunction(() => document.querySelectorAll('#grid .card').length >= 11);

    // everything is present before the click
    assert.deepEqual((await gridCreators()).sort(), ['Aki Test', 'Aki Test', 'Aki Test', 'Aki Test', 'Quiet Room', 'Quiet Room', 'Quiet Room', '例の声', '例の声', '例の声', '例の声'].sort());

    // --- space-containing name: byline click filters to exactly that creator ---
    await grid.locator('.ccreator', { hasText: 'Aki Test' }).first().click();
    await page.waitForFunction(() => document.querySelectorAll('#grid .card').length === 4
      && [...document.querySelectorAll('#grid .ccreator .creator-name')].every(el => el.textContent === 'Aki Test'));
    assert.deepEqual(await gridCreators(), ['Aki Test', 'Aki Test', 'Aki Test', 'Aki Test']);
    assert.match(await chip.textContent(), /creator:\s*Aki Test/, 'chip reads creator: <name>');
    // byline must never start playback
    assert.equal(await page.locator('#au').evaluate(el => el.paused), true);
    assert.ok(!(await page.locator('#au').getAttribute('src')), 'byline click must not set an audio source');

    // --- CJK name works through the same path after a clear ---
    await chip.click();
    await page.waitForFunction(() => document.querySelectorAll('#grid .card').length >= 11);
    assert.equal(await chip.count(), 0, 'chip cleared');
    await grid.locator('.ccreator', { hasText: '例の声' }).first().click();
    await page.waitForFunction(() => document.querySelectorAll('#grid .card').length === 4
      && [...document.querySelectorAll('#grid .ccreator .creator-name')].every(el => el.textContent === '例の声'));
    assert.deepEqual(await gridCreators(), ['例の声', '例の声', '例の声', '例の声']);
    assert.match(await chip.textContent(), /creator:\s*例の声/);

    // --- URL/pushState contract is shared with the filter setters ---
    const url = new URL(page.url());
    assert.equal(url.pathname, '/library');
    assert.equal(decodeURIComponent(url.searchParams.get('inc_creator')), '例の声');

    // --- one-chip clear returns to everything ---
    await chip.click();
    await page.waitForFunction(() => document.querySelectorAll('#grid .card').length >= 11);
    assert.equal(await chip.count(), 0);

    // --- browser Back restores the filtered state ---
    await page.evaluate(() => history.back());
    await page.waitForFunction(() => document.querySelectorAll('#grid .card').length === 4
      && [...document.querySelectorAll('#grid .ccreator .creator-name')].every(el => el.textContent === '例の声'));
    assert.match(await chip.textContent(), /creator:\s*例の声/);
  } finally {
    await browser.close();
  }
});

test('deep-link q=creator:"…" promotes to the exact facet: chip, header count, no substring bleed', { skip: !base && 'requires fixture preview' }, async () => {
  const { chromium } = require('playwright');
  const browser = await chromium.launch({ executablePath: process.env.SASA_BROWSER || 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe' });
  try {
    // Aki / Aki Test / Aki "Q" Test all share the "Aki" substring; only the exact facet keeps them apart.
    const works = makeWorks([['Aki Test', 2], ['Aki', 1], ['Aki "Q" Test', 1]]);

    // quoted space-name deep link: chip + header + exactly Aki Test
    let page = await newPage(browser, base, works, '/library?q=' + encodeURIComponent('creator:"Aki Test"') + '&realm=core&shell=0');
    await page.waitForFunction(() => document.querySelectorAll('#grid .card').length === 2
      && [...document.querySelectorAll('#grid .ccreator .creator-name')].every(el => el.textContent === 'Aki Test'));
    assert.match(await page.locator('#activefilter .afpill').textContent(), /creator:\s*Aki Test/);
    assert.ok(await page.locator('#filterHead').isVisible(), 'filtered-view header is visible on a deep link');
    assert.match(await page.locator('#filterHead .fhc').textContent(), /Aki Test · 2 works/, 'header shows the true count, not 0 works');
    await page.close();

    // bare prefix "Aki" matches only the creator literally named Aki — exact facet, no substring bleed
    page = await newPage(browser, base, works, '/library?q=' + encodeURIComponent('creator:"Aki"') + '&realm=core&shell=0');
    await page.waitForFunction(() => document.querySelectorAll('#grid .card').length === 1
      && [...document.querySelectorAll('#grid .ccreator .creator-name')].every(el => el.textContent === 'Aki'));
    assert.match(await page.locator('#activefilter .afpill').textContent(), /creator:\s*Aki/);
    assert.match(await page.locator('#filterHead .fhc').textContent(), /Aki · 1 work/);
    await page.close();
  } finally {
    await browser.close();
  }
});
