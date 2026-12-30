import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import gallery_build as gb  # noqa: E402


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class GalleryBuildTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        base = Path(t.name).resolve()
        self.root, self.wiki = base / "media", base / "wiki"
        self.root.mkdir(); self.wiki.mkdir()
        gb.paths.ROOT, gb.paths.WIKI = str(self.root), str(self.wiki)
        album = self.root / "Name  ไทย" / "(17+) Album One"
        (album / "artworks").mkdir(parents=True)
        (self.root / "Name  ไทย" / "Plain").mkdir()
        (self.root / "Name  ไทย" / "Plain" / "a.wav").write_bytes(b"x")
        self.album = album

    def make(self, name, w, h):
        out = self.album / "artworks" / name
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c=red:s={w}x{h}", "-frames:v", "1", str(out)], check=True)
        return out

    def test_builds_sized_copies_manifest_and_prunes(self):
        self.make("2.png", 3000, 1500); self.make("10.png", 800, 1200); self.make("1.png", 400, 400)
        (self.album / "artworks" / "empty.png").write_bytes(b"")
        self.assertEqual(gb.build_creator("Name  ไทย"), 0)
        man = json.loads((self.wiki / "Name  ไทย" / "_gallery.json").read_text(encoding="utf-8"))
        self.assertEqual(man["count"], 3)                       # the zero-byte file and the album without pictures are skipped
        self.assertEqual(len(man["albums"]), 1)
        self.assertEqual([i["name"] for i in man["albums"][0]["images"]], ["1.png", "2.png", "10.png"])   # natural order
        by = {i["name"]: i for i in man["albums"][0]["images"]}
        self.assertEqual((by["2.png"]["w"], by["2.png"]["h"]), (1600, 800))      # capped at 1600, aspect kept
        self.assertEqual((by["1.png"]["w"], by["1.png"]["h"]), (400, 400))       # never enlarged
        out = self.wiki / "Name  ไทย" / "_gallery"
        self.assertEqual(len(list(out.glob("*_t.jpg"))), 3)
        for i in man["albums"][0]["images"]:
            self.assertRegex(i["id"], r"^[0-9a-f]{12}$")
        # removing a picture removes its outputs on the next run
        (self.album / "artworks" / "10.png").unlink()
        gb.build_creator("Name  ไทย")
        self.assertEqual(len(list(out.glob("*_t.jpg"))), 2)
        self.assertEqual(len(list(out.glob("*_v.jpg"))), 2)

    def test_rerun_skips_fresh_outputs(self):
        self.make("1.png", 400, 400)
        gb.build_creator("Name  ไทย")
        t = next((self.wiki / "Name  ไทย" / "_gallery").glob("*_t.jpg"))
        before = t.stat().st_mtime_ns
        gb.build_creator("Name  ไทย")
        self.assertEqual(t.stat().st_mtime_ns, before)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class CollectTests(unittest.TestCase):
    """What counts as a picture that came with a work, and what happens to it over time."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        base = Path(t.name).resolve()
        self.root, self.wiki = base / "Me's media", base / "wiki"
        self.root.mkdir(); self.wiki.mkdir()
        gb.paths.ROOT, gb.paths.WIKI = str(self.root), str(self.wiki)
        self.shade = 0

    def track(self, rel):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b"x")

    def picture(self, rel, size="400x300", colour=None):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        self.shade += 1
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c={colour or '0x%06x' % (self.shade * 70001)}:s={size}",
                        "-frames:v", "1", str(p)], check=True)
        return p

    def sets(self):
        return {s["prefix"]: s for s in json.loads((self.wiki / "_gallery_index.json").read_text(encoding="utf-8"))["sets"]}

    def build(self):
        self.assertEqual(gb.build_all(), 0)
        return self.sets()

    def test_covers_and_thumbnails_stay_out(self):
        self.track("Ann/2024 talk.mp3"); self.picture("Ann/2024 talk.jpg"); self.picture("Ann/renamed talk.jpg")
        self.track("Ann/Pack/one.mp3"); self.picture("Ann/Pack/one.jpg"); self.picture("Ann/Pack/bonus.png")
        self.picture("Ann/_covers/x.jpg"); self.picture("Ann/.hidden/x.jpg"); self.picture("Ann/Pack/icon.png", "32x32")
        sets = self.build()
        self.assertEqual(list(sets), ["Ann/Pack"])
        self.assertEqual(len(sets["Ann/Pack"]["images"]), 1)

    def test_pictures_are_tied_to_the_work_they_came_with(self):
        self.track("Ann/Album/mp3/1.mp3"); self.track("Ann/Album/wav/1.wav")
        self.picture("Ann/Album/イラスト/a.png"); self.picture("Ann/Album/mp3/jacket.png")
        self.picture("Ann/イラスト/2024/b.png"); self.track("Ann/loose.mp3")
        self.track("DLsite/Audio/Circle/Product (RJ1)/SE/mp3/1.mp3")
        self.picture("DLsite/Audio/Circle/Product (RJ1)/特典/c.png"); self.picture("DLsite/Audio/Circle/Product (RJ1)/jacket.png")
        sets = self.build()
        self.assertEqual({p: (s["kind"], len(s["images"])) for p, s in sets.items()},
                         {"Ann/Album": ("work", 2), "Ann/イラスト": ("art", 1), "DLsite/Audio/Circle/Product (RJ1)": ("dlsite", 2)})

    def test_repeated_files_in_one_work_are_shown_once(self):
        self.track("Ann/Album/mp3/1.mp3"); self.track("Ann/Album/wav/1.wav"); self.track("Ann/Other/1.mp3")
        p = self.picture("Ann/Album/mp3/jacket.png")
        shutil.copy(p, self.root / "Ann/Album/wav/jacket.png"); shutil.copy(p, self.root / "Ann/Other/jacket.png")
        self.assertEqual({k: len(s["images"]) for k, s in self.build().items()}, {"Ann/Album": 1, "Ann/Other": 1})

    def test_cien_posts_join_the_creator_and_outlive_the_waiting_room(self):
        self.track("Example A - 音声あお/a.mp3"); self.track("Bea/b.mp3")
        post = "_cien_staging/cien/音声あお♡めいど/1001 〖サンプル有〗日記〖アミューズ♡プラン以上〗"
        self.picture(post + "/01.jpg")
        (self.root / post / "01.jpg.json").write_text('{"datePublished": "2024-05-06T10:00:00+09:00"}', encoding="utf-8")
        s = self.build()[post]
        self.assertEqual((s["creator"], s["title"], s["date"], s["kind"]), ("Example A - 音声あお", "日記", "2024-05-06", "cien"))
        shutil.rmtree(self.root / "_cien_staging")
        self.track("Bea/Pack/1.mp3"); self.picture("Bea/Pack/x.png")
        self.assertEqual(set(self.build()), {post, "Bea/Pack"})
        self.assertTrue((self.wiki / "Example A - 音声あお/_gallery" / (s["images"][0][0] + "_v.jpg")).is_file())

    def test_creator_names_match_only_when_one_folder_fits(self):
        who = ["Example B 音声みどり", "Example A - 音声あお", "Example C 音声あお"]
        self.assertEqual(gb.match_creator("音声みどり＠ASMR", who), who[0])
        self.assertEqual(gb.match_creator("音声あお♡めいど", who), "音声あお♡めいど")

    def test_deleted_pictures_leave_but_a_missing_library_changes_nothing(self):
        self.track("Ann/Pack/1.mp3"); a = self.picture("Ann/Pack/a.png"); self.picture("Bea/art/b.png")
        self.build()
        a.unlink()
        self.assertEqual(list(self.build()), ["Bea/art"])
        self.assertFalse((self.wiki / "Ann" / "_gallery.json").exists())
        self.assertEqual(list((self.wiki / "Ann" / "_gallery").iterdir()), [])
        away = self.root.with_name("away"); self.root.rename(away)
        self.assertEqual(gb.build_all(), 1)
        self.root.mkdir()                                         # an empty mount point where the library was
        self.assertEqual(gb.build_all(), 1)
        self.assertEqual(list(self.sets()), ["Bea/art"])

    def test_new_arrivals_are_dated_by_arrival_and_unchanged_runs_write_nothing(self):
        self.track("Ann/Old/1.mp3"); old = self.picture("Ann/Old/a.png"); os.utime(old, (1.6e9, 1.6e9))
        self.assertEqual(self.build()["Ann/Old"]["added"], "2020-09-13")
        index = self.wiki / "_gallery_index.json"; stamp = index.stat().st_mtime_ns
        self.build()
        self.assertEqual(index.stat().st_mtime_ns, stamp)
        self.track("Ann/New/1.mp3"); new = self.picture("Ann/New/b.png"); os.utime(new, (1.50003e9, 1.50003e9))
        sets = self.build()
        self.assertEqual(list(sets), ["Ann/New", "Ann/Old"])       # an old release bought today comes first
        self.assertEqual(sets["Ann/New"]["date"], "2017-07-14")

    def test_an_interrupted_first_run_does_not_make_old_stock_new(self):
        self.track("Ann/Old/1.mp3"); os.utime(self.picture("Ann/Old/a.png"), (1.6e9, 1.6e9))
        gb.build_creator("Ann")                                   # e.g. the run stopped after the first creator
        self.track("Bea/Old/1.mp3"); os.utime(self.picture("Bea/Old/b.png"), (1.6e9, 1.6e9))
        self.assertEqual({s["added"] for s in self.build().values()}, {"2020-09-13"})

    def test_cut_outs_get_a_light_background_and_broken_files_are_left_out(self):
        self.track("Ann/Pack/1.mp3")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black@0:s=300x300,format=rgba", "-frames:v", "1",
                        str(self.root / "Ann/Pack/clear.png")], check=True)
        (self.root / "Ann/Pack/broken.png").write_bytes(b"not a picture" * 40)
        s = self.build()["Ann/Pack"]
        self.assertEqual(len(s["images"]), 1)
        out = self.wiki / "Ann/_gallery" / (s["images"][0][0] + "_t.jpg")
        px = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-vf", "scale=1:1,format=gray", "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
        self.assertGreater(px[0], 200)


if __name__ == "__main__":
    unittest.main()
