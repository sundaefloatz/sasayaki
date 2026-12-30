const test = require('node:test');
const assert = require('node:assert/strict');

// SASA_TEST_URL points to _team/preview/serve.py, never the live library.
const base = process.env.SASA_TEST_URL;
const visible = loc => loc.evaluate(el => el.checkVisibility({opacityProperty:true, visibilityProperty:true}));

test('grid cards separate browsing, keyboard actions and bulk selection', {skip: !base && 'requires fixture preview'}, async () => {
  const {chromium} = require('playwright');
  const browser = await chromium.launch({executablePath: process.env.SASA_BROWSER || 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'});
  try {
    for (const touch of [false, true]) {
      const page = await browser.newPage({viewport:{width:touch ? 390 : 1024, height:900}, hasTouch:touch, reducedMotion:'reduce'});
      await page.route('**/*', r => new URL(r.request().url()).origin === new URL(base).origin ? r.continue() : r.abort());
      await page.goto(base + '/library?realm=core&shell=0');
      const card = page.locator('#grid .card').first();
      const control = sel => card.locator(sel);
      await control('.sub-chips').waitFor();
      for(const selector of ['#grid .card:not(.grp)', '#grid .card.grp', '#discoverRow .shelfcard']){
        const badge=page.locator(selector+' .art > .dur-badge').first();
        assert.ok(await visible(badge), selector+' shows duration before interaction');
        assert.match(await badge.textContent(), /^(?:\d+:)?\d{1,2}:\d{2}$/);
      }
      assert.equal(await visible(control('.cselect')), false, 'selection must be hidden while browsing');
      assert.equal(await visible(control('.play')), touch, 'only touch keeps play visible at rest');
      for (const sel of ['.layer-action','.cdots','.ctags','.cwiki']) {
        assert.equal(await visible(control(sel)), touch && sel === '.cdots', sel+' resting visibility');
      }
      assert.equal(await visible(control('.sub-chips')), true, 'subtitle languages stay on the jacket');
      if (!touch) {
        await card.hover();
        assert.ok(await visible(control('.card-extra')), 'hover reveals the card extras');
        assert.ok(await control('.cwiki').evaluate(el => {
          const r = el.getBoundingClientRect(), box = el.closest('.card-extra').getBoundingClientRect();
          return r.left >= box.left && r.right <= box.right && r.width > 0 &&
            el.contains(document.elementFromPoint(r.left + 2, r.top + r.height / 2));
        }), 'wiki link is fully inside the reveal and above the next row');
        await page.mouse.move(0, 0);
        // Enter through the tab sequence rather than manually focusing an invisible button.
        await page.locator('#manageBtn').focus();
        for (let i = 0; i < 25 && !await control('.play').evaluate(el => el === document.activeElement); i++) {
          await page.keyboard.press('Tab');
        }
        for (const sel of ['.play', '.cheart', '.cdots']) {
          assert.equal(await control(sel).evaluate(el => el === document.activeElement), true, 'Tab reaches ' + sel);
          assert.equal(await visible(control(sel)), true, sel + ' is visible when focused');
          assert.equal(await visible(control('.cselect')), false, 'focus does not opt into selection');
          await page.keyboard.press('Tab');
          assert.equal(await visible(control('.layer-action')), true, 'focus reveals the layer action');
        }
        assert.ok(await visible(control('.card-extra')), 'keyboard focus reveals the card extras');
        const manage = page.locator('#manageBtn');
        await manage.click();
        assert.equal(await visible(control('.cselect')), true, 'Manage reveals selection');
        // S1: Manage must not open the reveal panel, which would cover the next row's checkbox.
        await card.locator('.cselect').check();
        await card.hover();
        assert.equal(await visible(control('.card-extra')), false, 'Manage hides the reveal panel');
        const next = page.locator('#grid .card').nth(4);
        const nbox = await next.locator('.cselect').boundingBox();
        await page.mouse.click(nbox.x + nbox.width / 2, nbox.y + nbox.height / 2);
        assert.equal(Number(await page.locator('#selN').textContent()), 2, 'the click reaches the next row checkbox');
        assert.equal(await page.locator('#detail').evaluate(el => el.classList.contains('show')), false, 'the click is not swallowed into detail');
        await next.locator('.cselect').uncheck();
        await card.locator('.cselect').uncheck();
        const group = page.locator('#grid .card.grp').first();
        await group.locator('.cselect').check();
        assert.ok(Number(await page.locator('#selN').textContent()) > 1, 'group selects every version');
        await group.locator('.cselect').uncheck();
        assert.equal(await page.locator('#selN').textContent(), '0');
        await manage.click();
        assert.equal(await visible(control('.cselect')), false, 'leaving Manage restores browsing');
      }
      await page.close();
    }
  } finally { await browser.close(); }
});

function cardTest(name, touch, check) {
  test(name, {skip: !base && 'requires fixture preview'}, async () => {
    const browser = await require('playwright').chromium.launch({executablePath: process.env.SASA_BROWSER || 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'});
    try {
      const page = await browser.newPage({viewport:{width:touch ? 390 : 1024, height:900}, hasTouch:touch, reducedMotion:'reduce'});
      await page.route('**/*', r => {
        if (new URL(r.request().url()).origin !== new URL(base).origin) return r.abort();
        // Keep review/progress changes in this browser, not in the shared preview.
        if (r.request().method() === 'POST') return r.fulfill({json:{ok:true}});
        return r.continue();
      });
      await page.goto(base + '/library?realm=core&shell=0');
      await page.locator('#continueRow .cheart.on').waitFor({state:'attached'});
      await check(page);
    } finally { await browser.close(); }
  });
}

cardTest('only DLsite cards show editorial tags; timed triggers stay in details', false, async page => {
  const cards = page.locator('#grid .card');
  const rated = cards.filter({has:page.locator('.crating:not(.myr)')});
  assert.deepEqual({
    otherChips: await cards.first().locator('.ctags .ctag').count(),
    dlsiteHasTags: await rated.locator('.ctags [data-tag]').count() > 0,
    dlsiteTriggers: await rated.locator('.ctags .ctag.trig').count()
  }, {otherChips:0, dlsiteHasTags:true, dlsiteTriggers:0});
});

cardTest('shelves rest at cover and byline height with controls tucked away', false, async page => {
  // Progress and review responses can rebuild a shelf between separate browser reads.
  const shelves = await page.locator('.shelf-row:visible').evaluateAll(rows => rows.map(row => {
    const card = row.querySelector('.card:has(.cheart:not(.on))');
    const shown = sel => card.querySelector(sel).checkVisibility({opacityProperty:true, visibilityProperty:true});
    const height = card.getBoundingClientRect().height, cover = card.querySelector('.art').getBoundingClientRect().height;
    return {slim:cover > 0 && height - cover < 96, play:shown('.play'), heart:shown('.cheart'), options:shown('.cdots')};
  }));
  assert.ok(shelves.length, 'expected populated shelves');
  for (const shelf of shelves) assert.deepEqual(shelf,
    {slim:true, play:false, heart:false, options:false}, 'shelf must rest slim with controls hidden');
  // S2: the remaining-time pill is jacket furniture - inside .art, clear of the
  // subtitle chips and the byline.
  const pills = await page.evaluate(() => {
    const bad = [];
    for (const pill of document.querySelectorAll('.shelf-remain')) {
      const art = pill.closest('.art');
      if (!art) { bad.push('pill outside .art'); continue; }
      const pr = pill.getBoundingClientRect();
      for (const sib of [art.querySelector('.sub-chips'), pill.closest('.card').querySelector('.ccreator')]) {
        if (!sib) continue;
        const sr = sib.getBoundingClientRect();
        if (pr.left < sr.right && pr.right > sr.left && pr.top < sr.bottom && pr.bottom > sr.top)
          bad.push('pill overlaps ' + sib.className);
      }
    }
    return bad;
  });
  assert.deepEqual(pills, [], 'remaining-time pill stays on the jacket, clear of chips and byline');
  const card = page.locator('#continueRow .card').first();
  await card.locator('.play').focus();
  for (const sel of ['.play','.cheart','.cdots']) assert.ok(await visible(card.locator(sel)), 'keyboard reveals '+sel);
  await card.locator('.ctitle').click();
  for (const sel of ['#dtags [data-tag]','#dtags .trig','#dwiki']) assert.ok(await visible(page.locator(sel).first()), 'detail preserves '+sel);
});

cardTest('liked hearts stay filled at rest on grid and shelf', false, async page => {
  for (const container of ['#grid','#continueRow']) {
    const heart = page.locator(container+' .card').first().locator('.cheart');
    assert.equal(await visible(heart), true, container+' liked heart must be visible without hover or focus');
    assert.equal(await heart.locator('svg').getAttribute('fill'), 'currentColor');
    assert.equal(await visible(page.locator(container+' .cheart:not(.on)').first()), false, 'unliked heart stays tucked away');
  }
});

cardTest('touch options and likes do not play; only Play starts the work', true, async page => {
  const media = page.locator('#au');
  for (const container of ['#grid','#continueRow']) {
    const card = page.locator(container+' .card').first(), dots = card.locator('.cdots');
    await dots.scrollIntoViewIfNeeded();
    const box = await dots.boundingBox();
    // Tap the actual screen coordinate; an invisible, pointer-transparent menu
    // must not turn this tap into a play on the underlying cover.
    await page.touchscreen.tap(box.x+box.width/2, box.y+box.height/2);
    assert.equal(await media.getAttribute('src'), null, 'tapping options must not load playback');
    const like = page.locator('.cardmenu.show [data-act="like"]');
    assert.ok(await like.isVisible(), 'one tap opens a menu with the like action');
    // S1: the menu is a floating .cardmenu; the tap must not also reveal the
    // grid's hover panel, which focus-within would pin open over the next row.
    if (container === '#grid') assert.equal(await visible(card.locator('.card-extra')), false, 'options tap keeps the hover panel closed');
    const before = await card.locator('.cheart').getAttribute('aria-pressed');
    await like.tap();
    assert.notEqual(await card.locator('.cheart').getAttribute('aria-pressed'), before);
    await card.locator('.art').tap({position:{x:12,y:38}});
    assert.equal(await media.getAttribute('src'), null, 'liking and browsing leave playback idle');
    assert.ok(await page.locator('#detail.show').isVisible(), 'bare cover opens the work');
    await page.locator('#dx').tap();
  }
  const play = page.locator('#continueRow .play').first(), box = await play.boundingBox();
  assert.deepEqual([box.width,box.height], [40,40]);
  await play.tap();
  assert.match(await media.getAttribute('src'), /^\/audio\?id=/);
});
