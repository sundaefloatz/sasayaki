"""The integrity check must not call a thumbnail an orphan because of how its work id is spelled.

The server's old cache key hashed the id as stored in the index (backslashes on a Windows-built index);
the artwork worker hashes the forward-slash id. library_doctor --fix compared only the stored spelling,
so every thumbnail the worker made was deleted by the next nightly run (2026-10-03: three thumbnails made
at 20:05 were removed at 03:15)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

APP =os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, APP)
import artwork_worker
import library_doctor


class DoctorThumbKeys(unittest.TestCase):
    IDS = ["Creator\\track.m4a", "Creator 名前\\Pack 2026\\it's [live] 囁き.wav", "DLsite\\Audio\\Circle\\Product\\SE mp3\\Track01.mp3"]

    def test_worker_made_thumbnails_are_live_for_a_backslash_index(self):
        live = library_doctor.live_thumb_hashes(self.IDS)
        for work_id in self.IDS:
            with self.subTest(work_id=work_id):
                self.assertIn(artwork_worker.cache_key(work_id), live)                      # the worker's name
                self.assertIn(artwork_worker.cache_key(work_id.replace("\\", "/")), live)
                self.assertIn(library_doctor.thumb_hash(work_id), live)                     # the old server's name

    def test_a_forward_slash_index_keeps_old_backslash_thumbnails(self):
        ids = [i.replace("\\", "/") for i in self.IDS]
        live = library_doctor.live_thumb_hashes(ids)
        for stored, original in zip(ids, self.IDS):
            with self.subTest(stored=stored):
                self.assertIn(library_doctor.thumb_hash(original), live)
                self.assertIn(artwork_worker.cache_key(stored), live)

    def test_a_thumbnail_of_no_indexed_work_is_still_an_orphan(self):
        live = library_doctor.live_thumb_hashes(self.IDS)
        self.assertNotIn(library_doctor.thumb_hash("Gone\\removed.m4a"), live)
        self.assertNotIn(artwork_worker.cache_key("Gone/removed.m4a"), live)
        self.assertEqual(library_doctor.live_thumb_hashes([]), set())


class ThumbnailsBeyondTheIndex(unittest.TestCase):
    """The app shows works the acoustic index never holds: Sandbox works (ids start with "_data/"),
    .ts / .avi files and media inside "_"-prefixed subfolders. Their thumbnails are live too. Found by
    review on 2026-10-11: --fix deleted them every night while the worker's status file still said
    "ready", so the server did not ask again and the card showed the fallback for a day."""
    LIVE = ["Creator/a.m4a", "Creator/clip.ts", "Creator/_bonus/extra.mp4", "_data/yt_ingest/Chan 名前/x y.m4a"]
    GONE = "Gone/removed.m4a"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = self.tmp.name
        self.root, self.data, self.wiki = (os.path.join(base, n) for n in ("library", "data", "wiki"))
        for work_id in self.LIVE:
            parent = self.data if work_id.startswith("_data/") else self.root
            path = os.path.join(parent, *work_id.removeprefix("_data/").split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "wb").close()
        self.thumbs = os.path.join(self.wiki, "thumbs")
        self.status = os.path.join(self.data, "artwork", "status")
        os.makedirs(self.thumbs)
        os.makedirs(self.status)
        for work_id in self.LIVE + [self.GONE]:
            key = artwork_worker.cache_key(work_id)
            open(os.path.join(self.thumbs, key + ".jpg"), "wb").close()
            with open(os.path.join(self.status, key + ".json"), "w", encoding="utf-8") as fh:
                json.dump({"status": "ready"}, fh)
        with open(os.path.join(self.wiki, "audio_index.json"), "w", encoding="utf-8") as fh:
            json.dump({"Creator\\a.m4a": {"durationSec": 1.0}}, fh)

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_ids_the_index_never_holds_are_listed(self):
        ids = library_doctor.app_work_ids(self.root, self.data)
        live = library_doctor.live_thumb_hashes(ids)
        for work_id in self.LIVE:
            with self.subTest(work_id=work_id):
                self.assertIn(work_id, ids)
                self.assertIn(artwork_worker.cache_key(work_id), live)
        self.assertNotIn(artwork_worker.cache_key(self.GONE), live)

    def test_fix_keeps_them_and_lets_a_deleted_thumbnail_be_made_again(self):
        env = dict(os.environ, SASAYAKI_ROOT=self.root, SASAYAKI_DATA=self.data, SASAYAKI_WIKI=self.wiki,
                   PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        run = subprocess.run([sys.executable, "-B", os.path.join(APP, "library_doctor.py"), "--root", self.root, "--fix"],
                             env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        self.assertNotIn("Traceback", run.stderr)
        self.assertIn(run.returncode, (0, 1), run.stderr[-400:])
        for work_id in self.LIVE:
            key = artwork_worker.cache_key(work_id)
            with self.subTest(work_id=work_id):
                self.assertTrue(os.path.exists(os.path.join(self.thumbs, key + ".jpg")), "a live thumbnail was deleted")
                self.assertTrue(os.path.exists(os.path.join(self.status, key + ".json")))
        gone = artwork_worker.cache_key(self.GONE)
        self.assertFalse(os.path.exists(os.path.join(self.thumbs, gone + ".jpg")), "the real orphan was kept")
        self.assertFalse(os.path.exists(os.path.join(self.status, gone + ".json")), "its 'ready' status would block a re-make")


if __name__ == "__main__":
    unittest.main()
