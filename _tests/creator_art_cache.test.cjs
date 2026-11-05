'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {create} = require('../creator-art-cache.js');

function fixture(options = {}) {
  let clock = 0, serial = 0;
  const images = [], tiles = [], timers = new Map();
  const cache = create({
    createImage() {
      const image = {naturalWidth: 4000, naturalHeight: 2000, onload: null, onerror: null, src: ''};
      images.push(image); return image;
    },
    createCanvas(width, height) {
      const tile = {width, height, draws: 0, getContext() { return {drawImage() { tile.draws++; }}; }};
      tiles.push(tile); return tile;
    },
    setTimeout(fn, ms) { const id = ++serial; timers.set(id, {fn, at: clock + ms}); return id; },
    clearTimeout(id) { timers.delete(id); }, now: () => clock,
    ...options,
  });
  function advance(ms) {
    const end = clock + ms;
    for (;;) {
      const next = [...timers.entries()].filter(([, entry]) => entry.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
      if (!next) break;
      clock = next[1].at; timers.delete(next[0]); next[1].fn();
    }
    clock = end;
  }
  function target() { return {isConnected: true}; }
  function add(key, canvas = target(), work = {id: key}, callback = () => {}) {
    return cache.request(key, '/' + key + '.jpg', canvas, work, callback);
  }
  function load(image = images.at(-1)) { const callback = image.onload; assert.equal(typeof callback, 'function'); callback(); }
  return {cache, images, tiles, timers, target, add, load, advance};
}

test('200 creators retain at most 24 downscaled thumbnails and release every original image', () => {
  const f = fixture(); let painted = 0;
  for (let i = 0; i < 200; i++) {
    f.add('creator-' + i, f.target(), {id: i}, tile => {
      assert.equal(tile.width, 192); assert.equal(tile.height, 96); painted++;
    });
    f.load();
    const image = f.images.at(-1);
    assert.equal(image.src, ''); assert.equal(image.onload, null); assert.equal(image.onerror, null);
    assert.ok(f.cache.stats().cached <= 24);
    assert.ok(f.cache.stats().pixels <= 24 * 192 * 192);
    assert.equal(f.timers.size, 0);
  }
  assert.equal(painted, 200);
  assert.equal(f.cache.stats().cached, 24);
  assert.equal(f.tiles.filter(tile => tile.width > 0).length, 24);
  assert.equal(f.cache.stats().waiters, 0);
});

test('creator deduplication shares one load; detaching a paged-out canvas releases its waiter', () => {
  const f = fixture(); const a = f.target(), b = f.target(); let paints = 0;
  f.add('same', a, {}, () => paints++); f.add('same', b, {}, () => paints++);
  assert.equal(f.images.length, 1); assert.equal(f.cache.stats().waiters, 2);
  f.cache.detach(a); a.isConnected = false;
  assert.equal(f.cache.stats().waiters, 1);
  f.load(); assert.equal(paints, 1); assert.equal(f.cache.stats().waiters, 0);
});

test('repeated paging cancels orphaned images and late completion cannot repaint removed cards', () => {
  const f = fixture(); let paints = 0;
  const late = [];
  for (let page = 0; page < 50; page++) {
    const canvas = f.target(); f.add('page-' + page, canvas, {}, () => paints++);
    const image = f.images.at(-1); late.push(image.onload);
    canvas.isConnected = false; f.cache.detach(canvas);
    assert.equal(f.cache.stats().pending, 0); assert.equal(f.cache.stats().waiters, 0);
    assert.equal(image.src, ''); assert.equal(image.onload, null); assert.equal(image.onerror, null);
    assert.equal(f.timers.size, 0);
  }
  late.forEach(callback => callback());
  assert.equal(paints, 0); assert.equal(f.cache.stats().cached, 0);
});

test('reused canvas never receives old art, including an old cancellation handle', () => {
  const f = fixture(); const canvas = f.target(); const painted = [];
  const cancelA = f.add('a', canvas, {id: 'a'}, () => painted.push('a'));
  const oldLoad = f.images[0].onload;
  f.add('b', canvas, {id: 'b'}, () => painted.push('b'));
  cancelA(); oldLoad(); f.load(f.images[1]);
  assert.deepEqual(painted, ['b']);
});

test('a reused canvas is safe when another subscriber synchronously changes its request', () => {
  const f = fixture(); const a = f.target(), b = f.target(); const painted = [];
  f.add('same', a, {}, () => { painted.push('a'); f.add('new', b, {}, () => painted.push('new')); });
  f.add('same', b, {}, () => painted.push('stale'));
  f.load(f.images[0]); assert.deepEqual(painted, ['a']);
  f.load(f.images[1]); assert.deepEqual(painted, ['a', 'new']);
});

test('parallel loads, queued jobs and waiter registrations have hard bounds', () => {
  const f = fixture({maxPending: 2, maxQueued: 3, maxWaiters: 4});
  for (let i = 0; i < 100; i++) f.add('creator-' + i);
  assert.deepEqual(f.cache.stats(), {cached: 0, pending: 2, queued: 2, waiters: 4, failures: 0, pixels: 0, disposed: false});
  assert.equal(f.images.length, 2); assert.equal(f.timers.size, 2);
  f.load(f.images[0]); assert.equal(f.images.length, 3); assert.equal(f.cache.stats().pending, 2);
  const g = fixture({maxPending: 2, maxQueued: 3, maxWaiters: 20});
  for (let i = 0; i < 100; i++) g.add('creator-' + i);
  assert.equal(g.cache.stats().pending, 2); assert.equal(g.cache.stats().queued, 3);
  assert.equal(g.cache.stats().waiters, 5);
});

test('errors and timeouts clear all references and suppress repeated requests during cooldown', () => {
  const f = fixture({timeoutMs: 100, cooldownMs: 1000, maxFailures: 3}); let painted = 0;
  f.add('broken', f.target(), {}, () => painted++);
  const image = f.images[0], oldLoad = image.onload; image.onerror();
  for (let i = 0; i < 20; i++) f.add('broken');
  assert.equal(f.images.length, 1); assert.equal(f.cache.stats().pending, 0); assert.equal(f.cache.stats().waiters, 0);
  assert.equal(image.src, ''); assert.equal(image.onload, null); assert.equal(image.onerror, null);
  oldLoad(); assert.equal(painted, 0);
  f.advance(1000); f.add('broken'); assert.equal(f.images.length, 2);
  f.advance(100); assert.equal(f.cache.stats().pending, 0); assert.equal(f.cache.stats().waiters, 0);
  assert.equal(f.timers.size, 0);
  for (let i = 0; i < 10; i++) { f.add('error-' + i); f.images.at(-1).onerror(); }
  assert.equal(f.cache.stats().failures, 3);
});

test('LRU hits do not decode another image and eviction releases the least recently used tile', () => {
  const f = fixture({maxEntries: 2});
  f.add('a'); f.load(); const a = f.tiles[0];
  f.add('b'); f.load(); const b = f.tiles[1];
  let hit = null; f.add('a', f.target(), {}, tile => { hit = tile; });
  assert.equal(f.images.length, 2); assert.equal(hit, a);
  f.add('c'); f.load(); assert.equal(b.width, 0); assert.equal(b.height, 0); assert.equal(a.width, 192);
});

test('changing the URL of a creator invalidates an old load and cached tile', () => {
  const f = fixture(); const a = f.target(), b = f.target(); let oldPaints = 0, newPaints = 0;
  f.cache.request('creator', '/old.jpg', a, {}, () => oldPaints++); const oldLoad = f.images[0].onload;
  f.cache.request('creator', '/new.jpg', b, {}, () => newPaints++);
  oldLoad(); f.load(f.images[1]); assert.equal(oldPaints, 0); assert.equal(newPaints, 1);
  const tile = f.tiles[0];
  f.cache.request('creator', '/newer.jpg', b, {}, () => newPaints++);
  assert.equal(tile.width, 0); f.load(); assert.equal(newPaints, 2);
});

test('dispose releases pending and cached artwork, rejects new work, and makes late events harmless', () => {
  const f = fixture(); let paints = 0;
  f.add('cached'); f.load(); const tile = f.tiles[0];
  f.add('pending', f.target(), {}, () => paints++); const image = f.images.at(-1), late = image.onload;
  f.cache.dispose(); f.cache.dispose(); late(); f.add('later');
  assert.deepEqual(f.cache.stats(), {cached: 0, pending: 0, queued: 0, waiters: 0, failures: 0, pixels: 0, disposed: true});
  assert.equal(paints, 0); assert.equal(tile.width, 0); assert.equal(image.src, ''); assert.equal(f.timers.size, 0);
  assert.equal(f.images.length, 2);
});

test('invalid dimensions or a missing canvas context leave graceful fallback and release original image', () => {
  const f = fixture(); f.add('bad'); f.images[0].naturalWidth = 0; f.load();
  assert.equal(f.cache.stats().cached, 0); assert.equal(f.cache.stats().failures, 1); assert.equal(f.images[0].src, '');
  const g = fixture({createCanvas: (width, height) => ({width, height, getContext: () => null})});
  g.add('bad-context'); g.load(); assert.equal(g.cache.stats().cached, 0); assert.equal(g.cache.stats().failures, 1);
});

test('repeat subscription for the same canvas and work does not restart the image request', () => {
  const f = fixture(); const canvas = f.target(), work = {}; let stale = 0, current = 0;
  f.add('same', canvas, work, () => stale++); f.add('same', canvas, work, () => current++);
  assert.equal(f.images.length, 1); assert.equal(f.cache.stats().waiters, 1);
  f.load(); assert.equal(stale, 0); assert.equal(current, 1);
});

test('browser script exports the same factory without relying on CommonJS or a DOM at load time', () => {
  const context = vm.createContext({});
  vm.runInContext(fs.readFileSync(require.resolve('../creator-art-cache.js'), 'utf8'), context);
  assert.equal(typeof context.SasaCreatorArtCache.create, 'function');
});

test('thumbnail dimensions preserve portrait aspect ratio and never exceed 256 pixels', () => {
  const f = fixture({thumbnailSize: 4096});
  f.add('portrait'); f.images[0].naturalWidth = 2000; f.images[0].naturalHeight = 4000; f.load();
  assert.equal(f.tiles[0].width, 128); assert.equal(f.tiles[0].height, 256);
});

test('disconnected or externally reused canvases stay untouched without interrupting other subscribers', () => {
  const f = fixture(); const gone = f.target(), reused = f.target(), bad = f.target(), good = f.target(); let paints = 0;
  const oldWork = {};
  f.add('same', gone, {}, () => paints++);
  f.add('same', reused, oldWork, () => paints++);
  f.add('same', bad, {}, () => { throw Error('consumer error'); });
  f.add('same', good, {}, () => paints++);
  gone.isConnected = false; reused._cw = {};
  const late = f.images[0].onload; f.load(); late();
  assert.equal(paints, 1); assert.equal(f.cache.stats().waiters, 0);
});

test('native image source removal is used when available', () => {
  let removed = 0;
  const f = fixture(); f.add('native');
  f.images[0].removeAttribute = name => { assert.equal(name, 'src'); removed++; f.images[0].src = ''; };
  f.load(); assert.equal(removed, 1); assert.equal(f.images[0].onload, null); assert.equal(f.images[0].onerror, null);
});
