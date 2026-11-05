"""Unit tests for sasa_users.py, the admin CLI (docs/2026-10-02-login-design.md section 1).
Every command runs through main() with injected prompts against a temp auth directory:
nothing here needs a terminal, opens a socket or touches a real auth store."""
import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sasa_auth
import sasa_users
from sasa_auth import AuthStore

PW = "correct horse battery"
PW2 = "another fine passphrase"

_saved = {}


def setUpModule():
    _saved["n"], _saved["rounds"] = sasa_auth._SCRYPT_N, sasa_auth._PBKDF2_ITERATIONS
    sasa_auth._SCRYPT_N = 2 ** 4
    sasa_auth._PBKDF2_ITERATIONS = 1000


def tearDownModule():
    sasa_auth._SCRYPT_N, sasa_auth._PBKDF2_ITERATIONS = _saved["n"], _saved["rounds"]


class Prompts:
    """A scripted getpass/input: hands out the queued answers and records each prompt."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked = []

    def __call__(self, prompt=""):
        self.asked.append(prompt)
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)


class CliCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = temporary.name
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(sasa_users.ENV_DIR, None)

    def run_cli(self, *argv, password=None, confirm=None, auth_dir=True):
        args = (["--auth-dir", self.dir] if auth_dir else []) + list(argv)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sasa_users.main(args, getpass_fn=password, input_fn=confirm)
        return code, out.getvalue(), err.getvalue()

    def add(self, name, *flags, password=PW):
        code, out, err = self.run_cli("add", name, *flags, password=Prompts(password, password))
        self.assertEqual(code, 0, err)
        return out

    def store(self):
        return AuthStore(self.dir)

    def users(self):
        return {row["username"]: row for row in self.store().list_users()}


class AuthDirTests(CliCase):
    def test_no_auth_dir_exits_2(self):
        code, out, err = self.run_cli("list", auth_dir=False)
        self.assertEqual(code, 2)
        self.assertIn("no auth directory", err)

    def test_missing_dir_is_not_created(self):
        missing = os.path.join(self.dir, "typo")
        code, _, err = self.run_cli("--auth-dir", missing, "list", auth_dir=False)
        self.assertEqual(code, 2)
        self.assertFalse(os.path.exists(missing))
        self.assertIn("does not exist", err)

    def test_env_fallback(self):
        os.environ[sasa_users.ENV_DIR] = self.dir
        code, out, _ = self.run_cli("list", auth_dir=False)
        self.assertEqual(code, 0)
        self.assertIn("no accounts yet", out)

    def test_auth_dir_after_the_command(self):
        code, out, _ = self.run_cli("list", "--auth-dir", self.dir, auth_dir=False)
        self.assertEqual(code, 0)
        self.assertIn("no accounts yet", out)

    def test_resolve_auth_dir_prefers_the_argument(self):
        other = tempfile.mkdtemp(dir=self.dir)
        self.assertEqual(sasa_users.resolve_auth_dir(other, {sasa_users.ENV_DIR: self.dir}), other)
        self.assertEqual(sasa_users.resolve_auth_dir(None, {sasa_users.ENV_DIR: self.dir}), self.dir)
        with self.assertRaises(sasa_users.Usage):
            sasa_users.resolve_auth_dir(None, {})


class AddTests(CliCase):
    def test_add_admin_prompts_twice(self):
        prompts = Prompts(PW, PW)
        code, out, err = self.run_cli("add", "Alice", "--admin", password=prompts)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(prompts.asked), 2)
        self.assertIn("added alice (admin)", out)
        self.assertEqual(self.users()["alice"]["role"], "admin")
        ok, *_ = self.store().login("alice", PW)
        self.assertTrue(ok)

    def test_add_user_warns_when_no_admin_exists(self):
        code, out, err = self.run_cli("add", "bob", password=Prompts(PW, PW))
        self.assertEqual(code, 0)
        self.assertEqual(self.users()["bob"]["role"], "user")
        self.assertIn("no enabled admin", err)

    def test_mismatch_creates_nothing(self):
        code, _, err = self.run_cli("add", "alice", password=Prompts(PW, PW2))
        self.assertEqual(code, 1)
        self.assertIn("do not match", err)
        self.assertEqual(self.users(), {})

    def test_short_password_refused_before_the_retype(self):
        prompts = Prompts("short", "short")
        code, _, err = self.run_cli("add", "alice", password=prompts)
        self.assertEqual(code, 1)
        self.assertEqual(len(prompts.asked), 1)
        self.assertIn("10 to 256", err)
        self.assertEqual(self.users(), {})

    def test_cancelled_prompt(self):
        code, _, err = self.run_cli("add", "alice", password=Prompts())
        self.assertEqual(code, 1)
        self.assertIn("cancelled", err)

    def test_bad_reserved_and_existing_names_ask_nothing(self):
        self.add("alice", "--admin")
        for name, words in (("-bad", None), ("bad name", "not a valid username"),
                            ("Root", "reserved"), ("ALICE", "already exists")):
            prompts = Prompts(PW, PW)
            code, _, err = self.run_cli("add", name, password=prompts)
            self.assertIn(code, (1, 2), name)
            self.assertEqual(prompts.asked, [], name)
            if words:
                self.assertIn(words, err)

    def test_password_is_never_an_argument(self):
        code, _, _ = self.run_cli("add", "alice", "--password", PW, password=Prompts(PW, PW))
        self.assertEqual(code, 2)
        self.assertEqual(self.users(), {})

    def test_no_abbreviations(self):
        code, _, _ = self.run_cli("add", "alice", "--adm", password=Prompts(PW, PW))
        self.assertEqual(code, 2)
        self.assertEqual(self.users(), {})

    def test_no_terminal_refuses_before_asking(self):
        with mock.patch.object(sasa_users, "_interactive", return_value=False):
            code, _, err = self.run_cli("add", "alice")
        self.assertEqual(code, 2)
        self.assertIn("not a terminal", err)
        self.assertEqual(self.users(), {})

    def test_the_null_device_and_a_pipe_are_not_a_terminal(self):
        # On Windows NUL claims isatty(); getpass would then wait forever for console keys
        # that never come (a scheduled task, an agent, `< NUL`).
        with open(os.devnull, "r") as null, mock.patch.object(sys, "stdin", null):
            self.assertFalse(sasa_users._interactive())
        read_end, write_end = os.pipe()
        with os.fdopen(read_end, "r") as pipe, os.fdopen(write_end, "w"), \
                mock.patch.object(sys, "stdin", pipe):
            self.assertFalse(sasa_users._interactive())
        with mock.patch.object(sys, "stdin", None):
            self.assertFalse(sasa_users._interactive())


class AccountTests(CliCase):
    def setUp(self):
        super().setUp()
        self.add("alice", "--admin")
        self.add("bob")

    def session(self, name, password=PW):
        ok, raw, _, _ = self.store().login(name, password)
        self.assertTrue(ok)
        return raw

    def test_list_shows_no_secret_material(self):
        self.session("bob")
        code, out, _ = self.run_cli("list")
        self.assertEqual(code, 0)
        self.assertIn("alice", out)
        self.assertIn("bob", out)
        for secret in (PW, "scrypt$", "pbkdf2"):
            self.assertNotIn(secret, out)

    def test_passwd_ends_every_session(self):
        raw = self.session("bob")
        code, out, err = self.run_cli("passwd", "bob", password=Prompts(PW2, PW2))
        self.assertEqual(code, 0, err)
        self.assertIn("1 session(s) ended", out)
        self.assertIsNone(self.store().session_identity(raw))
        self.assertTrue(self.store().login("bob", PW2)[0])

    def test_passwd_unknown_account_asks_nothing(self):
        prompts = Prompts(PW2, PW2)
        code, _, err = self.run_cli("passwd", "nobody", password=prompts)
        self.assertEqual(code, 1)
        self.assertEqual(prompts.asked, [])
        self.assertIn("no account named", err)

    def test_disable_and_enable(self):
        raw = self.session("bob")
        self.assertEqual(self.run_cli("disable", "bob")[0], 0)
        self.assertTrue(self.users()["bob"]["disabled"])
        self.assertIsNone(self.store().session_identity(raw))
        self.assertFalse(self.store().login("bob", PW)[0])
        self.assertEqual(self.run_cli("enable", "bob")[0], 0)
        self.assertFalse(self.users()["bob"]["disabled"])

    def test_last_admin_is_kept(self):
        for argv in (("role", "alice", "user"), ("disable", "alice"), ("delete", "alice", "--yes")):
            code, _, err = self.run_cli(*argv)
            self.assertEqual(code, 1, argv)
            self.assertIn("only enabled admin", err)
        self.assertEqual(self.users()["alice"]["role"], "admin")

    def test_role(self):
        code, out, _ = self.run_cli("role", "bob", "admin")
        self.assertEqual(code, 0)
        self.assertEqual(self.users()["bob"]["role"], "admin")
        self.assertEqual(self.run_cli("role", "bob", "owner")[0], 2)

    def test_logout_ends_sessions(self):
        raw = self.session("bob")
        code, out, _ = self.run_cli("logout", "bob")
        self.assertEqual(code, 0)
        self.assertIsNone(self.store().session_identity(raw))

    def test_delete_needs_the_name_typed(self):
        code, _, err = self.run_cli("delete", "bob", confirm=Prompts("bo"))
        self.assertEqual(code, 1)
        self.assertIn("bob", self.users())
        code, out, _ = self.run_cli("delete", "bob", confirm=Prompts("bob"))
        self.assertEqual(code, 0)
        self.assertNotIn("bob", self.users())

    def test_delete_without_terminal_needs_yes(self):
        with mock.patch.object(sasa_users, "_interactive", return_value=False):
            code, _, err = self.run_cli("delete", "bob")
            self.assertEqual(code, 2)
            self.assertIn("bob", self.users())
            self.assertEqual(self.run_cli("delete", "bob", "--yes")[0], 0)
        self.assertNotIn("bob", self.users())

    def test_sessions_lists_no_token(self):
        raw = self.session("bob")
        code, out, _ = self.run_cli("sessions", "bob")
        self.assertEqual(code, 0)
        self.assertNotIn(raw, out)
        self.assertIn("remember", out)
        code, out, _ = self.run_cli("sessions", "alice")
        self.assertIn("no live session", out)


class TokenTests(CliCase):
    def setUp(self):
        super().setUp()
        self.add("alice", "--admin")

    def token_add(self, *scopes, owner="alice", name="push"):
        argv = ["token", "add", name, "--owner", owner]
        for scope in scopes:
            argv += ["--scope", scope]
        return self.run_cli(*argv)

    def test_token_printed_once_and_works_in_scope(self):
        code, out, err = self.token_add("POST /worker/register", "GET,HEAD /library.json")
        self.assertEqual(code, 0, err)
        raw = out.strip()
        self.assertTrue(raw.startswith("sasa_"))
        self.assertNotIn(raw, err)
        identity = self.store().token_identity(raw)
        self.assertIsNotNone(identity)
        self.assertTrue(sasa_auth.scope_allows(identity.scopes, "POST", "/worker/register"))
        self.assertFalse(sasa_auth.scope_allows(identity.scopes, "POST", "/settings/save"))
        code, listing, _ = self.run_cli("token", "list")
        self.assertEqual(code, 0)
        self.assertIn("push", listing)
        self.assertNotIn(raw, listing)

    def test_bad_scope_and_unknown_owner(self):
        for scope in ("* /", "get /library.json", "GET *", "GET /worker/../x", "GET"):
            code, out, err = self.token_add(scope)
            self.assertEqual(code, 1, scope)
            self.assertEqual(out, "", scope)
        code, out, err = self.token_add("GET /library.json", owner="nobody")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(self.store().list_tokens(), [])

    def test_revoke(self):
        code, out, _ = self.token_add("GET /library.json")
        raw = out.strip()
        token_id = self.store().list_tokens()[0]["id"]
        self.assertEqual(self.run_cli("token", "revoke", token_id)[0], 0)
        self.assertIsNone(self.store().token_identity(raw))
        self.assertEqual(self.run_cli("token", "revoke", token_id)[0], 1)

    def test_delete_owner_drops_tokens(self):
        self.add("bob")
        code, out, _ = self.token_add("GET /library.json", owner="bob")
        raw = out.strip()
        self.assertEqual(self.run_cli("delete", "bob", "--yes")[0], 0)
        self.assertIsNone(self.store().token_identity(raw))


if __name__ == "__main__":
    unittest.main()
