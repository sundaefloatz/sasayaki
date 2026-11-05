"""Synthetic receipt/import contracts. No networks, models, or library reads."""
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
import ai_candidate_receipts as receipts
import collect_ai_candidates as collector
from ai_outputs import OutputStore


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="sasayaki-candidate-test-")
        self.base = Path(self.temporary.name)
        self.audio = self.base / "Creator" / "Nested" / "Track.MP3"
        self.audio.parent.mkdir(parents=True)
        self.audio.write_bytes(b"synthetic audio fixture, not decodable")
        self.outbox = self.base / "outbox"
        self.data = self.base / "data"
        self.data.mkdir()
        self.cues = [{"start": 0.12525, "end": 2.7504, "text": "Synthetic first line."},
                     {"start": 3, "end": 5.5, "text": "Synthetic second line."}]

    def tearDown(self):
        self.temporary.cleanup()

    def make(self, **changes):
        args = dict(audio_sha256=receipts.hash_audio(self.audio), model_id="fixture/whisper",
                    device="cpu", compute_type="int8", language="ja",
                    details={"requested_vad": True, "effective_vad": False,
                             "successful_decode_options": {"beam_size": 3, "vad_filter": False},
                             "hotwords_sha256": "b" * 64,
                             "runtime_versions": {"faster_whisper": "fixture"}})
        args.update(changes)
        return receipts.build_asr_receipt(copy.deepcopy(self.cues), **args)

    def spool(self, receipt=None, **kwargs):
        return receipts.spool_asr_receipt(receipt or self.make(), work_id="Creator/Nested/Track.MP3",
                                           outbox=self.outbox, **kwargs)

    def collect(self, paths, **kwargs):
        return collector.collect(inbox=self.outbox, data_root=self.data,
                                 receipts=[p.name for p in paths], synthetic=True, **kwargs)

    def assert_code(self, code, function, *args, **kwargs):
        with self.assertRaises(receipts.CandidateReceiptError) as caught:
            function(*args, **kwargs)
        self.assertEqual(code, caught.exception.code)

    def test_import_is_stdlib_only(self):
        script = ("import sys; sys.path.insert(0, sys.argv[1]); import ai_candidate_receipts; "
                  "assert 'paths' not in sys.modules; assert 'ai_outputs' not in sys.modules; "
                  "assert 'faster_whisper' not in sys.modules; print('ok')")
        result = subprocess.run([sys.executable, "-c", script, str(APP)], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("ok", result.stdout.strip())

    def test_catalog_identity_preserves_nested_path_case_and_extension(self):
        self.assertEqual("Creator/Nested/Track.MP3", receipts.catalog_work_id(self.audio, self.base))
        self.assert_code("INPUT_OUTSIDE_LIBRARY", receipts.catalog_work_id, self.audio, self.data)
        self.assertEqual("Creator/Nested/Track.MP3", receipts.normalize_work_id("Creator\\Nested\\Track.MP3"))

    def test_hash_matches_bytes_and_rejects_changed_snapshot(self):
        signature = receipts.file_signature(self.audio)
        self.assertEqual(hashlib.sha256(self.audio.read_bytes()).hexdigest(), receipts.hash_audio(self.audio, signature))
        self.audio.write_bytes(b"changed synthetic fixture")
        self.assert_code("INPUT_CHANGED", receipts.hash_audio, self.audio, signature)

    def test_hash_detects_file_replacement_during_read(self):
        signature = receipts.file_signature(self.audio)
        changed = (*signature[:2], signature[2] + 1, *signature[3:])
        with mock.patch.object(receipts, "file_signature", side_effect=[signature, changed]):
            self.assert_code("INPUT_CHANGED", receipts.hash_audio, self.audio)

    def test_raw_seconds_preserved_and_payload_milliseconds_deterministic(self):
        raw = self.make()
        path = self.spool(raw, endpoint_id="desktop-3090")
        envelope = receipts.validate_envelope(receipts.read_json(path))
        self.assertEqual(0.12525, envelope["receipt"]["cues"][0]["start"])
        self.assertEqual(125, envelope["payload"]["output"]["cues"][0]["start_ms"])
        self.assertEqual(2750, envelope["payload"]["output"]["cues"][0]["end_ms"])
        self.assertEqual(raw, envelope["receipt"])
        self.assertEqual("acoustic_transcription", envelope["payload"]["evidence_kind"])
        self.assertEqual("desktop-3090", envelope["payload"]["engine"]["endpoint_id"])
        self.assertNotIn("endpoint_id", raw["engine"])

    def test_receipt_detaches_caller_details(self):
        details = {"runtime_versions": {"faster_whisper": "fixture"}}
        raw = self.make(details=details)
        details["runtime_versions"]["faster_whisper"] = "changed"
        self.assertEqual("fixture", raw["parameters"]["details"]["runtime_versions"]["faster_whisper"])

    def test_bad_timing_and_empty_outputs_rejected(self):
        for start, end in [(False, 1), (float("nan"), 1), (0, float("inf")), (-1, 1), (2, 2), (3, 2)]:
            self.cues = [{"start": start, "end": end, "text": "Synthetic"}]
            self.assert_code("INVALID_TIMING", self.make)
        self.cues = []
        self.assert_code("INVALID_CUE_COUNT", self.make)

    def test_empty_normalization_requires_explicit_boolean_opt_in(self):
        self.assert_code("INVALID_CUE_COUNT", receipts.normalized_cues, [])
        self.assertEqual([], receipts.normalized_cues([], allow_empty=True))
        self.assert_code("INVALID_EMPTY_OPTION", receipts.normalized_cues, [], allow_empty=1)
        self.assert_code("INVALID_CUE_COUNT", receipts.normalized_cues, None, allow_empty=True)

    def test_confirmed_empty_receipt_validates_but_default_builder_still_refuses(self):
        self.cues = []
        details = {"decode_completed": True, "decoded_duration": 1.125}
        self.assert_code("INVALID_CUE_COUNT", self.make, details=details)
        receipt = self.make(details=details, allow_empty=True)
        self.assertEqual([], receipt["cues"])
        self.assertEqual(receipt, receipts.validate_receipt(receipt))
        self.assertEqual(1.125, receipt["parameters"]["details"]["decoded_duration"])

    def test_empty_receipt_requires_true_completion_and_positive_real_duration(self):
        self.cues = []
        for details in ({}, {"decode_completed": True}, {"decoded_duration": 1},
                        {"decode_completed": False, "decoded_duration": 1},
                        {"decode_completed": 1, "decoded_duration": 1},
                        {"decode_completed": True, "decoded_duration": False},
                        {"decode_completed": True, "decoded_duration": "1"},
                        {"decode_completed": True, "decoded_duration": 0},
                        {"decode_completed": True, "decoded_duration": -1}):
            with self.subTest(details=details):
                self.assert_code("EMPTY_DECODE_NOT_CONFIRMED", self.make, details=details, allow_empty=True)
        for duration in (float("nan"), float("inf")):
            self.assert_code("INVALID_DETAIL", self.make,
                             details={"decode_completed": True, "decoded_duration": duration}, allow_empty=True)

    def test_empty_receipt_markers_are_revalidated_after_tampering(self):
        self.cues = []
        raw = self.make(details={"decode_completed": True, "decoded_duration": 1}, allow_empty=True)
        raw["parameters"]["details"]["decode_completed"] = False
        self.assert_code("EMPTY_DECODE_NOT_CONFIRMED", receipts.validate_receipt, raw)

    def test_confirmed_empty_chunk_cannot_be_published_as_completed_whole_work(self):
        self.cues = []
        raw = self.make(details={"decode_completed": True, "decoded_duration": 5}, allow_empty=True)
        self.assert_code("EMPTY_ASR_CANDIDATE_UNSUPPORTED", receipts.candidate_payload, raw,
                         work_id="Creator/Nested/Track.MP3")
        self.assert_code("EMPTY_ASR_CANDIDATE_UNSUPPORTED", self.spool, raw)
        self.assertFalse(self.outbox.exists())
        response = {"candidate_status": "available_empty", "candidate_receipt": raw, "cues": []}
        self.assert_code("REMOTE_RECEIPT_UNAVAILABLE", receipts.spool_remote_asr_response, response,
                         audio_sha256=raw["audio_sha256"], work_id="Creator/Nested/Track.MP3", outbox=self.outbox)
        self.assertFalse(self.outbox.exists())

    def test_submillisecond_interval_cannot_be_invented(self):
        self.cues = [{"start": 0.0001, "end": 0.0002, "text": "Synthetic"}]
        self.assert_code("TIMING_BELOW_STORE_PRECISION", self.make)
        self.assert_code("TIMING_BELOW_STORE_PRECISION", self.spool)

    def test_whitespace_only_output_and_duplicate_cue_ids_rejected(self):
        self.cues[0]["text"] = "   "
        self.assert_code("INVALID_TEXT", self.make)
        self.cues[0]["text"] = "Synthetic"
        self.cues[0]["id"] = self.cues[1]["id"] = 1
        self.assert_code("INVALID_CUE_ID", self.make)

    def test_endpoint_labels_and_private_parameters(self):
        for label in ["http://host/v1", "Bearer secret", "a/b", "", "a" * 65]:
            self.assert_code("INVALID_ENDPOINT_LABEL", self.make, endpoint_id=label)
        for details in [{"api_key": "secret"}, {"successful_decode_options": {"hotwords": "secret"}},
                        {"value": "Bearer private"}, {"endpoint": "http://example.test"}]:
            self.assert_code("PRIVATE_PARAMETER_DENIED", self.make, details=details)

    def test_unknown_and_oversized_receipt_fields(self):
        raw = self.make()
        raw["unexpected"] = True
        self.assert_code("INVALID_FIELDS", receipts.validate_receipt, raw)
        self.assert_code("DETAILS_TOO_LARGE", self.make,
                         details={"k" + str(i): "x" * 900 for i in range(20)})

    def test_spool_idempotent_and_conflict_never_overwrites(self):
        raw = self.make()
        path = self.spool(raw)
        before = path.read_bytes()
        self.assertEqual(path, self.spool(raw))
        conflicting = copy.deepcopy(raw)
        conflicting["cues"][0]["text"] = "Different synthetic text"
        self.assert_code("IMMUTABLE_FILE_CONFLICT", self.spool, conflicting)
        self.assertEqual(before, path.read_bytes())
        self.assertEqual([], list(self.outbox.glob("*.tmp")))

    def test_atomic_link_failure_has_no_published_partial_file(self):
        raw = self.make()
        with mock.patch.object(receipts.os, "link", side_effect=OSError("synthetic fault")):
            self.assert_code("OUTBOX_UNAVAILABLE", self.spool, raw)
        self.assertFalse((self.outbox / (raw["receipt_id"] + ".candidate.json")).exists())
        self.assertEqual([], list(self.outbox.iterdir()))

    def test_crash_between_link_publication_and_staging_cleanup_recovers(self):
        raw = self.make()
        path = self.spool(raw)
        staging = path.with_name("." + path.name + "." + "b" * 32 + ".tmp")
        os.link(path, staging)
        self.assertEqual(2, path.stat().st_nlink)
        self.assertEqual(raw, receipts.read_json(path)["receipt"])
        self.assertFalse(staging.exists())
        self.assertEqual(1, path.stat().st_nlink)
        self.assertEqual(path, self.spool(raw))
        self.assertEqual(1, self.collect([path])["imported"])

    def test_envelope_tampering_even_with_updated_digest_is_rejected(self):
        envelope = receipts.read_json(self.spool())
        envelope["payload"]["engine"]["model_id"] = "false/model"
        envelope["payload_sha256"] = receipts.digest(envelope["payload"])
        self.assert_code("ENVELOPE_BINDING_MISMATCH", receipts.validate_envelope, envelope)

    def test_remote_receipt_binds_uploaded_bytes_and_response_cues(self):
        raw = self.make()
        response = {"candidate_status": "available", "candidate_receipt": raw, "cues": self.cues}
        result = receipts.spool_remote_asr_response(response, audio_sha256=raw["audio_sha256"],
                  work_id="Creator/Nested/Track.MP3", outbox=self.outbox)
        self.assertTrue(result.is_file())
        self.assert_code("REMOTE_AUDIO_MISMATCH", receipts.spool_remote_asr_response, response,
                         audio_sha256="0" * 64, work_id="Creator/Track.MP3", outbox=self.outbox)
        response["cues"][0]["text"] = "Different returned synthetic line"
        self.assert_code("REMOTE_CUES_MISMATCH", receipts.spool_remote_asr_response, response,
                         audio_sha256=raw["audio_sha256"], work_id="Creator/Track.MP3", outbox=self.outbox)

    def test_remote_unavailable_never_spools(self):
        self.assert_code("REMOTE_RECEIPT_UNAVAILABLE", receipts.spool_remote_asr_response,
                         {"candidate_status": "empty_output"}, audio_sha256="0" * 64,
                         work_id="Creator/Track.MP3", outbox=self.outbox)
        self.assertFalse(self.outbox.exists())

    def test_selected_import_replay_ack_and_no_canonical_or_review_changes(self):
        selected, ignored = self.spool(), self.spool()
        canonical = self.data / "canonical.srt"
        canonical.write_text("Synthetic canonical marker", encoding="utf-8")
        first = self.collect([selected])
        self.assertEqual({"selected": 1, "imported": 1, "replayed": 0, "acknowledged": 1, "pending": 0}, first)
        self.assertEqual({"selected": 1, "imported": 0, "replayed": 1, "acknowledged": 1, "pending": 0}, self.collect([selected]))
        self.assertFalse(ignored.with_name(ignored.name.replace(".candidate", ".ack")).exists())
        status = OutputStore(str(self.data)).status("Creator/Nested/Track.MP3")
        self.assertEqual(1, status["counts"]["completed"])
        self.assertEqual(0, status["counts"]["reviews"])
        self.assertEqual(0, status["counts"]["acceptances"])
        self.assertEqual("Synthetic canonical marker", canonical.read_text(encoding="utf-8"))

    def test_crash_after_store_insert_before_ack_replays_exactly(self):
        path = self.spool()
        with mock.patch.object(collector, "immutable_json", side_effect=RuntimeError("synthetic crash")):
            first = self.collect([path])
        self.assertEqual(1, first["pending"])
        self.assertFalse(path.with_name(path.name.replace(".candidate", ".ack")).exists())
        second = self.collect([path])
        self.assertEqual(1, second["replayed"])
        self.assertEqual(1, second["acknowledged"])

    def test_store_provenance_conflict_leaves_receipt_pending(self):
        path = self.spool()
        envelope = receipts.read_json(path)
        conflicting = copy.deepcopy(envelope["payload"])
        conflicting["engine"]["model_id"] = "different/producer"
        OutputStore(str(self.data)).create_run(conflicting)
        result = self.collect([path])
        self.assertEqual(1, result["pending"])
        self.assertEqual(0, result["acknowledged"])
        self.assertFalse(path.with_name(path.name.replace(".candidate", ".ack")).exists())

    def test_store_output_conflict_leaves_receipt_pending(self):
        path = self.spool()
        envelope = receipts.read_json(path)
        conflicting = copy.deepcopy(envelope["payload"])
        conflicting["output"]["cues"][0]["text"] = "Conflicting synthetic output"
        OutputStore(str(self.data)).create_run(conflicting)
        self.assertEqual(1, self.collect([path])["pending"])

    def test_spurious_ack_cannot_bypass_store_verification(self):
        path = self.spool()
        envelope = receipts.read_json(path)
        ack = {"version": 1, "run_id": envelope["payload"]["run_id"],
               "receipt_sha256": envelope["receipt_sha256"], "payload_sha256": envelope["payload_sha256"],
               "artifact_sha256": receipts.digest(envelope["payload"]["output"])}
        receipts.immutable_json(path.with_name(path.name.replace(".candidate", ".ack")), ack)
        self.assertEqual(1, self.collect([path])["imported"])

    def test_wrong_ack_blocks_import_and_remains_unmodified(self):
        path = self.spool()
        ack_path = path.with_name(path.name.replace(".candidate", ".ack"))
        receipts.immutable_json(ack_path, {"version": 1, "run_id": "0" * 32})
        before = ack_path.read_bytes()
        self.assertEqual(1, self.collect([path])["pending"])
        self.assertEqual(before, ack_path.read_bytes())

    def test_filename_must_bind_receipt_id(self):
        path = self.spool()
        renamed = path.with_name("0" * 32 + ".candidate.json")
        path.rename(renamed)
        self.assertEqual(1, self.collect([renamed])["pending"])

    def test_many_cues_exact_replay_pages(self):
        self.cues = [{"start": i * 2, "end": i * 2 + 1, "text": f"Synthetic cue {i}"} for i in range(251)]
        path = self.spool()
        self.assertEqual(1, self.collect([path])["imported"])
        self.assertEqual(1, self.collect([path])["replayed"])

    def test_duplicate_json_keys_rejected(self):
        path = self.base / "bad.json"
        path.write_text('{"version":1,"version":2}', encoding="utf-8")
        self.assert_code("DUPLICATE_JSON_KEY", receipts.read_json, path)

    def test_private_and_traversal_ids_rejected_before_io(self):
        for value in ["../Track.MP3", "/Track.MP3", "C:/Track.MP3", "Creator/Owner_Private/x", "Creator//x"]:
            self.assert_code("INVALID_WORK_ID", receipts.normalize_work_id, value)
        self.assert_code("PRIVATE_PATH_DENIED", receipts.checked_path, self.base / "Family_Private" / "x", missing=True, file=True)
        self.assert_code("ABSOLUTE_PATH_REQUIRED", receipts.checked_path, self.base / ".." / "x", missing=True, file=True)

    def test_symlink_and_hardlinked_receipt_rejected(self):
        path = self.spool()
        hardlink = self.outbox / ("0" * 32 + ".candidate.json")
        try:
            os.link(path, hardlink)
        except OSError:
            self.skipTest("Hard links unavailable")
        self.assert_code("INVALID_RECEIPT_FILE", receipts.read_json, path)
        hardlink.unlink()
        alias = self.base / "linked"
        try:
            alias.symlink_to(self.outbox, target_is_directory=True)
        except OSError:
            return  # Symlink privileges are commonly unavailable on Windows.
        self.assert_code("LINKED_PATH_DENIED", receipts.checked_path, alias)

    def test_collector_requires_explicit_selections_and_linux_or_temp_synthetic(self):
        path = self.spool()
        for names in [[], ["../" + path.name], [path.name, path.name]]:
            self.assert_code("INVALID_RECEIPT_SELECTION", collector.collect, inbox=self.outbox,
                             data_root=self.data, receipts=names, synthetic=True)
        with mock.patch.object(collector.sys, "platform", "win32"):
            self.assert_code("PRODUCTION_REQUIRES_LINUX", collector.collect, inbox=self.outbox,
                             data_root=self.data, receipts=[path.name])

    def test_cli_only_emits_aggregate_counters(self):
        path = self.spool()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = collector.main(["--inbox", str(self.outbox), "--data-root", str(self.data),
                                     "--receipt", path.name, "--synthetic"])
        self.assertEqual(0, result)
        body = output.getvalue()
        self.assertEqual(1, json.loads(body)["imported"])
        for forbidden in [str(self.base), "Creator", "Synthetic first", path.stem, "fixture/whisper"]:
            self.assertNotIn(forbidden, body)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = collector.main(["--private-invalid-flag", "secret"])
        self.assertEqual(2, result)
        self.assertNotIn("secret", output.getvalue())


if __name__ == "__main__":
    unittest.main()
