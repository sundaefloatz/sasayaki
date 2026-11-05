"""Invented filesystem fixtures and real PowerShell with a fake ASR helper.

No model imports, inference, network, or real library/catalog content is used.
ffmpeg/ffprobe, when installed, only inspect deliberately invalid fixture bytes.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
import transcription_capture as capture


class CaptureValidation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="synthetic-capture-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root, self.data = self.base / "library", self.base / "data"
        self.creator = self.root / "Creator's 音"
        self.creator.mkdir(parents=True)
        self.data.mkdir()
        self.audio = self.creator / "Track.wav"
        self.audio.write_bytes(b"invented nonmedia placeholder")
        self.outbox = self.data / "ai-candidate-inbox" / "one-job"

    def validate(self, **changes):
        values = dict(input_path=self.creator, catalog_root=self.root, outbox=self.outbox,
                      configured_root=self.root, configured_data=self.data)
        values.update(changes)
        return capture.validate_capture(**values)

    def resolver(self, audio, extension, make=False):
        self.assertFalse(make)
        return self.data / "derived" / Path(audio).stem / extension

    def selected(self, files=None, **changes):
        values = dict(input_path=self.creator, catalog_root=self.root, outbox=self.outbox,
                      files=[str(self.audio)] if files is None else files, configured_root=self.root,
                      configured_data=self.data, artifact_resolver=self.resolver)
        values.update(changes)
        return capture.validate_selected(**values)

    def assert_code(self, code, method, **kwargs):
        with self.assertRaises(capture.CaptureError) as caught:
            method(**kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_canonical_strings_and_no_scans_or_mutation(self):
        with mock.patch.object(capture, "runtime_paths", side_effect=AssertionError("Explicit roots only")), \
                mock.patch.object(Path, "iterdir", side_effect=AssertionError("No scanning")), \
                mock.patch.object(Path, "mkdir", side_effect=AssertionError("No mutation")):
            result = self.validate()
        self.assertEqual(result, {"input_path": str(self.creator), "catalog_root": str(self.root),
                                  "candidate_outbox": str(self.outbox)})
        self.assertFalse(self.outbox.exists())

    def test_single_file_is_valid(self):
        self.assertEqual(self.validate(input_path=self.audio)["input_path"], str(self.audio))
        self.assertEqual(self.selected(input_path=self.audio)["selected_count"], 1)

    def test_configured_root_mismatch(self):
        other = self.base / "other"
        other.mkdir()
        self.assert_code("CAPTURE_CATALOG_ROOT_MISMATCH", self.validate, configured_root=other)

    def test_source_outside_catalog(self):
        self.assert_code("CAPTURE_INPUT_OUTSIDE_ROOT", self.validate, input_path=self.data)

    def test_relative_parent_and_private_paths_are_refused_without_open(self):
        for path in ("relative", str(self.root / ".." / "library"), str(self.root / "Owner_Private" / "never-open")):
            with self.subTest(path=path), self.assertRaises(capture.CaptureError):
                self.validate(input_path=path)

    def test_outbox_must_be_disjoint_from_media_in_both_directions(self):
        for path in (self.root, self.creator / "receipts", self.base):
            with self.subTest(path=path):
                self.assert_code("CAPTURE_OUTBOX_OVERLAPS_MEDIA", self.validate, outbox=path)

    def test_outbox_must_be_disjoint_from_derived_not_all_data(self):
        for path in (self.data, self.data / "derived", self.data / "derived" / "inbox"):
            with self.subTest(path=path):
                self.assert_code("CAPTURE_OUTBOX_OVERLAPS_OUTPUT", self.validate, outbox=path)
        self.validate()

    def test_selected_file_outside_initial_scope_is_refused(self):
        other = self.root / "Other.wav"
        other.write_bytes(b"another invented placeholder")
        self.assert_code("CAPTURE_SELECTED_FILE_OUTSIDE_SCOPE", self.selected, files=[str(other)])

    def test_missing_directory_or_duplicate_selected_items_are_refused(self):
        for files in ([str(self.creator)], [str(self.creator / "missing.wav")], [str(self.audio)] * 2):
            with self.subTest(files=files), self.assertRaises(capture.CaptureError):
                self.selected(files=files)

    def test_selected_canonical_collisions_fail_before_mkdir(self):
        nested = self.creator / "Nested"
        nested.mkdir()
        twin = nested / "Track.flac"
        twin.write_bytes(b"different invented placeholder")
        self.assert_code("CAPTURE_CANONICAL_COLLISION", self.selected, files=[str(self.audio), str(twin)])
        self.assertFalse((self.data / "derived").exists())

    def test_explicit_output_must_be_disjoint_from_outbox(self):
        for out_dir in (self.outbox, self.outbox.parent, self.outbox / "output"):
            with self.subTest(out_dir=out_dir):
                self.assert_code("CAPTURE_OUTBOX_OVERLAPS_OUTPUT", self.selected, out_dir=out_dir)
        self.selected(out_dir=self.data / "custom-output")

    def test_linked_source_or_output_is_refused(self):
        link = self.base / "linked"
        try:
            link.symlink_to(self.creator, target_is_directory=True)
        except OSError:
            self.skipTest("Symlink privilege unavailable")
        with self.assertRaises(capture.CaptureError):
            self.validate(input_path=link)
        with self.assertRaises(capture.CaptureError):
            self.validate(outbox=link / "outbox")

    def test_empty_and_oversized_selections_fail(self):
        for files in ([], [str(self.audio)] * (capture.MAX_FILES + 1)):
            with self.subTest(count=len(files)), self.assertRaises(capture.CaptureError):
                self.selected(files=files, input_path=self.audio)


FAKE_HELPER = '''import json, os, sys
from pathlib import Path
cfg=json.loads(Path(sys.argv[1]).read_text(encoding="utf-8-sig"))
Path(os.environ["SYNTHETIC_CONFIG_LOG"]).write_text(json.dumps(cfg,ensure_ascii=False),encoding="utf-8")
if os.environ.get("SYNTHETIC_HELPER_FAIL"):
    if cfg.get("candidate_outbox"):
        Path(cfg["candidate_outbox"],"retained.marker").write_text("invented partial completion")
    sys.exit(17)
print("DONE")
'''


class PowerShellCapture(unittest.TestCase):
    def setUp(self):
        CaptureValidation.setUp(self)
        self.pwsh = shutil.which("pwsh")
        if not self.pwsh:
            self.skipTest("PowerShell 7 unavailable")
        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            self.skipTest("Fixture ffmpeg/ffprobe tools unavailable")
        self.app = self.base / "app"
        self.app.mkdir()
        for name in ("New-SubtitledVideo.ps1", "transcription_capture.py", "ai_candidate_receipts.py", "paths.py"):
            shutil.copyfile(APP / name, self.app / name)
        (self.app / "fw_transcribe.py").write_text(FAKE_HELPER, encoding="utf-8")
        self.log = self.base / "helper-config.json"
        self.env = dict(os.environ, SASAYAKI_ROOT=str(self.root), SASAYAKI_DATA=str(self.data),
            SASAYAKI_WIKI=str(self.base / "wiki"), SASAYAKI_WIKI_SKILL=str(self.base / "skill"),
            SYNTHETIC_CONFIG_LOG=str(self.log), PYTHONDONTWRITEBYTECODE="1", TEMP=str(self.base),
            PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""))

    def run_script(self, extra=(), *, capture_mode=True, env=None, force=True):
        command = [self.pwsh, "-NoProfile", "-NonInteractive", "-File", str(self.app / "New-SubtitledVideo.ps1"),
                   "-Path", str(self.creator), "-SubsOnly", "-AudioOnly"]
        if force:
            command.append("-Force")
        command.extend(map(str, extra))
        if capture_mode:
            command.extend(["-CandidateOutbox", str(self.outbox), "-CatalogRoot", str(self.root)])
        return subprocess.run(command, cwd=self.app, env=env or self.env, capture_output=True,
                              text=True, encoding="utf-8", timeout=30)

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_real_launcher_preserves_default_config_plus_two_fields(self):
        self.assert_success(self.run_script(capture_mode=False))
        legacy = json.loads(self.log.read_text(encoding="utf-8"))
        self.assertEqual(legacy["tasks"], ["transcribe", "translate"])
        self.assertNotIn("candidate_outbox", legacy)
        self.assert_success(self.run_script())
        recorded = json.loads(self.log.read_text(encoding="utf-8"))
        self.assertEqual(recorded.pop("candidate_outbox"), str(self.outbox))
        self.assertEqual(recorded.pop("catalog_root"), str(self.root))
        self.assertEqual(recorded, legacy)
        self.assertTrue(self.outbox.is_dir())

    def test_animewhisper_retains_transcription_only_and_model_path(self):
        model = self.app / "models" / "invented-ct2"
        model.mkdir(parents=True)
        (model / "model.bin").write_bytes(b"not a real model; fake helper never reads it")
        self.assert_success(self.run_script(["-Engine", "animewhisper", "-Model", model]))
        config = json.loads(self.log.read_text(encoding="utf-8"))
        self.assertEqual(config["tasks"], ["transcribe"])
        self.assertEqual(config["model"], str(model))
        self.assertIsNone(config["items"][0]["srt_translate"])

    def test_unsupported_capture_fails_before_helper_or_output_creation(self):
        for options, error in ((["-Engine", "parakeet"], "CAPTURE_ENGINE_UNSUPPORTED"),
                               (["-Subs", "en"], "CAPTURE_TRANSLATION_ONLY_UNSUPPORTED")):
            with self.subTest(options=options):
                result = self.run_script(options)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
                self.assertFalse(self.log.exists())
                self.assertFalse((self.data / "derived").exists())

    def test_root_mismatch_blocks_before_enumeration_or_art_mutation(self):
        other = self.base / "other-library"
        other.mkdir()
        result = self.run_script(env=dict(self.env, SASAYAKI_ROOT=str(other)))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CAPTURE_CATALOG_ROOT_MISMATCH", result.stderr)
        self.assertFalse(self.log.exists())
        self.assertFalse((self.data / "derived").exists())

    def test_missing_pair_fails_before_helper(self):
        result = self.run_script(["-CandidateOutbox", self.outbox], capture_mode=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CAPTURE_PATH_PAIR_REQUIRED", result.stderr)
        self.assertFalse(self.log.exists())

    def test_partial_helper_failure_is_not_success_and_retains_output(self):
        result = self.run_script(env=dict(self.env, SYNTHETIC_HELPER_FAIL="1"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already-spooled receipts are retained", result.stdout)
        self.assertEqual((self.outbox / "retained.marker").read_text(), "invented partial completion")
        self.assertNotIn("SubsOnly: done", result.stdout)

    def test_existing_subtitles_report_no_new_candidate_without_model(self):
        target = self.data / "derived" / self.creator.name / "Track"
        target.mkdir(parents=True)
        for language in ("ja", "en"):
            (target / (language + ".srt")).write_text("invented existing subtitle", encoding="utf-8")
        result = self.run_script(force=False)
        self.assert_success(result)
        self.assertIn("0 transcription(s) scheduled; 1 file(s) skipped/no new candidate", result.stdout)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.outbox.exists())

    def test_capture_temp_config_does_not_depend_on_TEMP_environment(self):
        environment = self.env.copy()
        environment.pop("TEMP", None)
        self.assert_success(self.run_script(env=environment))

    def test_translation_only_pending_does_not_claim_candidate(self):
        target = self.data / "derived" / self.creator.name / "Track"
        target.mkdir(parents=True)
        (target / "ja.srt").write_text("invented existing subtitle", encoding="utf-8")
        result = self.run_script(force=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CAPTURE_NO_PENDING_TRANSCRIPTION", result.stderr)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.outbox.exists())

    def test_validator_cli_refuses_duplicate_fields_and_unknown_keys(self):
        payload = dict(input_path=str(self.creator), catalog_root=str(self.root), outbox=str(self.outbox))
        valid = json.dumps(payload)
        for value, code in ((valid[:-1] + ', "outbox":"ignored"}', "CAPTURE_DUPLICATE_JSON_KEY"),
                            (json.dumps({**payload, "python": "ignored"}), "CAPTURE_FIELDS_INVALID")):
            with self.subTest(code=code):
                result = subprocess.run([sys.executable, str(self.app / "transcription_capture.py")],
                    input=value, text=True, encoding="utf-8", capture_output=True, cwd=self.app,
                    env=self.env, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(json.loads(result.stdout), {"ok": False, "error": code})
                self.assertFalse(self.log.exists())
                self.assertFalse(self.outbox.exists())

    def test_recursive_same_stem_collision_refused_before_art_creation(self):
        nested = self.creator / "Nested"
        nested.mkdir()
        (nested / "Track.flac").write_bytes(b"another deliberately invalid media placeholder")
        result = self.run_script(["-Recurse"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CAPTURE_CANONICAL_COLLISION", result.stderr)
        self.assertFalse(self.log.exists())
        self.assertFalse((self.data / "derived").exists())


if __name__ == "__main__":
    unittest.main()
