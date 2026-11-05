/* Bounded creator-art thumbnails. Consumers paint the supplied tile immediately;
   tiles are owned by this cache and may be released on eviction. */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.SasaCreatorArtCache = api;
})(typeof globalThis === 'object' ? globalThis : this, function () {
  'use strict';
  function create(options = {}) {
    const positive = (value, fallback) => Number.isFinite(value) && value >= 1 ? Math.floor(value) : fallback;
    const limit = positive(options.maxEntries, 24);
    const parallel = positive(options.maxPending, 4);
    const jobLimit = parallel + positive(options.maxQueued, 48);
    const waiterLimit = positive(options.maxWaiters, 160);
    const failureLimit = positive(options.maxFailures, 64);
    const size = Math.min(256, positive(options.thumbnailSize, 192));
    const timeoutMs = positive(options.timeoutMs, 10000);
    const cooldownMs = positive(options.cooldownMs, 60000);
    const imageFactory = options.createImage || (() => new Image());
    const canvasFactory = options.createCanvas || ((width, height) => {
      const canvas = document.createElement('canvas'); canvas.width = width; canvas.height = height; return canvas;
    });
    const later = options.setTimeout || ((fn, ms) => setTimeout(fn, ms));
    const cancelLater = options.clearTimeout || (id => clearTimeout(id));
    const now = options.now || (() => Date.now());
    const cache = new Map(), jobs = new Map(), failures = new Map();
    let byCanvas = new WeakMap(), versions = new WeakMap(), active = 0, waiterCount = 0, disposed = false;

    function releaseTile(tile) { if (tile) { tile.width = 0; tile.height = 0; } }
    function releaseOriginal(job) {
      if (job.timer != null) { cancelLater(job.timer); job.timer = null; }
      const image = job.image; job.image = null;
      if (image) {
        image.onload = image.onerror = null;
        // Remove callbacks first: clearing src can synchronously emit an error in some hosts.
        try { if (typeof image.removeAttribute === 'function') image.removeAttribute('src'); else image.src = ''; } catch (_) {}
      }
    }
    function forgetWaiter(waiter) {
      if (byCanvas.get(waiter.canvas) === waiter) byCanvas.delete(waiter.canvas);
      if (waiter.job.waiters.delete(waiter)) waiterCount--;
    }
    function removeJob(job) {
      if (jobs.get(job.key) !== job) return;
      jobs.delete(job.key);
      if (job.state === 'loading') active--;
      job.state = 'done';
      releaseOriginal(job);
      for (const waiter of job.waiters) forgetWaiter(waiter);
    }
    function rememberFailure(job) {
      failures.delete(job.key);
      failures.set(job.key, {url: job.url, until: now() + cooldownMs});
      while (failures.size > failureLimit) failures.delete(failures.keys().next().value);
    }
    function fail(job) {
      if (disposed || jobs.get(job.key) !== job) return;
      rememberFailure(job); removeJob(job); pump();
    }
    function succeed(job) {
      if (disposed || jobs.get(job.key) !== job || job.state !== 'loading') return;
      let tile;
      try {
        const image = job.image;
        const width = Number(image.naturalWidth || image.width), height = Number(image.naturalHeight || image.height);
        if (!(width > 0 && height > 0 && Number.isFinite(width) && Number.isFinite(height))) throw Error('Invalid artwork dimensions');
        const scale = Math.min(1, size / Math.max(width, height));
        tile = canvasFactory(Math.max(1, Math.round(width * scale)), Math.max(1, Math.round(height * scale)));
        const context = tile.getContext('2d');
        if (!context) throw Error('Canvas unavailable');
        context.drawImage(image, 0, 0, tile.width, tile.height);
      } catch (_) { releaseTile(tile); fail(job); return; }
      const ready = [...job.waiters].filter(waiter => byCanvas.get(waiter.canvas) === waiter && waiter.canvas.isConnected !== false);
      removeJob(job);
      failures.delete(job.key);
      const old = cache.get(job.key); if (old) releaseTile(old.tile);
      cache.delete(job.key); cache.set(job.key, {url: job.url, tile});
      while (cache.size > limit) {
        const key = cache.keys().next().value; releaseTile(cache.get(key).tile); cache.delete(key);
      }
      // A callback may synchronously request another image or dispose this cache.
      for (const waiter of ready) {
        if (disposed || waiter.canvas.isConnected === false || versions.get(waiter.canvas) !== waiter.version) continue;
        if ('_cw' in waiter.canvas && waiter.canvas._cw !== waiter.work) continue;
        try { waiter.ready(tile, waiter.canvas, waiter.work); } catch (_) {}
      }
      pump();
    }
    function pump() {
      if (disposed) return;
      for (const job of jobs.values()) {
        if (active >= parallel) break;
        if (job.state !== 'queued') continue;
        job.state = 'loading'; active++;
        try {
          job.image = imageFactory();
          job.image.onload = () => succeed(job);
          job.image.onerror = () => fail(job);
          job.timer = later(() => fail(job), timeoutMs);
          job.image.src = job.url;
        } catch (_) { fail(job); }
      }
    }
    function detach(canvas) {
      if (canvas && (typeof canvas === 'object' || typeof canvas === 'function')) versions.delete(canvas);
      const waiter = canvas && byCanvas.get(canvas);
      if (!waiter) return;
      const job = waiter.job;
      forgetWaiter(waiter);
      if (!job.waiters.size) removeJob(job);
      pump();
    }
    function request(key, url, canvas, work, onReady) {
      if (!canvas || (typeof canvas !== 'object' && typeof canvas !== 'function')) return () => {};
      const prior = byCanvas.get(canvas);
      if (prior && prior.job.key === key && prior.job.url === url && prior.work === work && typeof onReady === 'function') {
        prior.ready = onReady;
        return () => { if (byCanvas.get(canvas) === prior) detach(canvas); };
      }
      detach(canvas);
      if (disposed || !key || !url || typeof onReady !== 'function' || canvas.isConnected === false) return () => {};
      const version = {}; versions.set(canvas, version);
      const hit = cache.get(key);
      if (hit && hit.url === url) {
        cache.delete(key); cache.set(key, hit);
        if (!('_cw' in canvas) || canvas._cw === work) { try { onReady(hit.tile, canvas, work); } catch (_) {} }
        return () => {};
      }
      if (hit) { releaseTile(hit.tile); cache.delete(key); }
      const time = now();
      for (const [failedKey, failure] of failures) if (failure.until <= time) failures.delete(failedKey);
      const failure = failures.get(key);
      if (failure && failure.url === url) return () => {};
      let job = jobs.get(key);
      if (job && job.url !== url) { removeJob(job); job = null; }
      if (waiterCount >= waiterLimit || (!job && jobs.size >= jobLimit)) { pump(); return () => {}; }
      if (!job) { job = {key, url, state: 'queued', image: null, timer: null, waiters: new Set()}; jobs.set(key, job); }
      const waiter = {canvas, work, ready: onReady, job, version};
      job.waiters.add(waiter); waiterCount++; byCanvas.set(canvas, waiter);
      pump();
      return () => { if (byCanvas.get(canvas) === waiter) detach(canvas); };
    }
    function dispose() {
      if (disposed) return;
      disposed = true;
      for (const job of jobs.values()) removeJob(job);
      for (const entry of cache.values()) releaseTile(entry.tile);
      cache.clear(); failures.clear(); byCanvas = new WeakMap(); versions = new WeakMap();
    }
    function stats() {
      let pixels = 0; for (const entry of cache.values()) pixels += entry.tile.width * entry.tile.height;
      return {cached: cache.size, pending: active, queued: jobs.size - active, waiters: waiterCount, failures: failures.size, pixels, disposed};
    }
    return {request, detach, dispose, stats};
  }
  return {create};
});
