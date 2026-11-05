/* Shared by standalone library and shell. One bounded poll sequence per work, no blank frame. */
(function (host) {
  'use strict';
  const jobs = new Map(), delays = [3000, 10000, 30000, 60000, 120000];
  const keyOf = id => String(id || '').replace(/\\/g, '/');
  function watch({id, realm = 'core', ready}) {
    const workId = keyOf(id), key = realm + '\0' + workId;
    if (!workId || workId.startsWith('remote:') || typeof ready !== 'function') return () => {};
    let job = jobs.get(key);
    if (job && job.until && job.until <= Date.now()) { jobs.delete(key); job = null; }
    if (job && job.until) return () => {};
    if (!job) {
      if (jobs.size >= 512) {
        for (const [oldKey, oldJob] of jobs) {
          if (!oldJob.listeners.size) { jobs.delete(oldKey); break; }
        }
        if (jobs.size >= 512) return () => {};
      }
      job = {id: workId, realm, listeners: new Set(), attempt: 0, timer: null, until: 0};
      jobs.set(key, job);
      job.timer = setTimeout(() => poll(key, job), delays[0]);
    }
    job.listeners.add(ready);
    return () => {
      job.listeners.delete(ready);
      if (!job.listeners.size) {
        clearTimeout(job.timer);
        if (jobs.get(key) === job) jobs.delete(key);
      }
    };
  }
  async function poll(key, job) {
    if (jobs.get(key) !== job || !job.listeners.size) return;
    let status = null;
    try {
      const response = await fetch('/thumb?id=' + encodeURIComponent(job.id) + '&realm=' + encodeURIComponent(job.realm) + '&status=1', {cache:'no-store'});
      if (response.ok) status = await response.json();
    } catch (_) { /* a transient network error consumes a retry, never clears the fallback */ }
    if (jobs.get(key) !== job || !job.listeners.size) return;
    if (status && status.status === 'ready') {
      jobs.delete(key);
      const url = '/thumb?id=' + encodeURIComponent(job.id) + '&realm=' + encodeURIComponent(job.realm) + '&v=' + Date.now();
      for (const ready of job.listeners) { try { ready(url); } catch (_) {} }
      job.listeners.clear();
      return;
    }
    if (status && ['missing','failed'].includes(status.status)) {
      job.until = Date.now() + Math.max(30000, Math.min(21600000, (Number(status.retryAfter) || 300) * 1000));
      job.listeners.clear();
      return;
    }
    job.attempt++;
    if (job.attempt >= delays.length) {
      job.until = Date.now() + 30000;
      job.listeners.clear();
      return;
    }
    job.timer = setTimeout(() => poll(key, job), delays[job.attempt]);
  }
  host.SasaArtworkRetry = {watch};
})(typeof window === 'object' ? window : globalThis);
