import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync(new URL('../artwork-retry.js', import.meta.url), 'utf8');
function fixture(responses) {
  const timers = new Map(), calls = [];
  let sequence = 0, now = 1000;
  const context = {
    window: {},
    Date: {now: () => now},
    setTimeout(callback, delay) { const id = ++sequence; timers.set(id, {callback, delay}); return id; },
    clearTimeout(id) { timers.delete(id); },
    fetch: async url => {calls.push(url); return {ok:true,json:async()=>responses.shift() || {status:'queued'}};},
  };
  vm.runInNewContext(source, context);
  return {watch:context.window.SasaArtworkRetry.watch, calls, timers,
    async tick() { const [id, timer] = timers.entries().next().value; timers.delete(id); now += timer.delay; await timer.callback(); },
    advance(ms) {now += ms;},
  };
}

test('one poll per canonical work and realm not per card', async () => {
  const f = fixture([{status:'ready'}]), ready = [];
  f.watch({id:'Creator\\clip.m4a',realm:'core',ready:url=>ready.push(url)});
  f.watch({id:'Creator/clip.m4a',realm:'core',ready:url=>ready.push(url)});
  assert.equal(f.timers.size, 1);
  await f.tick();
  assert.equal(f.calls.length, 1);
  assert.equal(ready.length, 2);
  assert.match(ready[0], /v=/);
  assert.equal(f.timers.size, 0);
});

test('cancelled cards cannot be repainted by a late response', async () => {
  const f = fixture([{status:'ready'}]);
  let painted = false;
  const cancel = f.watch({id:'Creator/clip.m4a',ready:()=>painted=true});
  cancel();
  assert.equal(f.timers.size, 0);
  assert.equal(painted, false);
});

test('pending retries are bounded and do not mix realms', async () => {
  const f = fixture([]);
  f.watch({id:'Creator/clip.m4a',realm:'core',ready:()=>{}});
  for (let index=0;index<5;index++) await f.tick();
  assert.equal(f.calls.length, 5);
  assert.equal(f.timers.size, 0);
  f.watch({id:'Creator/clip.m4a',realm:'core',ready:()=>{}});
  assert.equal(f.timers.size, 0);
  f.watch({id:'Creator/clip.m4a',realm:'sandbox',ready:()=>{}});
  assert.equal(f.timers.size, 1);
});

test('terminal missing art can retry after expiry without an endless timer', async () => {
  const f = fixture([{status:'missing',retryAfter:60},{status:'ready'}]);
  f.watch({id:'Creator/clip.m4a',ready:()=>{}});
  await f.tick();
  assert.equal(f.timers.size, 0);
  f.watch({id:'Creator/clip.m4a',ready:()=>{}});
  assert.equal(f.timers.size, 0);
  f.advance(61000);
  f.watch({id:'Creator/clip.m4a',ready:()=>{}});
  assert.equal(f.timers.size, 1);
  await f.tick();
  assert.equal(f.calls.length, 2);
});
