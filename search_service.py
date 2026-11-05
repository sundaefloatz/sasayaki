"""Shared, opt-in web search. SearXNG contract: https://docs.searxng.org/dev/search_api.html

No paid fallback. Queries are explicit, bounded strings; cache stores hashes, not query text.
Settings are non-secret. Future keyed adapters must obtain secrets directly from the vault.
"""
import hashlib
import html
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import paths


class SearchError(RuntimeError):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def settings():
    default = {'provider': 'searxng', 'enabled': False, 'endpoint': '', 'limitPerMinute': 20}
    try:
        with open(Path(paths.DATA) / 'search_settings.json', encoding='utf-8') as f:
            default.update({k: v for k, v in json.load(f).items() if k in default})
    except (OSError, ValueError, AttributeError):
        pass
    endpoint = os.environ.get('SASAYAKI_SEARXNG_URL')
    if endpoint and not default.get('endpoint'):
        default['endpoint'] = endpoint
    return default


def endpoint_url(value):
    u = urllib.parse.urlsplit(str(value).strip())
    if u.scheme not in ('http', 'https') or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise ValueError('Use an http(s) instance address without credentials, query, or fragment.')
    return urllib.parse.urlunsplit((u.scheme, u.netloc, u.path.rstrip('/'), '', ''))


def configure(body):
    if body.get('provider', 'searxng') != 'searxng':
        raise ValueError('Only SearXNG is connected in this release.')
    endpoint = endpoint_url(body.get('endpoint', ''))
    config = {'provider': 'searxng', 'enabled': body.get('enabled') is True,
              'endpoint': endpoint, 'limitPerMinute': max(1, min(60, int(body.get('limitPerMinute', 20))))}
    target = Path(paths.DATA) / 'search_settings.json'
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=target.parent, prefix='.search-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(config, f)
        os.replace(temporary, target)
        paths.make_host_writable(str(target))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return config


def _text(value, limit):
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]*>', '', str(value or '')))).strip()[:limit]


def search(query, n=5, *, config=None, opener=None, cache=True, fresh=False):
    opened = []
    try:
        return _search(query, n, config=config, opener=opener, cache=cache, fresh=fresh, opened=opened)
    except sqlite3.Error:
        return {'status': 'unavailable', 'provider': 'searxng', 'results': [],
                'error': 'Search cache is unavailable. Check local storage and retry.'}
    finally:
        for connection in opened:
            try:
                connection.close()
            except sqlite3.Error:
                pass


def _search(query, n=5, *, config=None, opener=None, cache=True, fresh=False, opened=None):
    cfg = config if config is not None else settings()
    def result(status, results=None, error=None):
        return {'status': status, 'provider': 'searxng', 'results': results or [], 'error': error}
    if not cfg.get('enabled'):
        return result('disabled', error='Web search is off in Settings.')
    query = str(query or '').strip()
    if not query or len(query) > 240 or '\n' in query or '\r' in query:
        return result('invalid_query', error='Enter a search query of 1–240 characters on one line.')
    try:
        endpoint = endpoint_url(cfg.get('endpoint', ''))
    except ValueError:
        return result('unavailable', error='Set a valid SearXNG instance address in Settings.')
    if not endpoint.endswith('/search'):
        endpoint += '/search'
    n = max(1, min(10, int(n)))
    key = hashlib.sha256(f'{endpoint}\0{query}\0{n}'.encode()).hexdigest()
    db = None
    if cache:
        Path(paths.DATA).mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(Path(paths.DATA) / 'search_cache.sqlite3', timeout=3)
        opened.append(db)
        db.execute('CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, ts REAL, value TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS requests (ts REAL)')
        db.execute('CREATE TABLE IF NOT EXISTS inflight (key TEXT PRIMARY KEY, ts REAL)')
        db.execute('BEGIN IMMEDIATE')
        now = time.time()
        db.execute('DELETE FROM cache WHERE ts < ?', (now - 600,))
        db.execute('DELETE FROM requests WHERE ts < ?', (now - 60,))
        db.execute('DELETE FROM inflight WHERE ts < ?', (now - 30,))
        hit = db.execute('SELECT value FROM cache WHERE key = ?', (key,)).fetchone()
        if hit and not fresh:
            db.commit(); db.close()
            return dict(json.loads(hit[0]), cached=True)
        if db.execute('SELECT COUNT(*) FROM requests').fetchone()[0] >= max(1, min(60, int(cfg.get('limitPerMinute', 20)))):
            db.commit(); db.close()
            return result('rate_limited', error='Local search limit reached; try again in a minute.')
        if db.execute('SELECT COUNT(*) FROM inflight').fetchone()[0] >= 2 or db.execute('SELECT 1 FROM inflight WHERE key=?', (key,)).fetchone():
            db.commit(); db.close()
            return result('unavailable', error='Search is busy. Retry shortly.')
        db.execute('INSERT INTO requests VALUES (?)', (now,))
        db.execute('INSERT INTO inflight VALUES (?,?)', (key, now))
        db.commit()
    payload = urllib.parse.urlencode({'q': query, 'format': 'json'}).encode()
    request = urllib.request.Request(endpoint, data=payload, headers={
        'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json', 'User-Agent': 'Sasayaki/1'})
    outcome = None
    try:
        with (opener or urllib.request.urlopen)(request, timeout=12) as response:
            raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError('Response too large')
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get('results'), list):
            raise ValueError('Unexpected response')
        rows, seen = [], set()
        for item in data['results']:
            if not isinstance(item, dict):
                continue
            url = str(item.get('url') or '')
            parsed = urllib.parse.urlsplit(url)
            if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password or url in seen:
                continue
            seen.add(url)
            rows.append({'title': _text(item.get('title'), 240), 'url': url, 'snippet': _text(item.get('content'), 1200),
                         'domain': parsed.hostname, 'provider': 'searxng'})
            if len(rows) >= n:
                break
        outcome = result('ok' if rows else 'empty', rows)
        if not rows and data.get('unresponsive_engines'):
            outcome = result('unavailable', error='Search engines did not respond; try again later.')
    except urllib.error.HTTPError as e:
        status = 'auth_failed' if e.code == 401 else 'format_disabled' if e.code == 403 else 'rate_limited' if e.code == 429 else 'unavailable'
        message = 'Enable JSON output on this SearXNG instance, or check its access rules.' if e.code == 403 else 'Search provider could not complete the request.'
        outcome = result(status, error=message)
    except (OSError, ValueError, TypeError):
        outcome = result('unavailable', error='Search provider timed out or returned an invalid response.')
    finally:
        if db:
            try:
                if outcome and outcome['status'] in ('ok', 'empty'):
                    db.execute('INSERT OR REPLACE INTO cache VALUES (?,?,?)', (key, time.time(), json.dumps(outcome)))
                db.execute('DELETE FROM inflight WHERE key=?', (key,))
                db.commit()
            finally:
                db.close()
    return outcome


def web_search(query, n=5):
    outcome = search(query, n)
    if outcome['status'] not in ('ok', 'empty'):
        raise SearchError(outcome['status'], outcome['error'])
    return outcome['results']


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else 'config'
    try:
        if command == 'config':
            outcome = {'ok': True, 'settings': settings()}
        elif command == 'configure':
            outcome = {'ok': True, 'settings': configure(json.load(sys.stdin))}
        elif command == 'test':
            # Fixed public query; a connection check never sends library data or a chat prompt.
            outcome = search('SearXNG documentation', 2, fresh=True)
        else:
            outcome = search(json.load(sys.stdin).get('query', ''))
    except (ValueError, OSError, TypeError) as e:
        outcome = {'ok': False, 'status': 'unavailable', 'error': 'Invalid search settings or unavailable local storage.'}
    print(json.dumps(outcome, ensure_ascii=False))


if __name__ == '__main__':
    main()
