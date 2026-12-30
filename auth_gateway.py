"""auth_gateway - the login gate in front of the Sasayaki app server.

A threaded raw-socket reverse proxy that owns the published port. It answers /login,
/account, /auth/*, /healthz itself and forwards everything else to the PowerShell server
(Show-SubtitlerLog.ps1, unpublished behind it) once the request has an identity and the
policy allows it. Contract: docs/2026-10-02-login-design.md section 3. Stdlib only,
Python 3.10+.

    python auth_gateway.py --listen 0.0.0.0:8080 --upstream sasayaki:8080 --auth-dir /auth
        [--secure-cookies auto|always|never] [--upstream-host HOST:PORT]
    env fallbacks: SASAYAKI_GATEWAY_LISTEN, SASAYAKI_UPSTREAM, SASAYAKI_AUTH_DIR,
                   SASAYAKI_AUTH_SECURE

Shape of the module:
  - parse_request()      the strict head grammar (3.1); raises HttpError.
  - decide()             the access decision and the Sasayaki policy (3.3, 3.4) as a PURE
                         function of (method, path, query, headers, identity).
  - build_upstream_head(), splice_response_head(), strip_gateway_cookies()
                         the header rewriting, also pure.
  - Gateway              the socket engine: one daemon thread per connection, exactly ONE
                         request per connection, both sockets closed in a finally.

The decision is taken on the request head alone; a refused request is answered without
its body being read. Nothing here logs a password, token, cookie or hash.

auth_login.html and auth_account.html are read from page_dir (default: this file's
directory) at request time and re-read when their mtime or size changes.
"""
from __future__ import annotations

import argparse
import http
import json
import os
import re
import secrets
import signal
import socket
import sys
import threading
import time
from urllib.parse import quote, unquote_plus

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sasa_auth import (                                          # noqa: E402
    DEVICE_COOKIE, PASSWORD_MAX, PASSWORD_MIN, SESSION_COOKIE, AuthError, AuthStore,
    Identity, bearer_token, canonical_path, origin_scheme, parse_cookie, same_origin,
    scope_allows)

# ------------------------------------------------------------------------ limits

HEAD_MAX = 32 * 1024                 # request head, blank line included
RESPONSE_HEAD_MAX = 64 * 1024        # upstream response head
AUTH_BODY_MAX = 8 * 1024             # the gateway's own /auth/* routes
PROXY_BODY_MAX = 8 * 1024 * 1024     # proxied requests
MAX_CONNECTIONS = 256
MAX_PENDING = 64                     # connections not yet past the access decision (oldest evicted)
PENDING_POLL = 0.25                  # reads before the decision look for eviction this often
HEAD_TIMEOUT = 15.0                  # total deadline for the request head
BODY_IDLE_TIMEOUT = 30.0             # per read while a proxied body arrives; TOTAL for /auth/*
CONNECT_TIMEOUT = 5.0                # upstream connect
FIRST_BYTE_TIMEOUT = 180.0           # upstream's first response byte
UPSTREAM_IDLE_TIMEOUT = 300.0        # upstream idle mid-head / mid-body
LINGER_SECONDS, LINGER_BYTES = 2.0, 64 * 1024   # drain after a gateway-written response
HEALTH_TTL = 5.0
CHUNK = 64 * 1024
REMEMBER_MAX_AGE = 7776000           # 90 days, the session cookie with "keep me signed in"
DEVICE_MAX_AGE = 31536000            # 1 year
SECURE_MODES = ("auto", "always", "never")
METHODS = ("GET", "HEAD", "POST", "OPTIONS")
LOGIN_PAGE, ACCOUNT_PAGE = "auth_login.html", "auth_account.html"

JSON = "application/json; charset=utf-8"
HTML = "text/html; charset=utf-8"
TEXT = "text/plain; charset=utf-8"
NDJSON = "application/x-ndjson; charset=utf-8"

# ------------------------------------------------------------------------ policy

PAGE_PATHS = ("/", "/index.html", "/app", "/home", "/library", "/discover", "/gallery", "/wiki",
              "/ai-chat", "/import", "/stats", "/dashboard", "/health", "/metrics", "/debug", "/settings",
              "/sandbox", "/ai-outputs", "/account")
_PAGE_SET = frozenset(PAGE_PATHS)
NEXT_PATHS = _PAGE_SET               # where a post-login `next` may point (safe_next's set)
SIDE_EFFECT_GETS = frozenset(("/xstream", "/wikitr", "/worksearch", "/segsearch"))

USER_PAGES = frozenset(("/", "/index.html", "/app", "/home", "/library",
                        "/discover", "/gallery", "/wiki", "/stats", "/account"))
# Every script and stylesheet the listener's pages load. A page that gains a <script src> needs
# its file added here, or that page breaks for a listener (found 2026-10-08: four scripts added
# to app/library/discover after this list was written).
# The webfonts sasa-theme.css links (three-font system, 2026-12-10): public, needed by /login too.
FONT_ASSETS = frozenset(("/fonts/zenmarugothic-medium.ttf", "/fonts/zenmarugothic-black.ttf",
                         "/fonts/kosugimaru-regular.ttf"))
USER_ASSETS = frozenset(("/realm.js", "/artwork-retry.js", "/listening-lease.js",
                         "/player-engine.js", "/player-shell.js", "/shell-navigation.js",
                         "/sasa-theme.css", "/player.css", "/player-tools.js", "/player-tools.css",
                         "/player-radio.js", "/player-queue.js", "/player-queue.css",
                         "/transcript-window.js", "/catalog-refresh.js",
                         "/creator-art-cache.js", "/search-suggestions.js", "/favicon.ico")) | FONT_ASSETS
# Assets that must answer before anyone signs in: the login page links the shared theme, and
# decide() sends every anonymous non-navigation request to 401 — without this /login renders
# unstyled (cp3 QA 2026-12-08).
ANON_ASSETS = frozenset(("/sasa-theme.css",)) | FONT_ASSETS
USER_MEDIA = frozenset(("/audio", "/download", "/subs", "/triggers", "/peaks", "/loudness", "/gallery.json", "/galimg", "/thumb",
                        "/pfp", "/wikimg", "/dlimg", "/wikinote", "/wikitr"))
MEDIA_ID_PATHS = frozenset(("/audio", "/download"))
MEDIA_EXTENSIONS = (".mp3", ".m4a", ".flac", ".wav", ".opus", ".ogg", ".aac", ".wma",
                    ".mp4", ".m4v", ".mkv", ".webm", ".mov", ".avi", ".ts")
USER_CATALOGS = frozenset(("/library.json", "/tags.json", "/tagmap.json", "/radar.json",
                           "/creator_radar.json", "/creator_similar.json",
                           "/similar_works.json", "/source_platform.json", "/wiki.json",
                           "/dlsite.json", "/sandbox/playlists.json", "/worksearch",
                           "/segsearch",
                           # the opaque "has the library changed" token Library and Discover
                           # poll every 15 s (catalog-refresh.js)
                           "/library/revision"))
# Owner state is never proxied for `user`: answered here, so a listener neither sees nor
# writes the owner's history.
OWNER_STATE_OBJECTS = frozenset(("/progress.json", "/reviews.json", "/bookmarks.json",
                                 "/playlists.json", "/smart_playlists.json"))
LISTEN_MONTHS = "/listen/months.json"
OWNER_STATE_SAVES = frozenset(("/progress/save", "/listen", "/reviews/save",
                               "/bookmarks/save", "/bookmarks/delete", "/playlists/save",
                               "/smart_playlists/save"))
# These run synchronously on the upstream's single request thread. Not /wikitr: it serves a cached
# translation or starts a detached one (Get-WikiTr), and the wiki page asks for every creator's note
# at once -- serialising it answered ~50 requests with 429 and the page retried them in a loop
# (seen in a real browser through the gateway, 2026-10-02).
SERIAL_PATHS = frozenset(("/worksearch", "/segsearch", "/subs"))

_GET_ROUTES = frozenset(("/healthz", "/login", "/auth/me", "/account"))
_POST_ROUTES = frozenset(("/auth/login", "/auth/logout", "/auth/logout-all",
                          "/auth/password"))

# ------------------------------------------------------------------------ grammar

_REQUEST_LINE = re.compile(rb"([!#$%&'*+.^_`|~0-9A-Za-z-]+) ([\x21-\x7e]+) HTTP/1\.([01])")
_HEADER_NAME = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_VALUE_CTL = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")
_CONTENT_LENGTH = re.compile(r"[0-9]{1,10}")
_BAD_BREAK = re.compile(rb"\r(?!\n)|(?<!\r)\n")
_STATUS_LINE = re.compile(rb"HTTP/1\.[01] ([0-9]{3})")
_SASA_AUTH = re.compile(r"[ \t]*bearer[ \t]+sasa_", re.IGNORECASE)
_LISTEN_MONTH = re.compile(r"/listen/[0-9]{4}-[0-9]{2}\.jsonl")
_HOSTPORT_TEXT = re.compile(r"[A-Za-z0-9._:\[\]-]+")

# Request headers that never reach the upstream (X-Sasayaki-* and sasa_ bearers too).
_HOP_BY_HOP = frozenset(("connection", "proxy-connection", "keep-alive", "te", "trailer",
                         "upgrade", "proxy-authorization", "expect"))
_GATEWAY_COOKIES = frozenset((SESSION_COOKIE.lower(), DEVICE_COOKIE.lower()))
_COOKIE_TRIES = 16                   # session cookie values looked up per request
_DEVICE_TRIES = 4                    # device cookie values tried per sign-in

_SECURITY_HEADERS = (
    ("Connection", "close"),
    ("Cache-Control", "no-store"),
    ("X-Frame-Options", "SAMEORIGIN"),
    ("Content-Security-Policy", "frame-ancestors 'self'"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "same-origin"),
)
_ALLOW = "GET, HEAD, POST, OPTIONS"
_AUTH_REQUIRED = (("X-Sasayaki-Auth", "required"),)

_FORBIDDEN_PAGE = (
    b'<!doctype html><html lang="en"><head><meta charset="utf-8">'
    b'<meta name="viewport" content="width=device-width,initial-scale=1">'
    b'<title>Not available</title></head>'
    b'<body style="margin:0;padding:2rem;background:#0b0b10;color:#ddd;'
    b'font:16px system-ui,sans-serif">'
    b'<p>This page is not available to your account.</p>'
    b'<p><a href="/app" target="_top" style="color:#e4405f">Back to the app</a></p>'
    b'</body></html>')

INVALID_TOKEN = object()   # decide()'s identity for a sasa_ bearer that does not validate


class HttpError(Exception):
    """A request the gateway answers itself with {"error": error}."""

    def __init__(self, status, error, headers=()):
        super().__init__(status)
        self.status = status
        self.error = error
        self.headers = tuple(headers)


class _Drop(Exception):
    """Close both sockets without writing anything (the client is gone or stalled)."""


def _log(message):
    print("[auth_gateway] %s" % message, file=sys.stderr, flush=True)


def _jbody(obj):
    return json.dumps(obj, separators=(",", ":")).encode("utf-8")


def _values(headers, name):
    """Every value of one header, in order (names compare case-insensitively)."""
    low = name.lower()
    return [value for key, value in headers if key.lower() == low]


def _first(headers, name, default=""):
    found = _values(headers, name)
    return found[0] if found else default


def _wants_html(headers):
    return "text/html" in ", ".join(_values(headers, "accept")).lower()


# ------------------------------------------------------------------------ framing

class Request:
    """One parsed request head. path is canonical (case kept); lpath is lowercased for
    every policy comparison. query is None when the target had no '?'."""

    __slots__ = ("method", "target", "version", "path", "lpath", "query", "headers",
                 "content_length", "expect_continue")

    def __init__(self, method, target, version, path, query, headers):
        self.method = method
        self.target = target
        self.version = version
        self.path = path
        self.lpath = path.lower()
        self.query = query
        self.headers = headers
        self.content_length = None
        self.expect_continue = False

    def values(self, name):
        return _values(self.headers, name)

    def first(self, name, default=""):
        return _first(self.headers, name, default)


def parse_request(head):
    """head = the request head WITHOUT its terminating blank line. -> Request, or
    HttpError for every rule in design 3.1: 400 for the grammar, then 501 (Transfer-
    Encoding), 411 (POST without Content-Length), 417 (Expect), 405 (method)."""
    lines = head.split(b"\r\n")
    for line in lines:
        if b"\r" in line or b"\n" in line:
            raise HttpError(400, "bad_request")          # a bare CR or LF
    match = _REQUEST_LINE.fullmatch(lines[0])
    if match is None:
        raise HttpError(400, "bad_request")
    method = match.group(1).decode("ascii")
    target = match.group(2).decode("ascii")
    version = "HTTP/1." + match.group(3).decode("ascii")
    # origin-form only; '#' is never part of a request-target
    if not target.startswith("/") or "#" in target:
        raise HttpError(400, "bad_request")
    path = canonical_path(target)
    if path is None:
        raise HttpError(400, "bad_request")
    query = target.split("?", 1)[1] if "?" in target else None
    headers = []
    for line in lines[1:]:
        if line[:1] in (b" ", b"\t"):
            raise HttpError(400, "bad_request")          # obs-fold
        name, sep, value = line.partition(b":")
        if not sep or not _HEADER_NAME.fullmatch(name):
            raise HttpError(400, "bad_request")
        value = value.strip(b" \t")
        if _VALUE_CTL.search(value):
            raise HttpError(400, "bad_request")
        headers.append((name.decode("ascii"), value.decode("latin-1")))
    req = Request(method, target, version, path, query, headers)
    hosts = req.values("host")
    if len(hosts) > 1 or (version == "HTTP/1.1" and not hosts):
        raise HttpError(400, "bad_request")
    lengths = req.values("content-length")
    if len(lengths) > 1:
        raise HttpError(400, "bad_request")
    if lengths:
        if not _CONTENT_LENGTH.fullmatch(lengths[0]):
            raise HttpError(400, "bad_request")
        req.content_length = int(lengths[0])
    if method in ("GET", "HEAD") and req.content_length:
        raise HttpError(400, "bad_request")
    if req.values("transfer-encoding"):
        raise HttpError(501, "not_implemented")
    if method == "POST" and req.content_length is None:
        raise HttpError(411, "length_required")
    expects = req.values("expect")
    if any(value.lower() != "100-continue" for value in expects):
        raise HttpError(417, "expectation_failed")
    req.expect_continue = bool(expects)
    if method not in METHODS:
        raise HttpError(405, "method_not_allowed", (("Allow", _ALLOW),))
    return req


def build_response(status, body=b"", ctype=None, headers=(), head_only=False):
    """A complete gateway-written response: Content-Length plus the fixed security set."""
    try:
        phrase = http.HTTPStatus(status).phrase
    except ValueError:
        phrase = "Status"
    lines = ["HTTP/1.1 %d %s" % (status, phrase)]
    if ctype:
        lines.append("Content-Type: " + ctype)
    lines.append("Content-Length: %d" % len(body))
    lines.extend("%s: %s" % pair for pair in headers)
    lines.extend("%s: %s" % pair for pair in _SECURITY_HEADERS)
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    return head if head_only else head + body


def strip_gateway_cookies(value):
    """A Cookie header value without the gateway's own two cookies (other cookies kept as
    sent), or None when nothing is left."""
    kept = []
    for part in value.split(";"):
        piece = part.strip()
        if not piece:
            continue
        if piece.partition("=")[0].strip().lower() in _GATEWAY_COOKIES:
            continue
        kept.append(piece)
    return "; ".join(kept) if kept else None


def build_upstream_head(req, identity, upstream_host=None):
    """The upstream request head, rebuilt from the parsed (name, value) list: the same
    request line; hop-by-hop headers, Expect, X-Sasayaki-*, sasa_ bearers and the
    gateway's cookies removed; Connection: close and the identity headers added."""
    lines = ["%s %s %s" % (req.method, req.target, req.version)]
    saw_host = False
    for name, value in req.headers:
        low = name.lower()
        if low in _HOP_BY_HOP or low.startswith("x-sasayaki-"):
            continue
        if low == "authorization" and _SASA_AUTH.match(value):
            continue
        if low == "cookie":
            value = strip_gateway_cookies(value)
            if value is None:
                continue
        elif low == "host":
            saw_host = True
            if upstream_host:
                value = upstream_host
        elif low == "content-length":
            value = str(req.content_length)
        lines.append("%s: %s" % (name, value))
    if upstream_host and not saw_host:
        lines.append("Host: " + upstream_host)
    lines.append("Connection: close")
    lines.append("X-Sasayaki-User: " + identity.username)
    lines.append("X-Sasayaki-Role: " + identity.role)
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


def splice_response_head(head):
    """head = the upstream response head INCLUDING its blank line. Byte splice: every
    Connection header becomes one 'Connection: close' (added when absent), Keep-Alive is
    dropped, 'X-Frame-Options: SAMEORIGIN' is added when absent; every other line - and
    Transfer-Encoding / Content-Length - is left exactly as sent."""
    lines = head[:-4].split(b"\r\n")
    out = [lines[0]]
    has_connection = has_xfo = skipping = False
    for line in lines[1:]:
        if line[:1] in (b" ", b"\t"):              # continuation of the previous header
            if not skipping:
                out.append(line)
            continue
        name = line.split(b":", 1)[0].strip().lower()
        skipping = False
        if name == b"connection":
            skipping = True
            if not has_connection:
                out.append(b"Connection: close")
                has_connection = True
            continue
        if name == b"keep-alive":
            skipping = True
            continue
        if name == b"x-frame-options":
            has_xfo = True
        out.append(line)
    if not has_connection:
        out.append(b"Connection: close")
    if not has_xfo:
        out.append(b"X-Frame-Options: SAMEORIGIN")
    return b"\r\n".join(out) + b"\r\n\r\n"


# ------------------------------------------------------------------------ decision

class Decision:
    """What decide() wants: action 'proxy' (serial=True: at most one in flight per
    session) or 'respond' with a gateway-written status, body, type and headers."""

    __slots__ = ("action", "status", "body", "ctype", "headers", "serial")

    def __init__(self, action, status=0, body=b"", ctype=None, headers=(), serial=False):
        self.action = action
        self.status = status
        self.body = body
        self.ctype = ctype
        self.headers = tuple(headers)
        self.serial = serial

    def __repr__(self):
        if self.action == "proxy":
            return "Decision(proxy%s)" % (", serial" if self.serial else "")
        return "Decision(%d %r)" % (self.status, self.body[:60])


def _proxy(serial=False):
    return Decision("proxy", serial=serial)


def _answer(status, obj, headers=()):
    return Decision("respond", status, _jbody(obj), JSON, headers)


def _redirect(location):
    return Decision("respond", 302, b"", None, (("Location", location),))


def _refuse(html):
    if html:
        return Decision("respond", 403, _FORBIDDEN_PAGE, HTML)
    return _answer(403, {"error": "forbidden"})


def media_id_ok(query):
    """/audio and /download for `user`: exactly one `id` parameter (named case-
    insensitively, as the upstream's query collection does) whose decoded value ends in a
    media extension. A %u escape or a control character refuses the request outright,
    so the two sides cannot decode the value differently."""
    if query is None:
        return False
    found = []
    for part in query.split("&"):
        name, _, value = part.partition("=")
        if unquote_plus(name).lower() == "id":
            found.append(value)
    if len(found) != 1 or "%u" in found[0].lower():
        return False
    value = unquote_plus(found[0])
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return False
    return value.lower().endswith(MEDIA_EXTENSIONS)


def _user_policy(method, lpath, query, html):
    """The read-only listener (3.4). Everything not listed - unknown paths too - is
    refused."""
    if method in ("GET", "HEAD"):
        if lpath in OWNER_STATE_OBJECTS:
            return _answer(200, {})
        if lpath == LISTEN_MONTHS:
            return _answer(200, [])
        if _LISTEN_MONTH.fullmatch(lpath):
            return Decision("respond", 200, b"", NDJSON)
        if lpath in USER_PAGES or lpath in USER_ASSETS or lpath in USER_CATALOGS:
            return _proxy(lpath in SERIAL_PATHS)
        if lpath in USER_MEDIA:
            if lpath in MEDIA_ID_PATHS and not media_id_ok(query):
                return _refuse(html)
            return _proxy(lpath in SERIAL_PATHS)
        return _refuse(html)
    if method == "POST" and lpath in OWNER_STATE_SAVES:
        return _answer(200, {"ok": True, "readonly": True})
    return _refuse(html)


def _policy(method, lpath, query, identity, html):
    """Step 5. A token goes only where its scopes allow AND its owner's role would (a
    user-owned token is no wider than that user)."""
    if identity.kind == "token":
        if not scope_allows(identity.scopes, method, lpath):
            return _refuse(html)
    if identity.role == "admin":
        return _proxy()
    if identity.role == "user":
        return _user_policy(method, lpath, query, html)
    return _refuse(html)


def decide(method, path, query, headers, identity):
    """The access decision for every request the gateway does not answer itself (design
    3.3 + 3.4), on the head alone. PURE: no store, no sockets, no clock.

    identity: None (nobody), INVALID_TOKEN (a sasa_ bearer that did not validate), or a
    sasa_auth.Identity. headers: the parsed [(name, value)] list. -> Decision."""
    lpath = path.lower()
    html = _wants_html(headers)
    read = method in ("GET", "HEAD")
    # 1. a bearer that does not validate never falls through to the cookie
    if identity is INVALID_TOKEN:
        return _answer(401, {"error": "invalid_token"}, _AUTH_REQUIRED)
    # 2. nobody: navigations go to the login page, everything else gets a 401 the shell
    #    and realm.js react to
    if identity is None:
        if read and html:
            target = path if query is None else path + "?" + query
            return _redirect("/login?next=" + quote(target, safe=""))
        # 2b. the login page is itself anonymous: its assets must load before sign-in,
        # or /login renders unstyled behind the redirect (cp3 QA 2026-12-08).
        if read and lpath in ANON_ASSETS:
            return _proxy()
        return _answer(401, {"error": "auth_required"}, _AUTH_REQUIRED)
    if identity.kind == "session":
        host = _first(headers, "host")
        if not read:
            # 3. the cookie is ambient: a state change must come from our own origin
            origins = _values(headers, "origin")
            if len(origins) != 1 or not same_origin(origins[0], host):
                return _answer(403, {"error": "bad_origin"})
        elif lpath not in _PAGE_SET:
            # 4. a cross-port page must not be able to pull data or trigger work
            sources = _values(headers, "referer") + _values(headers, "origin")
            if sources:
                if not all(same_origin(value, host) for value in sources):
                    return _answer(403, {"error": "bad_referer"})
            elif not html or lpath in SIDE_EFFECT_GETS:
                return _answer(403, {"error": "bad_referer"})
    # 5. policy (6. proxy is the caller's)
    return _policy(method, lpath, query, identity, html)


def pages_for(identity):
    """The page paths this identity may GET (what /auth/me reports), derived from the
    policy itself so the two never drift. /account needs a session."""
    if not isinstance(identity, Identity):
        return []
    pages = []
    for page in PAGE_PATHS:
        if page == "/account":
            if identity.kind == "session":
                pages.append(page)
        elif _policy("GET", page, None, identity, True).action == "proxy":
            pages.append(page)
    return pages


def _is_own_route(lpath):
    return (lpath in _GET_ROUTES or lpath in _POST_ROUTES or lpath == "/auth"
            or lpath.startswith("/auth/"))


def _cookie(name, value, max_age, secure):
    parts = ["%s=%s" % (name, value), "Path=/", "HttpOnly", "SameSite=Strict"]
    if max_age is not None:
        parts.append("Max-Age=%d" % max_age)
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def _json_object(body):
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _close(sock):
    if sock is not None:
        try:
            sock.close()
        except OSError:
            pass


# ------------------------------------------------------------------------ engine

class _Conn:
    __slots__ = ("client", "peer", "upstream", "req", "started", "evicted")

    def __init__(self, client, peer):
        self.client = client
        self.peer = peer[0] if isinstance(peer, tuple) and peer else str(peer)
        self.upstream = None
        self.req = None
        self.started = False      # response bytes have reached the client
        self.evicted = False      # dropped from the pre-decision set to make way: close it


class Gateway:
    """The proxy engine. start() binds listen (port 0 = ephemeral; .port tells which) and
    serves in daemon threads; stop() closes everything and flushes the store.

    store: a sasa_auth.AuthStore. upstream: (host, port), resolved per connection.
    Every timeout and size in design 3.1 is a constructor argument so tests can shrink
    them.

    Of the max_connections, at most max_pending may still be before their access decision
    (head unread, or an /auth/* body still arriving). Past that the OLDEST of them is
    dropped to make way: a client that sends its request at once gets through, while one
    that keeps stalled or dripping connections open (no account needed) only displaces
    its own. Requests past the decision are never evicted."""

    def __init__(self, store, upstream, *, listen=("127.0.0.1", 0), upstream_host=None,
                 secure_cookies="auto", page_dir=None, max_connections=MAX_CONNECTIONS,
                 max_pending=MAX_PENDING,
                 head_timeout=HEAD_TIMEOUT, body_idle_timeout=BODY_IDLE_TIMEOUT,
                 connect_timeout=CONNECT_TIMEOUT, first_byte_timeout=FIRST_BYTE_TIMEOUT,
                 upstream_idle_timeout=UPSTREAM_IDLE_TIMEOUT, linger_seconds=LINGER_SECONDS,
                 linger_bytes=LINGER_BYTES, health_ttl=HEALTH_TTL, head_max=HEAD_MAX,
                 response_head_max=RESPONSE_HEAD_MAX, auth_body_max=AUTH_BODY_MAX,
                 proxy_body_max=PROXY_BODY_MAX):
        if secure_cookies not in SECURE_MODES:
            raise ValueError("secure_cookies must be one of %s" % ", ".join(SECURE_MODES))
        if max_pending < 1:
            raise ValueError("max_pending must be at least 1")
        self.store = store
        self.upstream = (upstream[0], int(upstream[1]))
        self.listen = (listen[0], int(listen[1]))
        self.upstream_host = upstream_host
        self.secure_cookies = secure_cookies
        self.page_dir = os.path.abspath(page_dir or os.path.dirname(os.path.abspath(__file__)))
        self.max_connections = max_connections
        self.max_pending = max_pending
        self.head_timeout = head_timeout
        self.body_idle_timeout = body_idle_timeout
        self.connect_timeout = connect_timeout
        self.first_byte_timeout = first_byte_timeout
        self.upstream_idle_timeout = upstream_idle_timeout
        self.linger_seconds = linger_seconds
        self.linger_bytes = linger_bytes
        self.health_ttl = health_ttl
        self.head_max = head_max
        self.response_head_max = response_head_max
        self.auth_body_max = auth_body_max
        self.proxy_body_max = proxy_body_max
        self.port = None
        self._sock = None
        self._thread = None
        self._stopping = False
        self._lock = threading.Lock()
        self._conns = set()             # live _Conn objects (the 256 cap counts these)
        self._waiting = {}              # those not yet past the decision, oldest first
        self._inflight = set()          # sessions with a serial request upstream
        self._pages = {}                # name -> ((mtime_ns, size), bytes)
        self._page_lock = threading.Lock()
        self._health = None             # (monotonic time, ok)
        self._health_lock = threading.Lock()

    # ------------------------------------------------------------ lifecycle

    def start(self):
        host, port = self.listen
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            if os.name == "posix":      # on Windows SO_REUSEADDR would allow port theft
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
            sock.listen(128)
        except OSError:
            sock.close()
            raise
        self._sock = sock
        self.port = sock.getsockname()[1]
        self._thread = threading.Thread(target=self._accept_loop, args=(sock,),
                                        name="gateway-accept", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stopping = True
        sock, self._sock = self._sock, None
        if sock is None:
            return
        host = self.listen[0]
        wake = {"": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
        try:                            # accept() does not wake on close() everywhere
            socket.create_connection((wake, self.port), timeout=1).close()
        except OSError:
            pass
        _close(sock)
        if self._thread is not None:
            self._thread.join(2)
        with self._lock:
            conns = list(self._conns)
        for conn in conns:
            for s in (conn.client, conn.upstream):
                if s is not None:
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
        try:
            self.store.flush()
        except Exception:               # a failed flush must not stop the shutdown
            pass

    def _accept_loop(self, sock):
        while not self._stopping:
            try:
                client, peer = sock.accept()
            except OSError:
                if self._stopping:
                    return
                time.sleep(0.05)        # e.g. out of file descriptors: back off
                continue
            if self._stopping:
                _close(client)
                return
            conn = _Conn(client, peer)
            with self._lock:
                full = len(self._conns) >= self.max_connections
                if not full:
                    self._conns.add(conn)
                    if len(self._waiting) >= self.max_pending:
                        # the oldest connection still before its decision makes way; its
                        # thread sees the flag within PENDING_POLL (no cross-thread socket
                        # call: shutdown() does not wake a Windows recv, close() races)
                        oldest = next(iter(self._waiting))
                        del self._waiting[oldest]
                        oldest.evicted = True
                    self._waiting[conn] = None
            if full:
                self._overflow(client)
                continue
            try:
                threading.Thread(target=self._run, args=(conn,), daemon=True).start()
            except RuntimeError:
                with self._lock:
                    self._conns.discard(conn)
                    self._waiting.pop(conn, None)
                _close(client)

    def _overflow(self, client):
        """At the connection cap: 503 written from the accept loop itself (no thread, so
        no lingering read either), then closed."""
        try:
            client.settimeout(1.0)
            client.sendall(build_response(503, _jbody({"error": "busy"}), JSON,
                                          (("Retry-After", "2"),)))
            client.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        finally:
            _close(client)

    def _run(self, conn):
        try:
            self._serve(conn)
        finally:
            with self._lock:
                self._conns.discard(conn)
                self._waiting.pop(conn, None)

    def _passed(self, conn):
        """conn's request is past the access decision (to be proxied, or an /auth/* body
        fully read): it leaves the pre-decision set and is never evicted after this. One
        that was evicted first is dropped."""
        with self._lock:
            if conn.evicted:
                raise _Drop()
            self._waiting.pop(conn, None)

    # ------------------------------------------------------------ one connection

    def _serve(self, conn):
        try:
            try:
                conn.client.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            except OSError:
                pass
            try:
                reply = self._handle(conn)
            except HttpError as err:
                reply = build_response(err.status, _jbody({"error": err.error}), JSON,
                                       err.headers, self._head_only(conn))
            except _Drop:
                reply = None
            except OSError:
                reply = None
            except Exception as exc:    # a bug must not leak details or kill the server
                _log("internal error: %s" % type(exc).__name__)
                reply = build_response(500, _jbody({"error": "internal"}), JSON, (),
                                       self._head_only(conn))
            if reply is not None and not conn.started:
                self._finish(conn.client, reply)
        finally:
            _close(conn.upstream)
            _close(conn.client)

    @staticmethod
    def _head_only(conn):
        return conn.req is not None and conn.req.method == "HEAD"

    def _out(self, req, status, body=b"", ctype=None, headers=()):
        return build_response(status, body, ctype, headers, req.method == "HEAD")

    def _finish(self, client, data):
        """Write a gateway response, then the lingering close."""
        try:
            client.settimeout(self.body_idle_timeout)
            client.sendall(data)
        except OSError:                 # socket.timeout included
            return
        self._linger(client)

    def _linger(self, client):
        """The lingering close after a complete response: shut our side, read and discard
        until EOF / linger_bytes / linger_seconds, so the kernel does not answer bytes we
        never read (an unread body, a pipelined request) with an RST that eats the end of
        the response."""
        try:
            client.shutdown(socket.SHUT_WR)
            deadline = time.monotonic() + self.linger_seconds
            drained = 0
            while drained < self.linger_bytes:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                client.settimeout(left)
                chunk = client.recv(min(CHUNK, self.linger_bytes - drained))
                if not chunk:
                    break
                drained += len(chunk)
        except OSError:                 # socket.timeout included
            pass

    def _read_head(self, conn):
        """-> (head without its blank line, bytes already read after it), or None when the
        connection closed / timed out / reset with zero bytes read (dropped silently).
        Only the new bytes (and the few before them) are scanned after each read, so a
        head that trickles in a byte at a time costs linear work, not a rescan per byte.
        Reads wake every PENDING_POLL to notice an eviction (-> _Drop)."""
        client = conn.client
        deadline = time.monotonic() + self.head_timeout
        buf = bytearray()
        old = 0                         # len(buf) before the last read
        while True:
            end = buf.find(b"\r\n\r\n", max(0, old - 3))
            if end >= 0:
                return bytes(buf[:end]), bytes(buf[end + 4:])
            # a bare CR / LF can be refused at once; a CR at the very end may still be
            # followed by its LF (search() at pos still sees the byte before it)
            stop = len(buf) - 1 if buf.endswith(b"\r") else len(buf)
            if _BAD_BREAK.search(buf, max(0, old - 1), stop):
                raise HttpError(400, "bad_request")
            if len(buf) >= self.head_max:
                raise HttpError(400, "bad_request")
            left = deadline - time.monotonic()
            if left <= 0:
                if not buf:
                    return None
                raise HttpError(400, "bad_request")
            client.settimeout(min(left, PENDING_POLL))
            try:
                chunk = client.recv(self.head_max - len(buf))
            except socket.timeout:
                chunk = None            # the deadline is checked at the top
            except OSError:
                return None
            if conn.evicted:
                raise _Drop()
            if chunk is None:
                old = len(buf)          # nothing new to scan
                continue
            if not chunk:
                if not buf:
                    return None
                raise HttpError(400, "bad_request")
            old = len(buf)
            buf += chunk

    def _handle(self, conn):
        """-> the bytes of a gateway-written response, or None when the request was
        proxied (or dropped)."""
        got = self._read_head(conn)
        if got is None:
            return None
        head, rest = got
        req = parse_request(head)
        conn.req = req
        if req.method == "OPTIONS":
            return self._out(req, 204, headers=(("Allow", _ALLOW),))
        if _is_own_route(req.lpath):
            return self._own_route(conn, req, rest)
        identity = self._identity(req)
        decision = decide(req.method, req.path, req.query, req.headers, identity)
        if decision.action != "proxy":
            return self._out(req, decision.status, decision.body, decision.ctype,
                             decision.headers)
        self._passed(conn)
        return self._proxy(conn, req, rest, identity, decision.serial)

    # ------------------------------------------------------------ identity

    def _session(self, req):
        """(Identity, raw token) for the first sasayaki_session value that validates."""
        tried = 0
        for header in req.values("cookie"):
            for raw in parse_cookie(header, SESSION_COOKIE):
                if tried >= _COOKIE_TRIES:
                    return None
                tried += 1
                identity = self.store.session_identity(raw)
                if identity is not None:
                    return identity, raw
        return None

    def _identity(self, req):
        """Step 1: the sasa_ bearer when one is present (INVALID_TOKEN when it does not
        validate - no fall-through to the cookie), else the first valid session cookie."""
        bearers = [value for value in req.values("authorization") if _SASA_AUTH.match(value)]
        if bearers:
            tokens = {bearer_token(value) for value in bearers}
            if len(tokens) != 1 or None in tokens:
                return INVALID_TOKEN
            identity = self.store.token_identity(tokens.pop())
            return identity if identity is not None else INVALID_TOKEN
        found = self._session(req)
        return found[0] if found else None

    def _devices(self, req):
        found = [value for header in req.values("cookie")
                 for value in parse_cookie(header, DEVICE_COOKIE)]
        return found[:_DEVICE_TRIES] or [None]

    def _secure(self, req):
        if self.secure_cookies == "always":
            return True
        if self.secure_cookies == "never":
            return False
        origins = req.values("origin")
        return len(origins) == 1 and origin_scheme(origins[0]) == "https"

    # ------------------------------------------------------------ own routes

    def _own_route(self, conn, req, rest):
        path = req.lpath
        if path in _GET_ROUTES:
            if req.method not in ("GET", "HEAD"):
                raise HttpError(405, "method_not_allowed", (("Allow", "GET, HEAD, OPTIONS"),))
            if path == "/healthz":
                ok = self._upstream_up()
                return self._out(req, 200 if ok else 503, _jbody({"ok": ok}), JSON)
            if path == "/login":
                return self._page(req, LOGIN_PAGE)
            if path == "/auth/me":
                return self._me(req)
            return self._account(req)
        if path in _POST_ROUTES:
            if req.method != "POST":
                raise HttpError(405, "method_not_allowed", (("Allow", "POST, OPTIONS"),))
            return self._auth_post(conn, req, rest)
        return self._out(req, 404, _jbody({"error": "not_found"}), JSON)

    def _load_page(self, name):
        path = os.path.join(self.page_dir, name)
        try:
            st = os.stat(path)
        except OSError:
            return None
        sig = (st.st_mtime_ns, st.st_size)
        with self._page_lock:
            cached = self._pages.get(name)
            if cached is not None and cached[0] == sig:
                return cached[1]
        try:
            with open(path, "rb") as handle:
                data = handle.read()
        except OSError:
            return None
        with self._page_lock:
            self._pages[name] = (sig, data)
        return data

    def _page(self, req, name):
        data = self._load_page(name)
        if data is None:
            return self._out(req, 500, ("%s is missing on the server.\n" % name).encode("ascii"),
                             TEXT)
        return self._out(req, 200, data, HTML)

    def _me(self, req):
        identity = self._identity(req)
        out = {"authenticated": False, "configured": bool(self.store.has_users())}
        if isinstance(identity, Identity):
            out.update(authenticated=True, username=identity.username, role=identity.role,
                       pages=pages_for(identity))
        return self._out(req, 200, _jbody(out), JSON)

    def _account(self, req):
        identity = self._identity(req)
        decision = decide(req.method, req.path, req.query, req.headers, identity)
        if decision.action == "proxy":
            if identity.kind == "session":
                return self._page(req, ACCOUNT_PAGE)
            decision = _refuse(_wants_html(req.headers))       # a token has no account page
        return self._out(req, decision.status, decision.body, decision.ctype,
                         decision.headers)

    def _origin_ok(self, req):
        origins = req.values("origin")
        return len(origins) == 1 and same_origin(origins[0], req.first("host"))

    def _auth_post(self, conn, req, rest):
        session = None
        if req.lpath == "/auth/login":
            if not self._origin_ok(req):
                return self._out(req, 403, _jbody({"error": "bad_origin"}), JSON)
        else:
            session = self._session(req)
            if session is None:
                return self._out(req, 401, _jbody({"error": "auth_required"}), JSON,
                                 _AUTH_REQUIRED)
            if not self._origin_ok(req):
                return self._out(req, 403, _jbody({"error": "bad_origin"}), JSON)
        length = req.content_length
        if length > self.auth_body_max:
            return self._out(req, 413, _jbody({"error": "too_large"}), JSON)
        self._continue(conn, req, rest, length)
        body = self._read_body(conn, rest, length)
        self._passed(conn)
        try:
            if req.lpath == "/auth/login":
                return self._login(conn, req, body)
            identity, raw = session
            if req.lpath == "/auth/logout":
                self.store.logout(raw)
                return self._signed_out(req)
            if req.lpath == "/auth/logout-all":
                try:
                    self.store.logout_all(identity.username)
                except AuthError as err:
                    if err.code != "not_found":
                        raise
                return self._signed_out(req)
            return self._password(conn, req, body, identity)
        except AuthError:
            return self._out(req, 503, _jbody({"error": "store_unreadable"}), JSON)

    def _signed_out(self, req):
        clear = _cookie(SESSION_COOKIE, "", 0, self._secure(req))
        return self._out(req, 200, _jbody({"ok": True}), JSON, (("Set-Cookie", clear),))

    def _login(self, conn, req, body):
        data = _json_object(body)
        username = data.get("username") if data is not None else None
        password = data.get("password") if data is not None else None
        if not isinstance(username, str) or not isinstance(password, str):
            return self._out(req, 400, _jbody({"error": "bad_request"}), JSON)
        remember = bool(data.get("remember", True))
        # Every device cookie value is tried, but only past a 'throttled' answer (which
        # runs no hash): a cookie planted from another port cannot push the browser's
        # real device off its own counter.
        for device in self._devices(req):
            ok, token, minted, reason = self.store.login(
                username, password, client=conn.peer, user_agent=req.first("user-agent"),
                remember=remember, device_token=device)
            if reason != "throttled":
                break
        if reason == "throttled":
            return self._out(req, 429, _jbody({"error": "throttled"}), JSON)
        if not ok:
            return self._out(req, 401, _jbody({"error": "invalid"}), JSON)
        secure = self._secure(req)
        cookies = [("Set-Cookie", _cookie(SESSION_COOKIE, token,
                                          REMEMBER_MAX_AGE if remember else None, secure))]
        if minted:
            cookies.append(("Set-Cookie", _cookie(DEVICE_COOKIE, minted, DEVICE_MAX_AGE,
                                                  secure)))
        return self._out(req, 200, _jbody({"ok": True}), JSON, cookies)

    def _password(self, conn, req, body, identity):
        data = _json_object(body)
        current = data.get("current") if data is not None else None
        new = data.get("new") if data is not None else None
        if not isinstance(current, str) or not isinstance(new, str):
            return self._out(req, 400, _jbody({"error": "bad_request"}), JSON)
        if not PASSWORD_MIN <= len(new) <= PASSWORD_MAX:
            return self._out(req, 400, _jbody({"error": "weak_password"}), JSON)
        for device in self._devices(req):
            reason = self.store.check_password(identity.username, current, client=conn.peer,
                                               device_token=device)
            if reason != "throttled":
                break
        if reason == "throttled":
            return self._out(req, 429, _jbody({"error": "throttled"}), JSON)
        if reason != "ok":
            return self._out(req, 401, _jbody({"error": "invalid"}), JSON)
        try:
            self.store.set_password(identity.username, new,
                                    keep_session_hash=identity.session_hash)
        except AuthError as err:
            if err.code == "weak_password":
                return self._out(req, 400, _jbody({"error": "weak_password"}), JSON)
            if err.code == "not_found":
                return self._out(req, 401, _jbody({"error": "invalid"}), JSON)
            raise
        return self._out(req, 200, _jbody({"ok": True}), JSON)

    def _upstream_up(self):
        """GET /healthz: a TCP connect to the upstream, cached health_ttl seconds."""
        with self._health_lock:
            now = time.monotonic()
            if self._health is not None and 0 <= now - self._health[0] < self.health_ttl:
                return self._health[1]
            try:
                socket.create_connection(self.upstream, timeout=self.connect_timeout).close()
                ok = True
            except OSError:
                ok = False
            self._health = (time.monotonic(), ok)
            return ok

    # ------------------------------------------------------------ bodies

    def _continue(self, conn, req, rest, length):
        """100 Continue: only once the decision has passed, only to HTTP/1.1, only while
        body bytes are still to come."""
        if req.expect_continue and req.version == "HTTP/1.1" and len(rest) < length:
            conn.client.settimeout(self.body_idle_timeout)
            try:
                conn.client.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
            except OSError:
                raise _Drop() from None

    def _read_body(self, conn, rest, length):
        """Exactly `length` bytes (a gateway route's small body), within body_idle_timeout
        in TOTAL: a per-read deadline would let a client that drips a byte at a time hold
        the connection for hours, before any account is checked. Reads wake every
        PENDING_POLL to notice an eviction. Bytes after the body are never looked at."""
        data = rest[:length]
        deadline = time.monotonic() + self.body_idle_timeout
        while len(data) < length:
            left = deadline - time.monotonic()
            if left <= 0:
                raise _Drop()
            conn.client.settimeout(min(left, PENDING_POLL))
            try:
                chunk = conn.client.recv(min(CHUNK, length - len(data)))
            except socket.timeout:
                chunk = None
            except OSError:
                raise _Drop() from None
            if conn.evicted or chunk == b"":
                raise _Drop()
            if chunk:
                data += chunk
        return data

    # ------------------------------------------------------------ proxy

    def _proxy(self, conn, req, rest, identity, serial):
        length = req.content_length or 0
        if length > self.proxy_body_max:
            return self._out(req, 413, _jbody({"error": "too_large"}), JSON)
        key = None
        if serial:
            key = identity.session_hash or "token:%s" % identity.token_id
            with self._lock:
                if key in self._inflight:
                    return self._out(req, 429, _jbody({"error": "busy"}), JSON,
                                     (("Retry-After", "1"),))
                self._inflight.add(key)
        try:
            return self._forward(conn, req, rest, identity, length)
        finally:
            if key is not None:
                with self._lock:
                    self._inflight.discard(key)

    def _unavailable(self, req):
        return self._out(req, 502, _jbody({"error": "upstream_unavailable"}), JSON,
                         (("Retry-After", "2"),))

    def _forward(self, conn, req, rest, identity, length):
        try:
            upstream = socket.create_connection(self.upstream, timeout=self.connect_timeout)
        except OSError:                 # refused, unresolvable or timed out
            return self._unavailable(req)
        conn.upstream = upstream
        self._continue(conn, req, rest, length)
        # The request: rebuilt head + exactly Content-Length body bytes, streamed. Nothing
        # after the body is ever read; the upstream is never half-closed.
        body = rest[:length]
        remaining = length - len(body)
        upstream.settimeout(self.upstream_idle_timeout)
        try:
            upstream.sendall(build_upstream_head(req, identity, self.upstream_host) + body)
        except OSError:
            return self._unavailable(req)
        conn.client.settimeout(self.body_idle_timeout)
        while remaining > 0:
            try:
                chunk = conn.client.recv(min(CHUNK, remaining))
            except OSError:             # socket.timeout included: the 30 s idle deadline
                raise _Drop() from None
            if not chunk:
                raise _Drop()
            try:
                upstream.sendall(chunk)
            except OSError:
                return self._unavailable(req)
            remaining -= len(chunk)
        # The response head (interim 1xx answers are dropped: Expect never goes upstream).
        upstream.settimeout(self.first_byte_timeout)
        buf = b""
        while True:
            end = buf.find(b"\r\n\r\n")
            if end < 0:
                if len(buf) > self.response_head_max:
                    return self._unavailable(req)
                try:
                    chunk = upstream.recv(CHUNK)
                except socket.timeout:
                    return self._out(req, 504, _jbody({"error": "upstream_timeout"}), JSON)
                except OSError:
                    return self._unavailable(req)
                if not chunk:
                    return self._unavailable(req)
                buf += chunk
                upstream.settimeout(self.upstream_idle_timeout)
                continue
            if end + 4 > self.response_head_max:
                return self._unavailable(req)
            head, buf = buf[:end + 4], buf[end + 4:]
            status = _STATUS_LINE.match(head)
            if status is None or status.group(1) == b"101":
                return self._unavailable(req)
            if not head.startswith(b"1", status.start(1)):
                break
        # Splice and pipe to EOF. The client send has no timeout (a paused player stops
        # reading); SO_KEEPALIVE notices a peer that is gone. Any error on either side
        # ends here and _serve's finally closes both sockets at once.
        conn.client.settimeout(None)
        conn.started = True
        conn.client.sendall(splice_response_head(head) + buf)
        while True:
            try:
                data = upstream.recv(CHUNK)
            except OSError:             # socket.timeout included: idle mid-body
                raise _Drop() from None
            if not data:
                # a clean end: free the upstream, then the client's lingering close - bytes
                # after the request are still unread, and a plain close() over them is an
                # RST that can cut off the end of a close-delimited body
                _close(upstream)
                self._linger(conn.client)
                return None
            conn.client.sendall(data)


# ------------------------------------------------------------------------ command line

def _hostport(text):
    """'host:port' / '[v6]:port' -> (host, port); ValueError otherwise."""
    host, sep, port = (text or "").strip().rpartition(":")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not sep or not host or not port.isdigit() or not 0 <= int(port) <= 65535:
        raise ValueError(text)
    return host, int(port)


def parse_args(argv=None, environ=None):
    """The command line with its env fallbacks. Exits (argparse) when the listen
    address, the upstream or the auth directory is missing - there is no default auth
    directory: inside a container that would be a throwaway layer."""
    environ = os.environ if environ is None else environ
    parser = argparse.ArgumentParser(
        prog="auth_gateway.py",
        description="Sasayaki login gateway: answers /login and /auth/*, proxies the rest.")
    parser.add_argument("--listen", default=environ.get("SASAYAKI_GATEWAY_LISTEN"),
                        help="HOST:PORT to listen on (env SASAYAKI_GATEWAY_LISTEN)")
    parser.add_argument("--upstream", default=environ.get("SASAYAKI_UPSTREAM"),
                        help="HOST:PORT of the app server (env SASAYAKI_UPSTREAM)")
    parser.add_argument("--auth-dir", default=environ.get("SASAYAKI_AUTH_DIR"),
                        help="the auth state directory (env SASAYAKI_AUTH_DIR)")
    parser.add_argument("--secure-cookies", default=environ.get("SASAYAKI_AUTH_SECURE") or "auto",
                        help="auto | always | never (env SASAYAKI_AUTH_SECURE)")
    parser.add_argument("--upstream-host", default=None,
                        help="HOST:PORT sent upstream as Host instead of the client's")
    args = parser.parse_args(argv)
    if not args.auth_dir:
        parser.error("no auth directory: pass --auth-dir or set SASAYAKI_AUTH_DIR")
    if not args.listen:
        parser.error("no listen address: pass --listen or set SASAYAKI_GATEWAY_LISTEN")
    if not args.upstream:
        parser.error("no upstream: pass --upstream or set SASAYAKI_UPSTREAM")
    if args.secure_cookies not in SECURE_MODES:
        parser.error("--secure-cookies must be auto, always or never")
    try:
        args.listen = _hostport(args.listen)
    except ValueError:
        parser.error("--listen must be HOST:PORT")
    try:
        args.upstream = _hostport(args.upstream)
    except ValueError:
        parser.error("--upstream must be HOST:PORT")
    if args.upstream_host is not None and not _HOSTPORT_TEXT.fullmatch(args.upstream_host):
        parser.error("--upstream-host must be HOST:PORT")
    return args


def _writable(directory):
    probe = os.path.join(directory, ".gateway-probe-%s" % secrets.token_hex(4))
    try:
        fd = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        os.unlink(probe)
        return True
    except OSError:
        return False


def main(argv=None):
    args = parse_args(argv)
    directory = os.path.abspath(args.auth_dir)
    _log("auth dir: %s" % directory)
    if not os.path.isdir(directory) or not _writable(directory):
        _log("the auth dir is missing or not writable - refusing to start")
        return 2
    try:
        store = AuthStore(directory)
    except AuthError:
        _log("the auth store cannot be opened - refusing to start")
        return 2
    if not store.has_users():
        _log("no accounts exist yet: every request is refused until one is added with "
             "sasa_users.py add <name> --admin")
    gateway = Gateway(store, args.upstream, listen=args.listen,
                      upstream_host=args.upstream_host, secure_cookies=args.secure_cookies)
    try:
        gateway.start()
    except OSError as exc:
        _log("cannot listen on %s:%d (%s)" % (args.listen[0], args.listen[1],
                                              type(exc).__name__))
        return 2
    _log("listening on %s:%d -> upstream %s:%d (secure cookies: %s)"
         % (args.listen[0], gateway.port, args.upstream[0], args.upstream[1],
            args.secure_cookies))
    stopping = threading.Event()

    def _on_signal(_signum, _frame):
        stopping.set()

    for name in ("SIGTERM", "SIGINT"):
        signum = getattr(signal, name, None)
        if signum is not None:
            try:
                signal.signal(signum, _on_signal)
            except (ValueError, OSError):
                pass
    try:
        while not stopping.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        gateway.stop()
        _log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
