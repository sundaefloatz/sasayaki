"""The login cutover's deploy pieces (docs/2026-10-02-login-design.md sections 5 and 7):
nas-health-check.sh, and the cutover / rollback commands in the compose headers and the
design doc.

The health check runs under sh on a COPY of the script with fake curl and docker first on
PATH (checked before anything runs; otherwise the test is skipped), a base URL nothing
listens on and a container name that does not exist: it never reaches the network, port
8080 or a real container."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

REPO = Path(__file__).resolve().parents[1]
FAKE_DIR = "fakebin-sasayaki-health"

FAKE_CURL = """#!/bin/sh
# stand-in for curl: the URL is the last argument; never touches the network
for arg in "$@"; do url=$arg; done
case "$url" in
  https://ntfy.sh/*) : >"$FAKE_MARK"; exit 0 ;;
  */healthz) printf '%s' "${FAKE_HEALTHZ:-000}" ;;
  */library) printf '%s' "${FAKE_LIBRARY:-000}" ;;
  *) printf '000' ;;
esac
"""

FAKE_DOCKER = """#!/bin/sh
# stand-in for docker: the work count, then the doctor's exit status
case "$*" in
  *library.json*) echo "${FAKE_N:-0}" ;;
  *library_doctor*) exit "${FAKE_DOC:-0}" ;;
  *) exit 1 ;;
esac
"""


def posix(path):
    return str(path).replace("\\", "/")


class HealthCheckTests(unittest.TestCase):
    def setUp(self):
        self.sh = shutil.which("sh")
        if self.sh is None:
            self.skipTest("no sh on PATH")
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        fakes = root / FAKE_DIR
        fakes.mkdir()
        for name, text in (("curl", FAKE_CURL), ("docker", FAKE_DOCKER)):
            (fakes / name).write_bytes(text.encode("ascii"))
            os.chmod(fakes / name, 0o755)
        self.app = root / "app"
        (self.app / "_jobs").mkdir(parents=True)
        (self.app / "_jobs" / "ntfy_topic.txt").write_bytes(b"sasayaki-test-never-sent\n")
        self.script = root / "nas-health-check.sh"
        self.script.write_bytes((REPO / "nas-health-check.sh").read_bytes())
        self.mark = root / "ntfy-called"
        self.env = dict(os.environ)
        self.env.update(PATH=str(fakes) + os.pathsep + self.env.get("PATH", ""),
                        SASA_APPDIR=posix(self.app), SASA_BASE="http://127.0.0.1:9",
                        SASA_CONTAINER="sasayaki-health-test-no-such-container",
                        SASA_ROOT="/nonexistent-media", FAKE_MARK=posix(self.mark))
        found = subprocess.run([self.sh, "-c", "command -v curl; command -v docker"],
                               env=self.env, capture_output=True, text=True, timeout=30)
        lines = found.stdout.split()
        if len(lines) != 2 or not all(FAKE_DIR in line for line in lines):
            self.skipTest("the fake curl/docker are not first on sh's PATH: %r" % lines)

    def seed_logs(self, count=40):
        old = time.time() - 86400
        for index in range(count):
            path = self.app / "_jobs" / ("nas-health-20200101-0000%02d.log" % index)
            path.write_bytes(b"old\n")
            os.utime(path, (old + index, old + index))

    def logs(self):
        return sorted(self.app.glob("_jobs/nas-health-*.log"))

    def run_check(self, **fake):
        env = dict(self.env)
        env.update({key: str(value) for key, value in fake.items()})
        done = subprocess.run([self.sh, posix(self.script)], env=env, capture_output=True,
                              timeout=60)
        return done.returncode

    def test_a_failure_alerts_and_the_old_logs_are_pruned(self):
        # Before: `exit` inside the redirected { } group ended the whole script, so the
        # ntfy alert and the keep-30 prune after it never ran.
        cases = (dict(FAKE_HEALTHZ="000", FAKE_LIBRARY="000"),          # nothing on the port
                 dict(FAKE_HEALTHZ="503", FAKE_LIBRARY="502"),
                 dict(FAKE_HEALTHZ="200", FAKE_N="0"),                  # empty library
                 dict(FAKE_HEALTHZ="200", FAKE_N="5", FAKE_DOC="1"))    # the doctor says no
        for fake in cases:
            with self.subTest(**fake):
                if self.mark.exists():
                    self.mark.unlink()
                for path in self.logs():
                    path.unlink()
                self.seed_logs()
                self.assertEqual(self.run_check(**fake), 1)
                self.assertTrue(self.mark.exists(), "no ntfy alert was sent")
                self.assertEqual(len(self.logs()), 30)

    def test_a_healthy_run_prunes_the_logs_and_sends_nothing(self):
        self.seed_logs()
        # behind the gateway; then before the cutover or after a rollback (no /healthz)
        for fake in (dict(FAKE_HEALTHZ="200", FAKE_N="5"),
                     dict(FAKE_HEALTHZ="404", FAKE_LIBRARY="200", FAKE_N="5")):
            self.assertEqual(self.run_check(**fake), 0, fake)
        self.assertFalse(self.mark.exists())
        self.assertEqual(len(self.logs()), 30)
        newest = max(self.logs(), key=lambda path: path.stat().st_mtime)
        self.assertIn("doctor exit -> 0", newest.read_text(encoding="utf-8", errors="replace"))


class CutoverCommandTests(unittest.TestCase):
    FILES = ("_deploy/docker-compose.yml", "_deploy/docker-compose.zettlab.yml",
             "_deploy/docker-compose.noauth.yml", "_deploy/docker-compose.zettlab.noauth.yml",
             "docs/2026-10-02-login-design.md")

    def text(self, name):
        return (REPO / name).read_text(encoding="utf-8")

    def test_no_compose_command_removes_orphans(self):
        # `-p deploy` is also the project every compose file in _deploy/ gets when it is
        # run without -p (the ASR worker): --remove-orphans would delete those containers.
        for name in self.FILES:
            for line in self.text(name).splitlines():
                if "docker compose" in line:
                    self.assertNotIn("--remove-orphans", line, "%s: %s" % (name, line))

    def test_the_rollback_removes_the_gateway_by_name_first(self):
        # Without --remove-orphans the gateway has to go by name: its 0.0.0.0:8080 publish
        # would collide with the noauth file's port.
        for name in ("_deploy/docker-compose.noauth.yml",
                     "_deploy/docker-compose.zettlab.noauth.yml",
                     "docs/2026-10-02-login-design.md"):
            text = self.text(name)
            remove = text.find("docker rm -f sasayaki-gateway")
            self.assertGreaterEqual(remove, 0, name)
            self.assertRegex(text[remove:], r"docker compose -p deploy -f [^`\n]*noauth", name)


if __name__ == "__main__":
    unittest.main()
