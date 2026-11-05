"""Opt-in fixture API checks. Requires isolated server/data/media roots, never live data."""
import json
import os
from pathlib import Path
import sys
import time
import unittest
import wave
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from remote_catalog import merge_capture, youtube_source

BASE = os.environ.get("SASAYAKI_HTTP_FIXTURE", "")
FIXTURE = os.environ.get("SASAYAKI_HTTP_FIXTURE_ROOT", "")


@unittest.skipUnless(BASE and FIXTURE, "requires explicitly isolated HTTP fixture")
class FixtureHTTP(unittest.TestCase):
    def request(self, route, data=None, headers=None, method=None):
        req = Request(BASE + route, data=json.dumps(data).encode() if data is not None else None,
                      headers={"Content-Type": "application/json", **(headers or {})}, method=method)
        try:
            response = urlopen(req, timeout=15)
        except HTTPError as error:
            response = error
        with response:
            return response.status, response.headers, response.read()

    def data(self, route, body=None):
        status, headers, value = self.request(route, body)
        self.assertEqual(status, 200)
        return json.loads(value)

    def test_download_range_unicode_head_and_containment(self):
        rows = self.data("/library.json")
        row = next(r for r in rows if "日本語" in r["id"])
        route = "/download?id=" + quote(row["id"], safe="")
        status, headers, body = self.request(route, headers={"Range": "bytes=0-31"})
        self.assertEqual((status, len(body)), (206, 32))
        self.assertTrue(body.startswith(b"RIFF"))
        self.assertIn("attachment;", headers["Content-Disposition"])
        self.assertIn("filename*=UTF-8''", headers["Content-Disposition"])
        self.assertIn(quote("日本語"), headers["Content-Disposition"])
        status, headers, body = self.request(route, method="HEAD")
        self.assertEqual((status, body), (200, b""))
        self.assertGreater(int(headers["Content-Length"]), 32)
        for bad in ("../outside.wav", "remote:youtube:abcdefghijk", "_data/jobs/import/no.json"):
            self.assertEqual(self.request("/download?id=" + quote(bad, safe=""))[0], 404)

    def test_distinct_failed_jobs_do_not_claim_completion(self):
        ids = []
        for _ in range(2):
            started = self.data("/import/youtube", {"url": "https://youtube.com/watch?v=bad", "destination": "sandbox"})
            self.assertEqual(started["state"], "queued")
            ids.append(started["id"])
        self.assertNotEqual(*ids)
        for job_id in ids:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                job = self.data("/import/job?id=" + job_id)
                if job["state"] not in ("queued", "running"):
                    break
                time.sleep(.1)
            self.assertEqual(job["state"], "failed", job)
            self.assertEqual(job["exitCode"], 1)
            self.assertIn("Invalid YouTube video ID", job["error"])
            self.assertNotIn("request", job)

    def test_source_validation(self):
        result = self.data("/import/youtube", {"url": "https://youtube.com.evil.invalid/watch?v=abcdefghijk"})
        self.assertFalse(result["ok"])
        self.assertNotIn("id", result)
        self.assertEqual(self.request("/import/job?id=../escape")[0], 404)

    def test_remote_catalog_appears_with_explicit_capabilities(self):
        # Synthetic source metadata: no source request and no downloaded media.
        source = youtube_source("https://youtube.com/playlist?list=PLfixture123456789")
        merge_capture(Path(FIXTURE) / "data" / "sandbox_remote" / "catalog.json", source,
                      {"title": "Fixture saved playlist", "entries": [{"id": "abcdefghijk", "title": "Saved fixture", "channel": "Fixture remote creator"}]})
        playlists = self.data("/sandbox/playlists.json")["playlists"]
        self.assertIn(source["id"], [p["id"] for p in playlists])
        # The server's current cache may predate fixture insertion; bounded refresh window.
        deadline = time.monotonic() + 35
        rows = []
        while time.monotonic() < deadline:
            rows = self.data("/library.json?realm=sandbox")
            if any(r["id"] == "remote:youtube:abcdefghijk" for r in rows):
                break
            time.sleep(.5)
        remote = next(r for r in rows if r["id"] == "remote:youtube:abcdefghijk")
        self.assertEqual((remote["kind"], remote["canPlay"], remote["canDownload"]), ("remote", False, False))
        self.assertTrue(remote["sourceUrl"].startswith("https://www.youtube.com/"))
        self.assertEqual(self.request("/audio?id=remote%3Ayoutube%3Aabcdefghijk")[0], 404)

    def test_subtitle_fixture_response(self):
        row = self.data("/library.json")[0]
        status, headers, body = self.request("/subs?id=" + quote(row["id"], safe=""))
        self.assertEqual(status, 200)
        self.assertIsInstance(json.loads(body), (dict, list))

    def test_downloaded_sandbox_uses_exact_configured_data_root(self):
        # DATA intentionally ends in /data, not /_data; IDs remain the legacy logical form.
        audio = Path(FIXTURE) / "data" / "yt_ingest" / "Fixture Sandbox" / "Synthetic ' 音.wav"
        audio.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(audio), "wb") as fixture:
            fixture.setnchannels(1)
            fixture.setsampwidth(2)
            fixture.setframerate(8000)
            fixture.writeframes(b"\0\0" * 8000)
        work_id = "_data/yt_ingest/Fixture Sandbox/" + audio.name
        for route in ("/audio", "/download"):
            status, headers, body = self.request(route + "?id=" + quote(work_id, safe=""), headers={"Range": "bytes=0-3"})
            self.assertEqual((status, body), (206, b"RIFF"))


if __name__ == "__main__":
    unittest.main()
