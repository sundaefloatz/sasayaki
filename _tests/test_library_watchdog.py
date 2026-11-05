"""Synthetic filesystem + real builder subprocess regressions; no owned media."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import library_watchdog as watcher
import library_inventory


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="sasayaki-watch-fixture-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "media"
        self.creator = self.root / "InventedCreator"
        self.creator.mkdir(parents=True)
        self.audio = self.creator / "original.m4a"
        self.audio.write_bytes(b"invented media; must not probe")
        self.data = self.base / "appdata"
        self.wiki = self.base / "research"
        self.out = self.base / "generated"
        self.env = {"SASAYAKI_ROOT": str(self.root), "SASAYAKI_DATA": str(self.data),
                    "SASAYAKI_WIKI": str(self.wiki)}
        self.environ = patch.dict(os.environ, self.env)
        self.environ.start()
        self.addCleanup(self.environ.stop)
        self.catalog = self.out / "catalog.json"
        self.receipt = self.out / library_inventory.RECEIPT_NAME

    def cli(self, out=True, root=None):
        command = [sys.executable, watcher.__file__, "--root", str(root or self.root)]
        if out:
            command += ["--out", str(self.out)]
        return subprocess.run(command, capture_output=True, text=True, timeout=30)

    def build(self):
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Library refreshed:", result.stdout)
        return result

    def stale(self):
        return watcher.is_stale(str(self.root), str(self.catalog))[0]

    def fingerprints(self):
        return {name: (hashlib.sha256((self.out / name).read_bytes()).hexdigest(),
                       (self.out / name).stat().st_mtime_ns)
                for name in (*watcher.ARTIFACTS, library_inventory.RECEIPT_NAME)}

    def rows(self):
        return json.loads(self.catalog.read_text(encoding="utf-8"))

    def test_real_second_run_skips_and_does_not_rewrite_any_output(self):
        self.build()
        first = self.fingerprints()
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Library up to date: 1 media files; outputs verified", result.stdout)
        self.assertNotIn("rebuilding", result.stdout)
        self.assertEqual(self.fingerprints(), first)
        self.assertFalse((self.out / "catalog.json.watch.json").exists())
        self.assertFalse((self.out / ".durations.json").exists())
        self.assertFalse(self.stale())

    def test_default_output_is_configured_wiki_not_custom_output(self):
        result = self.cli(out=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.wiki / "catalog.json").is_file())
        self.assertFalse(self.out.exists())
        self.assertFalse(watcher.is_stale(str(self.root))[0])

    def test_old_timestamp_add_delete_and_dlsite_default_rebuild(self):
        self.build()
        dlsite = self.root / "DLsite" / "Audio" / "Circle" / "Product" / "mp3"
        dlsite.mkdir(parents=True)
        (dlsite / "old.mp3").write_bytes(b"invented dlsite")
        os.utime(dlsite / "old.mp3", (1, 1))
        self.assertTrue(self.stale())
        self.build()
        self.assertEqual({row["creator"] for row in self.rows()}, {"InventedCreator", "DLsite"})
        self.audio.unlink()
        self.assertTrue(self.stale())
        self.build()
        self.assertEqual(len(self.rows()), 1)

    def test_real_subtitle_cover_research_metadata_updates_without_media_change(self):
        self.build()
        original_media = watcher.media_snapshot(str(self.root))["files"]
        mirror = self.data / "derived" / "InventedCreator" / "original"
        mirror.mkdir(parents=True)
        (mirror / "ja.srt").write_text("\n".join(
            f"{i}\n00:00:0{i},000 --> 00:00:0{i + 1},000\nInvented cue\n"
            for i in range(1, 5)), encoding="utf-8")
        (mirror / "en.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nInvented\n", encoding="utf-8")
        self.assertTrue(self.stale())
        self.build()
        self.assertTrue(self.rows()[0]["ja"])
        self.assertTrue(self.rows()[0]["en"])
        (self.creator / "original.png").write_bytes(b"invented cover existence only")
        research = self.wiki / "InventedCreator"
        research.mkdir(parents=True)
        (research / "original.md").write_text("Invented wiki", encoding="utf-8")
        (research / "_profile.md").write_text("Invented profile", encoding="utf-8")
        self.assertTrue(self.stale())
        self.build()
        self.assertTrue(self.rows()[0]["cover"])
        self.assertTrue(self.rows()[0]["wiki"])
        self.assertEqual(watcher.media_snapshot(str(self.root))["files"], original_media)
        (mirror / "en.srt").unlink()
        self.assertTrue(self.stale())
        self.build()
        self.assertFalse(self.rows()[0]["en"])

    def test_ignored_folders_and_unrelated_metadata_do_not_invalidate(self):
        self.build()
        for name in ("_cien_staging", "the owner 2", "models", ".hidden"):
            directory = self.root / name
            directory.mkdir()
            (directory / "clip.m4a").write_bytes(b"not catalog media")
        (self.creator / "readme.txt").write_text("Unrelated invented note")
        self.data.mkdir(exist_ok=True)
        (self.data / "log.txt").write_text("Invented operational log")
        self.assertFalse(self.stale())

    def test_missing_corrupt_and_partial_outputs_all_rebuild(self):
        self.build()
        for name in watcher.ARTIFACTS:
            with self.subTest(name=name):
                (self.out / name).unlink()
                self.assertTrue(self.stale())
                self.build()
                (self.out / name).write_bytes(b"{partial")
                self.assertTrue(self.stale())
                self.build()
                self.assertFalse(self.stale())

    def test_invalid_receipt_cannot_certify_partial_output(self):
        self.build()
        receipt = json.loads(self.receipt.read_text())
        receipt["artifacts"].pop("stats.json")
        self.receipt.write_text(json.dumps(receipt))
        self.assertTrue(self.stale())
        self.build()
        # Even a matching hash cannot certify an invalid generated JSON shape.
        self.catalog.write_text("{}")
        receipt = json.loads(self.receipt.read_text())
        receipt["artifacts"]["catalog.json"] = hashlib.sha256(self.catalog.read_bytes()).hexdigest()
        self.receipt.write_text(json.dumps(receipt))
        self.assertTrue(self.stale())

    def test_failed_timeout_and_fake_success_never_write_receipt(self):
        self.build()
        before = self.receipt.read_bytes()
        (self.creator / "extra.mp3").write_bytes(b"invented new media")
        for failure in (subprocess.CompletedProcess([], 1), subprocess.CompletedProcess([], 0),
                        subprocess.TimeoutExpired([], 600)):
            with self.subTest(failure=type(failure).__name__):
                kwargs = {"side_effect": failure} if isinstance(failure, Exception) else {"return_value": failure}
                with patch.object(watcher.subprocess, "run", **kwargs), contextlib.redirect_stdout(io.StringIO()):
                    self.assertFalse(watcher.rebuild(str(self.root), out=str(self.out)))
                self.assertEqual(self.receipt.read_bytes(), before)
                self.assertTrue(self.stale())

    def test_real_build_followed_by_source_mutation_is_not_certified(self):
        self.build()
        actual_run = subprocess.run
        def mutate_after_build(*args, **kwargs):
            result = actual_run(*args, **kwargs)
            (self.creator / "arrived-during-build.mp3").write_bytes(b"invented race")
            return result
        with patch.object(watcher.subprocess, "run", side_effect=mutate_after_build), contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(watcher.rebuild(str(self.root), out=str(self.out)))
        self.assertTrue(self.stale())
        self.build()
        self.assertEqual(len(self.rows()), 2)

    def test_unavailable_root_refuses_before_creating_output(self):
        with self.assertRaises(OSError):
            watcher.is_stale(str(self.root / "unavailable"), str(self.catalog))
        result = self.cli(root=self.root / "unavailable")
        self.assertEqual(result.returncode, 1)
        self.assertIn("refresh refused", result.stdout)
        self.assertNotIn(str(self.root), result.stdout + result.stderr)
        self.assertFalse(self.out.exists())

    def test_real_watchdog_overlap_skips_and_lock_releases(self):
        with watcher.watchdog_lock(str(self.out)):
            result = self.cli()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), "SKIP: another library watchdog is running")
        self.assertFalse(self.receipt.exists())
        self.build()

    def test_manual_builder_lock_prevents_overlapping_publication(self):
        self.build()
        before = self.fingerprints()
        (self.creator / "new.mp3").write_bytes(b"invented")
        with library_inventory.build_lock(str(self.out)):
            result = self.cli()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("failed or is busy", result.stdout)
        self.assertEqual(self.fingerprints(), before)
        self.build()

    def test_default_does_not_request_durations_and_logs_only_aggregates(self):
        self.build()
        with patch.object(watcher.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertTrue(watcher.rebuild(str(self.root), out=str(self.out)))
        self.assertNotIn("--durations", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(output.getvalue().strip(), "Library refreshed: 1 media files; outputs verified")
        self.assertTrue(watcher.is_stale(str(self.root), str(self.catalog), durations=True)[0])

    def test_private_output_rejected_before_any_creation_or_read(self):
        # Names are only strings: no private directory is created or accessed.
        for name in ("Owner_Private", "Family_Private", "Private_Tier"):
            with self.subTest(name=name):
                with patch.object(watcher.os, "makedirs") as mkdir, patch("builtins.open") as opened:
                    with self.assertRaises(OSError):
                        watcher.rebuild(str(self.root), out=str(self.base / name / "generated"))
                mkdir.assert_not_called()
                opened.assert_not_called()

    def test_non_file_receipt_artifacts_and_lock_are_refused(self):
        self.build()
        for name in (*watcher.ARTIFACTS, library_inventory.RECEIPT_NAME):
            with self.subTest(name=name):
                target = self.out / name
                old = target.read_bytes()
                target.unlink()
                target.mkdir()
                try:
                    with self.assertRaises(OSError):
                        self.stale()
                finally:
                    target.rmdir()
                    target.write_bytes(old)
        lock = self.out / watcher.WATCH_LOCK
        lock.unlink()
        lock.mkdir()
        result = self.cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("refresh refused", result.stdout)


if __name__ == "__main__":
    unittest.main()
