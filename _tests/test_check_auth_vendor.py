"""check_auth_vendor.py: drift between sasa_auth.py and a hub/auth.py, compared by ast (never
imported). Temp copies only; the real ..\\another-project checkout is not read."""
import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import check_auth_vendor as cav

LOCAL = str(ROOT / "sasa_auth.py")


class VendorCheckTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = temporary.name
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(cav.ENV_HUB, None)

    def hub(self, text):
        path = os.path.join(self.dir, "auth.py")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def run_check(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cav.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_missing_default_hub_is_not_drift(self):
        with mock.patch.object(cav, "DEFAULT_HUB", os.path.join(self.dir, "nope", "auth.py")):
            code, out, _ = self.run_check()
        self.assertEqual(code, 0)
        self.assertIn("nothing to compare", out)

    def test_missing_explicit_hub_is_an_error(self):
        code, _, err = self.run_check("--hub", os.path.join(self.dir, "nope.py"))
        self.assertEqual(code, 2)
        self.assertIn("does not exist", err)

    def test_an_identical_copy_is_in_sync(self):
        with open(LOCAL, encoding="utf-8") as fh:
            path = self.hub(fh.read())
        code, out, _ = self.run_check("--hub", path)
        self.assertEqual(code, 0, out)
        self.assertIn("in sync", out)

    def test_drift_is_reported_without_importing_the_hub(self):
        with open(LOCAL, encoding="utf-8") as fh:
            text = fh.read()
        text = text.replace("PASSWORD_MIN, PASSWORD_MAX = 10, 256", "PASSWORD_MIN, PASSWORD_MAX = 12, 256")
        text = text.replace("def bearer_token(authorization_header: str)", "def bearer_token(header, strict=True)")
        text = text.replace("def same_origin(", "def same_origin_renamed(")
        # executing this file would raise: proves it is parsed, never imported
        path = self.hub("raise SystemExit('hub/auth.py was imported')\n" + text)
        code, out, _ = self.run_check("--hub", path, "--names")
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"DIFFERS\s+PASSWORD_MIN\s+here = 10")
        self.assertRegex(out, r"DIFFERS\s+bearer_token\s+here def \(authorization_header\)")
        self.assertIn("hub  def (header, strict=)", out)
        self.assertIn("same_origin_renamed", out)
        self.assertIn("DRIFT", out)

    def test_hash_scheme_mismatch_is_named(self):
        path = self.hub('HASH = "argon2id$v=19$..."\n')
        code, out, _ = self.run_check("--hub", path)
        self.assertEqual(code, 1)
        self.assertIn("NO shared hash scheme", out)

    def test_unparsable_hub(self):
        code, _, err = self.run_check("--hub", self.hub("def broken(:\n"))
        self.assertEqual(code, 2)
        self.assertIn("cannot parse", err)

    def test_env_path(self):
        os.environ[cav.ENV_HUB] = os.path.join(self.dir, "missing.py")
        code, _, _ = self.run_check()
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
