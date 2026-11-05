# Sasayaki login — design and build spec, v2 (2026-10-02)

Owner: the Sasayaki session. Inputs: `2026-10-02-login-handoff.md`, `2026-10-02-login-surface-report.md`,
`..\another-project\docs\another-project\understand\another-project.md`. v2 folds in a three-lens design critique
(36 findings). This file is the contract the code is written and reviewed against.
Python: **stdlib only**, must run on **3.10** (the container) and 3.13 (the PC).

## 0. Decision

**A Python auth gateway in front of the PowerShell server.** The gateway owns the published port, the
login page, sessions and the access check. `Show-SubtitlerLog.ps1` goes unpublished behind it and gets no
auth code (the roadmap freezes PowerShell work); it gets two containment fixes for holes that exist
regardless of login (section 5).

The shared house auth core `..\another-project\hub\auth.py` **did not exist** when this was built
(checked 2026-10-02), so the core is written here to the handoff contract as `sasa_auth.py`;
`check_auth_vendor.py` reports drift against `hub\auth.py` once that file exists.

Out of scope, flagged for the owner (section 9): per-user listening state, a web UI for managing accounts,
TOTP, tokens inside media URLs (VLC playlists), the remote-worker scripts that still target `:8787`.

## 1. Files (flat root layout — do not create `src/`)

| File | Role |
|---|---|
| `sasa_auth.py` | framework-free auth core: users, passwords, sessions, device cookies, machine tokens, throttle, origin check. No socket / `http.server` types. **Does not import `paths`** or any other repo module. |
| `sasa_users.py` | admin CLI (accounts, tokens). Passwords only via `getpass`, never an argument. |
| `auth_gateway.py` | threaded raw-socket reverse proxy + `/login`, `/account`, `/auth/*`, `/healthz` + the Sasayaki policy. |
| `auth_login.html`, `auth_account.html` | self-contained pages served by the gateway (inline CSS/JS, no external assets; original markup — no another-project code). |
| `check_auth_vendor.py` | drift check vs `..\another-project\hub\auth.py`. |
| `_tests/test_sasa_auth.py`, `_tests/test_sasa_users.py`, `_tests/test_auth_gateway.py` | unittest; loopback + temp dirs only. |
| `_tests/library_mutation.test.ps1`, `_tests/audio_extension.test.ps1` | PowerShell tests for the two server fixes. |
| `_tests/test_login_deploy.py`, `_tests/auth_pages.test.cjs`, `_tests/realm_auth.test.cjs` | the health check and cutover commands; the two pages' scripts; realm.js's login hooks. |

**Auth state directory** — never under the app dir or the library (the app's `/audio` route can read
those). Resolution, identical in gateway and CLI: `--auth-dir`, else env `SASAYAKI_AUTH_DIR`, else **exit
with an error** (no default; a default inside a container would be a throwaway layer). In Docker it is a
named volume `sasayaki-auth` mounted at `/auth` in the gateway container only. Contents: `users.json`,
`sessions.json`, `tokens.json`, `auth.log`, `.lock`. The gateway logs the resolved directory at start and
exits non-zero if it is not writable.

## 2. `sasa_auth.py` — API (exact names; the other modules import these)

```python
APP_ID = "sasayaki"                       # cookie names: f"{APP_ID}_session", f"{APP_ID}_device"
PASSWORD_MIN, PASSWORD_MAX = 10, 256
IDLE_SECONDS, ABSOLUTE_SECONDS = 30*86400, 90*86400          # "keep me signed in"
SHORT_IDLE_SECONDS, SHORT_ABSOLUTE_SECONDS = 12*3600, 24*3600  # remember=False
USERNAME_RE = r"^[a-z0-9][a-z0-9._-]{0,31}$"                 # usernames are lowercased labels
RESERVED = {"system", "api", "internal", "anonymous", "root"}

class AuthError(Exception):   # .code in: 'bad_username','reserved','exists','weak_password',
    code: str                 #           'not_found','last_admin','bad_role','bad_scope','store_unreadable'

@dataclass(frozen=True)
class Identity:
    uid: str; username: str; role: str      # role is read from the user record at lookup time, never stored in a session/token
    kind: str                                # 'session' | 'token'
    token_id: str | None = None
    scopes: tuple = ()                       # only for kind == 'token'
    session_hash: str | None = None          # only for kind == 'session'

class AuthStore:
    def __init__(self, directory, *, app_id=APP_ID, clock=time.time): ...
    def has_users(self) -> bool
    def create_user(self, username, password, role="user") -> dict            # role in {'admin','user'}
    def set_password(self, username, new_password, *, keep_session_hash=None) -> None   # bumps session_gen; the kept session is re-stamped
    def set_role(self, username, role) -> None            # refuses to leave zero enabled admins ('last_admin')
    def set_disabled(self, username, disabled: bool) -> None      # same refusal
    def delete_user(self, username) -> None               # same refusal; drops the user's sessions, devices and tokens
    def list_users(self) -> list[dict]                    # id, username, role, disabled, created, session count; no secret material
    def login(self, username, password, *, client="", user_agent="", remember=True, device_token=None)
            -> tuple[bool, str | None, str | None, str]
        # -> (ok, raw_session_token, raw_device_token, reason); reason in {'ok','invalid','throttled'}
        # 'invalid' covers unknown user, wrong password AND disabled (a dummy hash runs when no real one does).
    def session_identity(self, raw_token) -> Identity | None
    def logout(self, raw_token) -> None
    def logout_all(self, username) -> None                # bumps session_gen
    def list_sessions(self, username) -> list[dict]       # created, last_seen, remember, user_agent; no token material
    def create_token(self, name, owner_username, scopes: list[str]) -> tuple[str, str]   # (token_id, raw 'sasa_' + urlsafe(32)), raw shown ONCE
    def token_identity(self, raw_token) -> Identity | None        # None when the owner is missing or disabled
    def list_tokens(self) -> list[dict]
    def revoke_token(self, token_id) -> bool
    def flush(self) -> None                               # persist pending last_seen updates

def parse_cookie(cookie_header: str, name: str) -> list[str]     # EVERY value carried under that name, in order
def bearer_token(authorization_header: str) -> str | None        # only "Bearer sasa_<urlsafe>"
def same_origin(origin_or_referer: str, host_header: str) -> bool
def origin_scheme(origin: str) -> str | None                     # 'http' | 'https' | None
def canonical_path(target: str) -> str | None                    # request-target -> path, or None when not canonical
def safe_next(value: str, allowed_paths) -> str
def scope_allows(scopes, method: str, path: str) -> bool
def hash_password(pw: str) -> str
def verify_password(pw: str, stored: str) -> bool
```

Rules (each one needs a unit test):
- **Passwords:** `hashlib.scrypt(n=2**15, r=8, p=1, dklen=32, maxmem=128 MiB)`, 16-byte salt, stored as
  `scrypt$15$8$1$<salt b64>$<hash b64>`. `pbkdf2_sha256$600000$<salt>$<hash>` also verifies (and is what
  `hash_password` produces if scrypt is unavailable or refuses). `hmac.compare_digest`. A module-level
  semaphore lets at most 2 hashes run at once. Length outside `[PASSWORD_MIN, PASSWORD_MAX]` ->
  `weak_password` on set, and an over-long password at login is rejected without hashing. The dummy hash
  for a name with no account uses the scheme and cost `hash_password` would use (pbkdf2 where scrypt
  refuses), so the time taken does not tell which names exist.
- **Users** are keyed by an immutable random id; `username` is a label matched after `.strip().lower()`.
  Record: `id, username, pw, role, disabled, created, pw_changed, session_gen (int), devices: [sha256…]`
  (at most 20 device hashes, oldest dropped).
- **Sessions:** token `secrets.token_urlsafe(32)`; only `sha256(token).hexdigest()` is stored, with `uid,
  gen, created, last_seen, remember, ua` (ua truncated to 160 chars). Dead when: unknown; the user is
  missing or disabled; `gen != user.session_gen`; `now - last_seen > idle`; `now - created > absolute`
  (limits chosen by `remember`). `last_seen` is updated in memory on use and written at most once per 5
  minutes per session and on `flush()`. Dead sessions are pruned on load and on write.
- **Revocation uses the integer `session_gen`, never a timestamp** (the CLI and the gateway may run on
  different clocks). `logout_all`, `set_password`, `set_disabled(True)` and `delete_user` bump it.
- **Writes:** every mutation is `lock -> re-read the file from disk -> modify -> write temp -> fsync ->
  os.replace`. The cached copy is never written back. `os.replace` is retried 5 x 50 ms on
  `PermissionError`. `chmod 0600` on POSIX; a failed chmod or an unsupported lock logs once and continues.
  The lock is a `.lock` file with `fcntl.flock` (POSIX) / `msvcrt.locking` (Windows). A change is
  written to `users.json` first; once that has landed the change has taken effect, so a failed follow-up
  `sessions.json` / `tokens.json` write is logged, not reported as the change failing (what it would
  remove is already dead: a bumped `session_gen` or a missing owner).
- **Reads:** `users.json` / `tokens.json` are re-read when their mtime or size changes (checked at most
  once per second). A file that fails to parse: keep the last good copy for identity checks, log it, and
  make `login` return `invalid` / mutations raise `store_unreadable` until it parses again. A missing
  file is an empty store.
- **Throttle** (in memory; keys use the canonical username, one shared key for names that fail
  `USERNAME_RE`; `client` is whatever string the caller passes — the gateway passes the TCP peer address):
  - an attempt that presents a `device_token` whose hash is in that user's `devices` uses a per-device
    counter: 5 failures in 5 min -> that device falls back to the shared bucket for 5 min. An attempt
    counts as a failure from before its hash until it succeeds, so attempts sent at the same moment
    cannot pass 5 per window either;
  - every other attempt draws from a per-username token bucket (burst 5, refill 1 per 10 s) and a global
    bucket (burst 30, refill 1 per 2 s). An empty bucket -> `throttled`, **no hash is run**.
  - A successful login mints a device token (`secrets.token_urlsafe(24)`, hash appended to `devices`) when
    the attempt did not already present a valid one.
  This means other clients' failures cannot lock out a browser that has signed in before.
- **Machine tokens:** stored as sha256 with `id, name, owner uid, scopes, created, last_used`. A scope is
  `"<METHOD[,METHOD…]> <path>"`; it matches when the method is listed and the path is **equal**, or the
  scope path ends with `/` and the path starts with it. `"*"` is not a valid method or path.
- `same_origin(value, host)`: take the authority of `value` (text between `://` and the next `/`),
  lowercase, compare to the `Host` header lowercased, **no port defaulting**. Empty, `null` or
  unparsable -> False. (The browser derives both from the same URL, so they match textually on the LAN
  and behind `tailscale serve`.)
- `canonical_path(target)`: the part before `?` must match `^/[A-Za-z0-9._/-]*$`, contain no `//`, and no
  segment equal to `.` or `..`; otherwise None. (The upstream normalises dot segments, `%2e` and
  backslashes and matches routes case-insensitively, so anything outside this grammar is refused before
  any policy decision.) Policy comparisons use the lowercased path.
- `safe_next(value, allowed_paths)`: returns `value` only when it starts with exactly one `/`, has no
  backslash and no character below 0x20, and `canonical_path(value)` (lowercased) is in `allowed_paths`;
  otherwise `/app`.
- `auth.log`: append; 2 MiB cap with one `.1` rollover; lines of `time event username client`. Never a
  password, token, cookie or hash. Nothing in the module prints or raises secret material.

## 3. `auth_gateway.py`

`python auth_gateway.py --listen 0.0.0.0:8080 --upstream sasayaki:8080 --auth-dir /auth
[--secure-cookies auto|always|never] [--upstream-host HOST:PORT]` (env fallbacks
`SASAYAKI_GATEWAY_LISTEN`, `SASAYAKI_UPSTREAM`, `SASAYAKI_AUTH_DIR`, `SASAYAKI_AUTH_SECURE`). One daemon
thread per connection; at 256 live connections a new one is answered `503` and closed. At most 64 of them
may still be before the access decision (head unread, or a `/auth/*` body still arriving); past that the
oldest such connection is closed without an answer to make way, so stalled or dripping connections (no
account needed) cannot crowd out a client that sends its request at once. A request past the decision is
never evicted. The upstream name is resolved per connection.

### 3.1 Framing — exactly ONE request per client connection

- A connection that closes or times out with zero bytes read is dropped silently.
- Head: at most 32 KiB, **15 s total deadline**. Lines end in CRLF. `400` for: no blank line in time/size;
  a bare CR or LF inside a line; a line starting with SP/HTAB; a request line not exactly
  `METHOD SP target SP HTTP/1.0|HTTP/1.1`; a target that is not origin-form or for which
  `canonical_path` is None; a header name not matching `^[!#$%&'*+.^_`|~0-9A-Za-z-]+$`; a header value
  containing a byte below 0x20 other than HTAB, or 0x7F; more than one `Host`; no `Host` on HTTP/1.1; more
  than one `Content-Length`; `Content-Length` not matching `^[0-9]{1,10}$`; GET/HEAD with
  `Content-Length` > 0.
- `Transfer-Encoding` present -> `501`. POST without `Content-Length` -> `411`. `Expect` other than
  `100-continue` -> `417`. Method not in GET, HEAD, POST, OPTIONS (case-sensitive) -> `405`. OPTIONS ->
  `204`, no CORS headers, never proxied.
- **The whole access decision (3.3) is taken on the head alone.** A refused request is answered without
  reading its body. `100 Continue` is sent only after the decision passes, only to HTTP/1.1 clients.
- Body: exactly `Content-Length` bytes, **streamed** to the upstream in chunks (never buffered whole), 30 s
  idle deadline. The gateway's own `/auth/*` bodies have 30 s **in total** instead (a per-read deadline
  lets a client that drips a byte at a time hold the connection for hours before any account is
  checked). Caps: 8 KiB for the gateway's own `/auth/*` routes, 8 MiB for proxied requests (`413`).
  Bytes after the body are never read or forwarded; there is no client-to-upstream pipe after the body.
- Upstream request head is **rebuilt from the parsed (name, value) list**, not forwarded as raw lines:
  same request line; dropped: `Connection`, `Proxy-Connection`, `Keep-Alive`, `TE`, `Trailer`, `Upgrade`,
  `Proxy-Authorization`, `Expect`, every `X-Sasayaki-*` header, an `Authorization` whose value is a
  `sasa_` bearer; the gateway's own two cookies are removed from `Cookie` (other cookies kept; the header
  is dropped if nothing is left); added: `Connection: close`, `X-Sasayaki-User`, `X-Sasayaki-Role`; `Host`
  is the client's unless `--upstream-host` is given.
- Upstream: connect timeout 5 s (failure, or EOF before a head -> `502 {"error":"upstream_unavailable"}`
  with `Retry-After: 2`); first byte 180 s (`504`); idle mid-body 300 s; client send: no timeout,
  `SO_KEEPALIVE` on. The upstream is never half-closed.
- Response: read the upstream head (cap 64 KiB); by **byte splice** insert `X-Frame-Options: SAMEORIGIN`
  when absent, replace any `Connection` header with `Connection: close`, drop `Keep-Alive`; leave
  `Transfer-Encoding`, `Content-Length`, every other header and every body byte untouched; pipe to EOF.
- Teardown: on any error or timeout on either socket **both sockets are closed in a `finally`** (a client
  that drops mid-stream must free the upstream slot at once). Client leg after a gateway-written response,
  and after a proxied response that reached upstream EOF (the upstream is closed first): write,
  `shutdown(SHUT_WR)`, read and discard until EOF or 64 KiB or 2 s, then close (prevents an RST eating a
  401/403, or the end of a close-delimited body, when a body or a pipelined request is still unread).
- Every gateway-generated response carries `Content-Length`, `Connection: close`, `Cache-Control:
  no-store`, `X-Frame-Options: SAMEORIGIN`, `Content-Security-Policy: frame-ancestors 'self'`,
  `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`.

### 3.2 Routes the gateway answers itself (never proxied)

| Route | Needs | Behaviour |
|---|---|---|
| `GET /healthz` | nothing | `200 {"ok":true}` / `503 {"ok":false}` — TCP connect test to the upstream, cached 5 s |
| `GET /login` | nothing | `auth_login.html` (frameable same-origin — required for the frame bust-out) |
| `GET /auth/me` | nothing | `{"authenticated":bool,"configured":bool}` + when authenticated `"username","role","pages":[…]` |
| `POST /auth/login` `{username,password,remember}` | same-origin `Origin` | `200 {"ok":true}` + cookies; `401 {"error":"invalid"}`; `429 {"error":"throttled"}` |
| `POST /auth/logout` | session + Origin | revoke, clear the session cookie (the device cookie stays) |
| `POST /auth/logout-all` | session + Origin | revoke every session of the user, clear the session cookie |
| `POST /auth/password` `{current,new}` | session + Origin | `200` / `400 {"error":"weak_password"}` / `401 {"error":"invalid"}`; other sessions die, this one survives |
| `GET /account` | session | `auth_account.html` |

Cookies: `sasayaki_session=<token>; Path=/; HttpOnly; SameSite=Strict` (+ `Max-Age=7776000` when
`remember`); `sasayaki_device=<token>; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000`. `Secure` is
added per response: `always`, or in `auto` when the request's `Origin` scheme is `https`; never in
`never`. Clearing a cookie sends `Max-Age=0`. When a cookie name arrives more than once every value is
tried.

### 3.3 Decision order for every other request (on the head only)

1. Identity = the bearer token when an `Authorization: Bearer sasa_…` header is present (an invalid
   token is `401`, no fall-through to the cookie); else the first session cookie value that validates.
2. No identity: GET/HEAD with `text/html` in `Accept` -> `302 Location: /login?next=` +
   `quote(path_and_query, safe='')`; anything else -> `401 {"error":"auth_required"}` with header
   `X-Sasayaki-Auth: required`.
3. Session identity, method not GET/HEAD: `Origin` must be present and `same_origin(Origin, Host)`, else
   `403 {"error":"bad_origin"}`. (Token identities skip this — a bearer header is not ambient.)
4. Session identity, GET/HEAD, path not a page path: if `Referer` (or `Origin`) is present it must be
   same-origin, else `403 {"error":"bad_referer"}`; if both are absent the request is allowed only when
   `Accept` contains `text/html` (a typed/bookmarked navigation) **and** the path is not one of the
   side-effecting GETs `/xstream /wikitr /worksearch /segsearch`.
5. Policy (3.4). Refused: `403` — an HTML page with a link to `/app` when `Accept` contains `text/html`,
   else `{"error":"forbidden"}`.
6. Proxy.

**Page paths:** `/ /index.html /app /home /library /discover /wiki /ai-chat /import /stats /health /metrics
/debug /settings /sandbox /ai-outputs /account`. (`/ai-outputs`, the model-comparison page, was added
2026-10-08; it and everything under `/ai-outputs/` stay admin-only.)

### 3.4 Policy

`admin`: everything. Token identity: only where `scope_allows`. `user` (a read-only listener until
per-user state exists; everything not listed, including unknown paths, is refused):
- `GET /` and `/index.html` -> `302 /app` (the ops dashboard is admin-only).
- GET/HEAD pages: `/app /home /library /discover /wiki /stats /account`
- GET/HEAD assets: `/realm.js /artwork-retry.js /listening-lease.js /player-engine.js /player-shell.js
  /shell-navigation.js /player.css /player-tools.js /player-tools.css /player-radio.js
  /transcript-window.js /catalog-refresh.js /creator-art-cache.js /search-suggestions.js /favicon.ico`
  (the last four were added 2026-10-08: the pages gained them after this list was written, and a
  gateway test now reads the real pages so a new `<script src>` fails there first)
- GET/HEAD media + notes: `/audio /download /subs /triggers /peaks /thumb /pfp /wikimg /dlimg /wikinote
  /wikitr`. For `/audio` and `/download` the gateway additionally requires exactly one `id` parameter
  whose value ends (case-insensitive) in a media extension: `.mp3 .m4a .flac .wav .opus .ogg .aac .wma
  .mp4 .m4v .mkv .webm .mov .avi .ts`.
- GET/HEAD catalogs: `/library.json /tags.json /tagmap.json /radar.json /creator_radar.json
  /creator_similar.json /similar_works.json /source_platform.json /wiki.json /dlsite.json
  /sandbox/playlists.json /worksearch /segsearch /library/revision` (`/library/revision` is the
  opaque change token Library and Discover poll every 15 s, added 2026-10-08)
- **Owner state is never proxied for `user`:** `GET /progress.json /reviews.json /bookmarks.json
  /playlists.json /smart_playlists.json` -> `200 {}`; `GET /listen/months.json` -> `200 []`; `GET
  /listen/<yyyy-mm>.jsonl` -> `200` empty; `POST /progress/save /listen /reviews/save /bookmarks/save
  /bookmarks/delete /playlists/save /smart_playlists/save` -> `200 {"ok":true,"readonly":true}`.
- `/worksearch /segsearch /subs`: at most one request in flight per session (`429` otherwise) — they
  run synchronously on the upstream's single request thread. (`/wikitr` was on this list until the
  browser check: the wiki page requests one translation per creator at once, and `Get-WikiTr` is
  detached, so serialising it only broke the page.)
`/auth/me` `pages` = the page paths that identity may GET.

## 4. Pages

`auth_login.html`: one centred card on the app's dark background (rose `#e4405f` accent, the wordmark
"囁き · Sasayaki" as text); username, password (show/hide), "Keep me signed in" (checked by default), one
inline `role="alert"` error line (one message for every failed sign-in; a different one for
`throttled`), button disabled while working. **The first inline script in `<head>`:** when
`window.top !== window.self`, `top.location.replace('/login?next=' +
encodeURIComponent(top.location.pathname + top.location.search))` and stop. Then `GET /auth/me`:
authenticated -> `location.replace(next)`; not configured -> hide the form and show "No accounts exist
yet. On the server run: `docker exec -it sasayaki-gateway python /app/sasa_users.py add <name> --admin`".
`next` is read with `URLSearchParams.get('next')` and checked with the same rule as `safe_next`. The last
username is kept in `localStorage['sasa_last_user']` and focus goes to the password field.

`auth_account.html`: username and role, change password (current, new, confirm — client-side length and
match checks, server decides), "Sign out", "Sign out everywhere", a link back to `/app`. All navigation
uses `location.replace`.

## 5. Changes to existing files

- **`Show-SubtitlerLog.ps1` — two fixes only, nothing else in that file:**
  1. `Invoke-LibMutation`: reject any id that is empty, rooted, contains `:`, or has a `.`/`..` segment,
     and require the resolved library, trash and derived paths to stay under their roots
     (`[IO.Path]::GetFullPath` + ordinal prefix check with a trailing separator, the shape
     `Resolve-AudioPath` uses). A rejected id lands in `errors` and is never acted on. (Proven:
     `purge` with `..\..\X` deleted a folder outside the trash.)
  2. `Send-AudioFile`: apply the media-extension allowlist to `/audio` as well as `/download` (the list in
     3.4; it runs in a runspace, so the list is a literal there). (Proven live: `/audio?id=_data/settings.json`
     on the PC and `/audio?id=Sasayaki/CLAUDE.md` on the NAS return 200 — any file under the data root or,
     on the NAS, the whole app folder including the cookie vault.)
- `realm.js` (clean in git). **Do not touch `app.html` or `library.html`** — they carry another session's
  uncommitted edits. (a) Wrap `window.fetch` once: a 401 response carrying `X-Sasayaki-Auth: required`
  -> `window.top.location.replace('/login?next=' + encodeURIComponent(top path + search))`; never on
  `/login`. (b) One capture-phase `error` listener: when the target is an `HTMLMediaElement`,
  `fetch('/auth/me')`; `configured && !authenticated` -> the same redirect. (c) On load `fetch('/auth/me')`
  (a 404 means no gateway: do nothing); keep the result in a closure variable, set `window.SASA_AUTH`,
  dispatch a `sasa:auth` event, and re-run `build()`; inside `build()`, when authenticated, render an
  "Account" link (`href="/account" target="_top"`) right after the nav buttons and skip nav buttons
  whose path is not in `pages`.
- `home.html` (clean in git): one `<a href="/account" target="_top">` in its own nav, hidden until
  `sasa:auth` reports authenticated.
- `_deploy/docker-compose.yml`, `_deploy/docker-compose.zettlab.yml`: service `sasayaki` loses `ports:`
  (keeps `expose: ["8080"]`); new service `gateway` — same image, `container_name: sasayaki-gateway`,
  `working_dir: /app`, entrypoint `["python","/app/auth_gateway.py"]`, environment
  `SASAYAKI_GATEWAY_LISTEN=0.0.0.0:8080`, `SASAYAKI_UPSTREAM=sasayaki:8080`, `SASAYAKI_AUTH_DIR=/auth`,
  ports `"${SASAYAKI_BIND:-0.0.0.0}:8080:8080"`, volumes: the app dir at `/app` **read-only** and the named
  volume `sasayaki-auth:/auth`; no media mount; `depends_on: [sasayaki]`; `restart: unless-stopped`. Both
  services sit on a dedicated named network `sasayaki-internal` that no other compose file joins.
- New `_deploy/docker-compose.noauth.yml` (the pre-login PC file, but published on `127.0.0.1:8080` only)
  and `_deploy/docker-compose.zettlab.noauth.yml` (the pre-login NAS file unchanged) — the rollback targets.
- `nas-health-check.sh`: step 1 passes when `$BASE/healthz` is 200, else when `$BASE/library` is 200, 302
  or 401 (works before and after cutover, and after a rollback); step 2 counts works with `docker exec
  $CONTAINER python3 -c …` against `http://127.0.0.1:8080/library.json` **inside the app container**
  (behind the gateway, no credentials), timeout 60 s.
- `nas_activity_push.py`, `smoke_test.py`: send `Authorization: Bearer <token>` when one is configured —
  env `SASAYAKI_TOKEN` (smoke: also `--token`), else the file `_secrets/sasayaki_token.txt`; unchanged
  without one. On a 401 carrying `X-Sasayaki-Auth: required`, `smoke_test` prints "login is enabled: pass
  --token" and `nas_activity_push` stops after the first one instead of retrying every 20 s.

## 6. Tests

`python -m unittest discover -s _tests -p 'test_*.py'` must pass on Windows and Linux. The gateway test
starts a fake upstream on loopback (raw socket server so it can produce: an echo of method/path/headers/
body as JSON, a ranged resource with `206`, a `Transfer-Encoding: chunked` response, a close-delimited
response with no length, a slow first byte, an early close) and drives the gateway over real sockets.
Required cases: every rule in 3.1 (one test per rejection), 3.2, each step of 3.3, 3.4 (including the
synthesised owner-state answers and the `/audio` extension rule with `id=_data/auth/users.json` and
`id=Sasayaki/_secrets/x`), a pipelined second request not forwarded, the spoofed `X-Sasayaki-User`
replaced, the gateway cookies stripped upstream, client drop mid-`206` closing the upstream within 1 s,
`next` round-tripping for `/library?play=a&realm=sandbox` and `/app?p=%2Flibrary%3Frealm%3Dcore%26play%3DX`,
`next` rejecting `//evil`, `/\evil`, `javascript:…`, `/xstream?…`; token scope refused for
`/worker/../ai-chat/ask` (400 by framing) and outside its scope; `Origin https://name` with `Host name`
passing and yielding a `Secure` cookie in `auto`.

## 7. Deployment — the owner's steps; nothing here runs without their go

PC (PowerShell, repo root):
0. Pre-checks; send the output back before step 1. `docker ps -a --filter
   label=com.docker.compose.project=deploy --format '{{.Names}} {{.Label "com.docker.compose.service"}}'`
   lists only `sasayaki-app sasayaki` (any other line is a container of the same project — stop and say
   so). `docker run --rm --entrypoint python sasayaki-app:latest --version` prints `Python 3.10.x` (the
   gateway runs on this image; if it fails, add `--build` to step 1).
1. `docker compose -p deploy -f _deploy/docker-compose.yml up -d` — recreates `sasayaki-app` unpublished,
   starts `sasayaki-gateway` on 8080. Until an account exists every request is refused (the login page
   says so). **Never `--remove-orphans`:** `deploy` is also the project every compose file in `_deploy/`
   gets when it is run without `-p` (the ASR worker's `docker-compose.asr.yml`), so it would delete them.
2. `docker exec -it sasayaki-gateway python /app/sasa_users.py add <name> --admin` — prompts twice.
NAS (SSH): pre-check `docker version --format '{{.Server.Version}}'` is 28+ (it is 28.0.4) and run step
0's two checks; copy the current compose file into the deployment-backup directory; after Syncthing
delivers the code and the SHA-256 check in `docs/nas-deployment.md` passes, steps 1 and 2 with
`docker-compose.zettlab.yml`.
Rollback (either host): `docker rm -f sasayaki-gateway`, then `docker compose -p deploy -f <the noauth
file> up -d` (the gateway goes by name: its `0.0.0.0:8080` publish would collide with the noauth file's
port; the `sasayaki-auth` volume and its accounts are kept for the next cutover).
Also for the owner: remove the machine-wide `SASAYAKI_LAN=1` on the PC (a native `-Serve` run would open
the LAN again with no login).

## 8. What this covers and what it does not

Covers: unauthenticated LAN/tailnet access to every route; cross-site requests (the cookie is
`SameSite=Strict`); cross-port POSTs (Origin check) and cross-port GETs that carry a Referer or are not
navigations; session theft from the store (hashes only); fixation; brute force and lockout (token
buckets + device cookies); request smuggling (one request per connection, strict grammar, exact body
length, rebuilt head); scoped tokens escaping their scope (canonical paths only); reading the credential
store through the app (it lives in a volume the app container does not mount).

Does not cover: sniffing on the LAN (plain HTTP — a device that can capture the traffic can read the
password and the cookie; use the Tailscale HTTPS name for remote use); the session cookie is host-scoped,
so other apps on the same IP (another-project `:7000`, SearXNG, another-project) receive it in their request headers;
a cross-port page that navigates a tab with no Referer to a non-side-effecting GET; a process that can
reach the app container directly (another container joined to its network, a stale compose file, a native
`-Serve` run); an admin account can still run the shell agent by design.

## 9. Open questions for the owner

- Who the non-admin accounts are, and whether they get their own listening history. Until then a `user`
  is a read-only listener: it can browse and play, but sees no history and saves none.
- PC bind: keep `0.0.0.0` or set `SASAYAKI_BIND=127.0.0.1`.
- VLC `.m3u` playlists and the remote worker scripts (still pointed at the dead `:8787`) need a token form
  to work again; not built.
