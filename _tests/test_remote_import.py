import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import archive_meta as archive
import job_runner
import remote_catalog
from remote_catalog import atomic_json, merge_capture, youtube_source

A = "abcdefghijk"
B = "lmnopqrstuv"
C = "0123456789_"
PLAYLIST = "PLabTnzrajC2oWdw_8SprCaXybMIsmHYDy"


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="Sasayaki ' 音 ")
        self.root = Path(self.tmp.name)
        self.path = self.root / "catalog.json"
        self.source = youtube_source("https://youtube.com/playlist?list=" + PLAYLIST + "&si=tracking")

    def tearDown(self):
        self.tmp.cleanup()

    def capture(self, entries, **kwargs):
        return merge_capture(self.path, self.source, {"title": "Playlist", "entries": entries}, **kwargs)

    def test_url_canonicalization_and_rejections(self):
        self.assertEqual(self.source["url"], "https://www.youtube.com/playlist?list=" + PLAYLIST)
        self.assertEqual(youtube_source("https://youtu.be/" + A + "?si=x")["id"], A)
        for url in ("https://youtube.com.attacker.invalid/watch?v=" + A,
                    "https://evil.test/?youtu=1", "https://youtube.com@evil.test/watch?v=" + A,
                    "https://youtube.com/channel/foo", "file:///youtube.com", "https://youtube.com/playlist?list=bad",
                    "https://youtube.com:8443/watch?v=" + A):
            with self.assertRaises(ValueError, msg=url):
                youtube_source(url)

    def test_repeat_preserves_annotations_and_order(self):
        self.capture([{"id": A, "title": "日本語 & title", "channel": "Creator"}, {"id": B}])
        catalog = json.loads(self.path.read_text(encoding="utf-8"))
        wid = "remote:youtube:" + A
        catalog["works"][wid]["tags"] = ["user tag"]
        catalog["works"][wid]["rating"] = 5
        atomic_json(self.path, catalog)
        result = self.capture([{"id": B}, {"id": A, "title": "日本語 & title"}])
        current = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(result["added"], 0)
        self.assertEqual(current["playlists"][PLAYLIST]["workIds"], ["remote:youtube:" + B, wid])
        self.assertEqual(current["works"][wid]["tags"], ["user tag"])
        self.assertEqual(current["works"][wid]["rating"], 5)
        self.assertFalse(current["works"][wid]["canPlay"])
        self.assertFalse(current["works"][wid]["canDownload"])

    def test_partial_keeps_missing_and_known_metadata(self):
        self.capture([{"id": A, "title": "Known title", "thumbnail": "https://i.ytimg.com/a.jpg"}, {"id": B}])
        before = json.loads(self.path.read_text(encoding="utf-8"))["playlists"][PLAYLIST]["lastSuccessfulSync"]
        result = self.capture([{"id": A, "title": "[Private video]"}, None], complete=False)
        current = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["retained"], 1)
        self.assertEqual(result["unavailable"], 1)
        self.assertEqual(current["works"]["remote:youtube:" + A]["title"], "Known title")
        self.assertEqual(current["playlists"][PLAYLIST]["lastSuccessfulSync"], before)

    def test_two_playlists_share_a_work(self):
        self.capture([{"id": A}])
        other = {**self.source, "id": "PLother123456789"}
        merge_capture(self.path, other, {"entries": [{"id": A}]})
        current = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(len(current["works"]), 1)
        self.assertEqual(len(current["works"]["remote:youtube:" + A]["playlistIds"]), 2)

    def test_missing_prior_entry_is_partial_even_with_source_success(self):
        self.capture([{"id": A, "title": "Known title"}, {"id": B}])
        before = json.loads(self.path.read_text(encoding="utf-8"))["playlists"][PLAYLIST]["lastSuccessfulSync"]
        result = self.capture([{"id": A, "title": "Private video"}], complete=True)
        current = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "partial")
        self.assertIn("retained", result["error"])
        self.assertEqual(current["works"]["remote:youtube:" + A]["title"], "Known title")
        self.assertEqual(current["playlists"][PLAYLIST]["lastSuccessfulSync"], before)

    def test_concurrent_process_merges(self):
        # Separate interpreters exercise the cross-process lock, not just a thread lock.
        script = "import sys,json;from remote_catalog import merge_capture;merge_capture(sys.argv[1],json.loads(sys.argv[2]),json.loads(sys.argv[3]))"
        app = str(Path(archive.__file__).parent)
        def submit(vid):
            source = {**self.source, "id": "PL" + vid}
            return subprocess.run([sys.executable, "-c", script, str(self.path), json.dumps(source), json.dumps({"entries": [{"id": vid}]})], cwd=app, capture_output=True)
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(submit, (A, B, C)))
        self.assertEqual([r.returncode for r in results], [0, 0, 0], [r.stderr for r in results])
        self.assertEqual(len(json.loads(self.path.read_text(encoding="utf-8"))["works"]), 3)

    def test_catalog_and_lock_follow_host_writable_convention(self):
        with patch.object(remote_catalog.paths, "make_host_writable") as publish:
            self.capture([{"id": A}])
        changed = [call.args[0] for call in publish.call_args_list]
        self.assertIn(str(self.path), changed)
        self.assertIn(str(self.path) + ".lock", changed)

    def test_failed_capture_never_replaces_catalog(self):
        self.capture([{"id": A}])
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            self.capture([])
        self.assertEqual(self.path.read_bytes(), before)
        with patch.object(archive, "_runtime"), patch.object(archive, "cookie", return_value=""), patch.object(archive, "_run", return_value=subprocess.CompletedProcess([], 1, "", "private SECRET_TOKEN")):
            with self.assertRaises(archive.ImportFailure) as failure:
                archive.capture_sandbox(self.source)
            self.assertNotIn("SECRET_TOKEN", str(failure.exception))

    def test_sandbox_invocation_never_downloads_media(self):
        meta = json.dumps({"entries": [{"id": A}]})
        with patch.object(archive, "_runtime"), patch.object(archive, "cookie", return_value=""), patch.object(archive.paths, "DATA", str(self.root)), patch.object(archive, "_run", return_value=subprocess.CompletedProcess([], 0, meta, "")) as runner:
            result = archive.capture_sandbox(self.source)
        args = runner.call_args.args[0]
        self.assertIn("--skip-download", args)
        self.assertIn("--flat-playlist", args)
        self.assertNotIn("--write-auto-subs", args)
        self.assertEqual(args[-1], self.source["url"])
        self.assertEqual(result["status"], "completed")
        with patch.object(archive, "_runtime"), patch.object(archive, "cookie", return_value=""), patch.object(archive.paths, "DATA", str(self.root)), patch.object(archive, "_run", return_value=subprocess.CompletedProcess([], 1, meta, "private SECRET")):
            partial = archive.capture_sandbox(self.source)
        self.assertEqual(partial["status"], "partial")
        self.assertTrue(partial["error"])
        self.assertNotIn("SECRET", partial["error"])

    def test_missing_dependency_and_durable_worker_failure(self):
        with patch.object(archive.importlib.util, "find_spec", return_value=None):
            with self.assertRaisesRegex(archive.ImportFailure, "yt-dlp is missing"):
                archive._runtime()
        job = self.root / "123.json"
        atomic_json(job, {"id": "123", "request": {"url": self.source["url"]}})
        with patch.object(job_runner, "perform_import", side_effect=archive.ImportFailure("yt-dlp is missing")):
            self.assertEqual(job_runner.run(job), 1)
        status = json.loads(job.read_text(encoding="utf-8"))
        self.assertEqual((status["state"], status["exitCode"]), ("failed", 1))
        self.assertTrue(job.with_suffix(".log.json").exists())

    def test_wiki_does_not_report_prior_index_as_import_success(self):
        with patch.object(archive, "SEED", self.root / "wiki_seed"), patch.object(archive, "_runtime"), patch.object(archive, "cookie", return_value=""), patch.object(archive, "reindex", return_value=500), patch.object(archive, "_run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            with self.assertRaises(archive.ImportFailure):
                archive.capture_wiki(self.source, light=True)
        partial = subprocess.CompletedProcess([], 1, json.dumps({"id": A}) + "\n", "SECRET signed private URL")
        with patch.object(archive, "SEED", self.root / "wiki_seed"), patch.object(archive, "_runtime"), patch.object(archive, "cookie", return_value=""), patch.object(archive, "reindex", return_value=500), patch.object(archive, "_run", return_value=partial):
            result = archive.capture_wiki(self.source, light=True)
        self.assertEqual((result["status"], result["imported"]), ("partial", 1))
        self.assertNotIn("SECRET", result["error"])

    def test_light_wiki_refresh_preserves_prior_art_and_captions(self):
        seed = self.root / "wiki_seed"
        seed.mkdir()
        atomic_json(seed / "old-title.info.json", {"id": A, "title": "Older title", "channel": "Creator", "description": "Keep this"})
        (seed / "old-title.jpg").write_bytes(b"synthetic artwork reference")
        (seed / "old-title.en.srt").write_text("synthetic caption", encoding="utf-8")
        with patch.object(archive, "SEED", seed), patch.object(archive.paths, "DATA", str(self.root)):
            archive.reindex()
            new = seed / (A + ".info.json")
            atomic_json(new, {"id": A, "title": "Current title", "channel": "Creator"})
            os.utime(new, (2000000000, 2000000000))
            archive.reindex()
        row = json.loads((seed / "seeds.json").read_text(encoding="utf-8"))["seeds"][0]
        self.assertEqual(row["title"], "Current title")
        self.assertTrue(row["thumb"].endswith("old-title.jpg"))
        self.assertEqual(row["captions"], ["old-title.en.srt"])
        self.assertEqual(row["desc_len"], len("Keep this"))

    def test_playlist_occurrences_preserve_source_order(self):
        self.capture([{"id": A}, {"id": B}, {"id": A}])
        current = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(len(current["works"]), 2)
        self.assertEqual(current["playlists"][PLAYLIST]["workIds"], ["remote:youtube:" + A, "remote:youtube:" + B, "remote:youtube:" + A])

    def test_cookie_registry_uses_only_local_with_containment(self):
        vault = self.root / "_secrets" / "cookies"
        vault.mkdir(parents=True)
        (vault / "yt.txt").write_text("synthetic fixture; no real secrets", encoding="utf-8")
        reg = {"vault": "_secrets/cookies", "sources": {"youtube": {"runner": "local", "cookie": "yt.txt"}}}
        atomic_json(self.root / "_secrets" / "cookie_registry.json", reg)
        self.assertEqual(archive.cookie(self.root), str((vault / "yt.txt").resolve()))
        reg["sources"]["youtube"]["runner"] = "claude"
        atomic_json(self.root / "_secrets" / "cookie_registry.json", reg)
        self.assertEqual(archive.cookie(self.root), "")
        reg["sources"]["youtube"].update(runner="local", cookie="../../escape.txt")
        atomic_json(self.root / "_secrets" / "cookie_registry.json", reg)
        with self.assertRaises(archive.ImportFailure):
            archive.cookie(self.root)


if __name__ == "__main__":
    unittest.main()
