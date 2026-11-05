"""Exercise the acceptance tool without contacting the user's server."""
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("sasayaki_smoke", Path(__file__).resolve().parents[1] / "smoke_test.py")
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)


class SmokeTests(unittest.TestCase):
    def reply(self, base, path, headers=None, method="GET", max_bytes=None):
        self.assertEqual(method, "GET", "smoke testing must not submit jobs or listening beats")
        if path == "/library.json":
            return 200, json.dumps([{"id": "Creator/track.m4a", "creator": "Creator", "tags": ["sample"]}]).encode(), {}
        if path in ("/library", "/home", "/app", "/stats", "/settings"):
            return 200, b"<!doctype html><html></html>", {"content-type": "text/html"}
        if path.startswith("/audio?"):
            self.assertEqual(max_bytes, 1024)
            self.assertEqual(headers["Range"], "bytes=0-1023")
            return 206, b"audio", {"content-range": "bytes 0-4/5", "accept-ranges": "bytes"}
        if path.startswith(("/thumb?", "/pfp?")):
            return 404, b"", {}
        if path == "/tags.json":
            return 200, b'{"counts":{"sample":1}}', {}
        if path == "/subs":
            return 200, b'{"cues":[]}', {}
        if path == "/triggers":
            return 200, b'{"ranges":[]}', {}
        if path == "/listen/months.json":
            return 200, b'{"months":[]}', {}
        if path == "/worksearch?q=test":
            return 503, b'{"error":"optional search dependency unavailable"}', {}
        raise AssertionError(f"Unexpected request: {path}")

    def test_read_only_fixture_accepts_art_fallback_and_explicit_optional_error(self):
        with patch.object(smoke, "_get", side_effect=self.reply):
            checks = smoke.run("http://fixture", 1)
        self.assertFalse([c.detail for c in checks if c.status == "FAIL"])
        self.assertEqual(next(c for c in checks if c.key == "player_pages").status, "PASS")
        self.assertIn("first", next(c for c in checks if c.key == "library_latency").detail)

    def test_broken_range_support_fails_without_reading_whole_file(self):
        def ignored_range(base, path, **kwargs):
            if path.startswith("/audio?"):
                self.assertEqual(kwargs["max_bytes"], 1024)
                return 200, b"a" * 1024, {}
            return self.reply(base, path, **kwargs)
        with patch.object(smoke, "_get", side_effect=ignored_range):
            checks = smoke.run("http://fixture", 1)
        self.assertEqual(next(c for c in checks if c.key == "plays").status, "FAIL")

    def test_missing_subtitle_runtime_is_not_no_subtitles(self):
        def missing_python(base, path, **kwargs):
            if path == "/subs":
                return 503, b'{"error":"Python unavailable"}', {}
            return self.reply(base, path, **kwargs)
        with patch.object(smoke, "_get", side_effect=missing_python):
            checks = smoke.run("http://fixture", 1)
        self.assertEqual(next(c for c in checks if c.key == "degrades").status, "FAIL")


if __name__ == "__main__":
    unittest.main()
