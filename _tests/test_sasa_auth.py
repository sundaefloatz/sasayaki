"""Unit tests for sasa_auth.py - one (or more) per rule in docs/2026-10-02-login-design.md
section 2. Temp directories and a fake clock only: nothing here sleeps, opens a socket or
touches the real auth directory."""
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sasa_auth
from sasa_auth import AuthError, AuthStore

PW = "correct horse battery"
PW2 = "another fine passphrase"
WRONG = "definitely not it"
T0 = 1700000000.0
LOG_LINE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ \S+ \S+ \S+")

_saved = {}


def setUpModule():
    # Cheap hashing for the suite. The DEFAULT cost is asserted in PasswordTests with the
    # real parameters patched back in.
    _saved["n"], _saved["rounds"] = sasa_auth._SCRYPT_N, sasa_auth._PBKDF2_ITERATIONS
    sasa_auth._SCRYPT_N = 2 ** 4
    sasa_auth._PBKDF2_ITERATIONS = 1000


def tearDownModule():
    sasa_auth._SCRYPT_N, sasa_auth._PBKDF2_ITERATIONS = _saved["n"], _saved["rounds"]


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class StoreCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = temporary.name
        self.clock = Clock()
        self.store = AuthStore(self.dir, clock=self.clock)
        self.devices = {}

    def other(self, clock=None):
        return AuthStore(self.dir, clock=clock or self.clock)

    def path(self, name):
        return os.path.join(self.dir, name)

    def disk(self, name):
        with open(self.path(name), "r", encoding="utf-8") as handle:
            return json.load(handle)[name.split(".")[0]]

    def text(self, name):
        try:
            with open(self.path(name), "r", encoding="utf-8") as handle:
                return handle.read()
        except FileNotFoundError:
            return ""

    def add(self, username="alice", role="admin", password=PW):
        return self.store.create_user(username, password, role)

    def signin(self, username="alice", password=PW, store=None, **kwargs):
        """A successful login. Presents the device cookie a browser would have kept, so
        repeated sign-ins in one test do not run into the per-username bucket."""
        store = store or self.store
        kwargs.setdefault("device_token", self.devices.get(username))
        ok, token, device, reason = store.login(username, password, **kwargs)
        self.assertTrue(ok, reason)
        if device:
            self.devices[username] = device
        return token

    def code(self, func, *args, **kwargs):
        with self.assertRaises(AuthError) as caught:
            func(*args, **kwargs)
        self.assertEqual(str(caught.exception), caught.exception.code)
        return caught.exception.code


# ------------------------------------------------------------------------- passwords

class PasswordTests(StoreCase):
    def test_default_hash_is_scrypt_n15_r8_p1_with_16_byte_salt(self):
        with mock.patch.object(sasa_auth, "_SCRYPT_N", _saved["n"]):
            stored = sasa_auth.hash_password(PW)
        self.assertTrue(stored.startswith("scrypt$15$8$1$"))
        parts = stored.split("$")
        self.assertEqual(len(parts), 6)
        self.assertEqual(len(base64.b64decode(parts[4])), 16)
        self.assertEqual(len(base64.b64decode(parts[5])), 32)
        self.assertTrue(sasa_auth.verify_password(PW, stored))
        self.assertFalse(sasa_auth.verify_password(WRONG, stored))

    def test_scrypt_is_called_with_the_spec_parameters(self):
        seen = {}

        def fake(data, **kwargs):
            seen.update(kwargs)
            return b"\x00" * kwargs["dklen"]

        with mock.patch.object(sasa_auth, "_SCRYPT_N", _saved["n"]), \
                mock.patch.object(sasa_auth, "_scrypt", fake):
            sasa_auth.hash_password(PW)
        self.assertEqual((seen["n"], seen["r"], seen["p"], seen["dklen"]), (2 ** 15, 8, 1, 32))
        self.assertEqual(seen["maxmem"], 128 * 1024 * 1024)
        self.assertEqual(len(seen["salt"]), 16)

    def test_every_hash_has_its_own_salt(self):
        self.assertNotEqual(sasa_auth.hash_password(PW), sasa_auth.hash_password(PW))

    def test_verify_takes_the_cost_from_the_stored_string(self):
        stored = sasa_auth.hash_password(PW)                 # the suite's low cost
        self.assertTrue(stored.startswith("scrypt$4$8$1$"))
        with mock.patch.object(sasa_auth, "_SCRYPT_N", 2 ** 6):
            self.assertTrue(sasa_auth.verify_password(PW, stored))

    def test_pbkdf2_sha256_strings_verify(self):
        salt = b"0123456789abcdef"
        digest = hashlib.pbkdf2_hmac("sha256", PW.encode(), salt, 1200, dklen=32)
        stored = "pbkdf2_sha256$1200$%s$%s" % (base64.b64encode(salt).decode(),
                                               base64.b64encode(digest).decode())
        self.assertTrue(sasa_auth.verify_password(PW, stored))
        self.assertFalse(sasa_auth.verify_password(WRONG, stored))

    def test_pbkdf2_600000_is_produced_when_scrypt_is_unavailable(self):
        with mock.patch.object(sasa_auth, "_scrypt", None), \
                mock.patch.object(sasa_auth, "_PBKDF2_ITERATIONS", _saved["rounds"]):
            stored = sasa_auth.hash_password(PW)
            self.assertTrue(stored.startswith("pbkdf2_sha256$600000$"))
            self.assertTrue(sasa_auth.verify_password(PW, stored))

    def test_pbkdf2_is_the_fallback_when_scrypt_refuses(self):
        def refuses(data, **kwargs):
            raise ValueError("memory limit exceeded")

        with mock.patch.object(sasa_auth, "_scrypt", refuses):
            stored = sasa_auth.hash_password(PW)
        self.assertTrue(stored.startswith("pbkdf2_sha256$"))
        self.assertTrue(sasa_auth.verify_password(PW, stored))

    def test_comparison_uses_hmac_compare_digest(self):
        stored = sasa_auth.hash_password(PW)
        with mock.patch.object(sasa_auth.hmac, "compare_digest",
                               wraps=hmac.compare_digest) as compare:
            self.assertTrue(sasa_auth.verify_password(PW, stored))
        self.assertEqual(compare.call_count, 1)

    def test_at_most_two_hashes_run_at_once(self):
        entered = threading.Semaphore(0)
        release = threading.Event()
        guard = threading.Lock()
        state = {"active": 0, "peak": 0}

        def slow(data, **kwargs):
            with guard:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            entered.release()
            release.wait(30)
            with guard:
                state["active"] -= 1
            return b"\x00" * 32

        with mock.patch.object(sasa_auth, "_scrypt", slow):
            threads = [threading.Thread(target=sasa_auth.hash_password, args=(PW,))
                       for _ in range(5)]
            for thread in threads:
                thread.start()
            self.assertTrue(entered.acquire(timeout=30))
            self.assertTrue(entered.acquire(timeout=30))
            # both slots are taken: nothing else can start a hash
            self.assertFalse(sasa_auth._HASH_SLOTS.acquire(blocking=False))
            self.assertFalse(entered.acquire(blocking=False))
            release.set()
            for thread in threads:
                thread.join(30)
        self.assertEqual(state["peak"], 2)
        self.assertEqual(state["active"], 0)

    def test_length_outside_the_limits_is_weak_password_on_set(self):
        self.assertEqual((sasa_auth.PASSWORD_MIN, sasa_auth.PASSWORD_MAX), (10, 256))
        for bad in ("x" * 9, "x" * 257, "", None, 1234567890):
            self.assertEqual(self.code(self.store.create_user, "alice", bad), "weak_password")
            self.assertEqual(self.code(sasa_auth.hash_password, bad), "weak_password")
        self.assertFalse(self.store.has_users())
        self.store.create_user("alice", "x" * 10, "admin")
        self.store.create_user("bob", "y" * 256)
        for bad in ("x" * 9, "x" * 257):
            self.assertEqual(self.code(self.store.set_password, "alice", bad), "weak_password")
        self.store.set_password("alice", "z" * 256)
        self.assertTrue(self.store.login("alice", "z" * 256)[0])

    def test_over_long_password_at_login_is_rejected_without_hashing(self):
        self.add()
        with mock.patch.object(sasa_auth, "_derive", wraps=sasa_auth._derive) as kdf:
            self.assertEqual(self.store.login("alice", "x" * 257), (False, None, None, "invalid"))
            self.assertEqual(self.store.login("nobody", "x" * 5000), (False, None, None, "invalid"))
            self.assertEqual(self.store.login("alice", None), (False, None, None, "invalid"))
            self.assertFalse(sasa_auth._dummy_check("x" * 257))
            self.assertEqual(kdf.call_count, 0)

    def test_malformed_stored_strings_never_verify_or_raise(self):
        good = sasa_auth.hash_password(PW)
        salt, digest = good.split("$")[4:]
        for stored in ("", "plain", "scrypt$15$8$1$", "scrypt$x$8$1$%s$%s" % (salt, digest),
                       "scrypt$99$8$1$%s$%s" % (salt, digest), "scrypt$4$8$1$!!$" + digest,
                       "md5$1$a$b", "pbkdf2_sha256$0$a$b", "pbkdf2_sha256$abc$a$b", None, 5):
            self.assertFalse(sasa_auth.verify_password(PW, stored), stored)
        self.assertFalse(sasa_auth.verify_password(None, good))
        self.assertFalse(sasa_auth.verify_password("\ud800" * 12, good))    # lone surrogates

    def test_a_dummy_hash_runs_when_no_real_one_does(self):
        self.add()
        self.add("bob", "admin")
        self.store.set_disabled("bob", True)
        cases = (("alice", PW, "ok"), ("alice", WRONG, "invalid"), ("nobody", PW, "invalid"),
                 ("bob", PW, "invalid"), ("Not A Name!", PW, "invalid"))
        for username, password, expected in cases:
            with mock.patch.object(sasa_auth, "_derive", wraps=sasa_auth._derive) as kdf:
                self.assertEqual(self.store.login(username, password)[3], expected, username)
                self.assertEqual(kdf.call_count, 1, username)
                self.assertEqual(kdf.call_args[0][0], "scrypt")
                self.assertEqual(kdf.call_args[0][3], sasa_auth._SCRYPT_N)

    def test_the_dummy_hash_follows_the_pbkdf2_fallback_when_scrypt_refuses(self):
        # Where scrypt exists but refuses (a FIPS OpenSSL), real accounts are pbkdf2: an
        # unknown name must pay the same pbkdf2 cost, or the response time tells which
        # names exist.
        def refuses(data, **kwargs):
            raise ValueError("memory limit exceeded")

        with mock.patch.object(sasa_auth, "_scrypt", refuses):
            self.add()
            self.assertTrue(list(self.disk("users.json").values())[0]["pw"]
                            .startswith("pbkdf2_sha256$"))
            for username in ("alice", "nobody", "Not A Name!"):
                with mock.patch.object(sasa_auth, "_derive", wraps=sasa_auth._derive) as kdf:
                    self.assertEqual(self.store.login(username, WRONG)[3], "invalid")
                ran = [call[0] for call in kdf.call_args_list if call[0][0] == "pbkdf2"]
                self.assertEqual(len(ran), 1, username)
                self.assertEqual(ran[0][3], sasa_auth._PBKDF2_ITERATIONS, username)

    def test_passwords_are_stored_only_as_hashes(self):
        self.add()
        self.signin()
        record = list(self.disk("users.json").values())[0]
        self.assertTrue(record["pw"].startswith("scrypt$"))
        for name in ("users.json", "sessions.json", "auth.log"):
            self.assertNotIn(PW, self.text(name))


# ----------------------------------------------------------------------------- users

class UserTests(StoreCase):
    def test_record_shape_and_immutable_random_id(self):
        created = self.add(" Alice ")
        users = self.disk("users.json")
        self.assertEqual(list(users), [created["id"]])
        record = users[created["id"]]
        self.assertEqual(set(record), {"id", "username", "pw", "role", "disabled", "created",
                                       "pw_changed", "session_gen", "devices"})
        self.assertRegex(record["id"], r"^[0-9a-f]{16}$")
        self.assertEqual(record["username"], "alice")
        self.assertEqual((record["role"], record["disabled"], record["devices"]),
                         ("admin", False, []))
        self.assertIs(type(record["session_gen"]), int)
        self.assertEqual((record["created"], record["pw_changed"]), (T0, T0))
        self.add("bob", "admin")
        self.clock.advance(50)
        self.store.set_password("alice", PW2)
        self.store.set_role("alice", "user")
        after = self.disk("users.json")[created["id"]]
        self.assertEqual((after["id"], after["created"], after["pw_changed"]),
                         (created["id"], T0, T0 + 50))
        self.assertNotEqual(self.disk("users.json")[created["id"]]["pw"], record["pw"])

    def test_username_is_a_label_matched_after_strip_and_lower(self):
        self.add("Alice")
        token = self.signin("  ALICE ")
        self.assertEqual(self.store.session_identity(token).username, "alice")
        self.assertEqual(self.code(self.store.create_user, " aLiCe ", PW), "exists")
        self.store.set_password(" ALICE", PW2)
        self.assertEqual([row["username"] for row in self.store.list_users()], ["alice"])

    def test_bad_usernames(self):
        self.assertEqual(sasa_auth.USERNAME_RE, r"^[a-z0-9][a-z0-9._-]{0,31}$")
        for bad in ("", " ", "-abc", ".abc", "_abc", "a b", "a" * 33, "a/b", "a@b", "caf\u00e9",
                    "a\nb", None, 5):
            self.assertEqual(self.code(self.store.create_user, bad, PW), "bad_username", bad)
        for good in ("a", "a" * 32, "a.b-c_d", "0day", "alice\n"):     # the last one is stripped
            self.store.create_user(good, PW)
        self.assertEqual(len(self.store.list_users()), 5)

    def test_reserved_usernames(self):
        self.assertEqual(sasa_auth.RESERVED, {"system", "api", "internal", "anonymous", "root"})
        for name in sorted(sasa_auth.RESERVED) + ["ROOT", " Api "]:
            self.assertEqual(self.code(self.store.create_user, name, PW), "reserved", name)
        self.assertFalse(self.store.has_users())

    def test_roles(self):
        self.assertEqual(self.code(self.store.create_user, "alice", PW, "owner"), "bad_role")
        self.assertEqual(self.add("alice", "admin")["role"], "admin")
        self.assertEqual(self.store.create_user("bob", PW)["role"], "user")
        self.assertEqual(self.code(self.store.set_role, "bob", "root"), "bad_role")
        self.store.set_role("bob", "admin")
        self.assertEqual(self.store.list_users()[1]["role"], "admin")

    def test_not_found(self):
        self.add()
        for call in ((self.store.set_password, "ghost", PW2),
                     (self.store.set_role, "ghost", "user"),
                     (self.store.set_disabled, "ghost", True), (self.store.delete_user, "ghost"),
                     (self.store.logout_all, "ghost"), (self.store.list_sessions, "ghost"),
                     (self.store.create_token, "t", "ghost", ["GET /x"]),
                     (self.store.set_role, None, "user")):
            self.assertEqual(self.code(*call), "not_found", call[0].__name__)

    def test_has_users(self):
        self.assertFalse(self.store.has_users())
        self.add("bob", "user")
        self.assertTrue(self.store.has_users())

    def test_never_zero_enabled_admins(self):
        self.add("alice", "admin")
        self.add("bob", "user")
        self.assertEqual(self.code(self.store.set_role, "alice", "user"), "last_admin")
        self.assertEqual(self.code(self.store.set_disabled, "alice", True), "last_admin")
        self.assertEqual(self.code(self.store.delete_user, "alice"), "last_admin")
        self.assertEqual(self.store.list_users()[0],
                         {"id": self.store.list_users()[0]["id"], "username": "alice",
                          "role": "admin", "disabled": False, "created": T0, "sessions": 0})
        # a second admin that is disabled does not count
        self.add("carol", "admin")
        self.store.set_disabled("carol", True)
        self.assertEqual(self.code(self.store.set_role, "alice", "user"), "last_admin")
        self.assertEqual(self.code(self.store.delete_user, "alice"), "last_admin")
        self.store.delete_user("carol")              # a disabled admin can always go
        # with another ENABLED admin every one of them is allowed
        self.store.set_role("bob", "admin")
        self.store.set_role("alice", "user")
        self.store.set_role("alice", "admin")
        self.store.set_disabled("alice", True)
        self.store.set_disabled("alice", False)
        self.store.delete_user("alice")
        self.assertEqual([row["username"] for row in self.store.list_users()], ["bob"])

    def test_a_store_without_admins_can_still_be_tidied(self):
        self.add("bob", "user")
        self.add("carol", "user")
        self.store.set_disabled("bob", True)
        self.store.delete_user("bob")
        self.assertEqual([row["username"] for row in self.store.list_users()], ["carol"])

    def test_list_users_has_no_secret_material(self):
        self.add("bob", "user")
        self.add("alice", "admin")
        self.signin("alice")
        self.signin("alice")
        rows = self.store.list_users()
        self.assertEqual([row["username"] for row in rows], ["alice", "bob"])
        self.assertEqual([row["sessions"] for row in rows], [2, 0])
        for row in rows:
            self.assertEqual(set(row), {"id", "username", "role", "disabled", "created",
                                        "sessions"})
        self.assertNotIn("scrypt$", json.dumps(rows))
        self.assertNotIn(self.devices["alice"], json.dumps(rows))

    def test_at_most_20_device_hashes_oldest_dropped(self):
        uid = self.add()["id"]
        minted = []
        for _ in range(22):
            self.clock.advance(10)                   # one per-username token back each time
            ok, _token, device, _reason = self.store.login("alice", PW)
            self.assertTrue(ok)
            minted.append(device)
        devices = self.disk("users.json")[uid]["devices"]
        self.assertEqual(devices, [sha(device) for device in minted[2:]])
        self.assertEqual(len(devices), 20)

    def test_delete_drops_the_users_sessions_devices_and_tokens(self):
        self.add("alice", "admin")
        uid = self.add("bob", "user")["id"]
        session = self.signin("bob")
        keeper = self.signin("alice")
        token_id, raw = self.store.create_token("bob bot", "bob", ["GET /library.json"])
        other_id, other_raw = self.store.create_token("alice bot", "alice", ["GET /library.json"])
        self.store.delete_user("bob")
        self.assertNotIn(uid, self.disk("users.json"))
        self.assertEqual(list(self.disk("sessions.json")), [sha(keeper)])
        self.assertEqual(list(self.disk("tokens.json")), [other_id])
        self.assertNotIn(sha(self.devices["bob"]), self.text("users.json"))
        self.assertIsNone(self.store.session_identity(session))
        self.assertIsNone(self.store.token_identity(raw))
        self.assertIsNotNone(self.store.session_identity(keeper))
        self.assertIsNotNone(self.store.token_identity(other_raw))
        self.assertFalse(self.store.revoke_token(token_id))
        # the name is free again and gets a NEW id: the old cookie stays dead
        again = self.add("bob", "user")
        self.assertNotEqual(again["id"], uid)
        self.assertIsNone(self.store.session_identity(session))

    def test_directory_must_exist_and_cookie_names_follow_the_app_id(self):
        with self.assertRaises(AuthError) as caught:
            AuthStore(self.path("missing"))
        self.assertEqual(caught.exception.code, "store_unreadable")
        self.assertFalse(os.path.exists(self.path("missing")))
        self.assertEqual(sasa_auth.APP_ID, "sasayaki")
        self.assertEqual((sasa_auth.SESSION_COOKIE, sasa_auth.DEVICE_COOKIE),
                         ("sasayaki_session", "sasayaki_device"))
        self.assertEqual((self.store.session_cookie, self.store.device_cookie),
                         ("sasayaki_session", "sasayaki_device"))

    def test_another_apps_files_are_not_accepted(self):
        self.add()
        stranger = AuthStore(self.dir, app_id="otherapp", clock=self.clock)
        self.assertEqual(stranger.list_users(), [])
        self.assertEqual(stranger.login("alice", PW), (False, None, None, "invalid"))
        self.assertEqual(self.code(stranger.create_user, "bob", PW), "store_unreadable")


# -------------------------------------------------------------------------- sessions

class SessionTests(StoreCase):
    def setUp(self):
        super().setUp()
        self.uid = self.add("alice", "admin")["id"]
        self.add("bob", "admin")

    def test_only_the_sha256_of_the_token_is_stored(self):
        ok, token, device, reason = self.store.login("alice", PW, user_agent="UA/1")
        self.assertEqual((ok, reason), (True, "ok"))
        self.assertRegex(token, r"^[A-Za-z0-9_-]{43}$")           # secrets.token_urlsafe(32)
        self.assertRegex(device, r"^[A-Za-z0-9_-]{32}$")          # secrets.token_urlsafe(24)
        sessions = self.disk("sessions.json")
        self.assertEqual(list(sessions), [sha(token)])
        self.assertEqual(sessions[sha(token)], {"uid": self.uid, "gen": 1, "created": T0,
                                                "last_seen": T0, "remember": True, "ua": "UA/1"})
        for name in ("users.json", "sessions.json", "auth.log"):
            self.assertNotIn(token, self.text(name))
            self.assertNotIn(device, self.text(name))
        self.assertEqual(self.disk("users.json")[self.uid]["devices"], [sha(device)])

    def test_user_agent_is_truncated_to_160_chars(self):
        token = self.signin(user_agent="M" * 500)
        self.assertEqual(self.disk("sessions.json")[sha(token)]["ua"], "M" * 160)
        self.assertEqual(self.store.list_sessions("alice")[0]["user_agent"], "M" * 160)

    def test_identity_of_a_session(self):
        token = self.signin()
        identity = self.store.session_identity(token)
        self.assertEqual(identity, sasa_auth.Identity(uid=self.uid, username="alice",
                                                      role="admin", kind="session",
                                                      session_hash=sha(token)))
        self.assertEqual((identity.token_id, identity.scopes), (None, ()))
        self.assertNotIn(sha(token), repr(identity))
        with self.assertRaises(Exception):
            identity.role = "user"                   # frozen

    def test_unknown_tokens_are_dead(self):
        token = self.signin()
        for bad in ("", None, 5, b"x", token + "x", token[:-1], sha(token), "x" * 100000):
            self.assertIsNone(self.store.session_identity(bad))

    def test_role_is_read_at_lookup_time_not_stored_in_the_session(self):
        token = self.signin()
        self.assertEqual(self.store.session_identity(token).role, "admin")
        self.store.set_role("alice", "user")
        self.assertEqual(self.store.session_identity(token).role, "user")
        self.assertNotIn("role", self.disk("sessions.json")[sha(token)])

    def test_dead_when_the_user_is_disabled_and_stays_dead(self):
        token = self.signin()
        self.store.set_disabled("alice", True)
        self.assertIsNone(self.store.session_identity(token))
        self.assertEqual(self.store.login("alice", PW, device_token=self.devices["alice"]),
                         (False, None, None, "invalid"))
        self.store.set_disabled("alice", False)
        self.assertIsNone(self.store.session_identity(token))      # the generation moved on
        self.assertIsNotNone(self.store.session_identity(self.signin()))

    def test_dead_when_the_user_is_missing(self):
        token = self.signin()
        self.store.delete_user("alice")
        self.assertIsNone(self.store.session_identity(token))

    def test_dead_when_the_generation_differs(self):
        token = self.signin()
        users = json.loads(self.text("users.json"))
        users["users"][self.uid]["session_gen"] = 7
        Path(self.path("users.json")).write_text(json.dumps(users), encoding="utf-8")
        self.clock.advance(1)
        self.assertIsNone(self.store.session_identity(token))
        fresh = self.signin()
        self.assertEqual(self.disk("sessions.json")[sha(fresh)]["gen"], 7)

    def test_idle_limit_with_keep_me_signed_in(self):
        self.assertEqual((sasa_auth.IDLE_SECONDS, sasa_auth.ABSOLUTE_SECONDS),
                         (30 * 86400, 90 * 86400))
        alive, dead = self.signin(), self.signin()
        self.clock.advance(sasa_auth.IDLE_SECONDS)
        self.assertIsNotNone(self.store.session_identity(alive))   # exactly the limit: alive
        self.clock.advance(1)
        self.assertIsNone(self.store.session_identity(dead))       # one second past it
        self.assertIsNotNone(self.store.session_identity(alive))   # used a second ago

    def test_idle_limit_without_keep_me_signed_in(self):
        self.assertEqual((sasa_auth.SHORT_IDLE_SECONDS, sasa_auth.SHORT_ABSOLUTE_SECONDS),
                         (12 * 3600, 24 * 3600))
        short = self.signin(remember=False)
        self.clock.advance(5)
        long = self.signin(remember=True)
        self.assertEqual([row["remember"] for row in self.store.list_sessions("alice")],
                         [False, True])
        self.clock.advance(sasa_auth.SHORT_IDLE_SECONDS - 5)       # exactly the limit: alive
        self.assertEqual(len(self.store.list_sessions("alice")), 2)
        self.clock.advance(1)
        self.assertIsNone(self.store.session_identity(short))
        self.assertIsNotNone(self.store.session_identity(long))

    def test_absolute_limit_with_keep_me_signed_in(self):
        token = self.signin()
        for _ in range(3):                           # used every 29 days: never idle
            self.clock.advance(29 * 86400)
            self.assertIsNotNone(self.store.session_identity(token))
        self.clock.advance(3 * 86400)                # day 90 exactly
        self.assertIsNotNone(self.store.session_identity(token))
        self.clock.advance(1)
        self.assertIsNone(self.store.session_identity(token))

    def test_absolute_limit_without_keep_me_signed_in(self):
        token = self.signin(remember=False)
        for _ in range(2):                           # hour 10, hour 20
            self.clock.advance(10 * 3600)
            self.assertIsNotNone(self.store.session_identity(token))
        self.clock.advance(4 * 3600 + 1)             # 24 h + 1 s after sign-in, idle for 4 h
        self.assertIsNone(self.store.session_identity(token))

    def test_last_seen_is_written_at_most_once_per_5_minutes_and_on_flush(self):
        token = self.signin()
        key = sha(token)

        def on_disk():
            return self.disk("sessions.json")[key]["last_seen"]

        def in_memory():
            return self.store.list_sessions("alice")[0]["last_seen"]

        self.clock.advance(60)
        self.assertIsNotNone(self.store.session_identity(token))
        self.assertEqual((on_disk(), in_memory()), (T0, T0 + 60))
        self.clock.advance(239)                      # 299 s since the last write
        self.assertIsNotNone(self.store.session_identity(token))
        self.assertEqual((on_disk(), in_memory()), (T0, T0 + 299))
        self.clock.advance(1)                        # 300 s: due
        self.assertIsNotNone(self.store.session_identity(token))
        self.assertEqual((on_disk(), in_memory()), (T0 + 300, T0 + 300))
        self.clock.advance(120)
        self.assertIsNotNone(self.store.session_identity(token))
        self.assertEqual((on_disk(), in_memory()), (T0 + 300, T0 + 420))
        self.store.flush()
        self.assertEqual(on_disk(), T0 + 420)
        before = os.stat(self.path("sessions.json")).st_mtime_ns
        self.store.flush()                           # nothing pending: no write
        self.assertEqual(os.stat(self.path("sessions.json")).st_mtime_ns, before)

    def test_unwritten_last_seen_survives_another_instances_write(self):
        token = self.signin()
        other = self.other()
        self.clock.advance(100)
        self.assertIsNotNone(self.store.session_identity(token))   # last_seen only in memory
        other_token = self.signin("bob", store=other)              # rewrites sessions.json
        self.clock.advance(1)
        self.assertIsNotNone(self.store.session_identity(other_token))
        self.assertEqual(self.disk("sessions.json")[sha(token)]["last_seen"], T0)
        self.assertEqual(self.store.list_sessions("alice")[0]["last_seen"], T0 + 100)
        self.store.flush()
        self.assertEqual(self.disk("sessions.json")[sha(token)]["last_seen"], T0 + 100)

    def test_a_pending_last_seen_does_not_resurrect_a_revoked_session(self):
        token = self.signin()
        other = self.other()
        self.clock.advance(100)
        self.assertIsNotNone(self.store.session_identity(token))
        other.logout(token)
        self.store.flush()                           # before this instance noticed the logout
        self.assertNotIn(sha(token), self.disk("sessions.json"))
        self.assertIsNone(self.store.session_identity(token))

    def test_dead_sessions_are_pruned_on_write(self):
        expired = self.signin(remember=False)
        revoked = self.signin("bob")
        self.clock.advance(sasa_auth.SHORT_IDLE_SECONDS + 1)
        self.store.set_disabled("bob", True)
        self.assertEqual(set(self.disk("sessions.json")), {sha(expired), sha(revoked)})
        fresh = self.signin()                        # any write of sessions.json prunes
        self.assertEqual(list(self.disk("sessions.json")), [sha(fresh)])

    def test_dead_sessions_are_pruned_on_load(self):
        expired = self.signin(remember=False)
        kept = self.signin()
        self.clock.advance(sasa_auth.SHORT_IDLE_SECONDS + 1)
        self.assertIn(sha(expired), self.disk("sessions.json"))
        loaded = self.other()
        self.assertEqual(list(loaded._sessions.items), [sha(kept)])
        self.assertEqual(loaded.list_users()[0]["sessions"], 1)

    def test_logout_revokes_one_session(self):
        first, second = self.signin(), self.signin()
        self.store.logout(first)
        self.assertIsNone(self.store.session_identity(first))
        self.assertIsNotNone(self.store.session_identity(second))
        self.assertEqual(list(self.disk("sessions.json")), [sha(second)])
        self.assertEqual(self.disk("users.json")[self.uid]["session_gen"], 1)
        for nothing in ("no such token", "", None):
            self.store.logout(nothing)               # ignored
        self.assertIsNotNone(self.store.session_identity(second))

    def test_logout_all_revokes_every_session_of_that_user_only(self):
        first, second, bobs = self.signin(), self.signin(), self.signin("bob")
        self.store.logout_all("alice")
        self.assertIsNone(self.store.session_identity(first))
        self.assertIsNone(self.store.session_identity(second))
        self.assertIsNotNone(self.store.session_identity(bobs))
        self.assertEqual(list(self.disk("sessions.json")), [sha(bobs)])
        self.assertIsNotNone(self.store.session_identity(self.signin()))

    def test_list_sessions_has_no_token_material(self):
        first = self.signin(user_agent="First")
        self.clock.advance(5)
        second = self.signin(user_agent="Second", remember=False)
        rows = self.store.list_sessions("ALICE")
        self.assertEqual(rows, [
            {"created": T0, "last_seen": T0, "remember": True, "user_agent": "First"},
            {"created": T0 + 5, "last_seen": T0 + 5, "remember": False, "user_agent": "Second"}])
        dumped = json.dumps(rows)
        for secret in (first, second, sha(first), sha(second)):
            self.assertNotIn(secret, dumped)
        self.assertEqual(self.store.list_sessions("bob"), [])


class RevocationTests(StoreCase):
    def setUp(self):
        super().setUp()
        self.uid = self.add("alice", "admin")["id"]
        self.add("bob", "admin")

    def gen(self):
        return self.disk("users.json")[self.uid]["session_gen"]

    def test_session_gen_is_an_integer_bumped_by_each_revoking_change(self):
        self.assertEqual(self.gen(), 1)
        self.store.logout_all("alice")
        self.assertEqual(self.gen(), 2)
        self.store.set_password("alice", PW2)
        self.assertEqual(self.gen(), 3)
        self.store.set_disabled("alice", True)
        self.assertEqual(self.gen(), 4)
        self.store.set_disabled("alice", False)      # enabling revokes nothing
        self.store.set_role("alice", "user")
        self.assertEqual(self.gen(), 4)
        self.assertIs(type(self.gen()), int)

    def test_set_password_kills_other_sessions_and_keeps_the_named_one(self):
        mine, other = self.signin(), self.signin()
        keep = self.store.session_identity(mine).session_hash
        self.store.set_password("alice", PW2, keep_session_hash=keep)
        self.assertIsNotNone(self.store.session_identity(mine))
        self.assertIsNone(self.store.session_identity(other))
        self.assertEqual(self.disk("sessions.json")[keep]["gen"], 2)     # re-stamped
        self.assertEqual(list(self.disk("sessions.json")), [keep])
        device = self.devices["alice"]
        self.assertEqual(self.store.login("alice", PW, device_token=device)[3], "invalid")
        self.assertTrue(self.store.login("alice", PW2, device_token=device)[0])

    def test_set_password_without_a_kept_session_kills_them_all(self):
        mine = self.signin()
        self.store.set_password("alice", PW2)
        self.assertIsNone(self.store.session_identity(mine))

    def test_keep_session_hash_never_stamps_another_users_or_a_dead_session(self):
        bobs = self.signin("bob")
        revoked = self.signin()
        self.store.logout_all("alice")
        self.store.set_password("alice", PW2, keep_session_hash=sha(bobs))
        self.assertEqual(self.disk("sessions.json")[sha(bobs)]["gen"], 1)
        self.assertEqual(self.store.session_identity(bobs).username, "bob")
        self.store.set_password("alice", PW, keep_session_hash=sha(revoked))
        self.assertIsNone(self.store.session_identity(revoked))
        self.store.set_password("alice", PW2, keep_session_hash="not a hash")

    def test_revocation_works_across_instances_on_different_clocks(self):
        # The CLI (b) runs 10 hours behind the gateway (a): only the integer generation
        # carries the revocation, so the skew does not matter.
        behind = Clock(T0 - 36000)
        b = self.other(behind)
        first = self.signin()
        b.logout_all("alice")
        self.assertIsNotNone(self.store.session_identity(first))   # inside the reload window
        self.clock.advance(1)
        self.assertIsNone(self.store.session_identity(first))

        second = self.signin()
        b.set_password("alice", PW2)
        self.clock.advance(1)
        self.assertIsNone(self.store.session_identity(second))

        third = self.signin(password=PW2)
        b.set_role("alice", "user")
        self.clock.advance(1)
        self.assertEqual(self.store.session_identity(third).role, "user")   # no new login
        b.set_disabled("alice", True)
        self.clock.advance(1)
        self.assertIsNone(self.store.session_identity(third))
        b.set_disabled("alice", False)
        self.clock.advance(1)
        self.assertIsNone(self.store.session_identity(third))

        fourth = self.signin(password=PW2)
        b.delete_user("alice")
        self.clock.advance(1)
        self.assertIsNone(self.store.session_identity(fourth))


# ------------------------------------------------------------------ write discipline

class WriteTests(StoreCase):
    def test_a_missing_file_is_an_empty_store(self):
        self.assertEqual(os.listdir(self.dir), [])
        self.assertFalse(self.store.has_users())
        self.assertEqual((self.store.list_users(), self.store.list_tokens()), ([], []))
        self.assertIsNone(self.store.session_identity("anything"))
        self.assertIsNone(self.store.token_identity("sasa_anything"))
        self.assertEqual(self.store.login("alice", PW), (False, None, None, "invalid"))
        self.add()
        os.unlink(self.path("users.json"))
        self.clock.advance(1)
        self.assertFalse(self.store.has_users())

    def test_another_instance_observes_a_mutation_within_its_reload_window(self):
        observer = self.other()
        self.add()
        self.assertFalse(observer.has_users())       # it looked at the disk this same second
        self.clock.advance(0.5)
        self.assertFalse(observer.has_users())
        self.clock.advance(0.5)                      # one second after its last look
        self.assertTrue(observer.has_users())
        self.assertEqual(observer.list_users(), self.store.list_users())
        token = self.signin()
        _token_id, raw = self.store.create_token("bot", "alice", ["GET /library.json"])
        self.assertIsNone(observer.session_identity(token))
        self.assertIsNone(observer.token_identity(raw))
        self.clock.advance(1)
        self.assertEqual(observer.session_identity(token).username, "alice")
        self.assertEqual(observer.token_identity(raw).username, "alice")

    def test_a_same_size_rewrite_is_noticed(self):
        # session_gen 1 -> 2 -> 3 ... leaves users.json the same size, and two writes can
        # land in one mtime tick: the inode is part of what is compared.
        uid = self.add("alice", "admin")["id"]
        observer = self.other()
        for generation in range(2, 8):
            size = os.path.getsize(self.path("users.json"))
            self.store.logout_all("alice")
            self.assertEqual(os.path.getsize(self.path("users.json")), size)
            self.clock.advance(1)
            self.assertTrue(observer.has_users())
            self.assertEqual(observer._users.items[uid]["session_gen"], generation)

    def test_a_mutation_rereads_the_file_and_never_writes_its_cache_back(self):
        stale = self.other()
        with mock.patch.object(stale, "_refresh"):   # this instance never looks by itself
            self.add("alice", "admin")
            stale.create_user("bob", PW)
            self.assertEqual(sorted(rec["username"] for rec in self.disk("users.json").values()),
                             ["alice", "bob"])
        late = self.other()
        with mock.patch.object(late, "_refresh"):
            first = self.signin("alice")
            second = self.signin("bob", store=late)
            self.assertEqual(set(self.disk("sessions.json")), {sha(first), sha(second)})
            self.store.create_token("one", "alice", ["GET /a"])
            late.create_token("two", "bob", ["GET /b"])
            self.assertEqual(sorted(rec["name"] for rec in self.disk("tokens.json").values()),
                             ["one", "two"])

    def test_write_is_temp_file_then_fsync_then_replace(self):
        events = []
        real_fsync, real_replace = os.fsync, os.replace

        def fsync(fd):
            events.append(("fsync", None, None))
            return real_fsync(fd)

        def replace(src, dst):
            events.append(("replace", src, dst))
            return real_replace(src, dst)

        with mock.patch.object(sasa_auth.os, "fsync", fsync), \
                mock.patch.object(sasa_auth.os, "replace", replace):
            self.add()
        self.assertEqual([event[0] for event in events], ["fsync", "replace"])
        _name, src, dst = events[1]
        self.assertEqual(dst, self.path("users.json"))
        self.assertEqual(os.path.dirname(src), self.dir)
        self.assertTrue(os.path.basename(src).startswith("users.json.tmp."))
        self.assertEqual(sorted(os.listdir(self.dir)), [".lock", "auth.log", "users.json"])

    def test_replace_is_retried_5_times_50_ms_apart_on_permission_error(self):
        real_replace = os.replace
        calls = []

        def busy_then_free(src, dst):
            calls.append(dst)
            if len(calls) <= 5:
                raise PermissionError(13, "file in use")
            return real_replace(src, dst)

        with mock.patch.object(sasa_auth.os, "replace", busy_then_free), \
                mock.patch.object(sasa_auth, "_sleep") as nap:
            self.add()
        self.assertEqual(len(calls), 6)
        self.assertEqual(nap.call_args_list, [mock.call(0.05)] * 5)
        self.assertTrue(self.store.has_users())

    def test_a_replace_that_never_succeeds_fails_cleanly(self):
        self.add()
        before = self.text("users.json")
        with mock.patch.object(sasa_auth.os, "replace", side_effect=PermissionError(13, "busy")), \
                mock.patch.object(sasa_auth, "_sleep"):
            self.assertEqual(self.code(self.store.create_user, "bob", PW), "store_unreadable")
            self.assertEqual(self.store.login("alice", PW), (False, None, None, "invalid"))
        self.assertEqual(self.text("users.json"), before)
        self.assertEqual([name for name in os.listdir(self.dir) if ".tmp." in name], [])
        self.assertEqual([row["username"] for row in self.store.list_users()], ["alice"])
        self.assertIn("store_write_failed", self.text("auth.log"))

    def failing(self, name):
        """Every write of one store file fails (a full disk, a file held open on Windows)."""
        real = self.store._replace

        def replace(path, payload):
            if os.path.basename(path) == name:
                raise PermissionError(13, "no space left")
            return real(path, payload)

        return mock.patch.object(self.store, "_replace", replace)

    def test_a_password_change_that_landed_is_not_reported_as_failed(self):
        # users.json is written first; once it has landed the change has taken effect, so
        # a failed sessions.json write afterwards must not be reported as a failure.
        self.add()
        mine = self.signin()
        keep = self.store.session_identity(mine).session_hash
        with self.failing("sessions.json"):
            self.store.set_password("alice", PW2, keep_session_hash=keep)
        fresh = self.other()
        self.assertEqual(fresh.check_password("alice", PW2), "ok")
        self.assertEqual(fresh.check_password("alice", PW), "invalid")
        self.assertIn("store_write_failed - sessions.json", self.text("auth.log"))

    def test_logout_all_that_landed_is_not_reported_as_failed(self):
        self.add()
        token = self.signin()
        with self.failing("sessions.json"):
            self.store.logout_all("alice")
        self.assertIsNone(self.store.session_identity(token))   # the gen bump revoked it

    def test_a_deletion_that_landed_is_not_reported_as_failed(self):
        self.add("alice", "admin")
        self.add("bob", "admin")
        self.signin("bob")
        kept, _ = self.store.create_token("one", "alice", ["GET /a"])
        self.store.create_token("two", "bob", ["GET /b"])
        with self.failing("sessions.json"):
            self.store.delete_user("bob")
        self.assertEqual([row["username"] for row in self.other().list_users()], ["alice"])
        self.assertEqual(list(self.disk("tokens.json")), [kept])   # still attempted

    @unittest.skipUnless(os.name == "posix", "POSIX file modes")
    def test_files_are_chmod_0600_on_posix(self):
        self.add()
        self.signin()
        self.store.create_token("bot", "alice", ["GET /x"])
        for name in ("users.json", "sessions.json", "tokens.json", "auth.log", ".lock"):
            self.assertEqual(stat.S_IMODE(os.stat(self.path(name)).st_mode), 0o600, name)

    def test_a_failed_chmod_logs_once_and_continues(self):
        with mock.patch.object(sasa_auth, "_POSIX", True), \
                mock.patch.object(sasa_auth.os, "chmod", side_effect=OSError("not here")):
            self.add("alice", "admin")
            self.add("bob", "user")
        self.assertEqual(len(self.store.list_users()), 2)
        self.assertEqual(self.text("auth.log").count("chmod_failed"), 1)

    def test_an_unsupported_lock_logs_once_and_continues(self):
        with mock.patch.object(sasa_auth, "_os_lock", side_effect=OSError("no locks here")):
            self.add("alice", "admin")
            self.add("bob", "user")
            self.signin()
        self.assertEqual(len(self.store.list_users()), 2)
        self.assertEqual(self.text("auth.log").count("lock_unsupported"), 1)

    def test_the_lock_file_excludes_another_instance(self):
        other = self.other()
        self.add()
        self.assertTrue(os.path.exists(self.path(".lock")))
        with self.store._file_lock():                # a mutation in progress elsewhere
            with mock.patch.object(sasa_auth, "_LOCK_TIMEOUT", 0):
                self.assertEqual(self.code(other.create_user, "bob", PW), "store_unreadable")
        other.create_user("bob", PW)                 # released: goes through
        self.assertEqual(len(other.list_users()), 2)

    def test_the_lock_is_waited_for(self):
        other = self.other()
        self.add()
        naps = []
        manager = self.store._file_lock()

        def nap(seconds):
            naps.append(seconds)
            if len(naps) == 3:                       # the holder finishes while we wait
                manager.__exit__(None, None, None)

        manager.__enter__()
        with mock.patch.object(sasa_auth, "_sleep", nap):
            other.create_user("bob", PW)
        self.assertEqual(naps, [sasa_auth._LOCK_POLL] * 3)
        self.assertEqual(len(other.list_users()), 2)

    def test_store_files_carry_the_app_id(self):
        self.add()
        header = json.loads(self.text("users.json"))
        self.assertEqual((header["app"], header["version"]), ("sasayaki", 1))


class UnreadableTests(StoreCase):
    def corrupt(self, name, content="{ this is not json"):
        Path(self.path(name)).write_text(content, encoding="utf-8")
        self.clock.advance(1)

    def test_unparsable_users_json_keeps_the_last_good_copy_and_blocks_changes(self):
        self.add("alice", "admin")
        self.add("bob", "user")
        token = self.signin()
        token_id, raw = self.store.create_token("bot", "alice", ["GET /library.json"])
        good = Path(self.path("users.json")).read_bytes()
        self.corrupt("users.json")
        garbage = Path(self.path("users.json")).read_bytes()
        # identity checks carry on from the last good copy
        self.assertEqual(self.store.session_identity(token).username, "alice")
        self.assertEqual(self.store.token_identity(raw).username, "alice")
        self.assertTrue(self.store.has_users())
        self.assertEqual(len(self.store.list_users()), 2)
        # login is refused, with or without a known device, and still runs its hash
        with mock.patch.object(sasa_auth, "_derive", wraps=sasa_auth._derive) as kdf:
            self.assertEqual(self.store.login("alice", PW), (False, None, None, "invalid"))
            self.assertEqual(self.store.login("alice", PW, device_token=self.devices["alice"]),
                             (False, None, None, "invalid"))
            self.assertEqual(kdf.call_count, 2)
        self.assertEqual(self.store.check_password("alice", PW), "invalid")
        # every mutation of the accounts raises and writes nothing
        for call in ((self.store.create_user, "carol", PW),
                     (self.store.set_password, "alice", PW2),
                     (self.store.set_role, "bob", "admin"),
                     (self.store.set_disabled, "bob", True),
                     (self.store.delete_user, "bob"),
                     (self.store.logout_all, "alice"),
                     (self.store.create_token, "t", "alice", ["GET /x"])):
            self.assertEqual(self.code(*call), "store_unreadable", call[0].__name__)
        self.assertEqual(Path(self.path("users.json")).read_bytes(), garbage)
        self.assertEqual(list(self.disk("tokens.json")), [token_id])
        self.store.logout(token)                     # sessions.json only: still possible
        self.assertIsNone(self.store.session_identity(token))
        log = self.text("auth.log")
        self.assertEqual(log.count("store_unreadable"), 1)
        # ... until it parses again
        Path(self.path("users.json")).write_bytes(good)
        self.clock.advance(1)
        self.assertTrue(self.store.login("alice", PW, device_token=self.devices["alice"])[0])
        self.store.create_user("carol", PW)
        self.assertIn("store_recovered - users.json", self.text("auth.log"))

    def test_wrong_shape_json_counts_as_unparsable(self):
        self.add()
        record = list(self.disk("users.json").values())[0]
        broken = dict(record, session_gen="1")
        shapes = ("[]", "null", "{}", '{"app": "sasayaki", "version": 1, "users": []}',
                  json.dumps({"app": "other", "version": 1, "users": {record["id"]: record}}),
                  json.dumps({"app": "sasayaki", "version": 1, "users": {record["id"]: broken}}),
                  json.dumps({"app": "sasayaki", "version": 1, "users": {"wrong-key": record}}),
                  "")
        for content in shapes:
            self.corrupt("users.json", content)
            self.assertEqual(self.code(self.store.create_user, "bob", PW), "store_unreadable",
                             content)
            self.assertEqual(self.store.login("alice", PW)[3], "invalid")
            self.clock.advance(20)                   # keep the per-username bucket out of this
        self.assertEqual(len(self.store.list_users()), 1)

    def test_a_store_started_on_an_unparsable_users_json(self):
        Path(self.path("users.json")).write_text("{ nope", encoding="utf-8")
        store = self.other()
        self.assertTrue(store.has_users())           # broken is not "no accounts yet"
        self.assertEqual(store.list_users(), [])
        self.assertEqual(store.login("alice", PW), (False, None, None, "invalid"))
        self.assertEqual(self.code(store.create_user, "alice", PW), "store_unreadable")
        self.assertEqual(self.text("users.json"), "{ nope")

    def test_unparsable_tokens_json(self):
        self.add()
        token_id, raw = self.store.create_token("bot", "alice", ["GET /library.json"])
        self.corrupt("tokens.json")
        self.assertEqual(self.store.token_identity(raw).token_id, token_id)     # last good copy
        self.assertEqual(self.code(self.store.create_token, "t", "alice", ["GET /x"]),
                         "store_unreadable")
        self.assertEqual(self.code(self.store.revoke_token, token_id), "store_unreadable")
        self.add("bob", "admin")
        self.assertEqual(self.code(self.store.delete_user, "bob"), "store_unreadable")
        self.assertEqual(len(self.store.list_users()), 2)        # nothing was half-deleted
        self.assertEqual(self.text("tokens.json"), "{ this is not json")
        self.assertTrue(self.store.login("alice", PW)[0])        # accounts are unaffected

    def test_unparsable_sessions_json_starts_again_instead_of_blocking_sign_in(self):
        self.add()
        old = self.signin()
        self.corrupt("sessions.json")
        self.assertIsNotNone(self.store.session_identity(old))   # last good copy, for now
        new = self.signin()
        self.assertEqual(list(self.disk("sessions.json")), [sha(new)])
        self.assertIsNone(self.store.session_identity(old))
        self.assertIn("store_reset - sessions.json", self.text("auth.log"))


# -------------------------------------------------------------------------- throttle

class ThrottleTests(StoreCase):
    def setUp(self):
        super().setUp()
        self.add("alice", "admin")

    def attempt(self, username="alice", password=WRONG, **kwargs):
        return self.store.login(username, password, **kwargs)[3]

    def drain_global(self):
        for index in range(30):
            self.attempt("user%02d" % index)
        self.assertEqual(self.attempt("someone-new"), "throttled")

    def test_per_username_bucket_burst_5_refill_1_per_10_s(self):
        for _ in range(5):
            self.assertEqual(self.attempt(), "invalid")
        self.assertEqual(self.store.login("alice", PW), (False, None, None, "throttled"))
        self.clock.advance(9)
        self.assertEqual(self.attempt(password=PW), "throttled")
        self.clock.advance(1)                        # 10 s: one token
        self.assertEqual(self.attempt(), "invalid")
        self.assertEqual(self.attempt(password=PW), "throttled")
        self.clock.advance(30)                       # three tokens
        for _ in range(3):
            self.assertEqual(self.attempt(), "invalid")
        self.assertEqual(self.attempt(), "throttled")
        self.clock.advance(3600)                     # refills to the burst, not beyond
        for _ in range(5):
            self.assertEqual(self.attempt(), "invalid")
        self.assertEqual(self.attempt(), "throttled")
        self.assertEqual(self.attempt("bob"), "invalid")         # another name is unaffected

    def test_a_successful_attempt_draws_from_the_bucket_too(self):
        for _ in range(5):
            self.assertEqual(self.attempt(password=PW), "ok")
        self.assertEqual(self.attempt(password=PW), "throttled")

    def test_a_throttled_attempt_runs_no_hash(self):
        for _ in range(5):
            self.attempt()
        with mock.patch.object(sasa_auth, "_derive", wraps=sasa_auth._derive) as kdf:
            self.assertEqual(self.attempt(password=PW), "throttled")
            self.assertEqual(self.store.check_password("alice", PW), "throttled")
            self.assertEqual(kdf.call_count, 0)
        self.assertEqual(self.text("sessions.json"), "")

    def test_keys_use_the_canonical_username(self):
        for name in ("alice", " ALICE ", "Alice", "aLICE", "alice "):
            self.assertEqual(self.attempt(name), "invalid")
        self.assertEqual(self.attempt("ALICE"), "throttled")

    def test_names_that_fail_username_re_share_one_bucket(self):
        for name in ("Not A Name!", "", "x" * 40, "caf\u00e9", None):
            self.assertEqual(self.attempt(name), "invalid")
        self.assertEqual(self.attempt("another bad one"), "throttled")
        self.assertEqual(self.attempt(12345), "throttled")
        self.assertEqual(self.attempt("alice"), "invalid")       # real names are unaffected
        self.assertEqual(self.attempt("validname"), "invalid")

    def test_global_bucket_burst_30_refill_1_per_2_s(self):
        for index in range(30):
            self.assertEqual(self.attempt("user%02d" % index), "invalid")
        self.assertEqual(self.attempt("user-fresh"), "throttled")
        self.assertEqual(self.attempt(password=PW), "throttled")
        self.clock.advance(1)
        self.assertEqual(self.attempt("user-fresh"), "throttled")
        self.clock.advance(1)                        # 2 s: one token
        self.assertEqual(self.attempt("user-fresh"), "invalid")
        self.assertEqual(self.attempt("user-fresh"), "throttled")
        self.clock.advance(3600)
        for index in range(30):
            self.assertEqual(self.attempt("again%02d" % index), "invalid")
        self.assertEqual(self.attempt("again-fresh"), "throttled")

    def test_a_global_refusal_does_not_drain_the_username_bucket(self):
        self.drain_global()
        for _ in range(10):
            self.assertEqual(self.attempt(), "throttled")
        self.clock.advance(10)                       # global: 5 tokens; alice's is still full
        for _ in range(5):
            self.assertEqual(self.attempt(), "invalid")

    def test_success_mints_a_device_token_unless_a_valid_one_was_presented(self):
        ok, _token, device, _reason = self.store.login("alice", PW)
        self.assertTrue(ok)
        self.assertRegex(device, r"^[A-Za-z0-9_-]{32}$")
        uid = self.store.list_users()[0]["id"]
        self.assertEqual(self.disk("users.json")[uid]["devices"], [sha(device)])
        ok, _token, again, _reason = self.store.login("alice", PW, device_token=device)
        self.assertTrue(ok)
        self.assertIsNone(again)                     # already has one: nothing new to set
        self.assertEqual(self.disk("users.json")[uid]["devices"], [sha(device)])
        ok, _token, replaced, _reason = self.store.login("alice", PW, device_token="made-up")
        self.assertTrue(ok)
        self.assertIsNotNone(replaced)
        self.assertEqual(self.disk("users.json")[uid]["devices"], [sha(device), sha(replaced)])
        self.assertEqual(self.store.login("alice", WRONG, device_token="x")[2], None)

    def test_other_clients_failures_cannot_lock_out_a_known_device(self):
        _ok, _token, device, _reason = self.store.login("alice", PW)
        for _ in range(4):
            self.assertEqual(self.attempt(), "invalid")
        self.assertEqual(self.attempt(password=PW), "throttled")         # username bucket empty
        self.drain_global()                                              # and the global one
        self.assertEqual(self.attempt(password=PW, device_token="guess"), "throttled")
        ok, token, minted, reason = self.store.login("alice", PW, device_token=device)
        self.assertEqual((ok, minted, reason), (True, None, "ok"))
        self.assertEqual(self.store.session_identity(token).username, "alice")
        self.assertEqual(self.store.check_password("alice", PW, device_token=device), "ok")
        self.assertEqual(self.store.check_password("alice", PW), "throttled")

    def test_a_device_falls_back_to_the_shared_bucket_after_5_failures_in_5_min(self):
        _ok, _token, device, _reason = self.store.login("alice", PW)
        for _ in range(4):
            self.attempt()
        self.assertEqual(self.attempt(password=PW), "throttled")         # shared bucket is empty
        for _ in range(5):
            self.assertEqual(self.attempt(device_token=device), "invalid")
        # the sixth is on the shared bucket again - which is empty
        self.assertEqual(self.attempt(password=PW, device_token=device), "throttled")
        self.clock.advance(299)
        for _ in range(5):                           # the shared bucket has refilled; use it up
            self.attempt()
        self.assertEqual(self.attempt(password=PW, device_token=device), "throttled")
        self.clock.advance(1)                        # 5 minutes: the device counts again
        self.assertEqual(self.attempt(password=PW, device_token=device), "ok")

    def test_device_failures_older_than_5_min_do_not_count(self):
        _ok, _token, device, _reason = self.store.login("alice", PW)
        for _ in range(4):
            self.assertEqual(self.attempt(device_token=device), "invalid")
        self.clock.advance(300)
        for _ in range(4):
            self.assertEqual(self.attempt(device_token=device), "invalid")
        for _ in range(5):
            self.attempt()
        self.assertEqual(self.attempt(password=PW), "throttled")
        self.assertEqual(self.attempt(password=PW, device_token=device), "ok")

    def test_a_success_resets_the_device_counter(self):
        _ok, _token, device, _reason = self.store.login("alice", PW)
        for _ in range(2):
            for _ in range(4):
                self.assertEqual(self.attempt(device_token=device), "invalid")
            self.assertEqual(self.attempt(password=PW, device_token=device), "ok")
        for _ in range(4):
            self.assertEqual(self.attempt(device_token=device), "invalid")
        for _ in range(4):
            self.attempt()
        self.assertEqual(self.attempt(password=PW), "throttled")
        self.assertEqual(self.attempt(password=PW, device_token=device), "ok")

    def test_a_device_of_another_user_is_not_a_known_device(self):
        self.add("bob", "user")
        _ok, _token, bobs_device, _reason = self.store.login("bob", PW)
        for _ in range(5):
            self.attempt()
        self.assertEqual(self.attempt(password=PW, device_token=bobs_device), "throttled")

    def race(self, call, attempts=60):
        """attempts threads, released together, each make one wrong-password attempt with
        alice's known device. A gate in _derive (outside the 2-slot semaphore) holds every
        attempt that reached its hash until all the others have been through the throttle,
        so nothing depends on thread timing. -> (hashes run, the reasons returned)."""
        _ok, _token, device, _reason = self.store.login("alice", PW)
        real = sasa_auth._derive
        gate = threading.Event()
        guard = threading.Lock()
        state = {"hashes": 0, "done": 0}
        reasons = []

        def gated(*args, **kwargs):
            with guard:
                state["hashes"] += 1
            gate.wait(30)
            return real(*args, **kwargs)

        def one(barrier):
            barrier.wait(30)
            reason = call(device)
            with guard:
                reasons.append(reason)
                state["done"] += 1

        barrier = threading.Barrier(attempts)
        with mock.patch.object(sasa_auth, "_derive", gated):
            threads = [threading.Thread(target=one, args=(barrier,)) for _ in range(attempts)]
            for thread in threads:
                thread.start()
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                with guard:
                    if state["hashes"] + state["done"] >= attempts:
                        break
                time.sleep(0.01)
            gate.set()
            for thread in threads:
                thread.join(30)
        self.assertEqual(len(reasons), attempts)
        return state["hashes"], reasons

    def test_concurrent_attempts_with_a_known_device_cannot_skip_the_throttle(self):
        # Five on the device's own counter, then the shared bucket - which the sign-in that
        # minted the device already drew one from. Every other attempt: throttled, no hash.
        hashes, reasons = self.race(
            lambda device: self.store.login("alice", WRONG, device_token=device)[3])
        self.assertEqual(hashes, sasa_auth._DEVICE_FAILS + sasa_auth._USER_BURST - 1)
        self.assertEqual(reasons.count("invalid"), hashes)
        self.assertEqual(reasons.count("throttled"), 60 - hashes)

    def test_concurrent_password_checks_with_a_known_device_cannot_skip_the_throttle(self):
        hashes, reasons = self.race(
            lambda device: self.store.check_password("alice", WRONG, device_token=device))
        self.assertEqual(hashes, sasa_auth._DEVICE_FAILS + sasa_auth._USER_BURST - 1)
        self.assertEqual(reasons.count("throttled"), 60 - hashes)

    def test_check_password_verifies_without_creating_a_session(self):
        self.assertEqual(self.store.check_password("alice", PW), "ok")
        self.assertEqual(self.store.check_password(" ALICE ", WRONG), "invalid")
        self.assertEqual(self.store.check_password("nobody", PW), "invalid")
        self.assertEqual(self.text("sessions.json"), "")
        uid = self.store.list_users()[0]["id"]
        self.assertEqual(self.disk("users.json")[uid]["devices"], [])
        for _ in range(3):
            self.assertEqual(self.store.check_password("alice", WRONG), "invalid")
        self.assertEqual(self.store.check_password("alice", PW), "throttled")      # same bucket


# ---------------------------------------------------------------------------- tokens

class TokenTests(StoreCase):
    def setUp(self):
        super().setUp()
        self.uid = self.add("alice", "admin")["id"]
        self.add("bob", "user")

    def test_token_is_shown_once_and_stored_as_sha256(self):
        token_id, raw = self.store.create_token("nas push", "Alice",
                                                ["POST /worker/", "GET,HEAD /Library.json"])
        self.assertRegex(raw, r"^sasa_[A-Za-z0-9_-]{43}$")        # 'sasa_' + token_urlsafe(32)
        record = self.disk("tokens.json")[token_id]
        self.assertEqual(record, {"id": token_id, "name": "nas push", "owner": self.uid,
                                  "scopes": ["POST /worker/", "GET,HEAD /library.json"],
                                  "created": T0, "last_used": None, "hash": sha(raw)})
        for name in ("tokens.json", "users.json", "auth.log"):
            self.assertNotIn(raw, self.text(name))
            self.assertNotIn(raw[5:], self.text(name))

    def test_identity_of_a_token(self):
        token_id, raw = self.store.create_token("bot", "bob", ["GET /library.json"])
        identity = self.store.token_identity(raw)
        self.assertEqual(identity, sasa_auth.Identity(
            uid=self.store.list_users()[1]["id"], username="bob", role="user", kind="token",
            token_id=token_id, scopes=("GET /library.json",)))
        self.assertIsNone(identity.session_hash)
        self.store.set_role("bob", "admin")                       # role is the owner's CURRENT one
        self.assertEqual(self.store.token_identity(raw).role, "admin")
        for bad in ("", None, 5, raw + "x", raw[5:], "sasa_", "sasa_" + "x" * 43, sha(raw)):
            self.assertIsNone(self.store.token_identity(bad))

    def test_sessions_and_tokens_are_not_interchangeable(self):
        session = self.signin()
        _token_id, raw = self.store.create_token("bot", "alice", ["GET /x"])
        self.assertIsNone(self.store.token_identity(session))
        self.assertIsNone(self.store.session_identity(raw))

    def test_none_when_the_owner_is_disabled(self):
        _token_id, raw = self.store.create_token("bot", "bob", ["GET /x"])
        self.store.set_disabled("bob", True)
        self.assertIsNone(self.store.token_identity(raw))
        self.store.set_disabled("bob", False)
        self.assertIsNotNone(self.store.token_identity(raw))

    def test_none_when_the_owner_is_missing(self):
        token_id, raw = self.store.create_token("bot", "bob", ["GET /x"])
        tokens = json.loads(self.text("tokens.json"))
        tokens["tokens"][token_id]["owner"] = "0000000000000000"
        Path(self.path("tokens.json")).write_text(json.dumps(tokens), encoding="utf-8")
        self.clock.advance(1)
        self.assertIsNone(self.store.token_identity(raw))
        self.assertEqual(self.store.list_tokens()[0]["owner"], None)

    def test_bad_scopes(self):
        for scopes in (["*"], ["* /x"], ["GET *"], ["GET"], ["get /x"], ["GET /a/../b"],
                       ["GET /a//b"], ["GET /a?x=1"], ["GET  /x"], ["GET x"], ["GET,/x"],
                       ["GET, POST /x"], ["GET /x", "nonsense"], [5], [], None, "GET /x",
                       [" GET /x"], ["GET /%2e%2e/x"], ["GET /a\\b"], ["GET /x "]):
            self.assertEqual(self.code(self.store.create_token, "t", "alice", scopes),
                             "bad_scope", scopes)
        self.assertEqual(self.store.list_tokens(), [])
        self.assertEqual(self.text("tokens.json"), "")

    def test_list_and_revoke(self):
        first, raw_first = self.store.create_token("first", "alice", ["GET /a"])
        self.clock.advance(5)
        second, raw_second = self.store.create_token("second", "bob", ["POST /b/", "GET /c"])
        rows = self.store.list_tokens()
        self.assertEqual(rows, [
            {"id": first, "name": "first", "owner": "alice", "owner_id": self.uid,
             "scopes": ["GET /a"], "created": T0, "last_used": None},
            {"id": second, "name": "second", "owner": "bob", "owner_id": rows[1]["owner_id"],
             "scopes": ["POST /b/", "GET /c"], "created": T0 + 5, "last_used": None}])
        dumped = json.dumps(rows)
        for secret in (raw_first, raw_second, sha(raw_first), sha(raw_second)):
            self.assertNotIn(secret, dumped)
        self.assertTrue(self.store.revoke_token(first))
        self.assertFalse(self.store.revoke_token(first))
        self.assertFalse(self.store.revoke_token("nope"))
        self.assertFalse(self.store.revoke_token(None))
        self.assertIsNone(self.store.token_identity(raw_first))
        self.assertIsNotNone(self.store.token_identity(raw_second))
        self.assertEqual([row["id"] for row in self.store.list_tokens()], [second])

    def test_last_used_is_tracked_and_written_sparingly(self):
        token_id, raw = self.store.create_token("bot", "alice", ["GET /x"])

        def on_disk():
            return self.disk("tokens.json")[token_id]["last_used"]

        self.clock.advance(10)
        self.assertIsNotNone(self.store.token_identity(raw))
        self.assertEqual(on_disk(), T0 + 10)                      # first use is written
        self.clock.advance(100)
        self.assertIsNotNone(self.store.token_identity(raw))
        self.assertEqual(on_disk(), T0 + 10)
        self.assertEqual(self.store.list_tokens()[0]["last_used"], T0 + 110)
        self.store.flush()
        self.assertEqual(on_disk(), T0 + 110)
        self.clock.advance(300)
        self.assertIsNotNone(self.store.token_identity(raw))
        self.assertEqual(on_disk(), T0 + 410)


# ------------------------------------------------------------------- pure functions

class ScopeTests(unittest.TestCase):
    def test_exact_scope_matches_only_the_equal_path(self):
        scopes = ["GET /library.json"]
        self.assertTrue(sasa_auth.scope_allows(scopes, "GET", "/library.json"))
        for path in ("/library.json/x", "/library.jsonx", "/library", "/", "/library.json/"):
            self.assertFalse(sasa_auth.scope_allows(scopes, "GET", path), path)
        self.assertFalse(sasa_auth.scope_allows(scopes, "POST", "/library.json"))
        self.assertFalse(sasa_auth.scope_allows(scopes, "HEAD", "/library.json"))

    def test_trailing_slash_scope_is_a_prefix(self):
        scopes = ["POST /worker/"]
        for path in ("/worker/register", "/worker/deregister", "/worker/", "/worker/a/b"):
            self.assertTrue(sasa_auth.scope_allows(scopes, "POST", path), path)
        for path in ("/worker", "/workerx", "/workers.json", "/", "/ai-chat/ask", "/x/worker/"):
            self.assertFalse(sasa_auth.scope_allows(scopes, "POST", path), path)
        self.assertFalse(sasa_auth.scope_allows(scopes, "GET", "/worker/register"))

    def test_methods_are_a_case_sensitive_list(self):
        scopes = ["GET,HEAD /audio", "POST /listen"]
        self.assertTrue(sasa_auth.scope_allows(scopes, "GET", "/audio"))
        self.assertTrue(sasa_auth.scope_allows(scopes, "HEAD", "/audio"))
        self.assertTrue(sasa_auth.scope_allows(scopes, "POST", "/listen"))
        self.assertFalse(sasa_auth.scope_allows(scopes, "POST", "/audio"))
        self.assertFalse(sasa_auth.scope_allows(scopes, "get", "/audio"))
        self.assertFalse(sasa_auth.scope_allows(scopes, "GET,HEAD", "/audio"))
        self.assertFalse(sasa_auth.scope_allows(scopes, None, "/audio"))

    def test_paths_compare_lowercased(self):
        self.assertTrue(sasa_auth.scope_allows(["POST /worker/"], "POST", "/WORKER/Register"))
        self.assertTrue(sasa_auth.scope_allows(["GET /Library.json"], "GET", "/library.JSON"))

    def test_the_query_is_not_part_of_the_path(self):
        self.assertTrue(sasa_auth.scope_allows(["GET /audio"], "GET", "/audio?id=a/../b.mp3"))

    def test_non_canonical_paths_are_never_allowed(self):
        scopes = ["POST /worker/", "GET /"]
        for path in ("/worker/../ai-chat/ask", "/worker//x", "/worker/%2e%2e/x", "/worker/a\\b",
                     "/worker/./x", "worker/x", "", None, "/worker/x y"):
            self.assertFalse(sasa_auth.scope_allows(scopes, "POST", path), path)
            self.assertFalse(sasa_auth.scope_allows(scopes, "GET", path), path)

    def test_star_and_malformed_scopes_match_nothing(self):
        for scopes in (["*"], ["* /x"], ["GET *"], ["* *"], ["GET"], ["get /x"], [None], [],
                       None, "GET /x", ["GET /x/../"], ["GET /x?y"]):
            self.assertFalse(sasa_auth.scope_allows(scopes, "GET", "/x"), scopes)
            self.assertFalse(sasa_auth.scope_allows(scopes, "*", "/x"), scopes)

    def test_slash_alone_is_the_prefix_of_everything(self):
        self.assertTrue(sasa_auth.scope_allows(["GET,HEAD /"], "GET", "/library.json"))
        self.assertTrue(sasa_auth.scope_allows(["GET,HEAD /"], "HEAD", "/"))
        self.assertFalse(sasa_auth.scope_allows(["GET,HEAD /"], "POST", "/library.json"))


class HeaderHelperTests(unittest.TestCase):
    def test_parse_cookie_returns_every_value_of_a_repeated_name_in_order(self):
        header = "theme=dark; sasayaki_session=one; other=x; sasayaki_session=two"
        self.assertEqual(sasa_auth.parse_cookie(header, "sasayaki_session"), ["one", "two"])
        self.assertEqual(sasa_auth.parse_cookie(header, "theme"), ["dark"])
        self.assertEqual(sasa_auth.parse_cookie(header, "missing"), [])

    def test_parse_cookie_details(self):
        parse = sasa_auth.parse_cookie
        self.assertEqual(parse("sasayaki_session=a;sasayaki_session=b", "sasayaki_session"),
                         ["a", "b"])
        self.assertEqual(parse("  k = v  ;k=w", "k"), ["v", "w"])
        self.assertEqual(parse("xk=1; k_old=2; K=3; kk=4", "k"), [])       # exact, case-sensitive
        self.assertEqual(parse("k=a=b", "k"), ["a=b"])
        self.assertEqual(parse('k="quoted"', "k"), ["quoted"])
        self.assertEqual(parse("k=; k=real; k", "k"), ["real"])
        self.assertEqual(parse("", "k"), [])
        self.assertEqual(parse(None, "k"), [])
        self.assertEqual(parse("k=v", ""), [])

    def test_bearer_token_only_accepts_sasa_bearers(self):
        bearer = sasa_auth.bearer_token
        self.assertEqual(bearer("Bearer sasa_abc-DEF_123"), "sasa_abc-DEF_123")
        self.assertEqual(bearer("bearer sasa_x"), "sasa_x")       # the scheme is case-insensitive
        self.assertEqual(bearer("  Bearer   sasa_x  "), "sasa_x")
        for header in ("Bearer other_token", "Bearer sasa_", "Bearer sasa_a b", "Bearer sasa_a$",
                       "Bearer sasa_a=", "Basic sasa_x", "sasa_x", "Bearer", "", None, 5,
                       "Bearer sasa_x\n", "Bearer SASA_x", "Bearersasa_x", "Bearer sasa_x, y"):
            self.assertIsNone(bearer(header), header)

    def test_bearer_token_accepts_what_create_token_makes(self):
        with tempfile.TemporaryDirectory() as directory:
            store = AuthStore(directory, clock=Clock())
            store.create_user("alice", PW, "admin")
            _token_id, raw = store.create_token("bot", "alice", ["GET /x"])
            self.assertEqual(sasa_auth.bearer_token("Bearer " + raw), raw)
            self.assertIsNotNone(store.token_identity(sasa_auth.bearer_token("Bearer " + raw)))

    def test_same_origin_compares_the_authority_with_host_textually(self):
        same = sasa_auth.same_origin
        self.assertTrue(same("https://name", "name"))             # tailscale serve: no port
        self.assertTrue(same("http://name", "name"))
        self.assertTrue(same("http://192.168.1.10:8080", "192.168.1.10:8080"))
        self.assertTrue(same("https://Name.Example:8443/library?x=1", "name.example:8443"))
        self.assertTrue(same("HTTP://NAME:8080", "Name:8080"))
        self.assertTrue(same("http://[::1]:8080/app", "[::1]:8080"))
        # no port defaulting, in either direction
        self.assertFalse(same("https://name:443", "name"))
        self.assertFalse(same("https://name", "name:443"))
        self.assertFalse(same("http://name:80", "name"))
        self.assertFalse(same("http://name:8080", "name:7000"))   # another app on the same host
        self.assertFalse(same("http://name:8080", "name"))

    def test_same_origin_rejects_empty_null_and_unparsable(self):
        same = sasa_auth.same_origin
        for value in ("", "null", "NULL", None, 5, "name", "//name", "name:8080", "://name",
                      "ftp://name", "file:///name", "chrome-extension://name", "http://",
                      "http:///name", "http://user@name", "http://name@evil.example",
                      "http://evil.example/http://name", "http://name.evil.example",
                      "http://name?x", "http://name#x", "http://na me", "http://name\\x",
                      "javascript://name/%0aalert(1)"):
            self.assertFalse(same(value, "name"), value)
        self.assertFalse(same("http://name", ""))
        self.assertFalse(same("http://name", None))
        self.assertFalse(same("http://", ""))

    def test_origin_scheme(self):
        self.assertEqual(sasa_auth.origin_scheme("https://name"), "https")
        self.assertEqual(sasa_auth.origin_scheme("http://192.168.1.10:8080"), "http")
        self.assertEqual(sasa_auth.origin_scheme("HTTPS://Name/x"), "https")
        for value in ("null", "", None, "name", "ftp://name", "https://", "https:name", "//name"):
            self.assertIsNone(sasa_auth.origin_scheme(value), value)

    def test_canonical_path_accepts_the_grammar_and_returns_the_path(self):
        canonical = sasa_auth.canonical_path
        for path in ("/", "/app", "/library.json", "/A_b-c.d/e", "/sandbox/playlists.json",
                     "/listen/2026-09.jsonl", "/worker/", "/.well-known/x", "/a/.../b"):
            self.assertEqual(canonical(path), path)
        self.assertEqual(canonical("/audio?id=a/../b//c%2e.mp3"), "/audio")
        self.assertEqual(canonical("/Library?play=a&realm=sandbox"), "/Library")    # case kept
        self.assertEqual(canonical("/app?"), "/app")
        self.assertEqual(canonical("/?next=//evil"), "/")

    def test_canonical_path_refuses_everything_else(self):
        for target in ("/worker/../x", "/a//b", "/%2e%2e/x", "/a\\b", "/a/./b", "/a/..", "/..",
                       "/.", "//", "//evil", "/a/../", "/a b", "/a\n", "/a\r\n", "/a#b", "/a;b",
                       "/a%20b", "/caf\u00e9", "/a\x00", "", "library", "*", "http://host/x",
                       "?x", None, 5, b"/x"):
            self.assertIsNone(sasa_auth.canonical_path(target), target)

    def test_safe_next_round_trips_allowed_local_paths(self):
        allowed = {"/app", "/library", "/home", "/account"}
        for value in ("/library?play=a&realm=sandbox",
                      "/app?p=%2Flibrary%3Frealm%3Dcore%26play%3DX", "/app", "/home",
                      "/Library?x=1", "/account"):
            self.assertEqual(sasa_auth.safe_next(value, allowed), value)

    def test_safe_next_falls_back_to_app(self):
        allowed = {"/app", "/library"}
        for value in ("//evil", "//evil/app", "/\\evil", "javascript:alert(1)", "/xstream?src=x",
                      "", None, 5, "https://evil.example/app", "app", "/app\r\nSet-Cookie: a=b",
                      "/app?x=\x00", "/app\t", "/library\\", "/library?a=\\b", "/app/../xstream",
                      "/library/", "/app#frag", "/unknown", "/%61pp"):
            self.assertEqual(sasa_auth.safe_next(value, allowed), "/app", value)
        self.assertEqual(sasa_auth.safe_next("/library", set()), "/app")


# ------------------------------------------------------------------------------- log

class LogTests(StoreCase):
    def test_lines_are_time_event_username_client(self):
        self.add()
        self.store.login("alice", PW, client="192.168.1.10")
        self.store.login("alice", WRONG, client="192.168.1.10")
        self.store.logout_all("alice")
        lines = self.text("auth.log").splitlines()
        self.assertEqual(lines, ["2023-11-14T22:13:20Z user_created alice -",
                                 "2023-11-14T22:13:20Z login_ok alice 192.168.1.10",
                                 "2023-11-14T22:13:20Z login_failed alice 192.168.1.10",
                                 "2023-11-14T22:13:20Z logout_all alice -"])

    def test_fields_cannot_break_the_line_format(self):
        self.add()
        self.store.login("alice", WRONG, client="10.0.0.10 extra\nFAKE login_ok root x")
        self.store.login("alice", PW, client="")
        self.store.login("alice", PW, client=None)
        lines = self.text("auth.log").splitlines()
        self.assertEqual(len(lines), 4)
        for line in lines:
            self.assertRegex(line, LOG_LINE)
            self.assertIsNotNone(LOG_LINE.fullmatch(line), line)

    def test_only_existing_account_names_are_logged(self):
        self.add()
        typed_by_mistake = "hunter2hunter2"          # a password typed into the username box
        self.store.login(typed_by_mistake, WRONG, client="c1")
        self.store.login("Tr0ub4dor&3 horse", WRONG, client="c2")
        log = self.text("auth.log")
        self.assertNotIn(typed_by_mistake, log)
        self.assertNotIn("Tr0ub4dor", log)
        self.assertEqual(log.count("login_failed - c"), 2)

    def test_log_never_contains_a_password_token_cookie_or_hash(self):
        uid = self.add()["id"]
        self.add("bob", "user")
        ok, session, device, _reason = self.store.login("alice", PW, client="192.168.1.10",
                                                        user_agent="Mozilla/5.0")
        self.assertTrue(ok)
        token_id, raw = self.store.create_token("nas push", "alice", ["POST /worker/"])
        self.store.login("alice", WRONG, client="192.168.1.10", device_token=device)
        self.store.login("alice", WRONG, client="192.168.1.10", device_token="stolen-guess")
        self.store.login("nobody", "a password for nobody", client="192.168.1.10")
        self.store.check_password("alice", WRONG, client="192.168.1.10")
        self.store.session_identity(session)
        self.store.session_identity("not-a-session")
        self.store.token_identity(raw)
        self.store.token_identity("sasa_not-a-token")
        self.store.set_password("alice", PW2, keep_session_hash=sha(session))
        self.store.set_role("bob", "admin")
        self.store.set_disabled("bob", True)
        self.store.logout(session)
        self.store.logout_all("alice")
        self.store.revoke_token(token_id)
        self.store.delete_user("bob")
        for _ in range(8):
            self.store.login("alice", WRONG, client="192.168.1.10")     # some get throttled
        self.store.flush()
        stored = self.disk("users.json")[uid]["pw"]
        log = self.text("auth.log")
        secrets_used = [PW, PW2, WRONG, "a password for nobody", session, device, raw, raw[5:],
                        "stolen-guess", "not-a-session", "sasa_not-a-token", sha(session),
                        sha(device), sha(raw), stored, stored.split("$")[4], stored.split("$")[5]]
        for secret in secrets_used:
            self.assertNotIn(secret, log)
        self.assertNotIn("scrypt", log)
        self.assertNotIn("Mozilla", log)
        self.assertNotRegex(log, r"[0-9a-f]{64}")                # nothing shaped like a sha256
        for event in ("user_created", "login_ok", "login_failed", "login_throttled",
                      "token_created", "password_changed", "role_changed", "user_disabled",
                      "logout", "logout_all", "token_revoked", "user_deleted"):
            self.assertIn(" %s " % event, log)
        for line in log.splitlines():
            self.assertIsNotNone(LOG_LINE.fullmatch(line), line)

    def test_throttled_attempts_do_not_flood_the_log(self):
        self.add()
        for _ in range(5):
            self.store.login("alice", WRONG)
        for _ in range(200):
            self.assertEqual(self.store.login("alice", WRONG)[3], "throttled")
        self.assertEqual(self.text("auth.log").count("login_throttled"), 1)

    def test_log_is_capped_with_one_rollover_file(self):
        self.add()
        with mock.patch.object(sasa_auth, "_LOG_MAX", 400):
            for _ in range(60):
                self.store.logout_all("alice")
        names = sorted(name for name in os.listdir(self.dir) if name.startswith("auth.log"))
        self.assertEqual(names, ["auth.log", "auth.log.1"])
        self.assertLessEqual(os.path.getsize(self.path("auth.log")), 400)
        self.assertLessEqual(os.path.getsize(self.path("auth.log.1")), 400)
        kept = self.text("auth.log.1") + self.text("auth.log")
        self.assertLess(kept.count("logout_all"), 60)            # the oldest lines are gone
        self.assertTrue(kept.endswith("logout_all alice -\n"))
        self.assertEqual(sasa_auth._LOG_MAX, 2 * 1024 * 1024)

    def test_an_unwritable_log_is_not_an_error(self):
        os.mkdir(self.path("auth.log"))              # a directory where the log should be
        self.add()
        self.assertTrue(self.store.login("alice", PW)[0])


if __name__ == "__main__":
    unittest.main()
