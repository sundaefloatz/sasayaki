import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
import artwork_worker as art


class ArtworkTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.root, self.data, self.wiki = [self.folder / name for name in ("media", "fixture-data", "wiki")]
        for path in (self.root, self.data, self.wiki):
            path.mkdir()
        self.audio = self.root / "Creator" / "track.m4a"
        self.audio.parent.mkdir()
        self.audio.write_bytes(b"synthetic media")
        self.id = "Creator/track.m4a"

    def enqueue(self, signature="fixture-v1"):
        key = art.cache_key(self.id)
        file = self.data / "artwork" / "queue" / (key + ".json")
        art.atomic_json(file, {"id": self.id, "signature": signature})
        return file

    def process(self, request):
        return art.process_request(request, self.root, self.data, self.wiki)

    def test_ids_are_canonical_and_contained(self):
        self.assertEqual(art.cache_key(self.id), art.cache_key(self.id.replace("/", "\\")))
        for value in ("../outside.m4a", "/Creator/track.m4a", "C:/track.m4a", "Creator//track.m4a"):
            with self.assertRaises(ValueError):
                art.resolve_audio(value, self.root, self.data)
        nested = self.data / "yt_ingest" / "Creator" / "clip.m4a"
        nested.parent.mkdir(parents=True)
        nested.write_bytes(b"fake")
        self.assertEqual(art.resolve_audio("_data/yt_ingest/Creator/clip.m4a", self.root, self.data), nested)

    def test_failure_preserves_good_thumbnail_and_is_retryable(self):
        request = self.enqueue()
        cached = self.wiki / "thumbs" / (art.cache_key(self.id) + ".jpg")
        cached.parent.mkdir()
        original = b"\xff\xd8existing good image\xff\xd9"
        cached.write_bytes(original)
        def failed(audio, work_id, temporary, *args):
            Path(temporary).write_bytes(b"broken output")
            raise RuntimeError("tool failure")
        with patch.object(art, "generate", side_effect=failed):
            state = self.process(request)
        self.assertEqual(cached.read_bytes(), original)
        self.assertEqual(state["status"], "failed")
        self.assertGreater(state["retryAt"], time.time())
        self.assertFalse(request.exists())
        self.assertEqual(list(cached.parent.glob("*.tmp.jpg")), [])

    def test_success_replaces_atomically_and_missing_is_not_a_zero_byte_jpeg(self):
        def success(audio, work_id, temporary, *args):
            Path(temporary).write_bytes(b"\xff\xd8new image\xff\xd9")
            return True
        with patch.object(art, "generate", side_effect=success):
            state = self.process(self.enqueue())
        self.assertEqual(state["status"], "ready")
        cached = self.wiki / "thumbs" / (art.cache_key(self.id) + ".jpg")
        self.assertTrue(art.valid_jpeg(cached))
        cached.unlink()
        with patch.object(art, "generate", return_value=False):
            state = self.process(self.enqueue("fixture-v2"))
        self.assertEqual(state["status"], "missing")
        self.assertFalse(cached.exists())
        self.assertGreater(state["retryAt"] - time.time(), art.MISSING_TTL - 2)

    def test_failed_probe_is_not_recorded_as_missing(self):
        with patch.object(art, "probe_video", side_effect=RuntimeError("ffprobe missing")):
            state = self.process(self.enqueue())
        self.assertEqual(state["status"], "failed")

    def test_known_youtube_id_only_from_acquisition_metadata(self):
        self.audio.with_suffix(".source.json").write_text(json.dumps({"url": "https://youtube.com/watch?v=abcdefghijk"}))
        self.assertEqual(art.youtube_id(self.audio, self.id), "abcdefghijk")
        self.audio.with_suffix(".source.json").write_text(json.dumps({"url": "https://evil.example/?v=abcdefghijk"}))
        self.assertIsNone(art.youtube_id(self.audio, self.id))

    def test_cover_named_after_the_work_is_found(self):
        # FANBOX-style packs ship "<work>_cover.jpg" beside "<work>.wav" (17 works on 2026-10-05 showed
        # the placeholder because only "<work>.jpg", cover.* and folder.* were tried)
        pack = self.root / "Creator" / "Pack 2026"
        pack.mkdir()
        audio = pack / "2607 耳舐め [live] it's.wav"
        audio.write_bytes(b"fake")
        other = pack / "another work.wav"
        other.write_bytes(b"fake")
        cover = pack / "2607 耳舐め [live] it's_cover.jpg"
        cover.write_bytes(b"\xff\xd8fake\xff\xd9")
        dirs = art.search_dirs(audio, "Creator/Pack 2026/" + audio.name, self.root, self.data)
        self.assertEqual(art.local_image(audio, dirs), cover)
        # another work in the same folder must not borrow it
        self.assertIsNone(art.local_image(other, art.search_dirs(other, "Creator/Pack 2026/" + other.name, self.root, self.data)))
        # an image named exactly after the work still wins
        exact = pack / "2607 耳舐め [live] it's.png"
        exact.write_bytes(b"\x89PNGfake")
        self.assertEqual(art.local_image(audio, dirs), exact)

    def test_album_artwork_folder_supplies_cover_after_named_covers(self):
        # an album with only an "artworks" folder used to show the placeholder; the first picture, in
        # natural order (2 before 10), is the cover -- but a cover named after the work still wins
        album = self.root / "Creator" / "Album"
        (album / "artworks").mkdir(parents=True)
        audio = album / "01 track.wav"
        audio.write_bytes(b"fake")
        for n in ("10_x.png", "2_x.png", "1_high.png"):
            (album / "artworks" / n).write_bytes(b"pngfake")
        dirs = art.search_dirs(audio, "Creator/Album/" + audio.name, self.root, self.data)
        self.assertEqual(art.local_image(audio, dirs).name, "1_high.png")
        self.assertEqual([p.name for p in art.album_images(album)], ["1_high.png", "2_x.png", "10_x.png"])
        named = album / "cover.jpg"
        named.write_bytes(b"jpgfake")
        self.assertEqual(art.local_image(audio, dirs), named)

    def test_dlsite_cover_walk_stops_at_product(self):
        work_id = "DLsite/Audio/Circle/Product/Variant/mp3/track.mp3"
        audio = self.root / work_id
        audio.parent.mkdir(parents=True)
        audio.write_bytes(b"fake")
        directories = art.search_dirs(audio, work_id, self.root, self.data)
        self.assertEqual(directories[-1], self.root / "DLsite/Audio/Circle/Product")
        self.assertNotIn(self.root / "DLsite/Audio/Circle", directories)

    def test_worker_lock_deduplicates_and_recovers_on_close(self):
        lock_dir = self.data / "artwork"
        with art.worker_lock(lock_dir) as first:
            self.assertTrue(first)
            with art.worker_lock(lock_dir) as second:
                self.assertFalse(second)
        with art.worker_lock(lock_dir) as next_worker:
            self.assertTrue(next_worker)


if __name__ == "__main__":
    unittest.main()
