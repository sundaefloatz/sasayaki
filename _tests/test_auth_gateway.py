"""Tests for auth_gateway.py - docs/2026-10-02-login-design.md section 3, cases from
section 6. Real sockets on loopback ephemeral ports only, a raw-socket fake upstream
(not http.server: it must send a 206, a chunked body, a close-delimited body, a slow
first byte and an early close, and record every request it receives), temp directories
for the auth store and for tiny stand-in login/account pages. Timeouts are shrunk
through the Gateway constructor so the whole module runs in seconds."""
import contextlib
import io
import itertools
import json
import os
from pathlib import Path
import queue
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import auth_gateway
import sasa_auth
from auth_gateway import INVALID_TOKEN, PAGE_PATHS, decide
from sasa_auth import AuthStore, Identity

PW = "correct horse battery"
PW2 = "another fine passphrase"
WRONG = "definitely not it"
HOST = "gw.test"
ORIGIN = "http://gw.test"
REFERER = "http://gw.test/app?p=%2Flibrary"
LOGIN_HTML = b"<!doctype html><title>login stand-in</title><p>login</p>"
ACCOUNT_HTML = b"<!doctype html><title>account stand-in</title><p>account</p>"
FAST = dict(head_timeout=2.0, body_idle_timeout=2.0, connect_timeout=1.0,
            first_byte_timeout=3.0, upstream_idle_timeout=3.0, linger_seconds=0.5)
SECURITY = (("Connection", "close"), ("Cache-Control", "no-store"),
            ("X-Frame-Options", "SAMEORIGIN"),
            ("Content-Security-Policy", "frame-ancestors 'self'"),
            ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "same-origin"))
USER_PAGES = ["/", "/index.html", "/app", "/home", "/library", "/discover", "/gallery", "/wiki", "/stats", "/account"]
CHUNKED_BODY = b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n"
CLOSE_BODY = bytes(range(256)) * 400
BIG_BODY = bytes(range(256)) * (64 * 1024)          # 16 MiB: more than the socket buffers
SPLICE_SOURCE = (b"HTTP/1.1 200 OK\r\nX-Frame-Options: DENY\r\nConnection: keep-alive\r\n"
                 b"Keep-Alive: timeout=5, max=100\r\nX-Odd:   spaced  \r\n"
                 b"Content-Length: 2\r\n\r\nok")

_saved = {}


def setUpModule():
    # Cheap hashing for the suite (sasa_auth's own tests assert the real cost).
    _saved["n"], _saved["rounds"] = sasa_auth._SCRYPT_N, sasa_auth._PBKDF2_ITERATIONS
    sasa_auth._SCRYPT_N = 2 ** 4
    sasa_auth._PBKDF2_ITERATIONS = 1000


def tearDownModule():
    sasa_auth._SCRYPT_N, sasa_auth._PBKDF2_ITERATIONS = _saved["n"], _saved["rounds"]


# ---------------------------------------------------------------------- wire helpers

def build(method="GET", target="/echo", headers=(), body=b"", version="HTTP/1.1",
          host=HOST):
    """A request as bytes. A POST gets a Content-Length unless the caller set one."""
    lines = ["%s %s %s" % (method, target, version)]
    if host is not None:
        lines.append("Host: " + host)
    names = {name.lower() for name, _ in headers}
    lines.extend("%s: %s" % pair for pair in headers)
    if method == "POST" and "content-length" not in names:
        lines.append("Content-Length: %d" % len(body))
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


def recv_all(sock, timeout=5.0):
    """Everything until EOF (or timeout / reset)."""
    deadline = time.monotonic() + timeout
    out = bytearray()
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return bytes(out)
        sock.settimeout(left)
        try:
            chunk = sock.recv(65536)
        except socket.timeout:
            return bytes(out)
        except OSError:
            return bytes(out)
        if not chunk:
            return bytes(out)
        out += chunk


def recv_head(sock, timeout=5.0):
    """Read until at least one blank line has arrived."""
    deadline = time.monotonic() + timeout
    out = b""
    while b"\r\n\r\n" not in out:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        sock.settimeout(left)
        chunk = sock.recv(65536)
        if not chunk:
            break
        out += chunk
    return out


def free_port():
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


class Resp:
    """One parsed response: status, headers in order, body."""

    def __init__(self, raw):
        self.raw = raw
        head, sep, self.body = raw.partition(b"\r\n\r\n")
        if not sep:
            raise AssertionError("no complete response head in %r" % raw[:200])
        lines = head.decode("latin-1").split("\r\n")
        self.status = int(lines[0].split(" ")[1])
        self.headers = []
        for line in lines[1:]:
            name, _, value = line.partition(":")
            self.headers.append((name.strip(), value.strip()))

    def all(self, name):
        return [value for key, value in self.headers if key.lower() == name.lower()]

    def get(self, name, default=None):
        found = self.all(name)
        return found[0] if found else default

    def json(self):
        return json.loads(self.body.decode("utf-8"))


def header_values(rec, name):
    return [value for key, value in rec["headers"] if key.lower() == name.lower()]


def cookie_attrs(set_cookie):
    return [part.strip() for part in set_cookie.split(";")]


# ---------------------------------------------------------------------- fake upstream

class FakeUpstream:
    """Raw-socket stand-in for the app server. Reads one request per connection and
    records it (head bytes, parsed headers, body, any bytes after the body); the `kind`
    query parameter picks the answer: echo (default, JSON of the request), range (206),
    chunked, close (no length, close-delimited), slow (&d=seconds before the first
    byte), early (close before any head), headers (odd headers for the splice), interim
    (a 100 first), hold (wait for .release), drain (look 0.3 s for extra bytes), stream
    (an endless 206 that notes when its peer goes away), stall (head + part of the body,
    then silence until the peer closes), big (16 MiB, close-delimited)."""

    def __init__(self):
        self.requests = []
        self.lock = threading.Lock()
        self.release = threading.Event()
        self.stream_closed = threading.Event()
        self.stream_closed_at = None
        self.stall_closed = threading.Event()
        self.stall_eof = False
        self.body_progress = 0
        self._stopped = False
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def stop(self):
        if self._stopped:
            return
        self._stopped = True
        self.release.set()
        try:
            socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
        except OSError:
            pass
        self.sock.close()
        self.thread.join(2)

    def _loop(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            if self._stopped:
                conn.close()
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            conn.settimeout(5)
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    return              # a TCP-only probe (healthz) or an aborted request
                buf += chunk
            head, _, body = buf.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, target, version = lines[0].split(" ", 2)
            headers = []
            for line in lines[1:]:
                name, _, value = line.partition(":")
                headers.append((name, value.strip()))
            lengths = [v for k, v in headers if k.lower() == "content-length"]
            length = int(lengths[0]) if lengths else 0
            self.body_progress = len(body)
            while len(body) < length:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                body += chunk
                self.body_progress = len(body)
            query = parse_qs(urlsplit(target).query)
            kind = query.get("kind", ["echo"])[0]
            rec = {"method": method, "target": target, "version": version,
                   "headers": headers, "raw_head": head, "body": body[:length],
                   "extra": body[length:], "complete": len(body) >= length, "eof": False}
            if kind == "drain" and rec["complete"]:
                conn.settimeout(0.3)
                try:
                    more = conn.recv(65536)
                    rec["extra"] += more
                    rec["eof"] = more == b""
                except socket.timeout:
                    pass
                conn.settimeout(5)
            with self.lock:
                self.requests.append(rec)
            if rec["complete"]:
                self._respond(conn, kind, query, rec)
        except OSError:
            pass
        finally:
            conn.close()

    def _respond(self, conn, kind, query, rec):
        if kind == "early":
            return
        if kind == "slow":
            time.sleep(float(query.get("d", ["1"])[0]))
        if kind == "hold":
            self.release.wait(5)
        if kind == "range":
            conn.sendall(b"HTTP/1.1 206 Partial Content\r\nContent-Type: audio/mpeg\r\n"
                         b"Accept-Ranges: bytes\r\nContent-Range: bytes 0-9/100\r\n"
                         b"Content-Length: 10\r\n\r\n0123456789")
        elif kind == "chunked":
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                         b"Transfer-Encoding: chunked\r\n\r\n" + CHUNKED_BODY)
        elif kind == "close":
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\n\r\n"
                         + CLOSE_BODY)
        elif kind == "headers":
            conn.sendall(SPLICE_SOURCE)
        elif kind == "interim":
            conn.sendall(b"HTTP/1.1 100 Continue\r\n\r\n"
                         b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        elif kind == "stream":
            self._stream(conn)
        elif kind == "stall":
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n0123456789")
            conn.settimeout(3)
            try:
                self.stall_eof = conn.recv(1) == b""    # the gateway closing its side
            except OSError:
                self.stall_eof = False
            self.stall_closed.set()
        elif kind == "big":
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\n\r\n")
            conn.sendall(BIG_BODY)
        else:
            payload = json.dumps({"method": rec["method"], "target": rec["target"],
                                  "version": rec["version"], "headers": rec["headers"],
                                  "body": rec["body"].decode("latin-1")}).encode("utf-8")
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                         b"Content-Length: %d\r\n\r\n" % len(payload) + payload)

    def _stream(self, conn):
        conn.sendall(b"HTTP/1.1 206 Partial Content\r\nContent-Type: audio/mpeg\r\n"
                     b"Accept-Ranges: bytes\r\nContent-Range: bytes 0-99999999/100000000\r\n"
                     b"Content-Length: 100000000\r\n\r\n")
        block = b"\x00" * 16384
        deadline = time.monotonic() + 10
        try:
            while time.monotonic() < deadline:
                conn.sendall(block)
                time.sleep(0.005)
        except OSError:
            pass
        self.stream_closed_at = time.monotonic()
        self.stream_closed.set()


# ---------------------------------------------------------------------- base case

class GatewayCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = temporary.name
        self.pages = os.path.join(root, "pages")
        os.mkdir(self.pages)
        self.write_page(auth_gateway.LOGIN_PAGE, LOGIN_HTML)
        self.write_page(auth_gateway.ACCOUNT_PAGE, ACCOUNT_HTML)
        auth_dir = os.path.join(root, "auth")
        os.mkdir(auth_dir)
        self.store = AuthStore(auth_dir)
        self.up = FakeUpstream()
        self.addCleanup(self.up.stop)
        self._ids = itertools.count(1)
        self.gw = self.start_gateway()

    def write_page(self, name, data):
        with open(os.path.join(self.pages, name), "wb") as handle:
            handle.write(data)

    def start_gateway(self, upstream=None, **options):
        settings = dict(FAST)
        settings.update(options)
        gateway = auth_gateway.Gateway(self.store, upstream or ("127.0.0.1", self.up.port),
                                       page_dir=self.pages, **settings)
        gateway.start()
        self.addCleanup(gateway.stop)
        return gateway

    # -- talking

    def talk(self, data, gw=None, timeout=5.0):
        gw = gw or self.gw
        with socket.create_connection(("127.0.0.1", gw.port), timeout=timeout) as sock:
            if data:
                sock.sendall(data)
            return recv_all(sock, timeout)

    def request(self, method="GET", target="/echo", headers=(), body=b"", gw=None, **kw):
        return Resp(self.talk(build(method, target, list(headers), body, **kw), gw=gw))

    def assertRefused(self, raw, status, gw=None):
        resp = Resp(self.talk(raw, gw=gw))
        self.assertEqual(resp.status, status, resp.raw[:300])
        self.assertEqual(self.up.requests, [])
        return resp

    def wait_for(self, predicate, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return predicate()

    # -- identities

    def user(self, role="user"):
        name = "%s%d" % (role, next(self._ids))
        self.store.create_user(name, PW, role)
        return name

    def session(self, role="user", name=None):
        name = name or self.user(role)
        ok, token, _device, reason = self.store.login(name, PW)
        self.assertTrue(ok, reason)
        return name, token

    def token(self, scopes, role="admin", name=None):
        name = name or self.user(role)
        _tid, raw = self.store.create_token("test", name, scopes)
        return name, raw

    @staticmethod
    def signed(token):
        """What a same-origin page request from the app carries."""
        return [("Cookie", "sasayaki_session=" + token), ("Referer", REFERER),
                ("Origin", ORIGIN)]

    def only_request(self):
        self.assertEqual(len(self.up.requests), 1, self.up.requests)
        return self.up.requests[0]


# ---------------------------------------------------------------------- 3.1 framing

class FramingTests(GatewayCase):
    def test_zero_bytes_then_close_is_dropped_silently(self):
        with socket.create_connection(("127.0.0.1", self.gw.port), timeout=5) as sock:
            sock.shutdown(socket.SHUT_WR)
            self.assertEqual(recv_all(sock), b"")

    def test_zero_bytes_then_timeout_is_dropped_silently(self):
        gw = self.start_gateway(head_timeout=0.3)
        with socket.create_connection(("127.0.0.1", gw.port), timeout=5) as sock:
            started = time.monotonic()
            self.assertEqual(recv_all(sock), b"")
            self.assertLess(time.monotonic() - started, 3)

    def test_no_blank_line_in_time_is_400(self):
        gw = self.start_gateway(head_timeout=0.3)
        self.assertRefused(b"GET /echo HTTP/1.1\r\nHost: gw.test\r\n", 400, gw=gw)

    def test_no_blank_line_within_32_kib_is_400(self):
        raw = (b"GET /echo HTTP/1.1\r\nHost: gw.test\r\nX-Big: " + b"a" * (32 * 1024)
               + b"\r\n\r\n")
        self.assertRefused(raw, 400)

    def test_a_head_of_exactly_32_kib_is_read(self):
        start = b"GET /echo HTTP/1.1\r\nHost: gw.test\r\nX-Pad: "
        raw = start + b"a" * (32 * 1024 - len(start) - 4) + b"\r\n\r\n"
        self.assertEqual(len(raw), 32 * 1024)
        self.assertEqual(Resp(self.talk(raw)).status, 401)     # parsed, then no identity

    def test_bare_lf_is_400(self):
        self.assertRefused(b"GET /echo HTTP/1.1\nHost: gw.test\r\n\r\n", 400)

    def test_bare_lf_without_any_crlf_is_refused_at_once(self):
        started = time.monotonic()
        self.assertRefused(b"GET /echo HTTP/1.1\nHost: gw.test\n\n", 400)
        self.assertLess(time.monotonic() - started, 1.5)       # not the 2 s head deadline

    def test_bare_cr_is_400(self):
        self.assertRefused(b"GET /echo HTTP/1.1\r\nHost: gw\rtest\r\n\r\n", 400)

    def test_a_line_starting_with_space_or_tab_is_400(self):
        for lead in (b" ", b"\t"):
            with self.subTest(lead=lead):
                self.assertRefused(b"GET /echo HTTP/1.1\r\nHost: gw.test\r\nX-A: 1\r\n"
                                   + lead + b"folded\r\n\r\n", 400)

    def test_request_line_must_be_exact(self):
        for line in (b"GET  /echo HTTP/1.1", b"GET /echo  HTTP/1.1", b"GET /echo HTTP/1.1 ",
                     b" GET /echo HTTP/1.1", b"GET /echo", b"GET /echo HTTP/2.0",
                     b"GET /echo http/1.1", b"GET /echo HTTP/1.2", b"GET /echo x HTTP/1.1",
                     b"GET\t/echo HTTP/1.1", b"G@T /echo HTTP/1.1", b""):
            with self.subTest(line=line):
                self.assertRefused(line + b"\r\nHost: gw.test\r\n\r\n", 400)

    def test_target_must_be_origin_form(self):
        for target in (b"http://gw.test/echo", b"*", b"gw.test:80", b"echo", b"/echo#frag",
                       b"/caf\xc3\xa9"):
            with self.subTest(target=target):
                self.assertRefused(b"GET " + target + b" HTTP/1.1\r\nHost: gw.test\r\n\r\n",
                                   400)

    def test_a_non_canonical_path_is_400(self):
        for target in (b"/a/../echo", b"/./echo", b"/echo/..", b"/a//echo", b"//echo",
                       b"/%2e%2e/echo", b"/a%2fb", b"/a\\b", b"/echo;x", b"/~user",
                       b"/worker/../ai-chat/ask"):
            with self.subTest(target=target):
                self.assertRefused(b"GET " + target + b" HTTP/1.1\r\nHost: gw.test\r\n\r\n",
                                   400)

    def test_a_bad_header_name_is_400(self):
        for line in (b"Bad Name: x", b"Host : gw.test", b"NoColon", b": no-name",
                     b"X(y): z", b"X-\xc3\xa9: z"):
            with self.subTest(line=line):
                self.assertRefused(b"GET /echo HTTP/1.1\r\nHost: gw.test\r\n" + line
                                   + b"\r\n\r\n", 400)

    def test_a_control_byte_in_a_header_value_is_400(self):
        for value in (b"a\x00b", b"a\x01b", b"a\x0bb", b"a\x1fb", b"a\x7fb"):
            with self.subTest(value=value):
                self.assertRefused(b"GET /echo HTTP/1.1\r\nHost: gw.test\r\nX-A: " + value
                                   + b"\r\n\r\n", 400)

    def test_tab_and_high_bytes_in_a_header_value_are_kept(self):
        _, tok = self.session("admin")
        raw = (b"GET /echo HTTP/1.1\r\nHost: gw.test\r\nCookie: sasayaki_session="
               + tok.encode() + b"\r\nAccept: text/html\r\nX-A: a\tb\xe9\r\n\r\n")
        self.assertEqual(Resp(self.talk(raw)).status, 200)
        self.assertEqual(header_values(self.only_request(), "X-A"), ["a\tb\xe9"])

    def test_two_host_headers_are_400(self):
        self.assertRefused(b"GET /echo HTTP/1.1\r\nHost: gw.test\r\nHost: gw.test\r\n\r\n",
                           400)

    def test_http11_without_host_is_400(self):
        self.assertRefused(b"GET /echo HTTP/1.1\r\nAccept: */*\r\n\r\n", 400)

    def test_http10_without_host_is_parsed(self):
        self.assertEqual(Resp(self.talk(b"GET /echo HTTP/1.0\r\n\r\n")).status, 401)

    def test_two_content_lengths_are_400(self):
        self.assertRefused(build("POST", "/echo", [("Content-Length", "1"),
                                                   ("Content-Length", "1")], b"x"), 400)

    def test_a_malformed_content_length_is_400(self):
        for value in ("-1", "+5", "1e3", "0x10", "12345678901", "", "5 5", "five"):
            with self.subTest(value=value):
                self.assertRefused(build("POST", "/echo", [("Content-Length", value)]), 400)

    def test_get_or_head_with_a_body_length_is_400(self):
        for method in ("GET", "HEAD"):
            with self.subTest(method=method):
                self.assertRefused(build(method, "/echo", [("Content-Length", "3")], b"abc"),
                                   400)
        self.assertEqual(self.request("GET", "/echo", [("Content-Length", "0")]).status, 401)

    def test_transfer_encoding_is_501(self):
        raw = (b"POST /echo HTTP/1.1\r\nHost: gw.test\r\nTransfer-Encoding: chunked\r\n\r\n"
               b"5\r\nhello\r\n0\r\n\r\n")
        self.assertRefused(raw, 501)
        self.assertRefused(build("GET", "/echo", [("Transfer-Encoding", "identity")]), 501)

    def test_post_without_content_length_is_411(self):
        self.assertRefused(b"POST /echo HTTP/1.1\r\nHost: gw.test\r\n\r\n", 411)

    def test_expect_other_than_100_continue_is_417(self):
        for value in ("bogus", "100-continue, foo"):
            with self.subTest(value=value):
                self.assertRefused(build("POST", "/echo", [("Expect", value)], b"x"), 417)

    def test_a_method_outside_the_four_is_405(self):
        for method in ("PUT", "DELETE", "PATCH", "get", "Post"):
            with self.subTest(method=method):
                resp = self.assertRefused(build(method, "/echo"), 405)
                self.assertEqual(resp.get("Allow"), "GET, HEAD, POST, OPTIONS")

    def test_options_is_204_without_cors_and_never_proxied(self):
        _, tok = self.session("admin")
        resp = self.request("OPTIONS", "/echo", self.signed(tok) + [
            ("Access-Control-Request-Method", "POST")])
        self.assertEqual(resp.status, 204)
        self.assertEqual(resp.body, b"")
        self.assertFalse([n for n, _ in resp.headers if n.lower().startswith("access-control")])
        self.assertEqual(self.up.requests, [])

    def test_a_refused_request_is_answered_before_its_body_arrives(self):
        _, tok = self.session("admin")
        for headers, status in (([("Content-Length", "100000")], 401),
                                ([("Content-Length", "100000"),
                                  ("Cookie", "sasayaki_session=" + tok),
                                  ("Origin", "http://evil.test")], 403)):
            with self.subTest(status=status):
                with socket.create_connection(("127.0.0.1", self.gw.port), timeout=5) as s:
                    s.sendall(build("POST", "/echo", headers))
                    started = time.monotonic()
                    resp = Resp(recv_head(s, 3))
                    self.assertLess(time.monotonic() - started, 1.0)
                self.assertEqual(resp.status, status)
        self.assertEqual(self.up.requests, [])

    def test_100_continue_is_sent_once_the_decision_passes(self):
        _, tok = self.session("admin")
        with socket.create_connection(("127.0.0.1", self.gw.port), timeout=5) as sock:
            sock.sendall(build("POST", "/echo", self.signed(tok) + [
                ("Expect", "100-continue"), ("Content-Length", "5")]))
            first = recv_head(sock)
            self.assertTrue(first.startswith(b"HTTP/1.1 100 Continue\r\n\r\n"), first)
            sock.sendall(b"hello")
            raw = first[len(b"HTTP/1.1 100 Continue\r\n\r\n"):] + recv_all(sock)
        resp = Resp(raw)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.json()["body"], "hello")
        self.assertEqual(header_values(self.only_request(), "Expect"), [])

    def test_no_100_continue_for_a_refused_request(self):
        with socket.create_connection(("127.0.0.1", self.gw.port), timeout=5) as sock:
            sock.sendall(build("POST", "/echo", [("Expect", "100-continue"),
                                                 ("Content-Length", "5")]))
            raw = recv_all(sock, 3)
        self.assertTrue(raw.startswith(b"HTTP/1.1 401 "), raw[:80])
        self.assertNotIn(b"100 Continue", raw)

    def test_no_100_continue_for_an_http10_client(self):
        _, tok = self.session("admin")
        head = build("POST", "/echo", self.signed(tok) + [
            ("Expect", "100-continue"), ("Content-Length", "5")], version="HTTP/1.0")
        with socket.create_connection(("127.0.0.1", self.gw.port), timeout=5) as sock:
            sock.sendall(head)
            sock.settimeout(0.4)
            with self.assertRaises(socket.timeout):
                sock.recv(1)
            sock.sendall(b"hello")
            raw = recv_all(sock)
        self.assertTrue(raw.startswith(b"HTTP/1.1 200 "), raw[:80])
        self.assertEqual(Resp(raw).json()["body"], "hello")

    def test_the_body_is_forwarded_with_exactly_its_length(self):
        _, tok = self.session("admin")
        raw = build("POST", "/echo?kind=drain", self.signed(tok) + [("Content-Length", "5")],
                    b"helloEXTRA BYTES THAT ARE NOT THE BODY")
        self.assertEqual(Resp(self.talk(raw)).status, 200)
        rec = self.only_request()
        self.assertEqual(rec["body"], b"hello")
        self.assertEqual(rec["extra"], b"")
        self.assertFalse(rec["eof"], "the upstream was half-closed")

    def test_the_body_is_streamed_not_buffered(self):
        _, tok = self.session("admin")
        body = bytes(range(256)) * 16
        half = len(body) // 2
        with socket.create_connection(("127.0.0.1", self.gw.port), timeout=5) as sock:
            sock.sendall(build("POST", "/echo", self.signed(tok) + [
                ("Content-Length", str(len(body)))]) + body[:half])
            self.assertTrue(self.wait_for(lambda: self.up.body_progress >= half),
                            "the first half never reached the upstream")
            sock.sendall(body[half:])
            resp = Resp(recv_all(sock))
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.only_request()["body"], body)

    def test_a_pipelined_second_request_is_never_forwarded(self):
        _, tok = self.session("admin")
        raw = (build("GET", "/echo?kind=drain", self.signed(tok))
               + build("GET", "/echo?second=1", self.signed(tok)))
        out = self.talk(raw)
        self.assertEqual(out.count(b"HTTP/1.1 "), 1)
        self.assertEqual(Resp(out).status, 200)
        rec = self.only_request()
        self.assertEqual(rec["target"], "/echo?kind=drain")
        self.assertEqual(rec["extra"], b"")
        time.sleep(0.2)
        self.assertEqual(len(self.up.requests), 1)

    def test_the_body_idle_deadline_closes_both_sockets(self):
        gw = self.start_gateway(body_idle_timeout=0.3)
        _, tok = self.session("admin")
        with socket.create_connection(("127.0.0.1", gw.port), timeout=5) as sock:
            sock.sendall(build("POST", "/echo", self.signed(tok) + [("Content-Length", "10")])
                         + b"abc")
            started = time.monotonic()
            self.assertEqual(recv_all(sock, 3), b"")
            self.assertLess(time.monotonic() - started, 2.5)
        self.assertTrue(self.wait_for(lambda: len(self.up.requests) == 1))
        rec = self.up.requests[0]
        self.assertFalse(rec["complete"])      # the upstream saw its connection end
        self.assertEqual(rec["body"], b"abc")

    def test_an_auth_route_body_over_8_kib_is_413(self):
        raw = build("POST", "/auth/login", [("Origin", ORIGIN), ("Content-Length", "8193")])
        self.assertRefused(raw, 413)
        body = json.dumps({"username": "nobody", "password": "x" * 8100}).encode()
        self.assertLessEqual(len(body), 8192)
        resp = self.request("POST", "/auth/login", [("Origin", ORIGIN)], body)
        self.assertEqual(resp.status, 401)                     # read and judged

    def test_a_proxied_body_over_8_mib_is_413(self):
        _, tok = self.session("admin")
        raw = build("POST", "/echo", self.signed(tok) + [("Content-Length", str(8 * 1024 * 1024 + 1))])
        self.assertRefused(raw, 413)

    def test_the_upstream_head_is_rebuilt_from_the_parsed_headers(self):
        name, tok = self.session("admin")
        headers = [
            ("Cookie", "a=1; sasayaki_session=%s; b=2; sasayaki_device=devicevalue" % tok),
            ("Origin", ORIGIN), ("Connection", "keep-alive, Upgrade"),
            ("Proxy-Connection", "keep-alive"), ("Keep-Alive", "timeout=5"),
            ("TE", "trailers"), ("Trailer", "X-T"), ("Upgrade", "websocket"),
            ("Proxy-Authorization", "Basic eHg6eXk="), ("X-Sasayaki-User", "root"),
            ("X-Sasayaki-Role", "admin"), ("x-sasayaki-anything", "1"),
            ("Authorization", "Basic dXNlcjpwdw=="), ("X-Spaced", "   padded value \t"),
            ("Content-Length", "005")]
        self.assertEqual(self.request("POST", "/echo", headers, b"abcde").status, 200)
        rec = self.only_request()
        raw = rec["raw_head"].lower()
        for needle in (b"sasayaki_session", b"sasayaki_device", b"devicevalue", b"keep-alive",
                       b"\r\nte:", b"trailer", b"upgrade", b"proxy-", b"expect", b"root",
                       b"anything", tok.lower().encode()):
            self.assertNotIn(needle, raw)
        self.assertEqual(raw.count(b"\r\nx-sasayaki-user:"), 1)
        self.assertEqual(raw.count(b"\r\nx-sasayaki-role:"), 1)
        self.assertEqual(rec["raw_head"].split(b"\r\n")[0], b"POST /echo HTTP/1.1")
        self.assertEqual(header_values(rec, "X-Sasayaki-User"), [name])
        self.assertEqual(header_values(rec, "X-Sasayaki-Role"), ["admin"])
        self.assertEqual(header_values(rec, "Cookie"), ["a=1; b=2"])
        self.assertEqual(header_values(rec, "Authorization"), ["Basic dXNlcjpwdw=="])
        self.assertEqual(header_values(rec, "Connection"), ["close"])
        self.assertEqual(header_values(rec, "Host"), [HOST])
        self.assertEqual(header_values(rec, "Content-Length"), ["5"])
        self.assertIn(b"\r\nX-Spaced: padded value\r\n", rec["raw_head"] + b"\r\n")
        self.assertEqual(rec["body"], b"abcde")

    def test_upstream_host_replaces_the_clients_host(self):
        gw = self.start_gateway(upstream_host="app.internal:19191")
        _, tok = self.session("admin")
        self.assertEqual(self.request("GET", "/echo", self.signed(tok), gw=gw).status, 200)
        self.assertEqual(header_values(self.only_request(), "Host"), ["app.internal:19191"])

    def test_an_upstream_that_refuses_the_connection_is_502(self):
        gw = self.start_gateway(upstream=("127.0.0.1", free_port()), connect_timeout=0.3)
        _, tok = self.session("admin")
        resp = self.request("GET", "/echo", self.signed(tok), gw=gw)
        self.assertEqual(resp.status, 502)
        self.assertEqual(resp.json(), {"error": "upstream_unavailable"})
        self.assertEqual(resp.get("Retry-After"), "2")

    def test_an_upstream_that_closes_before_a_head_is_502(self):
        _, tok = self.session("admin")
        resp = self.request("GET", "/echo?kind=early", self.signed(tok))
        self.assertEqual(resp.status, 502)
        self.assertEqual(resp.json(), {"error": "upstream_unavailable"})
        self.assertEqual(resp.get("Retry-After"), "2")

    def test_a_slow_first_byte_is_504(self):
        gw = self.start_gateway(first_byte_timeout=0.3)
        _, tok = self.session("admin")
        started = time.monotonic()
        resp = self.request("GET", "/echo?kind=slow&d=1.5", self.signed(tok), gw=gw)
        self.assertEqual(resp.status, 504)
        self.assertLess(time.monotonic() - started, 1.4)

    def test_an_upstream_idle_mid_body_closes_both_sockets(self):
        gw = self.start_gateway(upstream_idle_timeout=0.3)
        _, tok = self.session("admin")
        started = time.monotonic()
        out = self.talk(build("GET", "/echo?kind=stall", self.signed(tok)), gw=gw)
        self.assertLess(time.monotonic() - started, 1.5)
        resp = Resp(out)                                         # head + partial body, EOF
        self.assertEqual((resp.status, resp.get("Content-Length")), (200, "1000"))
        self.assertEqual(resp.body, b"0123456789")
        self.assertTrue(self.up.stall_closed.wait(2))
        self.assertTrue(self.up.stall_eof, "the gateway kept its upstream socket open")

    def test_a_client_that_pauses_mid_response_is_not_timed_out(self):
        # The client leg has no send timeout: a paused player stops reading for a while.
        gw = self.start_gateway(head_timeout=0.3, body_idle_timeout=0.3,
                                upstream_idle_timeout=0.3, linger_seconds=0.3)
        _, tok = self.session("admin")
        with socket.create_connection(("127.0.0.1", gw.port), timeout=5) as sock:
            sock.sendall(build("GET", "/echo?kind=big", self.signed(tok)))
            head = recv_head(sock)
            time.sleep(1.0)
            out = head + recv_all(sock, 10)
        resp = Resp(out)
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(resp.body), len(BIG_BODY))
        self.assertEqual(resp.body, BIG_BODY)

    def test_the_response_head_is_spliced_not_rebuilt(self):
        _, tok = self.session("admin")
        out = self.talk(build("GET", "/echo?kind=headers", self.signed(tok)))
        head, _, body = out.partition(b"\r\n\r\n")
        self.assertEqual(body, b"ok")
        self.assertEqual(head.count(b"X-Frame-Options"), 1)
        self.assertIn(b"\r\nX-Frame-Options: DENY\r\n", head + b"\r\n")
        self.assertIn(b"\r\nX-Odd:   spaced  \r\n", head + b"\r\n")
        self.assertIn(b"\r\nContent-Length: 2\r\n", head + b"\r\n")
        self.assertEqual(head.lower().count(b"connection:"), 1)
        self.assertIn(b"\r\nConnection: close\r\n", head + b"\r\n")
        self.assertNotIn(b"keep-alive", head.lower())

    def test_x_frame_options_is_added_when_the_upstream_sends_none(self):
        _, tok = self.session("admin")
        resp = self.request("GET", "/echo", self.signed(tok))
        self.assertEqual(resp.all("X-Frame-Options"), ["SAMEORIGIN"])
        self.assertEqual(resp.all("Connection"), ["close"])

    def test_a_ranged_206_passes_through(self):
        _, tok = self.session("user")
        resp = self.request("GET", "/audio?id=Creator/Work.mp3&kind=range",
                            self.signed(tok) + [("Range", "bytes=0-9")])
        self.assertEqual(resp.status, 206)
        self.assertEqual(resp.get("Content-Range"), "bytes 0-9/100")
        self.assertEqual(resp.get("Content-Length"), "10")
        self.assertEqual(resp.body, b"0123456789")
        self.assertEqual(header_values(self.only_request(), "Range"), ["bytes=0-9"])

    def test_a_chunked_response_passes_through_untouched(self):
        _, tok = self.session("admin")
        resp = self.request("GET", "/echo?kind=chunked", self.signed(tok))
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.get("Transfer-Encoding"), "chunked")
        self.assertIsNone(resp.get("Content-Length"))
        self.assertEqual(resp.body, CHUNKED_BODY)

    def test_a_close_delimited_response_is_piped_to_eof(self):
        _, tok = self.session("admin")
        resp = self.request("GET", "/echo?kind=close", self.signed(tok))
        self.assertEqual(resp.status, 200)
        self.assertIsNone(resp.get("Content-Length"))
        self.assertEqual(resp.body, CLOSE_BODY)

    def test_an_interim_upstream_100_is_dropped(self):
        _, tok = self.session("admin")
        out = self.talk(build("GET", "/echo?kind=interim", self.signed(tok)))
        self.assertNotIn(b" 100 ", out)
        resp = Resp(out)
        self.assertEqual((resp.status, resp.body), (200, b"ok"))
        self.assertEqual(resp.get("X-Frame-Options"), "SAMEORIGIN")

    def test_a_client_drop_mid_206_closes_the_upstream_within_a_second(self):
        _, tok = self.session("user")
        raw = build("GET", "/audio?id=Creator/Work.mp3&kind=stream",
                    self.signed(tok) + [("Range", "bytes=0-")])
        sock = socket.create_connection(("127.0.0.1", self.gw.port), timeout=5)
        try:
            sock.sendall(raw)
            got = b""
            while len(got) < 200000:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                got += chunk
            self.assertTrue(got.startswith(b"HTTP/1.1 206 "), got[:80])
            dropped = time.monotonic()
        finally:
            sock.close()
        self.assertTrue(self.up.stream_closed.wait(3), "the upstream kept streaming")
        self.assertLess(self.up.stream_closed_at - dropped, 1.0)

    def test_every_gateway_response_carries_the_security_headers(self):
        _, user_tok = self.session("user")
        _, admin_tok = self.session("admin")
        cases = [
            b"GET /a/../b HTTP/1.1\r\nHost: gw.test\r\n\r\n",                       # 400
            build("GET", "/library.json"),                                        # 401
            build("GET", "/library", [("Accept", "text/html")]),                  # 302
            build("OPTIONS", "/echo"),                                            # 204
            build("GET", "/auth/me"),                                             # 200
            build("GET", "/settings.json", self.signed(user_tok)),                # 403
            build("GET", "/echo?kind=early", self.signed(admin_tok)),             # 502
            build("GET", "/auth/nope"),                                           # 404
            build("GET", "/login"),                                               # 200 page
            build("GET", "/progress.json", self.signed(user_tok)),                # 200 synth
            build("HEAD", "/login"),                                              # HEAD
        ]
        for raw in cases:
            with self.subTest(request=raw.split(b"\r\n")[0]):
                resp = Resp(self.talk(raw))
                for name, value in SECURITY:
                    self.assertEqual(resp.all(name), [value], (name, resp.headers))
                expected = len(LOGIN_HTML) if raw.startswith(b"HEAD") else len(resp.body)
                self.assertEqual(resp.all("Content-Length"), [str(expected)])

    def test_the_lingering_close_delivers_a_401_while_the_body_is_unread(self):
        body = b"x" * 50000
        raw = build("POST", "/echo", [("Content-Length", str(len(body)))]) + body
        resp = Resp(self.talk(raw))
        self.assertEqual(resp.status, 401)
        self.assertEqual(resp.json(), {"error": "auth_required"})

    def test_the_lingering_close_survives_a_client_that_reads_late(self):
        # Body bytes beyond what the head read took are still unread in the gateway's
        # kernel buffer when it answers; a plain close() there sends an RST, which can
        # destroy the 401 before this (late) reader gets to it.
        raw = build("POST", "/echo", [("Content-Length", "100000")]) + b"x" * 40000
        with socket.create_connection(("127.0.0.1", self.gw.port), timeout=5) as sock:
            sock.sendall(raw)
            time.sleep(0.3)
            out = recv_all(sock, 3)
        self.assertTrue(out.startswith(b"HTTP/1.1 401 "), out[:80])
        self.assertEqual(Resp(out).json(), {"error": "auth_required"})

    def test_the_connection_cap_answers_503(self):
        gw = self.start_gateway(max_connections=2, head_timeout=3)
        first = socket.create_connection(("127.0.0.1", gw.port), timeout=5)
        second = socket.create_connection(("127.0.0.1", gw.port), timeout=5)
        try:
            first.sendall(b"GET")
            second.sendall(b"GET")
            resp = Resp(self.talk(b"", gw=gw))
            self.assertEqual(resp.status, 503)
            self.assertEqual(resp.get("Connection"), "close")
        finally:
            first.close()
            second.close()
        self.assertTrue(self.wait_for(
            lambda: b" 200 " in self.talk(build("GET", "/auth/me"), gw=gw)[:20]))

    def test_a_dripped_auth_route_body_cannot_hold_a_connection(self):
        # A byte every 0.3 s never trips a per-read idle deadline. The own routes' small
        # body has a TOTAL deadline, so four unauthenticated drippers cannot keep a
        # four-connection gateway full (before: 8192 bytes x 30 s each, ~66 hours).
        gw = self.start_gateway(max_connections=4, body_idle_timeout=1.0, head_timeout=1.0,
                                linger_seconds=0.2, health_ttl=0)
        head = build("POST", "/auth/login", [("Origin", ORIGIN),
                                             ("Content-Type", "application/json"),
                                             ("Content-Length", "8192")])
        drippers = [socket.create_connection(("127.0.0.1", gw.port), timeout=5)
                    for _ in range(4)]
        stop = threading.Event()

        def drip():
            while not stop.wait(0.3):
                for sock in drippers:
                    try:
                        sock.send(b"x")
                    except OSError:
                        pass

        dripper = threading.Thread(target=drip, daemon=True)
        try:
            for sock in drippers:
                sock.sendall(head)
            dripper.start()
            started = time.monotonic()
            self.assertTrue(self.wait_for(
                lambda: b" 200 " in self.talk(build("GET", "/healthz"), gw=gw)[:20],
                timeout=4.0), "the drippers still hold every connection")
            self.assertLess(time.monotonic() - started, 3.0)
            for sock in drippers:                    # dropped without an answer
                self.assertEqual(recv_all(sock, 1.0), b"")
        finally:
            stop.set()
            if dripper.is_alive():
                dripper.join(2)
            for sock in drippers:
                sock.close()

    def test_connections_before_the_decision_make_way_for_new_ones(self):
        # Past max_pending connections that have not yet passed the access decision the
        # OLDEST is dropped: stalled heads cannot crowd out a client that sends at once.
        gw = self.start_gateway(max_connections=16, max_pending=2, head_timeout=10.0)
        stalled = []
        try:
            for _ in range(4):                       # accepted in this order (FIFO backlog)
                sock = socket.create_connection(("127.0.0.1", gw.port), timeout=5)
                sock.sendall(b"GET /library HTTP/1.1\r\nHost: gw.test\r\n")
                stalled.append(sock)
            started = time.monotonic()
            self.assertEqual(recv_all(stalled[0], 3.0), b"")          # evicted, silently
            self.assertEqual(recv_all(stalled[1], 3.0), b"")
            self.assertLess(time.monotonic() - started, 2.0)
            for sock in stalled[2:]:                 # the newest two are still waiting
                sock.settimeout(0.3)
                with self.assertRaises(socket.timeout):
                    sock.recv(1)
            resp = Resp(self.talk(build("GET", "/healthz"), gw=gw))
            self.assertEqual(resp.status, 200)
            started = time.monotonic()
            self.assertEqual(recv_all(stalled[2], 3.0), b"")          # made way for it:
            self.assertLess(time.monotonic() - started, 2.0)         # EOF, not the timeout
            self.assertTrue(self.wait_for(lambda: len(gw._waiting) == 1))  # stalled[3] only
        finally:
            for sock in stalled:
                sock.close()

    def test_a_request_past_the_decision_is_never_evicted(self):
        gw = self.start_gateway(max_pending=1)
        _, tok = self.session("admin")
        with socket.create_connection(("127.0.0.1", gw.port), timeout=5) as held:
            held.sendall(build("GET", "/echo?kind=hold", self.signed(tok)))
            self.assertTrue(self.wait_for(lambda: len(self.up.requests) == 1))
            self.assertEqual(len(gw._waiting), 0)    # past the decision: out of the evictable set
            for _ in range(3):
                self.assertEqual(self.request("GET", "/healthz", gw=gw).status, 200)
            self.up.release.set()
            self.assertEqual(Resp(recv_all(held)).status, 200)

    def test_the_head_is_scanned_once_however_it_is_split(self):
        # A head that arrives a byte per read must cost linear work, not a rescan of the
        # whole buffer per byte (CPU an unauthenticated client could burn).
        data = (b"GET /library HTTP/1.1\r\nHost: gw.test\r\nX-Pad: " + b"a" * 16000
                + b"\r\n\r\nREST")

        class Trickle:
            def __init__(self):
                self.pos = 0

            def settimeout(self, _value):
                pass

            def recv(self, _size):
                self.pos += 1
                return data[self.pos - 1:self.pos]

        real = auth_gateway._BAD_BREAK
        scanned = []

        class Counting:
            def search(self, buf, pos=0, endpos=None):
                end = len(buf) if endpos is None else endpos
                scanned.append(end - pos)
                return real.search(buf, pos, end)

        conn = auth_gateway._Conn(Trickle(), ("127.0.0.1", 1))
        with mock.patch.object(auth_gateway, "_BAD_BREAK", Counting()):
            head, rest = self.gw._read_head(conn)
        self.assertEqual(bytes(head), data[:-8])
        self.assertEqual(bytes(rest), b"")           # read a byte at a time: nothing beyond
        self.assertLess(sum(scanned), 4 * len(data))

    def test_a_proxied_response_ends_in_a_clean_close_while_extra_bytes_are_unread(self):
        # Bytes after the request (pipelined, or a stray CRLF) are never read. Closing over
        # them is an abortive close: an RST that can cut off the end of the response.
        _, tok = self.session("admin")
        with socket.create_connection(("127.0.0.1", self.gw.port), timeout=5) as sock:
            sock.sendall(build("GET", "/echo?kind=hold", self.signed(tok)))
            self.assertTrue(self.wait_for(lambda: len(self.up.requests) == 1))
            sock.sendall(b"\r\n")                    # unread, in the gateway's buffer
            time.sleep(0.2)
            self.up.release.set()
            time.sleep(0.5)                          # the gateway is done by now
            out, error = b"", None
            sock.settimeout(5)
            while True:
                try:
                    chunk = sock.recv(65536)
                except OSError as exc:
                    error = exc
                    break
                if not chunk:
                    break
                out += chunk
        self.assertIsNone(error)
        resp = Resp(out)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.json()["target"], "/echo?kind=hold")


# ---------------------------------------------------------------------- 3.2 own routes

class RouteTests(GatewayCase):
    def login(self, username, password, remember=None, origin=ORIGIN, host=HOST, extra=()):
        payload = {"username": username, "password": password}
        if remember is not None:
            payload["remember"] = remember
        headers = [("Content-Type", "application/json")]
        if origin is not None:
            headers.append(("Origin", origin))
        headers.extend(extra)
        return self.request("POST", "/auth/login", headers, json.dumps(payload).encode(),
                            host=host)

    @staticmethod
    def set_cookie(resp, name):
        found = [c for c in resp.all("Set-Cookie") if c.startswith(name + "=")]
        return found[0] if found else None

    @staticmethod
    def cookie_value(set_cookie):
        return set_cookie.split(";", 1)[0].split("=", 1)[1]

    def me(self, token):
        return self.request("GET", "/auth/me", [("Cookie", "sasayaki_session=" + token)]).json()

    def test_healthz_reports_the_upstream_and_is_cached(self):
        gw = self.start_gateway(health_ttl=60)
        resp = self.request("GET", "/healthz", gw=gw)
        self.assertEqual((resp.status, resp.json()), (200, {"ok": True}))
        self.up.stop()
        self.assertEqual(self.request("GET", "/healthz", gw=gw).status, 200)   # cached
        down = self.start_gateway(health_ttl=0, connect_timeout=0.3)
        resp = self.request("GET", "/healthz", gw=down)
        self.assertEqual((resp.status, resp.json()), (503, {"ok": False}))
        self.assertEqual(self.up.requests, [])          # a TCP connect, never a request

    def test_the_login_page_is_served_and_frameable_same_origin(self):
        resp = self.request("GET", "/login?next=%2Flibrary", [("Accept", "text/html")])
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.body, LOGIN_HTML)
        self.assertTrue(resp.get("Content-Type").startswith("text/html"))
        self.assertEqual(resp.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertEqual(resp.get("Content-Security-Policy"), "frame-ancestors 'self'")
        head = self.request("HEAD", "/login")
        self.assertEqual((head.status, head.body), (200, b""))
        self.assertEqual(head.get("Content-Length"), str(len(LOGIN_HTML)))
        self.assertEqual(self.up.requests, [])

    def test_a_missing_page_is_a_plain_500(self):
        os.remove(os.path.join(self.pages, auth_gateway.LOGIN_PAGE))
        resp = self.request("GET", "/login")
        self.assertEqual(resp.status, 500)
        self.assertTrue(resp.get("Content-Type").startswith("text/plain"))
        self.assertIn(b"auth_login.html", resp.body)
        _, tok = self.session("user")
        os.remove(os.path.join(self.pages, auth_gateway.ACCOUNT_PAGE))
        self.assertEqual(self.request("GET", "/account", self.signed(tok)).status, 500)

    def test_pages_are_reread_when_they_change(self):
        self.assertEqual(self.request("GET", "/login").body, LOGIN_HTML)
        path = os.path.join(self.pages, auth_gateway.LOGIN_PAGE)
        before = os.stat(path).st_mtime_ns
        self.write_page(auth_gateway.LOGIN_PAGE, b"<p>new login</p>")
        os.utime(path, ns=(before + 5 * 10 ** 9, before + 5 * 10 ** 9))
        self.assertEqual(self.request("GET", "/login").body, b"<p>new login</p>")

    def test_auth_me_before_any_account_exists(self):
        resp = self.request("GET", "/auth/me")
        self.assertEqual(resp.json(), {"authenticated": False, "configured": False})

    def test_auth_me_with_nobody_signed_in(self):
        self.user("admin")
        self.assertEqual(self.request("GET", "/auth/me").json(),
                         {"authenticated": False, "configured": True})

    def test_auth_me_for_a_user_session(self):
        name, tok = self.session("user")
        self.assertEqual(self.me(tok), {"authenticated": True, "configured": True,
                                        "username": name, "role": "user",
                                        "pages": USER_PAGES})

    def test_auth_me_for_an_admin_session_lists_every_page(self):
        name, tok = self.session("admin")
        info = self.me(tok)
        self.assertEqual((info["username"], info["role"]), (name, "admin"))
        self.assertEqual(info["pages"], list(PAGE_PATHS))

    def test_auth_me_for_a_token(self):
        name, raw = self.token(["GET /library", "GET,HEAD /stats", "GET /account"])
        info = self.request("GET", "/auth/me", [("Authorization", "Bearer " + raw)]).json()
        self.assertTrue(info["authenticated"])
        self.assertEqual(info["username"], name)
        self.assertEqual(info["pages"], ["/library", "/stats"])     # /account needs a session

    def test_login_sets_the_session_and_device_cookies(self):
        name = self.user("user")
        resp = self.login(name, PW)
        self.assertEqual((resp.status, resp.json()), (200, {"ok": True}))
        session = self.set_cookie(resp, "sasayaki_session")
        device = self.set_cookie(resp, "sasayaki_device")
        for cookie, max_age in ((session, "Max-Age=7776000"), (device, "Max-Age=31536000")):
            attrs = cookie_attrs(cookie)
            for want in ("Path=/", "HttpOnly", "SameSite=Strict", max_age):
                self.assertIn(want, attrs)
            self.assertNotIn("Secure", attrs)
        info = self.me(self.cookie_value(session))
        self.assertEqual((info["authenticated"], info["username"]), (True, name))
        self.assertEqual(self.up.requests, [])

    def test_login_without_remember_sets_a_session_cookie_without_max_age(self):
        name = self.user("user")
        resp = self.login(name, PW, remember=False)
        self.assertEqual(resp.status, 200)
        attrs = cookie_attrs(self.set_cookie(resp, "sasayaki_session"))
        self.assertFalse([a for a in attrs if a.startswith("Max-Age")])

    def test_wrong_password_and_unknown_user_are_the_same_401(self):
        name = self.user("user")
        for username, password in ((name, WRONG), ("nobody", PW)):
            resp = self.login(username, password)
            self.assertEqual((resp.status, resp.json()), (401, {"error": "invalid"}))
            self.assertIsNone(resp.get("X-Sasayaki-Auth"))
            self.assertEqual(resp.all("Set-Cookie"), [])

    def test_the_sixth_rapid_failure_is_throttled(self):
        name = self.user("user")
        for _ in range(5):
            self.assertEqual(self.login(name, WRONG).status, 401)
        resp = self.login(name, PW)
        self.assertEqual((resp.status, resp.json()), (429, {"error": "throttled"}))

    def test_login_requires_a_same_origin_origin(self):
        name = self.user("user")
        for origin in (None, "http://evil.test", "null", "http://gw.test:8443", ""):
            with self.subTest(origin=origin):
                resp = self.login(name, PW, origin=origin)
                self.assertEqual((resp.status, resp.json()), (403, {"error": "bad_origin"}))
        resp = self.login(name, PW, extra=[("Origin", ORIGIN)])     # two Origin headers
        self.assertEqual(resp.status, 403)

    def test_an_https_origin_with_a_bare_host_passes_and_gets_secure_cookies(self):
        name = self.user("user")
        resp = self.login(name, PW, origin="https://name", host="name")
        self.assertEqual(resp.status, 200)
        for cookie in resp.all("Set-Cookie"):
            self.assertIn("Secure", cookie_attrs(cookie))
        self.assertEqual(len(resp.all("Set-Cookie")), 2)

    def test_secure_cookie_modes(self):
        name = self.user("user")
        always = self.start_gateway(secure_cookies="always")
        never = self.start_gateway(secure_cookies="never")
        payload = json.dumps({"username": name, "password": PW}).encode()
        resp = self.request("POST", "/auth/login", [("Origin", ORIGIN)], payload, gw=always)
        self.assertIn("Secure", cookie_attrs(self.set_cookie(resp, "sasayaki_session")))
        resp = self.request("POST", "/auth/login", [("Origin", "https://name")], payload,
                            gw=never, host="name")
        self.assertNotIn("Secure", cookie_attrs(self.set_cookie(resp, "sasayaki_session")))
        with self.assertRaises(ValueError):
            auth_gateway.Gateway(self.store, ("127.0.0.1", 1), secure_cookies="sometimes")

    def test_a_known_device_cookie_is_kept(self):
        name = self.user("user")
        device = self.cookie_value(self.set_cookie(self.login(name, PW), "sasayaki_device"))
        resp = self.login(name, PW, extra=[("Cookie", "sasayaki_device=" + device)])
        self.assertEqual(resp.status, 200)
        self.assertIsNone(self.set_cookie(resp, "sasayaki_device"))

    def test_every_device_cookie_value_is_tried(self):
        name = self.user("user")
        ok, _tok, device, _ = self.store.login(name, PW)
        self.assertTrue(ok and device)
        for _ in range(5):
            self.store.login(name, WRONG)                     # someone else, no device
        self.assertEqual(self.store.login(name, PW)[3], "throttled")
        planted = [("Cookie", "sasayaki_device=planted-from-another-port")]
        self.assertEqual(self.login(name, PW, extra=planted).status, 429)
        both = [("Cookie", "sasayaki_device=planted-from-another-port; sasayaki_device="
                 + device)]
        self.assertEqual(self.login(name, PW, extra=both).status, 200)

    def test_malformed_login_bodies_are_400(self):
        for body in (b"not json", b"[1,2]", b'{"username":"a"}', b'{"username":"a","password":5}',
                     b"\xff\xfe"):
            with self.subTest(body=body):
                resp = self.request("POST", "/auth/login", [("Origin", ORIGIN)], body)
                self.assertEqual((resp.status, resp.json()), (400, {"error": "bad_request"}))

    def test_logout_revokes_the_session_and_clears_only_its_cookie(self):
        _, tok = self.session("user")
        resp = self.request("POST", "/auth/logout", self.signed(tok))
        self.assertEqual((resp.status, resp.json()), (200, {"ok": True}))
        cookies = resp.all("Set-Cookie")
        self.assertEqual(len(cookies), 1)
        attrs = cookie_attrs(cookies[0])
        self.assertEqual(attrs[0], "sasayaki_session=")
        self.assertIn("Max-Age=0", attrs)
        self.assertIsNone(self.store.session_identity(tok))
        self.assertFalse(self.me(tok)["authenticated"])

    def test_logout_needs_a_session_then_a_same_origin_origin(self):
        _, tok = self.session("user")
        resp = self.request("POST", "/auth/logout", [("Origin", ORIGIN)])
        self.assertEqual((resp.status, resp.json()), (401, {"error": "auth_required"}))
        self.assertEqual(resp.get("X-Sasayaki-Auth"), "required")
        resp = self.request("POST", "/auth/logout", [("Cookie", "sasayaki_session=" + tok)])
        self.assertEqual((resp.status, resp.json()), (403, {"error": "bad_origin"}))
        self.assertIsNotNone(self.store.session_identity(tok))

    def test_logout_all_ends_every_session_of_the_user(self):
        name, first = self.session("user")
        _, second = self.session(name=name)
        resp = self.request("POST", "/auth/logout-all", self.signed(first))
        self.assertEqual(resp.status, 200)
        self.assertIn("Max-Age=0", cookie_attrs(self.set_cookie(resp, "sasayaki_session")))
        self.assertIsNone(self.store.session_identity(first))
        self.assertIsNone(self.store.session_identity(second))

    def test_a_password_change_keeps_this_session_and_ends_the_others(self):
        name, this = self.session("user")
        _, other = self.session(name=name)
        body = json.dumps({"current": PW, "new": PW2}).encode()
        resp = self.request("POST", "/auth/password", self.signed(this), body)
        self.assertEqual((resp.status, resp.json()), (200, {"ok": True}))
        self.assertIsNotNone(self.store.session_identity(this))
        self.assertIsNone(self.store.session_identity(other))
        self.assertTrue(self.store.login(name, PW2)[0])

    def test_password_change_refusals(self):
        _, tok = self.session("user")
        weak = json.dumps({"current": PW, "new": "short"}).encode()
        resp = self.request("POST", "/auth/password", self.signed(tok), weak)
        self.assertEqual((resp.status, resp.json()), (400, {"error": "weak_password"}))
        wrong = json.dumps({"current": WRONG, "new": PW2}).encode()
        resp = self.request("POST", "/auth/password", self.signed(tok), wrong)
        self.assertEqual((resp.status, resp.json()), (401, {"error": "invalid"}))
        self.assertIsNone(resp.get("X-Sasayaki-Auth"))       # not a "sign in again"
        resp = self.request("POST", "/auth/password",
                            [("Cookie", "sasayaki_session=" + tok),
                             ("Origin", "http://evil.test")], wrong)
        self.assertEqual(resp.status, 403)
        self.assertEqual(self.request("POST", "/auth/password", [("Origin", ORIGIN)],
                                      wrong).status, 401)
        self.assertIsNotNone(self.store.session_identity(tok))

    def test_the_account_page_needs_a_session(self):
        resp = self.request("GET", "/account", [("Accept", "text/html")])
        self.assertEqual((resp.status, resp.get("Location")), (302, "/login?next=%2Faccount"))
        self.assertEqual(self.request("GET", "/account").status, 401)
        _, raw = self.token(["GET /account"])
        resp = self.request("GET", "/account", [("Authorization", "Bearer " + raw)])
        self.assertEqual(resp.status, 403)
        _, tok = self.session("user")
        resp = self.request("GET", "/account", [("Cookie", "sasayaki_session=" + tok),
                                                ("Accept", "text/html")])
        self.assertEqual((resp.status, resp.body), (200, ACCOUNT_HTML))
        self.assertEqual(self.up.requests, [])

    def test_every_session_cookie_value_is_tried(self):
        name, tok = self.session("user")
        for headers in ([("Cookie", "sasayaki_session=bogus; sasayaki_session=" + tok)],
                        [("Cookie", "sasayaki_session=bogus"),
                         ("Cookie", "theme=dark; sasayaki_session=" + tok)]):
            with self.subTest(headers=len(headers)):
                info = self.request("GET", "/auth/me", headers).json()
                self.assertEqual((info["authenticated"], info["username"]), (True, name))

    def test_own_routes_are_never_proxied(self):
        resp = self.request("POST", "/healthz", [("Origin", ORIGIN)])
        self.assertEqual(resp.status, 405)
        self.assertEqual(self.request("GET", "/auth/login").status, 405)
        self.assertEqual(self.request("GET", "/auth/nope").status, 404)
        self.assertEqual(self.request("GET", "/AUTH/ME").status, 200)
        self.assertEqual(self.up.requests, [])


# ---------------------------------------------------------------------- 3.3 decision order

class DecisionTests(GatewayCase):
    def test_step1_a_valid_bearer_is_the_identity(self):
        name, raw = self.token(["GET /library.json"])
        resp = self.request("GET", "/library.json", [("Authorization", "Bearer " + raw)])
        self.assertEqual(resp.status, 200)
        rec = self.only_request()
        self.assertEqual(header_values(rec, "X-Sasayaki-User"), [name])
        self.assertNotIn(b"sasa_", rec["raw_head"])
        self.assertEqual(header_values(rec, "Authorization"), [])

    def test_step1_an_invalid_bearer_never_falls_back_to_the_cookie(self):
        _, tok = self.session("admin")
        _, raw = self.token(["GET /library.json"])
        self.store.revoke_token(self.store.list_tokens()[0]["id"])
        for value in ("Bearer sasa_bogus", "Bearer sasa_has spaces", "Bearer " + raw,
                      "bearer   sasa_bogus"):
            with self.subTest(value=value[:20]):
                resp = self.request("GET", "/library.json", self.signed(tok) + [
                    ("Authorization", value)])
                self.assertEqual((resp.status, resp.json()), (401, {"error": "invalid_token"}))
                self.assertEqual(resp.get("X-Sasayaki-Auth"), "required")
        self.assertEqual(self.up.requests, [])

    def test_step2_a_navigation_without_identity_goes_to_login(self):
        for method in ("GET", "HEAD"):
            with self.subTest(method=method):
                resp = self.request(method, "/library?play=a", [("Accept", "text/html,*/*")])
                self.assertEqual(resp.status, 302)
                self.assertEqual(resp.get("Location"), "/login?next=%2Flibrary%3Fplay%3Da")

    def test_step2_anything_else_without_identity_is_401(self):
        for method, target, headers in (("GET", "/library.json", [("Accept", "*/*")]),
                                        ("GET", "/library", []),
                                        ("POST", "/progress/save", [("Origin", ORIGIN)])):
            with self.subTest(target=target):
                resp = self.request(method, target, headers)
                self.assertEqual((resp.status, resp.json()), (401, {"error": "auth_required"}))
                self.assertEqual(resp.get("X-Sasayaki-Auth"), "required")
        self.assertEqual(self.up.requests, [])

    def test_step3_a_session_state_change_needs_a_same_origin_origin(self):
        _, tok = self.session("admin")
        cookie = [("Cookie", "sasayaki_session=" + tok)]
        for extra in ([], [("Origin", "http://evil.test")], [("Origin", "http://gw.test:81")],
                      [("Referer", REFERER)], [("Origin", "null")]):
            with self.subTest(extra=extra):
                resp = self.request("POST", "/echo", cookie + extra, b"{}")
                self.assertEqual((resp.status, resp.json()), (403, {"error": "bad_origin"}))
        self.assertEqual(self.up.requests, [])
        self.assertEqual(self.request("POST", "/echo", cookie + [("Origin", ORIGIN)],
                                      b"{}").status, 200)

    def test_step3_a_token_skips_the_origin_check(self):
        _, raw = self.token(["POST /echo"])
        resp = self.request("POST", "/echo", [("Authorization", "Bearer " + raw)], b"{}")
        self.assertEqual(resp.status, 200)

    def test_step4_a_session_read_of_a_non_page_path_checks_the_referer(self):
        _, tok = self.session("user")
        cookie = [("Cookie", "sasayaki_session=" + tok)]
        refused = ([("Referer", "http://evil.test/x")], [("Origin", "http://evil.test")],
                   [("Referer", REFERER), ("Origin", "http://evil.test")], [("Accept", "*/*")],
                   [])
        for extra in refused:
            with self.subTest(extra=extra):
                resp = self.request("GET", "/library.json", cookie + extra)
                self.assertEqual((resp.status, resp.json()), (403, {"error": "bad_referer"}))
        self.assertEqual(self.up.requests, [])
        for extra in ([("Referer", REFERER)], [("Accept", "text/html")]):
            with self.subTest(allowed=extra):
                self.assertEqual(self.request("GET", "/library.json", cookie + extra).status,
                                 200)

    def test_step4_side_effecting_gets_need_a_referer_even_as_navigations(self):
        _, tok = self.session("admin")
        for path in ("/xstream", "/wikitr", "/worksearch", "/segsearch"):
            with self.subTest(path=path):
                resp = self.request("GET", path + "?q=x", [
                    ("Cookie", "sasayaki_session=" + tok), ("Accept", "text/html")])
                self.assertEqual(resp.status, 403)
        self.assertEqual(self.up.requests, [])

    def test_step4_page_paths_need_no_referer(self):
        _, tok = self.session("user")
        resp = self.request("GET", "/library", [("Cookie", "sasayaki_session=" + tok),
                                                ("Referer", "http://evil.test/")])
        self.assertEqual(resp.status, 200)

    def test_step5_a_refusal_is_html_for_navigations_and_json_otherwise(self):
        _, tok = self.session("user")
        resp = self.request("GET", "/settings", [("Cookie", "sasayaki_session=" + tok),
                                                 ("Accept", "text/html")])
        self.assertEqual(resp.status, 403)
        self.assertTrue(resp.get("Content-Type").startswith("text/html"))
        self.assertIn(b'href="/app"', resp.body)
        resp = self.request("GET", "/settings.json", self.signed(tok))
        self.assertEqual((resp.status, resp.json()), (403, {"error": "forbidden"}))
        self.assertEqual(self.up.requests, [])

    def test_step6_an_allowed_request_is_proxied(self):
        _, tok = self.session("user")
        resp = self.request("HEAD", "/library.json", self.signed(tok))
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.only_request()["method"], "HEAD")


# ---------------------------------------------------------------------- 3.4 policy

ADMIN = Identity(uid="a1", username="ada", role="admin", kind="session", session_hash="ha")
USER = Identity(uid="u1", username="ulf", role="user", kind="session", session_hash="hu")


def same(accept="*/*"):
    return [("Host", HOST), ("Referer", REFERER), ("Origin", ORIGIN), ("Accept", accept)]


def run(method, target, identity, accept="*/*"):
    path, _, query = target.partition("?")
    return decide(method, path, query if "?" in target else None, same(accept), identity)


class PolicyTests(unittest.TestCase):
    """decide() is pure: no sockets, no store."""

    def assertProxied(self, decision, serial=False):
        self.assertEqual(decision.action, "proxy", decision)
        self.assertEqual(decision.serial, serial)

    def assertForbidden(self, decision):
        self.assertEqual((decision.action, decision.status), ("respond", 403), decision)

    def test_admin_may_do_everything(self):
        for method, target in (("GET", "/"), ("GET", "/settings.json"), ("POST", "/secrets/save"),
                               ("POST", "/library/purge"), ("POST", "/ai-chat/ask"),
                               ("GET", "/xstream?src=x"), ("GET", "/unknown/thing"),
                               ("GET", "/progress.json"), ("GET", "/audio?id=_data/settings.json")):
            with self.subTest(target=target):
                self.assertProxied(run(method, target, ADMIN))

    def test_user_root_is_proxied(self):
        for method in ("GET", "HEAD"):
            for target in ("/", "/index.html", "/INDEX.HTML"):
                with self.subTest(method=method, target=target):
                    self.assertProxied(run(method, target, USER))

    def test_user_pages_assets_media_and_catalogs_are_proxied(self):
        allowed = (sorted(auth_gateway.USER_PAGES) + sorted(auth_gateway.USER_ASSETS)
                   + sorted(auth_gateway.USER_MEDIA) + sorted(auth_gateway.USER_CATALOGS))
        for path in allowed:
            target = path + ("?id=Creator/Work.mp3" if path in ("/audio", "/download") else "")
            for method in ("GET", "HEAD"):
                with self.subTest(target=target, method=method):
                    self.assertProxied(run(method, target, USER),
                                       serial=path in auth_gateway.SERIAL_PATHS)

    def test_listener_pages_can_load_every_script_they_reference(self):
        """A <script src>/<link href> a listener page gains must be in USER_ASSETS, or that page
        breaks for a listener. Reads the real pages, so a new script fails here first."""
        app_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for page in ("app.html", "home.html", "library.html", "discover.html", "wiki.html",
                     "stats.html"):
            with open(os.path.join(app_dir, page), encoding="utf-8", errors="replace") as handle:
                text = handle.read()
            assets = (re.findall(r'<script[^>]+src="(/?[A-Za-z0-9_.\-/]+\.js)', text)
                      + re.findall(r'<link[^>]+href="(/?[A-Za-z0-9_.\-/]+\.css)', text))
            for asset in assets:
                asset = asset if asset.startswith("/") else "/" + asset
                with self.subTest(page=page, asset=asset):
                    self.assertIn(asset, auth_gateway.USER_ASSETS)
                    self.assertProxied(run("GET", asset, USER))

    def test_anonymous_visitors_load_the_login_page_assets(self):
        """The login page is the one anonymous page: its assets must answer before sign-in,
        or /login renders unstyled (cp3 QA 2026-12-08). Navigations still redirect."""
        for asset in sorted(auth_gateway.ANON_ASSETS):
            with self.subTest(asset=asset):
                self.assertProxied(run("GET", asset, None))
                self.assertProxied(run("HEAD", asset, None))
        dec = run("GET", "/", None, accept="text/html")
        self.assertEqual((dec.action, dec.status), ("respond", 302), dec)

    def test_listener_can_poll_the_library_revision(self):
        for target in ("/library/revision", "/library/revision?realm=sandbox"):
            with self.subTest(target=target):
                self.assertProxied(run("GET", target, USER))
        self.assertForbidden(run("POST", "/library/revision", USER))

    def test_ai_outputs_is_an_admin_page(self):
        self.assertIn("/ai-outputs", PAGE_PATHS)
        self.assertIn("/ai-outputs", auth_gateway.pages_for(ADMIN))
        self.assertNotIn("/ai-outputs", auth_gateway.pages_for(USER))
        for target in ("/ai-outputs", "/ai-outputs/runs?work=x", "/ai-outputs/jobs/status"):
            with self.subTest(target=target):
                self.assertProxied(run("GET", target, ADMIN))

    def test_user_is_refused_everything_else(self):
        refused = [("GET", p) for p in ("/settings", "/ai-chat", "/debug", "/health", "/metrics",
                                        "/import", "/sandbox", "/settings.json", "/secrets.json",
                                        "/data.json", "/activity.json", "/xstream?src=x",
                                        "/workers.json", "/library/trash.json", "/ledger.json",
                                        "/worker/manifest", "/unknown", "/library/",
                                        "/ai-outputs", "/ai-outputs.js", "/ai-outputs.css",
                                        "/ai-outputs/runs", "/ai-outputs/text",
                                        "/ai-outputs/profiles", "/comparison-profiles.js",
                                        "/settings/models", "/library/revision/x")]
        refused += [("POST", p) for p in ("/library/purge", "/command", "/secrets/save",
                                          "/settings/save", "/ai-chat/ask", "/worker/register",
                                          "/library/title", "/sandbox/run", "/open", "/library",
                                          "/ai-outputs/jobs/start", "/ai-outputs/review",
                                          "/ai-outputs/acceptance", "/ai-outputs/profiles/save",
                                          "/workers/role")]
        for method, target in refused:
            with self.subTest(method=method, target=target):
                self.assertForbidden(run(method, target, USER))

    def test_user_owner_state_is_answered_here(self):
        for path in sorted(auth_gateway.OWNER_STATE_OBJECTS):
            with self.subTest(path=path):
                decision = run("GET", path, USER)
                self.assertEqual((decision.status, decision.body), (200, b"{}"))
        self.assertEqual(run("GET", "/listen/months.json", USER).body, b"[]")
        decision = run("GET", "/listen/2026-09.jsonl", USER)
        self.assertEqual((decision.action, decision.status, decision.body),
                         ("respond", 200, b""))
        self.assertForbidden(run("GET", "/listen/2026-9.jsonl", USER))
        for path in sorted(auth_gateway.OWNER_STATE_SAVES):
            with self.subTest(path=path):
                decision = run("POST", path, USER)
                self.assertEqual(json.loads(decision.body), {"ok": True, "readonly": True})

    def test_the_media_id_rule(self):
        refused = ("id=_data/auth/users.json", "id=Sasayaki/_secrets/x", "", "x=a.mp3",
                   "id=a.mp3&id=b.mp3", "id=a.mp3&ID=b.json", "id=a.json", "id=a.mp3.json",
                   "id=a.json%00.mp3", "id=a.json%u002emp3", "id=a.json%0a.mp3", "id")
        for query in refused:
            for path in ("/audio", "/download"):
                with self.subTest(path=path, query=query):
                    self.assertForbidden(run("GET", path + "?" + query, USER))
        self.assertForbidden(run("GET", "/audio", USER))
        for query in ("id=Creator/Work.MP3", "id=Creator%2FWork%20One.flac", "id=a.mp3&t=5",
                      "id=a+b.webm", "%69d=a.ts"):
            with self.subTest(query=query):
                self.assertProxied(run("GET", "/audio?" + query, USER))

    def test_tokens_go_only_where_their_scopes_allow(self):
        token = Identity(uid="a1", username="ada", role="admin", kind="token", token_id="t1",
                         scopes=("GET /library.json", "POST /worker/"))
        bare = [("Host", HOST)]
        self.assertProxied(decide("GET", "/library.json", None, bare, token))
        self.assertProxied(decide("POST", "/worker/register", None, bare, token))
        self.assertProxied(decide("POST", "/Worker/Register", None, bare, token))
        for method, path in (("HEAD", "/library.json"), ("GET", "/worker/manifest"),
                             ("GET", "/settings.json"), ("POST", "/worker"),
                             ("POST", "/workers/x")):
            with self.subTest(method=method, path=path):
                self.assertForbidden(decide(method, path, None, bare, token))

    def test_a_user_owned_token_is_no_wider_than_its_user(self):
        token = Identity(uid="u1", username="ulf", role="user", kind="token", token_id="t2",
                         scopes=("GET /progress.json", "GET /settings.json", "GET /subs"))
        bare = [("Host", HOST)]
        self.assertEqual(decide("GET", "/progress.json", None, bare, token).body, b"{}")
        self.assertForbidden(decide("GET", "/settings.json", None, bare, token))
        self.assertProxied(decide("GET", "/subs", "id=x", bare, token), serial=True)

    def test_an_invalid_token_is_401(self):
        decision = decide("GET", "/library.json", None, same(), INVALID_TOKEN)
        self.assertEqual(decision.status, 401)
        self.assertIn(("X-Sasayaki-Auth", "required"), decision.headers)

    def test_pages_for_each_identity(self):
        self.assertEqual(auth_gateway.pages_for(ADMIN), list(PAGE_PATHS))
        self.assertEqual(auth_gateway.pages_for(USER), USER_PAGES)
        token = Identity(uid="a1", username="ada", role="admin", kind="token", token_id="t1",
                         scopes=("GET /wiki", "GET /account"))
        self.assertEqual(auth_gateway.pages_for(token), ["/wiki"])
        self.assertEqual(auth_gateway.pages_for(None), [])
        self.assertEqual(auth_gateway.pages_for(INVALID_TOKEN), [])


class PolicyWireTests(GatewayCase):
    def test_user_root_is_proxied(self):
        _, tok = self.session("user")
        for target in ("/", "/index.html"):
            resp = self.request("GET", target, self.signed(tok))
            self.assertEqual(resp.status, 200)
        self.assertEqual([r["target"] for r in self.up.requests], ["/", "/index.html"])

    def test_owner_state_is_synthesised_without_the_upstream(self):
        _, tok = self.session("user")
        for path in sorted(auth_gateway.OWNER_STATE_OBJECTS):
            with self.subTest(path=path):
                resp = self.request("GET", path, self.signed(tok))
                self.assertEqual((resp.status, resp.body), (200, b"{}"))
        self.assertEqual(self.request("GET", "/listen/months.json", self.signed(tok)).body, b"[]")
        resp = self.request("GET", "/listen/2026-10.jsonl", self.signed(tok))
        self.assertEqual((resp.status, resp.body), (200, b""))
        for path in sorted(auth_gateway.OWNER_STATE_SAVES):
            with self.subTest(path=path):
                resp = self.request("POST", path, self.signed(tok), b'{"x":1}')
                self.assertEqual((resp.status, resp.json()), (200, {"ok": True, "readonly": True}))
        self.assertEqual(self.up.requests, [])

    def test_the_audio_extension_rule(self):
        _, tok = self.session("user")
        for path in ("/audio", "/download"):
            for query in ("id=_data/auth/users.json", "id=Sasayaki/_secrets/x",
                          "id=_data%2Fsettings.json"):
                with self.subTest(path=path, query=query):
                    resp = self.request("GET", path + "?" + query, self.signed(tok))
                    self.assertEqual(resp.status, 403)
        self.assertEqual(self.up.requests, [])
        resp = self.request("GET", "/audio?id=Creator%2FWork%20One.M4A", self.signed(tok))
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.only_request()["target"], "/audio?id=Creator%2FWork%20One.M4A")

    def test_serial_paths_allow_one_request_in_flight_per_session(self):
        _, tok = self.session("user")
        _, other = self.session("user")
        results = {}

        def first():
            results["first"] = self.request("GET", "/subs?id=a&kind=hold", self.signed(tok))

        worker = threading.Thread(target=first)
        worker.start()
        try:
            self.assertTrue(self.wait_for(lambda: len(self.up.requests) == 1))
            resp = self.request("GET", "/subs?id=b", self.signed(tok))
            self.assertEqual((resp.status, resp.json()), (429, {"error": "busy"}))
            resp = self.request("GET", "/worksearch?q=x", self.signed(tok))
            self.assertEqual(resp.status, 429)                  # one slot per session
            self.assertEqual(self.request("GET", "/subs?id=c", self.signed(other)).status, 200)
            self.assertEqual(self.request("GET", "/thumb?id=c", self.signed(tok)).status, 200)
            # /wikitr is not serialised: the wiki page fires one per creator at once (detached upstream)
            self.assertEqual(self.request("GET", "/wikitr?id=a.md&lang=en", self.signed(tok)).status, 200)
        finally:
            self.up.release.set()
            worker.join(5)
        self.assertEqual(results["first"].status, 200)
        self.assertEqual(self.request("GET", "/subs?id=d", self.signed(tok)).status, 200)

    def test_token_scope_over_the_wire(self):
        _, raw = self.token(["GET /worker/manifest", "POST /worker/"])
        bearer = [("Authorization", "Bearer " + raw)]
        self.assertEqual(self.request("GET", "/worker/manifest", bearer).status, 200)
        self.assertEqual(self.request("POST", "/worker/register", bearer, b"{}").status, 200)
        self.assertEqual(self.request("GET", "/settings.json", bearer).status, 403)
        self.assertEqual(self.request("POST", "/ai-chat/ask", bearer, b"{}").status, 403)
        resp = self.request("POST", "/worker/../ai-chat/ask", bearer, b"{}")
        self.assertEqual(resp.status, 400)                       # refused by framing
        self.assertEqual(len(self.up.requests), 2)


# ---------------------------------------------------------------------- next, spoofing

class NextTests(GatewayCase):
    def test_next_round_trips(self):
        for target in ("/library?play=a&realm=sandbox",
                       "/app?p=%2Flibrary%3Frealm%3Dcore%26play%3DX"):
            with self.subTest(target=target):
                resp = self.request("GET", target, [("Accept", "text/html")])
                self.assertEqual(resp.status, 302)
                location = urlsplit(resp.get("Location"))
                self.assertEqual(location.path, "/login")
                carried = parse_qs(location.query)["next"]
                self.assertEqual(carried, [target])
                self.assertEqual(sasa_auth.safe_next(carried[0], auth_gateway.NEXT_PATHS), target)

    def test_next_rejects_what_is_not_a_local_page(self):
        for bad in ("//evil", "//evil.test/app", "/\\evil", "javascript:alert(1)",
                    "/xstream?src=x&ref=y", "https://evil.test/app", "/login?next=/app",
                    "/app\r\nX-A: y", "", "app"):
            with self.subTest(bad=bad):
                self.assertEqual(sasa_auth.safe_next(bad, auth_gateway.NEXT_PATHS), "/app")
        resp = self.request("GET", "/xstream?src=x", [("Accept", "text/html")])
        carried = parse_qs(urlsplit(resp.get("Location")).query)["next"][0]
        self.assertEqual(carried, "/xstream?src=x")
        self.assertEqual(sasa_auth.safe_next(carried, auth_gateway.NEXT_PATHS), "/app")


class SpoofTests(GatewayCase):
    def test_a_spoofed_x_sasayaki_user_is_replaced(self):
        name, tok = self.session("user")
        resp = self.request("GET", "/library.json", self.signed(tok) + [
            ("X-Sasayaki-User", "admin"), ("X-Sasayaki-Role", "admin"),
            ("X-SASAYAKI-USER", "root"), ("X-Sasayaki-Extra", "1")])
        self.assertEqual(resp.status, 200)
        rec = self.only_request()
        raw = rec["raw_head"].lower()
        self.assertEqual(raw.count(b"\r\nx-sasayaki-user:"), 1)
        self.assertEqual(raw.count(b"\r\nx-sasayaki-role:"), 1)
        self.assertNotIn(b"x-sasayaki-extra", raw)
        self.assertNotIn(b"root", raw)
        self.assertEqual(header_values(rec, "X-Sasayaki-User"), [name])
        self.assertEqual(header_values(rec, "X-Sasayaki-Role"), ["user"])

    def test_the_gateway_cookies_are_stripped_upstream(self):
        _, tok = self.session("user")
        headers = [("Cookie", "theme=dark; sasayaki_session=%s; sasayaki_device=abc; lang=ja"
                    % tok), ("Referer", REFERER)]
        self.assertEqual(self.request("GET", "/library.json", headers).status, 200)
        rec = self.only_request()
        self.assertEqual(header_values(rec, "Cookie"), ["theme=dark; lang=ja"])
        self.assertNotIn(b"sasayaki_", rec["raw_head"].lower())
        self.assertNotIn(tok.encode(), rec["raw_head"])
        self.up.requests.clear()
        self.request("GET", "/library.json", self.signed(tok))
        self.assertEqual(header_values(self.only_request(), "Cookie"), [])


# ---------------------------------------------------------------------- pure helpers

class HelperTests(unittest.TestCase):
    def test_strip_gateway_cookies(self):
        strip = auth_gateway.strip_gateway_cookies
        self.assertEqual(strip("a=1; sasayaki_session=x; b=2"), "a=1; b=2")
        self.assertEqual(strip("Sasayaki_Device=x;sasayaki_session=y"), None)
        self.assertEqual(strip("a=1;;  ; b"), "a=1; b")

    def test_splice_response_head(self):
        splice = auth_gateway.splice_response_head
        out = splice(b"HTTP/1.1 200 OK\r\nConnection: keep-alive\r\n  folded-on\r\n"
                     b"X-A: 1\r\nconnection: Upgrade\r\nKeep-Alive: x\r\n\r\n")
        self.assertEqual(out, b"HTTP/1.1 200 OK\r\nConnection: close\r\nX-A: 1\r\n"
                              b"X-Frame-Options: SAMEORIGIN\r\n\r\n")
        out = splice(b"HTTP/1.1 304 Not Modified\r\nX-Frame-Options: DENY\r\n\r\n")
        self.assertEqual(out, b"HTTP/1.1 304 Not Modified\r\nX-Frame-Options: DENY\r\n"
                              b"Connection: close\r\n\r\n")

    def test_parse_request(self):
        req = auth_gateway.parse_request(b"GET /Library?play=a HTTP/1.1\r\nHost: h\r\n"
                                         b"X-A:  v  ")
        self.assertEqual((req.method, req.path, req.lpath, req.query),
                         ("GET", "/Library", "/library", "play=a"))
        self.assertEqual(req.headers, [("Host", "h"), ("X-A", "v")])
        self.assertIsNone(auth_gateway.parse_request(b"GET / HTTP/1.0").query)


# ---------------------------------------------------------------------- command line

class CommandLineTests(unittest.TestCase):
    ARGS = ["--listen", "127.0.0.1:0", "--upstream", "app.internal:19191"]

    def parse(self, argv, environ=None):
        with contextlib.redirect_stderr(io.StringIO()):
            return auth_gateway.parse_args(argv, environ or {})

    def test_the_auth_dir_is_required(self):
        with self.assertRaises(SystemExit) as caught:
            self.parse(self.ARGS)
        self.assertNotEqual(caught.exception.code, 0)

    def test_env_fallbacks(self):
        args = self.parse([], {"SASAYAKI_GATEWAY_LISTEN": "0.0.0.0:18181",
                               "SASAYAKI_UPSTREAM": "app.internal:19191",
                               "SASAYAKI_AUTH_DIR": "/auth", "SASAYAKI_AUTH_SECURE": "never"})
        self.assertEqual(args.listen, ("0.0.0.0", 18181))
        self.assertEqual(args.upstream, ("app.internal", 19191))
        self.assertEqual((args.auth_dir, args.secure_cookies), ("/auth", "never"))
        args = self.parse(self.ARGS + ["--auth-dir", "/x", "--upstream-host", "h:1"])
        self.assertEqual((args.secure_cookies, args.upstream_host), ("auto", "h:1"))
        self.assertEqual(self.parse(["--listen", "[::]:18181", "--upstream", "a:1",
                                     "--auth-dir", "/x"]).listen, ("::", 18181))

    def test_bad_values_are_refused(self):
        for argv, env in ((self.ARGS + ["--auth-dir", "/x"], {"SASAYAKI_AUTH_SECURE": "maybe"}),
                          (["--listen", "nope", "--upstream", "a:1", "--auth-dir", "/x"], {}),
                          (["--listen", "h:1", "--auth-dir", "/x"], {}),
                          (self.ARGS + ["--auth-dir", "/x", "--upstream-host", "a b"], {})):
            with self.subTest(argv=argv):
                with self.assertRaises(SystemExit):
                    self.parse(argv, env)

    def test_main_refuses_a_missing_or_unwritable_auth_dir(self):
        with tempfile.TemporaryDirectory() as directory:
            with contextlib.redirect_stderr(io.StringIO()) as err:
                missing = os.path.join(directory, "nope")
                self.assertEqual(auth_gateway.main(self.ARGS + ["--auth-dir", missing]), 2)
                with mock.patch.object(auth_gateway, "_writable", return_value=False):
                    self.assertEqual(auth_gateway.main(self.ARGS + ["--auth-dir", directory]), 2)
            self.assertIn("auth dir: " + os.path.abspath(directory), err.getvalue())
            self.assertTrue(auth_gateway._writable(directory))

    def test_a_real_launch_listens_answers_and_stops(self):
        script = str(Path(__file__).resolve().parents[1] / "auth_gateway.py")
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("SASAYAKI_")}
        env["PYTHONUNBUFFERED"] = "1"
        with tempfile.TemporaryDirectory() as directory:
            proc = subprocess.Popen(
                [sys.executable, script, "--listen", "127.0.0.1:0",
                 "--upstream", "127.0.0.1:%d" % free_port(), "--auth-dir", directory],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                env=env)
            lines = queue.Queue()
            reader = threading.Thread(
                target=lambda: [lines.put(line.decode("utf-8", "replace"))
                                for line in iter(proc.stderr.readline, b"")], daemon=True)
            reader.start()
            seen = []
            try:
                port = None
                deadline = time.monotonic() + 15
                while port is None and time.monotonic() < deadline:
                    try:
                        line = lines.get(timeout=0.5)
                    except queue.Empty:
                        continue
                    seen.append(line)
                    found = re.search(r"listening on 127\.0\.0\.1:(\d+) ", line)
                    if found:
                        port = int(found.group(1))
                self.assertIsNotNone(port, seen)
                self.assertNotEqual(port, 0)
                with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
                    sock.sendall(build("GET", "/healthz"))
                    resp = Resp(recv_all(sock, 10))
                self.assertEqual((resp.status, resp.json()), (503, {"ok": False}))
                if os.name == "posix":              # SIGTERM runs the clean shutdown
                    proc.send_signal(signal.SIGTERM)
                    self.assertEqual(proc.wait(10), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(10)
                reader.join(2)
                proc.stderr.close()
            while not lines.empty():
                seen.append(lines.get())
            text = "".join(seen)
            self.assertIn("auth dir: " + os.path.abspath(directory), text)
            self.assertIn("no accounts exist yet", text)
            if os.name == "posix":
                self.assertIn("stopped", text)


if __name__ == "__main__":
    unittest.main()
