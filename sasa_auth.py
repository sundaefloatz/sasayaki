"""sasa_auth - the framework-free auth core behind auth_gateway.py and sasa_users.py.

Users, passwords, sessions, device cookies, machine tokens, the login throttle and the
origin / path helpers. Contract: docs/2026-10-02-login-design.md section 2. Stdlib only,
Python 3.10+. Imports nothing from this repo (not even paths) and knows nothing about
sockets or http.server - callers hand it strings.

State lives in ONE directory that must already exist (it is never created here: a
mistyped --auth-dir must fail, not start an empty throwaway store):
    users.json  sessions.json  tokens.json  auth.log  .lock
The gateway and the CLI are separate processes on that directory, possibly on different
clocks, so:
  - every mutation is lock -> re-read from disk -> modify -> temp file -> fsync ->
    os.replace; a cached copy is never the base of a write;
  - readers notice the other side's writes within a second (mtime/size/inode);
  - revocation is the integer session_gen on the user record, never a timestamp.

Nothing in this module prints, logs or raises a password, token, cookie or hash.

Additions to the spec'd API (everything in section 2 is here with its exact signature):
  AuthStore.check_password()  - verify a password with the login throttle but WITHOUT
                                minting a session (what POST /auth/password needs);
  SESSION_COOKIE / DEVICE_COOKIE, AuthStore.session_cookie / .device_cookie.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import copy
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field

try:
    import fcntl
except ImportError:            # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:            # POSIX
    msvcrt = None

APP_ID = "sasayaki"                       # cookie names: f"{APP_ID}_session", f"{APP_ID}_device"
SESSION_COOKIE = APP_ID + "_session"
DEVICE_COOKIE = APP_ID + "_device"
PASSWORD_MIN, PASSWORD_MAX = 10, 256
IDLE_SECONDS, ABSOLUTE_SECONDS = 30 * 86400, 90 * 86400            # "keep me signed in"
SHORT_IDLE_SECONDS, SHORT_ABSOLUTE_SECONDS = 12 * 3600, 24 * 3600  # remember=False
USERNAME_RE = r"^[a-z0-9][a-z0-9._-]{0,31}$"                       # usernames are lowercased labels
RESERVED = {"system", "api", "internal", "anonymous", "root"}
ROLES = ("admin", "user")
TOKEN_PREFIX = "sasa_"
DEFAULT_NEXT = "/app"

# Password hashing. The stored string carries its own parameters, so verify_password()
# never reads these - tests lower _SCRYPT_N / _PBKDF2_ITERATIONS to keep the suite fast.
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2 ** 15, 8, 1
_SCRYPT_MAXMEM = 128 * 1024 * 1024
_PBKDF2_ITERATIONS = 600000
_SALT_BYTES, _DKLEN = 16, 32
_HASH_SLOTS = threading.BoundedSemaphore(2)     # at most 2 hashes run at once, process-wide
_scrypt = getattr(hashlib, "scrypt", None)      # None on an OpenSSL build without scrypt

_RELOAD_SECONDS = 1.0            # how often the files are checked for another process's write
_SEEN_WRITE_SECONDS = 300        # last_seen / last_used reach the disk at most this often
_FLUSH_RETRY_SECONDS = 5
_UA_MAX = 160
_DEVICES_MAX = 20
_TOKEN_MAX = 512                 # longest credential string that is even looked at
_LOG_MAX = 2 * 1024 * 1024
_REPLACE_RETRIES, _REPLACE_WAIT = 5, 0.05
_LOCK_TIMEOUT, _LOCK_POLL = 10.0, 0.02
_USER_BURST, _USER_REFILL = 5, 10.0          # per-username bucket: burst 5, 1 per 10 s
_GLOBAL_BURST, _GLOBAL_REFILL = 30, 2.0      # global bucket: burst 30, 1 per 2 s
_DEVICE_FAILS, _DEVICE_WINDOW = 5, 300       # per known device: 5 failures in 5 min
_THROTTLE_LOG_SECONDS = 5
_BUCKETS_MAX = 512
_GLOBAL_KEY = ("global", "")
_POSIX = os.name == "posix"
_sleep = time.sleep

_USERNAME = re.compile(USERNAME_RE)
_PATH = re.compile(r"/[A-Za-z0-9._/-]*")
_AUTHORITY = re.compile(r"[a-z0-9._:\[\]-]+")
_BEARER = re.compile(r"[Bb][Ee][Aa][Rr][Ee][Rr][ \t]+(sasa_[A-Za-z0-9_-]+)")
_METHODS = re.compile(r"[A-Z]+(,[A-Z]+)*")
_LOG_UNSAFE = re.compile(r"[^A-Za-z0-9._:@\[\]-]")


class AuthError(Exception):
    """A refused operation. .code is one of: 'bad_username', 'reserved', 'exists',
    'weak_password', 'not_found', 'last_admin', 'bad_role', 'bad_scope', 'store_unreadable'
    (the last also covers an auth directory that is missing or cannot be locked or
    written). The message is the code itself - never caller input."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Identity:
    uid: str
    username: str
    role: str                    # read from the user record at lookup time, never stored
    kind: str                    # 'session' | 'token'
    token_id: str | None = None
    scopes: tuple = ()           # only for kind == 'token'
    session_hash: str | None = field(default=None, repr=False)   # only for kind == 'session'


class _Unparsable(Exception):
    """A store file exists but is not the JSON this module writes."""

    def __init__(self, sig):
        super().__init__("unparsable")
        self.sig = sig


# --------------------------------------------------------------------------- passwords

def _b64(raw):
    return base64.b64encode(raw).decode("ascii")


def _unb64(text):
    return base64.b64decode(text.encode("ascii"), validate=True)


def _derive(scheme, pw, salt, cost, r=0, p=0):
    """Run ONE key derivation. Every hash in the module goes through here, so the
    two-at-a-time limit holds and tests can count the calls."""
    data = pw.encode("utf-8", "surrogatepass")
    with _HASH_SLOTS:
        if scheme == "scrypt":
            return _scrypt(data, salt=salt, n=cost, r=r, p=p, dklen=_DKLEN, maxmem=_SCRYPT_MAXMEM)
        return hashlib.pbkdf2_hmac("sha256", data, salt, cost, dklen=_DKLEN)


def hash_password(pw: str) -> str:
    """-> 'scrypt$15$8$1$<salt b64>$<hash b64>', or 'pbkdf2_sha256$600000$<salt>$<hash>'
    when this Python has no scrypt. Raises AuthError('weak_password') when the length is
    outside [PASSWORD_MIN, PASSWORD_MAX]."""
    if not isinstance(pw, str) or not PASSWORD_MIN <= len(pw) <= PASSWORD_MAX:
        raise AuthError("weak_password")
    salt = secrets.token_bytes(_SALT_BYTES)
    if _scrypt is not None:
        try:
            digest = _derive("scrypt", pw, salt, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P)
            return "scrypt$%d$%d$%d$%s$%s" % (_SCRYPT_N.bit_length() - 1, _SCRYPT_R, _SCRYPT_P,
                                              _b64(salt), _b64(digest))
        except (ValueError, MemoryError, OSError):
            pass                 # scrypt refused by this OpenSSL: fall back
    digest = _derive("pbkdf2", pw, salt, _PBKDF2_ITERATIONS)
    return "pbkdf2_sha256$%d$%s$%s" % (_PBKDF2_ITERATIONS, _b64(salt), _b64(digest))


def verify_password(pw: str, stored: str) -> bool:
    """True when pw matches a string hash_password() produced. The cost parameters come
    from the stored string. Anything malformed, or a pw longer than PASSWORD_MAX, is
    False (the over-long case without hashing). Never raises."""
    if not isinstance(pw, str) or not isinstance(stored, str) or len(pw) > PASSWORD_MAX:
        return False
    parts = stored.split("$")
    try:
        if parts[0] == "scrypt" and len(parts) == 6 and _scrypt is not None:
            log_n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
            if not (1 <= log_n <= 20 and 1 <= r <= 32 and 1 <= p <= 16):
                return False
            salt, want = _unb64(parts[4]), _unb64(parts[5])
            got = _derive("scrypt", pw, salt, 2 ** log_n, r, p)
        elif parts[0] == "pbkdf2_sha256" and len(parts) == 4:
            rounds = int(parts[1])
            if not 1 <= rounds <= 10000000:
                return False
            salt, want = _unb64(parts[2]), _unb64(parts[3])
            got = _derive("pbkdf2", pw, salt, rounds)
        else:
            return False
    except (ValueError, MemoryError, OSError, binascii.Error):
        return False
    return hmac.compare_digest(got, want)


def _dummy_check(pw):
    """What a login for an unknown account runs instead of verify_password(), so it takes
    as long as a real one: one hash chosen the way hash_password() chooses - scrypt, or
    pbkdf2 when this Python has no scrypt OR its scrypt refuses (a FIPS OpenSSL), since the
    real accounts are then pbkdf2 too. Always False; a pw verify_password() would refuse
    without hashing is refused here without hashing as well."""
    if not isinstance(pw, str) or len(pw) > PASSWORD_MAX:
        return False
    salt = secrets.token_bytes(_SALT_BYTES)
    if _scrypt is not None:
        try:
            _derive("scrypt", pw, salt, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P)
            return False
        except (ValueError, MemoryError, OSError):
            pass                 # scrypt refused by this OpenSSL: as hash_password() does
    _derive("pbkdf2", pw, salt, _PBKDF2_ITERATIONS)
    return False


# --------------------------------------------------------------- request-header helpers

def parse_cookie(cookie_header: str, name: str) -> list[str]:
    """EVERY value carried under that cookie name, in header order (a name can arrive more
    than once; the caller tries each). Names are case-sensitive; empty values are skipped."""
    values = []
    if not isinstance(cookie_header, str) or not name:
        return values
    for part in cookie_header.split(";"):
        key, sep, value = part.partition("=")
        if not sep or key.strip() != name:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        if value:
            values.append(value)
    return values


def bearer_token(authorization_header: str) -> str | None:
    """The token from 'Bearer sasa_<urlsafe>' and nothing else (the scheme word is matched
    case-insensitively, as HTTP defines it). Any other header -> None."""
    if not isinstance(authorization_header, str):
        return None
    match = _BEARER.fullmatch(authorization_header.strip(" \t"))
    return match.group(1) if match else None


def _split_origin(value):
    """'https://Name:8443/x' -> ('https', 'name:8443'); None when it is not an http(s) URL."""
    if not isinstance(value, str):
        return None
    scheme, sep, rest = value.strip().partition("://")
    scheme = scheme.lower()
    if not sep or scheme not in ("http", "https"):
        return None
    authority = rest.split("/", 1)[0].lower()
    if not _AUTHORITY.fullmatch(authority):
        return None
    return scheme, authority


def same_origin(origin_or_referer: str, host_header: str) -> bool:
    """Is this Origin / Referer the same host[:port] the request was sent to? Textual
    comparison of the authority with the Host header, both lowercased, NO port defaulting
    ('https://name' matches Host 'name', not 'name:443'). Empty, 'null' or unparsable -> False."""
    parsed = _split_origin(origin_or_referer)
    if parsed is None or not isinstance(host_header, str):
        return False
    host = host_header.strip().lower()
    return bool(host) and parsed[1] == host


def origin_scheme(origin: str) -> str | None:
    """'http' | 'https' | None."""
    parsed = _split_origin(origin)
    return parsed[0] if parsed else None


def canonical_path(target: str) -> str | None:
    """Request-target -> its path (case kept; compare lowercased), or None when the path is
    not canonical: it must match /[A-Za-z0-9._/-]*, hold no '//' and no '.' or '..' segment.
    The upstream normalises dot segments, %2e and backslashes itself, so anything outside
    this grammar has to be refused before any policy decision."""
    if not isinstance(target, str):
        return None
    path = target.split("?", 1)[0]
    if not _PATH.fullmatch(path) or "//" in path:
        return None
    if any(segment in (".", "..") for segment in path.split("/")):
        return None
    return path


def safe_next(value: str, allowed_paths) -> str:
    """The post-login destination: value itself when it is a local path+query whose
    canonical lowercased path is in allowed_paths, otherwise '/app'."""
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//"):
        return DEFAULT_NEXT
    if "\\" in value or any(ord(ch) < 0x20 for ch in value):
        return DEFAULT_NEXT
    path = canonical_path(value)
    if path is None or path.lower() not in allowed_paths:
        return DEFAULT_NEXT
    return value


def _parse_scope(scope):
    """'GET,HEAD /Worker/' -> (('GET', 'HEAD'), '/worker/'), or None when malformed. '*' is
    neither a method nor a path."""
    if not isinstance(scope, str):
        return None
    methods, sep, path = scope.partition(" ")
    if not sep or not _METHODS.fullmatch(methods) or canonical_path(path) != path:
        return None
    return tuple(methods.split(",")), path.lower()


def scope_allows(scopes, method: str, path: str) -> bool:
    """Does any '<METHOD[,METHOD...]> <path>' scope cover this request? The method must be
    listed; the path must be EQUAL to the scope path, or the scope path ends with '/' and
    the path starts with it. Paths compare lowercased; a path that is not canonical
    ('/worker/../x') is never allowed, whatever the scopes say."""
    if not isinstance(method, str) or not isinstance(scopes, (list, tuple, set, frozenset)):
        return False
    path = canonical_path(path)
    if path is None:
        return False
    path = path.lower()
    for scope in scopes:
        parsed = _parse_scope(scope)
        if parsed is None or method not in parsed[0]:
            continue
        base = parsed[1]
        if path == base or (base.endswith("/") and path.startswith(base)):
            return True
    return False


# ------------------------------------------------------------------------------ store

def _sha(text):
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _canonical_name(username):
    return username.strip().lower() if isinstance(username, str) else ""


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _user_ok(uid, rec):
    return (isinstance(rec, dict) and rec.get("id") == uid
            and isinstance(rec.get("username"), str) and isinstance(rec.get("pw"), str)
            and rec.get("role") in ROLES and isinstance(rec.get("disabled"), bool)
            and type(rec.get("session_gen")) is int
            and isinstance(rec.get("devices"), list)
            and all(isinstance(item, str) for item in rec["devices"]))


def _session_ok(_key, rec):
    return (isinstance(rec, dict) and isinstance(rec.get("uid"), str)
            and type(rec.get("gen")) is int and _is_number(rec.get("created"))
            and _is_number(rec.get("last_seen")) and isinstance(rec.get("remember"), bool))


def _token_ok(tid, rec):
    return (isinstance(rec, dict) and rec.get("id") == tid
            and isinstance(rec.get("hash"), str) and isinstance(rec.get("owner"), str)
            and isinstance(rec.get("scopes"), list)
            and all(isinstance(item, str) for item in rec["scopes"])
            and (rec.get("last_used") is None or _is_number(rec.get("last_used"))))


_RECORD_OK = {"users": _user_ok, "sessions": _session_ok, "tokens": _token_ok}


def _expired(rec, now):
    """Past its idle or absolute limit (chosen by remember). Permanent once true."""
    if rec["remember"]:
        idle, absolute = IDLE_SECONDS, ABSOLUTE_SECONDS
    else:
        idle, absolute = SHORT_IDLE_SECONDS, SHORT_ABSOLUTE_SECONDS
    return now - rec["last_seen"] > idle or now - rec["created"] > absolute


def _alive(rec, users, now):
    user = users.get(rec["uid"])
    return (user is not None and not user["disabled"]
            and rec["gen"] == user["session_gen"] and not _expired(rec, now))


def _require(users, username):
    name = _canonical_name(username)
    for rec in users.values():
        if rec["username"] == name:
            return rec
    raise AuthError("not_found")


def _guard_last_admin(users, rec):
    """Refuse a change that takes away the only enabled admin. (A store that already has
    none is not made worse by touching someone else, so that is allowed.)"""
    if rec["role"] != "admin" or rec["disabled"]:
        return
    for other in users.values():
        if other is not rec and other["role"] == "admin" and not other["disabled"]:
            return
    raise AuthError("last_admin")


def _public_user(rec, sessions=0):
    return {"id": rec["id"], "username": rec["username"], "role": rec["role"],
            "disabled": rec["disabled"], "created": rec.get("created"), "sessions": sessions}


def _clean_scopes(scopes):
    """Validate and normalise a scope list for storage, or raise AuthError('bad_scope').
    An empty list is refused too: such a token could do nothing."""
    if isinstance(scopes, (str, bytes)) or not isinstance(scopes, (list, tuple)) or not scopes:
        raise AuthError("bad_scope")
    clean = []
    for scope in scopes:
        parsed = _parse_scope(scope)
        if parsed is None:
            raise AuthError("bad_scope")
        text = "%s %s" % (",".join(parsed[0]), parsed[1])
        if text not in clean:
            clean.append(text)
    return clean


def _label(name):
    text = name if isinstance(name, str) else ""
    text = "".join(ch if " " <= ch != "\x7f" else " " for ch in text).strip()[:64]
    return text or "unnamed"


def _log_field(value):
    text = value if isinstance(value, str) else ""
    return _LOG_UNSAFE.sub("_", text)[:64] or "-"


def _stamp(now):
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    except (OverflowError, OSError, ValueError):
        return "%d" % now


def _os_lock(fd):
    """Try ONCE, without blocking, to take the exclusive lock on fd. True = held, False =
    another holder has it. OSError = locking does not work here at all."""
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
    if msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except PermissionError:
            return False         # EACCES: the byte is locked by someone else
    raise OSError("no file locking on this platform")


def _os_unlock(fd):
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    elif msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


class _Doc:
    """One JSON file: its records as last read, and what is needed to see it change."""

    __slots__ = ("name", "key", "path", "items", "sig", "loaded", "unreadable")

    def __init__(self, directory, key):
        self.key = key
        self.name = key + ".json"
        self.path = os.path.join(directory, self.name)
        self.items = {}
        self.sig = None           # (mtime_ns, size, inode) of the copy in items; None = no file
        self.loaded = False       # a good copy has been read at least once
        self.unreadable = False   # the file on disk does not parse right now


class AuthStore:
    """The accounts, sessions and machine tokens of one app, kept in one directory.

    Thread-safe; several AuthStore objects (in one process or several) may share the
    directory. clock is injectable so tests never sleep. Password hashing always happens
    outside the locks."""

    def __init__(self, directory, *, app_id=APP_ID, clock=time.time):
        self.directory = os.path.abspath(os.fspath(directory))
        if not os.path.isdir(self.directory):
            raise AuthError("store_unreadable")
        self.app_id = app_id
        self.session_cookie = app_id + "_session"
        self.device_cookie = app_id + "_device"
        self._clock = clock
        self._lock = threading.RLock()
        self._log_lock = threading.Lock()
        self._log_path = os.path.join(self.directory, "auth.log")
        self._lock_path = os.path.join(self.directory, ".lock")
        self._users = _Doc(self.directory, "users")
        self._tokens = _Doc(self.directory, "tokens")
        self._sessions = _Doc(self.directory, "sessions")
        self._names = {}           # username -> uid
        self._token_ids = {}       # sha256(raw token) -> token id
        self._seen_disk = {}       # session hash -> the last_seen value that is on disk
        self._used_disk = {}       # token id -> the last_used value that is on disk
        self._checked = None       # clock time of the last look at the files
        self._flush_retry = None   # a failed background flush is not retried before this
        self._buckets = {}         # throttle key -> (tokens, clock time)
        self._device_fails = {}    # (uid, device hash) -> [clock times of recent failures]
        self._device_hold = {}     # (uid, device hash) -> back on the shared bucket until
        self._throttle_logged = None
        self._warned = set()
        with self._lock:
            self._refresh(self._clock(), force=True)

    # ------------------------------------------------------------------ log

    def _log(self, event, username="-", client="-"):
        """Append 'time event username client' to auth.log (2 MiB, one .1 rollover). Callers
        pass only event names, account names and the caller-supplied client string - never
        secret material. A log that cannot be written is not an error."""
        line = "%s %s %s %s\n" % (_stamp(self._clock()), event, _log_field(username),
                                  _log_field(client))
        data = line.encode("ascii", "replace")
        try:
            with self._log_lock:
                try:
                    if os.path.getsize(self._log_path) + len(data) > _LOG_MAX:
                        os.replace(self._log_path, self._log_path + ".1")
                except OSError:
                    pass
                fd = os.open(self._log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                try:
                    os.write(fd, data)
                finally:
                    os.close(fd)
        except OSError:
            pass

    def _once(self, event):
        if event not in self._warned:
            self._warned.add(event)
            self._log(event)

    # ------------------------------------------------------------ disk reads

    def _read_disk(self, doc):
        """Parse doc's file -> (records, sig). A missing file is an empty store. Raises
        _Unparsable when it is not our JSON (wrong shape and wrong app count too) and
        OSError when it cannot be read at all."""
        try:
            st = os.stat(doc.path)
            with open(doc.path, "rb") as handle:
                raw = handle.read()
        except FileNotFoundError:
            return {}, None
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        try:
            data = json.loads(raw.decode("utf-8"))
            items = data[doc.key]
            if data.get("app") != self.app_id or not isinstance(items, dict):
                raise ValueError("shape")
            check = _RECORD_OK[doc.key]
            if not all(check(key, rec) for key, rec in items.items()):
                raise ValueError("record")
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            raise _Unparsable(sig) from None
        return items, sig

    def _install(self, doc, items, sig, now):
        """Make a freshly read (or just written) copy the cached one."""
        if doc is self._sessions:
            disk = {key: rec["last_seen"] for key, rec in items.items()}
            for key, rec in items.items():       # keep last_seen values not written yet
                old = doc.items.get(key)
                if old is not None and old["last_seen"] > rec["last_seen"]:
                    rec["last_seen"] = old["last_seen"]
            # Pruned on load - by age only here: an expired session stays expired, while
            # "its user is gone / disabled / re-generationed" is judged at lookup and, with
            # the lock held and fresh users, on write.
            for key in [key for key, rec in items.items() if _expired(rec, now)]:
                del items[key]
            self._seen_disk = {key: disk[key] for key in items}
        elif doc is self._tokens:
            self._used_disk = {key: rec.get("last_used") for key, rec in items.items()}
            for key, rec in items.items():
                old = doc.items.get(key)
                if old is not None and (old.get("last_used") or 0) > (rec.get("last_used") or 0):
                    rec["last_used"] = old["last_used"]
            self._token_ids = {rec["hash"]: key for key, rec in items.items()}
        else:
            self._names = {rec["username"]: key for key, rec in items.items()}
        recovered = doc.unreadable
        doc.items, doc.sig, doc.loaded, doc.unreadable = items, sig, True, False
        if recovered:
            self._log("store_recovered", client=doc.name)

    def _mark_unreadable(self, doc):
        if not doc.unreadable:
            doc.unreadable = True
            self._log("store_unreadable", client=doc.name)

    def _load(self, doc, now):
        """Reload for readers. A file that does not parse keeps the last good copy."""
        try:
            items, sig = self._read_disk(doc)
        except _Unparsable as exc:
            doc.sig = exc.sig
            self._mark_unreadable(doc)
            return
        except OSError:
            if not doc.loaded:       # nothing to fall back on; otherwise the next check retries
                self._mark_unreadable(doc)
            return
        self._install(doc, items, sig, now)

    def _refresh(self, now, force=False):
        """Pick up another process's writes: look at the files at most once a second."""
        last = self._checked
        if not force and last is not None and 0 <= now - last < _RELOAD_SECONDS:
            return
        self._checked = now
        for doc in (self._users, self._tokens, self._sessions):
            try:
                st = os.stat(doc.path)
                sig = (st.st_mtime_ns, st.st_size, st.st_ino)
            except FileNotFoundError:
                sig = None
            except OSError:
                continue
            if sig != doc.sig or not doc.loaded:
                self._load(doc, now)

    # ----------------------------------------------------------- disk writes

    @contextlib.contextmanager
    def _file_lock(self, timeout=None):
        """The cross-process lock every mutation holds: an exclusive lock on .lock (flock on
        POSIX, msvcrt.locking on Windows). Where locking is unsupported this logs once and
        carries on unlocked; a lock that stays busy raises store_unreadable."""
        if timeout is None:
            timeout = _LOCK_TIMEOUT
        try:
            fd = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            raise AuthError("store_unreadable") from None
        held = False
        try:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    if _os_lock(fd):
                        held = True
                        break
                except OSError:
                    self._once("lock_unsupported")
                    break
                if time.monotonic() >= deadline:
                    if timeout > 0:              # timeout 0 is the "only if free" probe
                        self._once("lock_timeout")
                    raise AuthError("store_unreadable")
                _sleep(_LOCK_POLL)
            yield
        finally:
            if held:
                try:
                    _os_unlock(fd)
                except OSError:
                    pass
            os.close(fd)

    def _read_locked(self, doc, now):
        """With the file lock held: re-read doc from disk and hand back a private copy to
        modify and write. The cached copy is never written back. Unparsable users.json /
        tokens.json -> store_unreadable (nothing is written, so one bad edit cannot wipe
        the accounts). Unparsable sessions.json starts empty: sessions are disposable and
        a blocked file would otherwise block every login."""
        try:
            items, sig = self._read_disk(doc)
        except _Unparsable as exc:
            if doc is not self._sessions:
                doc.sig = exc.sig
                self._mark_unreadable(doc)
                raise AuthError("store_unreadable") from None
            self._log("store_reset", client=doc.name)
            items, sig = {}, exc.sig
        except OSError:
            raise AuthError("store_unreadable") from None
        self._install(doc, items, sig, now)
        return copy.deepcopy(items)

    def _users_current(self, now):
        """With the file lock held: bring the cached users up to date. False when the file
        cannot be read - then sessions are pruned by age only, never by stale accounts."""
        try:
            self._read_locked(self._users, now)
            return True
        except AuthError:
            return False

    def _replace(self, path, payload):
        """temp file -> fsync -> os.replace (retried on PermissionError: on Windows a reader
        holding the file open blocks the rename for a moment)."""
        temp = "%s.tmp.%d.%s" % (path, os.getpid(), secrets.token_hex(4))
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(temp, flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            if _POSIX:
                try:
                    os.chmod(temp, 0o600)
                except OSError:
                    self._once("chmod_failed")
            for attempt in range(_REPLACE_RETRIES + 1):
                try:
                    os.replace(temp, path)
                    break
                except PermissionError:
                    if attempt == _REPLACE_RETRIES:
                        raise
                    _sleep(_REPLACE_WAIT)
        except BaseException:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise

    def _write(self, doc, items, now):
        """With the file lock held: persist items (a copy from _read_locked) as doc."""
        body = {"app": self.app_id, "version": 1, doc.key: items}
        payload = (json.dumps(body, indent=1, sort_keys=True) + "\n").encode("ascii")
        try:
            self._replace(doc.path, payload)
            st = os.stat(doc.path)
        except OSError:
            self._log("store_write_failed", client=doc.name)
            raise AuthError("store_unreadable") from None
        self._install(doc, items, (st.st_mtime_ns, st.st_size, st.st_ino), now)

    def _write_sessions(self, items, now, by_user=True):
        """Persist sessions, dropping the dead ones. The cached users must be current (every
        caller re-read or wrote them under this same lock) unless by_user is False."""
        for key in [key for key, rec in items.items()
                    if _expired(rec, now) or (by_user and not _alive(rec, self._users.items, now))]:
            del items[key]
        self._write(self._sessions, items, now)

    @staticmethod
    def _write_after(write, *args):
        """A follow-up write once the users.json write that carries a change has landed.
        The change has taken effect by then (session_gen is bumped or the account is gone,
        so what this would remove is already dead), so a failure here must not be reported
        as the change failing. _write has logged it; the next good write prunes the rest."""
        try:
            write(*args)
        except AuthError:
            pass

    def _flush(self, now, timeout):
        """Write last_seen / last_used values that so far exist only in memory. Never
        raises; a failure is retried later."""
        seen = any(rec["last_seen"] > self._seen_disk.get(key, 0)
                   for key, rec in self._sessions.items.items())
        used = any((rec.get("last_used") or 0) > (self._used_disk.get(key) or 0)
                   for key, rec in self._tokens.items.items())
        if not (seen or used):
            return
        try:
            with self._file_lock(timeout):
                if seen:
                    by_user = self._users_current(now)
                    # the re-read keeps our newer last_seen only for sessions still on disk
                    self._write_sessions(self._read_locked(self._sessions, now), now, by_user)
                if used:
                    self._write(self._tokens, self._read_locked(self._tokens, now), now)
            self._flush_retry = None
        except AuthError:
            self._flush_retry = now + _FLUSH_RETRY_SECONDS

    def _flush_due(self, now, written):
        if self._flush_retry is not None and 0 <= self._flush_retry - now <= _FLUSH_RETRY_SECONDS:
            return False
        return now - written >= _SEEN_WRITE_SECONDS

    def flush(self) -> None:
        """Persist pending last_seen (sessions) and last_used (tokens) updates."""
        with self._lock:
            self._flush(self._clock(), None)

    # ---------------------------------------------------------------- users

    def has_users(self) -> bool:
        """True when at least one account exists. Also True while users.json is unreadable:
        a broken store is not 'no accounts yet'."""
        with self._lock:
            self._refresh(self._clock())
            return bool(self._users.items) or self._users.unreadable

    def create_user(self, username, password, role="user") -> dict:
        """role in {'admin', 'user'}. -> the new account as list_users() shows it."""
        name = _canonical_name(username)
        if not _USERNAME.fullmatch(name):
            raise AuthError("bad_username")
        if name in RESERVED:
            raise AuthError("reserved")
        if role not in ROLES:
            raise AuthError("bad_role")
        if not isinstance(password, str) or not PASSWORD_MIN <= len(password) <= PASSWORD_MAX:
            raise AuthError("weak_password")
        now = self._clock()
        with self._lock:
            self._refresh(now, force=True)
            if self._users.unreadable:
                raise AuthError("store_unreadable")
            if name in self._names:
                raise AuthError("exists")
        stored = hash_password(password)
        with self._lock, self._file_lock():
            users = self._read_locked(self._users, now)
            if any(rec["username"] == name for rec in users.values()):
                raise AuthError("exists")
            uid = secrets.token_hex(8)
            while uid in users:
                uid = secrets.token_hex(8)
            users[uid] = {"id": uid, "username": name, "pw": stored, "role": role,
                          "disabled": False, "created": now, "pw_changed": now,
                          "session_gen": 1, "devices": []}
            self._write(self._users, users, now)
            created = _public_user(users[uid])
        self._log("user_created", name)
        return created

    def set_password(self, username, new_password, *, keep_session_hash=None) -> None:
        """Bumps session_gen, so every session of the user dies - except keep_session_hash
        (Identity.session_hash of the session making the change), which is re-stamped when
        it is a live session of that same user."""
        if (not isinstance(new_password, str)
                or not PASSWORD_MIN <= len(new_password) <= PASSWORD_MAX):
            raise AuthError("weak_password")
        now = self._clock()
        with self._lock:
            self._refresh(now, force=True)
            if self._users.unreadable:
                raise AuthError("store_unreadable")
            _require(self._users.items, username)
        stored = hash_password(new_password)
        with self._lock, self._file_lock():
            users = self._read_locked(self._users, now)
            user = _require(users, username)
            sessions = self._read_locked(self._sessions, now)
            kept = sessions.get(keep_session_hash) if isinstance(keep_session_hash, str) else None
            if kept is not None and (kept["uid"] != user["id"] or not _alive(kept, users, now)):
                kept = None          # never revive a dead session or stamp someone else's
            user["pw"] = stored
            user["pw_changed"] = now
            user["session_gen"] += 1
            self._write(self._users, users, now)
            if kept is not None:
                kept["gen"] = user["session_gen"]
            self._write_after(self._write_sessions, sessions, now)  # failed: kept session dies
            name = user["username"]
        self._log("password_changed", name)

    def set_role(self, username, role) -> None:
        """Refuses to leave zero enabled admins ('last_admin')."""
        if role not in ROLES:
            raise AuthError("bad_role")
        now = self._clock()
        with self._lock, self._file_lock():
            users = self._read_locked(self._users, now)
            user = _require(users, username)
            if role != "admin":
                _guard_last_admin(users, user)
            user["role"] = role
            self._write(self._users, users, now)
            name = user["username"]
        self._log("role_changed", name, role)

    def set_disabled(self, username, disabled: bool) -> None:
        """Disabling bumps session_gen and refuses to leave zero enabled admins."""
        disabled = bool(disabled)
        now = self._clock()
        with self._lock, self._file_lock():
            users = self._read_locked(self._users, now)
            user = _require(users, username)
            if disabled:
                _guard_last_admin(users, user)
                user["session_gen"] += 1
            user["disabled"] = disabled
            self._write(self._users, users, now)
            name = user["username"]
        self._log("user_disabled" if disabled else "user_enabled", name)

    def delete_user(self, username) -> None:
        """Refuses to leave zero enabled admins. Drops the user's sessions, devices and
        tokens with the record."""
        now = self._clock()
        with self._lock, self._file_lock():
            users = self._read_locked(self._users, now)
            user = _require(users, username)
            _guard_last_admin(users, user)
            sessions = self._read_locked(self._sessions, now)   # read everything before
            tokens = self._read_locked(self._tokens, now)       # writing anything
            uid, name = user["id"], user["username"]
            del users[uid]
            self._write(self._users, users, now)
            # the user is gone: so are these (each tried even when the other fails)
            self._write_after(self._write_sessions, sessions, now)
            owned = [key for key, rec in tokens.items() if rec["owner"] == uid]
            for key in owned:
                del tokens[key]
            if owned:
                self._write_after(self._write, self._tokens, tokens, now)
            for key in [key for key in self._device_fails if key[0] == uid]:
                del self._device_fails[key]
            for key in [key for key in self._device_hold if key[0] == uid]:
                del self._device_hold[key]
        self._log("user_deleted", name)

    def list_users(self) -> list[dict]:
        """id, username, role, disabled, created, sessions (live session count). No secret
        material."""
        now = self._clock()
        with self._lock:
            self._refresh(now)
            users = self._users.items
            counts = {}
            for rec in self._sessions.items.values():
                if _alive(rec, users, now):
                    counts[rec["uid"]] = counts.get(rec["uid"], 0) + 1
            rows = [_public_user(rec, counts.get(uid, 0)) for uid, rec in users.items()]
        return sorted(rows, key=lambda row: row["username"])

    # ------------------------------------------------------------- throttle

    def _level(self, key, now):
        burst, refill = ((_GLOBAL_BURST, _GLOBAL_REFILL) if key == _GLOBAL_KEY
                         else (_USER_BURST, _USER_REFILL))
        state = self._buckets.get(key)
        if state is None:
            return float(burst)
        tokens, stamp = state
        if now > stamp:
            tokens = min(float(burst), tokens + (now - stamp) / refill)
        return tokens

    def _take(self, key, now):
        self._buckets[key] = (self._level(key, now) - 1.0, now)
        if len(self._buckets) > _BUCKETS_MAX:        # forget the buckets that are full again
            for other in [k for k in self._buckets if k != key and k != _GLOBAL_KEY
                          and self._level(k, now) >= _USER_BURST]:
                del self._buckets[other]

    def _attempt(self, username, password, client, device_token, now):
        """The front half of login() and check_password(): throttle first, then exactly one
        hash (a dummy when no real one applies). -> (reason, uid, stored, device) where
        device is the presented device's hash when it is one of that user's."""
        name = _canonical_name(username)
        shaped = _USERNAME.fullmatch(name) is not None
        device = None
        if isinstance(device_token, str) and 0 < len(device_token) <= _TOKEN_MAX:
            device = _sha(device_token)
        with self._lock:
            self._refresh(now)
            uid = self._names.get(name) if shaped else None
            user = self._users.items.get(uid) if uid is not None else None
            usable = (user is not None and not user["disabled"]
                      and not self._users.unreadable)
            stored = user["pw"] if user is not None else None
            # Only an existing account name reaches the log: people type passwords into
            # the username box.
            log_name = user["username"] if user is not None else "-"
            if user is None or device not in user["devices"]:
                device = None
            via_device = False
            if device is not None:
                key = (uid, device)
                hold = self._device_hold.get(key)
                if hold is None or not 0 < hold - now <= _DEVICE_WINDOW:
                    self._device_hold.pop(key, None)
                    # Counted as a failure NOW, before the hash: attempts already in flight
                    # each see the ones before them, so however many arrive at once at most
                    # _DEVICE_FAILS per window get past here. A success takes it back.
                    fails = [t for t in self._device_fails.get(key, ())
                             if 0 <= now - t < _DEVICE_WINDOW]
                    if len(fails) >= _DEVICE_FAILS:
                        self._device_hold[key] = now + _DEVICE_WINDOW
                        self._device_fails.pop(key, None)
                    else:
                        self._device_fails[key] = fails + [now]
                        via_device = True
            throttled = announce = False
            if not via_device:
                # one shared bucket for every name that is not even username-shaped
                bucket = ("user", name if shaped else "")
                if self._level(bucket, now) < 1 or self._level(_GLOBAL_KEY, now) < 1:
                    throttled = True
                    last = self._throttle_logged
                    if last is None or not 0 <= now - last < _THROTTLE_LOG_SECONDS:
                        self._throttle_logged = now
                        announce = True
                else:
                    self._take(bucket, now)
                    self._take(_GLOBAL_KEY, now)
        if throttled:                # no hash is run for a throttled attempt
            if announce:
                self._log("login_throttled", log_name, client)
            return "throttled", None, None, None
        ok = False
        if isinstance(password, str) and len(password) <= PASSWORD_MAX:
            ok = (verify_password(password, stored) if stored is not None
                  else _dummy_check(password))
        ok = ok and usable
        if device is not None:
            with self._lock:
                key = (uid, device)
                if ok:
                    self._device_fails.pop(key, None)
                    self._device_hold.pop(key, None)
                elif via_device:
                    # already counted before the hash; the failure that fills the window
                    # starts the hold (a success meanwhile may have cleared the list)
                    fails = [t for t in self._device_fails.get(key, ())
                             if 0 <= now - t < _DEVICE_WINDOW]
                    if len(fails) >= _DEVICE_FAILS:
                        self._device_hold[key] = now + _DEVICE_WINDOW
                        self._device_fails.pop(key, None)
        if not ok:
            self._log("login_failed", log_name, client)
            return "invalid", None, None, None
        return "ok", uid, stored, device

    def check_password(self, username, password, *, client="", device_token=None) -> str:
        """Is this the account's current password? -> 'ok' | 'invalid' | 'throttled'. Same
        throttle and dummy-hash behaviour as login(), but no session or device is created.
        (Not in the spec's API block: POST /auth/password needs it.)"""
        return self._attempt(username, password, client, device_token, self._clock())[0]

    def login(self, username, password, *, client="", user_agent="", remember=True,
              device_token=None) -> tuple[bool, str | None, str | None, str]:
        """-> (ok, raw_session_token, raw_device_token, reason); reason in {'ok', 'invalid',
        'throttled'}. 'invalid' covers unknown user, wrong password, disabled account and
        an unreadable store. raw_device_token is None when the attempt already presented a
        valid one (the caller sets the device cookie only when it gets a value)."""
        now = self._clock()
        reason, uid, stored, device = self._attempt(username, password, client, device_token, now)
        if reason != "ok":
            return (False, None, None, reason)
        token = secrets.token_urlsafe(32)
        minted = None
        agent = user_agent[:_UA_MAX] if isinstance(user_agent, str) else ""
        try:
            with self._lock, self._file_lock():
                users = self._read_locked(self._users, now)
                user = users.get(uid)
                if user is None or user["disabled"] or user["pw"] != stored:
                    raise AuthError("not_found")      # changed while the hash ran
                if device is None or device not in user["devices"]:
                    minted = secrets.token_urlsafe(24)
                    user["devices"] = (user["devices"] + [_sha(minted)])[-_DEVICES_MAX:]
                    self._write(self._users, users, now)
                sessions = self._read_locked(self._sessions, now)
                sessions[_sha(token)] = {"uid": uid, "gen": user["session_gen"], "created": now,
                                         "last_seen": now, "remember": bool(remember),
                                         "ua": agent}
                self._write_sessions(sessions, now)
                name = user["username"]
        except AuthError:
            self._log("login_error", "-", client)
            return (False, None, None, "invalid")
        self._log("login_ok", name, client)
        return (True, token, minted, "ok")

    # ------------------------------------------------------------- sessions

    def session_identity(self, raw_token) -> Identity | None:
        """The live session this cookie value names, or None. Updates last_seen in memory;
        that reaches the disk at most once per 5 minutes per session, and on flush()."""
        if not isinstance(raw_token, str) or not 0 < len(raw_token) <= _TOKEN_MAX:
            return None
        key = _sha(raw_token)
        now = self._clock()
        with self._lock:
            self._refresh(now)
            rec = self._sessions.items.get(key)
            if rec is None or not _alive(rec, self._users.items, now):
                return None
            user = self._users.items[rec["uid"]]
            identity = Identity(uid=user["id"], username=user["username"], role=user["role"],
                                kind="session", session_hash=key)
            if now > rec["last_seen"]:
                rec["last_seen"] = now
            if self._flush_due(now, self._seen_disk.get(key, now)):
                self._flush(now, 0)
            return identity

    def logout(self, raw_token) -> None:
        """Revoke this one session. Unknown tokens are ignored."""
        if not isinstance(raw_token, str) or not 0 < len(raw_token) <= _TOKEN_MAX:
            return
        key = _sha(raw_token)
        now = self._clock()
        name = None
        with self._lock, self._file_lock():
            by_user = self._users_current(now)
            sessions = self._read_locked(self._sessions, now)
            rec = sessions.pop(key, None)
            if rec is not None:
                owner = self._users.items.get(rec["uid"])
                name = owner["username"] if owner is not None else "-"
                self._write_sessions(sessions, now, by_user)
        if name is not None:
            self._log("logout", name)

    def logout_all(self, username) -> None:
        """Revoke every session of the user (bumps session_gen)."""
        now = self._clock()
        with self._lock, self._file_lock():
            users = self._read_locked(self._users, now)
            user = _require(users, username)
            sessions = self._read_locked(self._sessions, now)
            user["session_gen"] += 1
            self._write(self._users, users, now)
            self._write_after(self._write_sessions, sessions, now)
            name = user["username"]
        self._log("logout_all", name)

    def list_sessions(self, username) -> list[dict]:
        """The user's live sessions, oldest first: created, last_seen, remember, user_agent.
        No token material."""
        now = self._clock()
        with self._lock:
            self._refresh(now)
            users = self._users.items
            uid = _require(users, username)["id"]
            rows = [{"created": rec["created"], "last_seen": rec["last_seen"],
                     "remember": rec["remember"], "user_agent": rec.get("ua", "")}
                    for rec in self._sessions.items.values()
                    if rec["uid"] == uid and _alive(rec, users, now)]
        return sorted(rows, key=lambda row: row["created"])

    # --------------------------------------------------------------- tokens

    def create_token(self, name, owner_username, scopes: list[str]) -> tuple[str, str]:
        """-> (token_id, raw token 'sasa_' + urlsafe(32)). The raw token is returned ONCE and
        only its sha256 is stored. scopes: a non-empty list of '<METHOD[,METHOD...]> <path>'
        (see scope_allows); anything else raises 'bad_scope'."""
        clean = _clean_scopes(scopes)
        label = _label(name)
        raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
        now = self._clock()
        with self._lock, self._file_lock():
            users = self._read_locked(self._users, now)
            owner = _require(users, owner_username)
            tokens = self._read_locked(self._tokens, now)
            token_id = secrets.token_hex(6)
            while token_id in tokens:
                token_id = secrets.token_hex(6)
            tokens[token_id] = {"id": token_id, "name": label, "owner": owner["id"],
                                "scopes": clean, "created": now, "last_used": None,
                                "hash": _sha(raw)}
            self._write(self._tokens, tokens, now)
            owner_name = owner["username"]
        self._log("token_created", owner_name, "token:" + token_id)
        return token_id, raw

    def token_identity(self, raw_token) -> Identity | None:
        """The machine token's identity (its owner's uid, username and CURRENT role, plus the
        token's scopes), or None - also None when the owner is missing or disabled."""
        if (not isinstance(raw_token, str) or not raw_token.startswith(TOKEN_PREFIX)
                or len(raw_token) > _TOKEN_MAX):
            return None
        digest = _sha(raw_token)
        now = self._clock()
        with self._lock:
            self._refresh(now)
            token_id = self._token_ids.get(digest)
            rec = self._tokens.items.get(token_id) if token_id is not None else None
            if rec is None:
                return None
            owner = self._users.items.get(rec["owner"])
            if owner is None or owner["disabled"]:
                return None
            identity = Identity(uid=owner["id"], username=owner["username"], role=owner["role"],
                                kind="token", token_id=token_id, scopes=tuple(rec["scopes"]))
            if now > (rec.get("last_used") or 0):
                rec["last_used"] = now
            if self._flush_due(now, self._used_disk.get(token_id) or 0):
                self._flush(now, 0)
            return identity

    def list_tokens(self) -> list[dict]:
        """id, name, owner (username, None when the account is gone), owner_id, scopes,
        created, last_used - oldest first. Never the token or its hash."""
        with self._lock:
            self._refresh(self._clock())
            users = self._users.items
            rows = []
            for rec in self._tokens.items.values():
                owner = users.get(rec["owner"])
                rows.append({"id": rec["id"], "name": rec.get("name", ""),
                             "owner": owner["username"] if owner is not None else None,
                             "owner_id": rec["owner"], "scopes": list(rec["scopes"]),
                             "created": rec.get("created"), "last_used": rec.get("last_used")})
        return sorted(rows, key=lambda row: (row["created"] or 0, row["id"]))

    def revoke_token(self, token_id) -> bool:
        """True when the token existed (and is now gone)."""
        now = self._clock()
        with self._lock, self._file_lock():
            tokens = self._read_locked(self._tokens, now)
            rec = tokens.pop(token_id, None) if isinstance(token_id, str) else None
            if rec is None:
                return False
            self._write(self._tokens, tokens, now)
            owner = self._users.items.get(rec["owner"])
            owner_name = owner["username"] if owner is not None else "-"
        self._log("token_revoked", owner_name, "token:" + token_id)
        return True
