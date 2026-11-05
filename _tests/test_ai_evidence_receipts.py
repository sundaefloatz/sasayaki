"""Synthetic v2 evidence/import cases; legacy v1 tests run separately unchanged."""
import base64
import contextlib
import copy
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
from uuid import uuid4

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
import ai_candidate_receipts as legacy
import ai_evidence_receipts as evidence
import ai_outputs
import collect_ai_candidates as collector


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="sasayaki-evidence-test-")
        self.base = Path(self.temporary.name)
        self.outbox = self.base / "outbox"
        self.data = self.base / "data"
        self.data.mkdir()

    def tearDown(self):
        self.temporary.cleanup()

    def research(self, text="Synthetic research brief.", **changes):
        value = {"run_id": uuid4().hex, "work_id": "Fixture/Nested/Track.MP3", "role": "research",
                 "engine": {"model_id": "fixture/model", "runtime": "fixture", "endpoint_id": "fixture-local"},
                 "parameters": {"operation": "preprocessing_brief", "input_scope": "title_profile_sidecar_metadata"},
                 "prompt_sha256": "a" * 64, "inputs": [{"kind": "metadata", "sha256": "b" * 64}],
                 "evidence_kind": "text_derived", "output": {"text": text}, "language": "en"}
        value.update(changes)
        return value

    def sound(self, *, detections=False):
        return self.research(role="sound_cues", evidence_kind="acoustic_detection", language="und",
                    engine={"model_id": "fixture/clap", "runtime": "transformers"},
                    inputs=[{"kind": "audio", "sha256": "c" * 64}],
                    output={"cues": ([{"cue_id": "1", "start_ms": 0, "end_ms": 5000, "text": "Synthetic tapping"}]
                                     if detections else [])},
                    coverage={"decoded_complete": True, "decoded_duration_ms": 10000,
                              "windows_total": 2, "windows_scored": 1 if detections else 0,
                              "windows_skipped": 1 if detections else 2,
                              "outcome": "detections" if detections else "no_detections"})

    def spool(self, payload=None, raw_output=None):
        return evidence.spool_evidence_candidate(payload or self.research(), outbox=self.outbox, raw_output=raw_output)

    def collect(self, *paths):
        return collector.collect(inbox=self.outbox, data_root=self.data, receipts=[p.name for p in paths], synthetic=True)

    def assert_code(self, code, function, *args, **kwargs):
        with self.assertRaises(legacy.CandidateReceiptError) as caught:
            function(*args, **kwargs)
        self.assertEqual(code, caught.exception.code)

    def test_pure_validation_normalizes_without_store_or_input_mutation(self):
        original = self.research()
        before = copy.deepcopy(original)
        with mock.patch.object(ai_outputs, "OutputStore", side_effect=AssertionError("No DB permitted")):
            path = self.spool(original)
        saved = evidence.validate_evidence_envelope(legacy.read_json(path))
        self.assertEqual(before, original)
        self.assertEqual(2, saved["version"])
        self.assertEqual("completed", saved["payload"]["status"])
        self.assertEqual([], saved["payload"]["output"]["cues"])
        self.assertFalse((self.data / "ai_outputs").exists())

    def test_missing_run_id_assigned_once_in_saved_envelope(self):
        payload = self.research()
        del payload["run_id"]
        path = self.spool(payload)
        saved = legacy.read_json(path)
        self.assertEqual(saved["receipt"]["receipt_id"], saved["payload"]["run_id"])
        self.assertEqual(saved["payload"]["run_id"] + ".candidate.json", path.name)
        self.assertNotIn("run_id", payload)

    def test_stable_run_replay_preserves_first_timestamp_and_bytes(self):
        payload = self.research()
        raw = {"fixture": "private synthetic model response"}
        path = self.spool(payload, raw)
        before = path.read_bytes()
        with mock.patch.object(evidence, "datetime", wraps=evidence.datetime) as clock:
            self.assertEqual(path, self.spool(payload, raw))
            clock.now.assert_not_called()
        self.assertEqual(before, path.read_bytes())

    def test_matching_race_winner_is_replayed_despite_different_timestamp(self):
        payload = self.research()
        original = evidence.immutable_json
        def concurrent_winner(path, value):
            other = copy.deepcopy(value)
            other["receipt"]["created_at"] = "2026-01-01T00:00:00.000000Z"
            other["receipt_sha256"] = legacy.digest(other["receipt"])
            original(path, other)
            raise legacy.CandidateReceiptError("IMMUTABLE_FILE_CONFLICT")
        with mock.patch.object(evidence, "immutable_json", side_effect=concurrent_winner):
            path = self.spool(payload, "Synthetic raw")
        self.assertEqual("2026-01-01T00:00:00.000000Z", legacy.read_json(path)["receipt"]["created_at"])

    def test_raw_bytes_retained_losslessly_and_hashed_as_original_bytes(self):
        raw = b'{"fixture":"\xff\x00","whitespace": true}\n'
        saved = legacy.read_json(self.spool(raw_output=raw))
        descriptor = saved["receipt"]["raw_output"]
        self.assertEqual("bytes", descriptor["kind"])
        self.assertEqual(raw, base64.b64decode(descriptor["data"], validate=True))
        self.assertEqual(hashlib.sha256(raw).hexdigest(), saved["receipt"]["raw_output_sha256"])
        evidence.validate_evidence_envelope(saved)

    def test_raw_text_and_json_have_distinct_honest_descriptors(self):
        for raw, kind in [("Synthetic 日本語", "text"), ({"nested": [1, False, "Synthetic"]}, "json")]:
            saved = legacy.read_json(self.spool(raw_output=raw))
            self.assertEqual(kind, saved["receipt"]["raw_output"]["kind"])
            self.assertEqual(raw, saved["receipt"]["raw_output"]["data"])
            evidence.validate_evidence_envelope(saved)

    def test_raw_bounds_and_nonfinite_json_rejected(self):
        with mock.patch.object(evidence, "MAX_RAW_BYTES", 16):
            for raw in [b"x" * 17, "x" * 17, {"text": "x" * 17}]:
                self.assert_code("RAW_OUTPUT_TOO_LARGE", self.spool, raw_output=raw)
        self.assert_code("INVALID_JSON", self.spool, raw_output={"value": float("nan")})
        self.assertFalse(self.outbox.exists())

    def test_same_id_changed_raw_or_provenance_does_not_overwrite(self):
        payload = self.research()
        path = self.spool(payload, "first synthetic response")
        before = path.read_bytes()
        self.assert_code("IMMUTABLE_FILE_CONFLICT", self.spool, payload, "second synthetic response")
        payload["engine"]["model_id"] = "fixture/different"
        self.assert_code("IMMUTABLE_FILE_CONFLICT", self.spool, payload, "first synthetic response")
        self.assertEqual(before, path.read_bytes())

    def test_raw_binding_mismatch_detected_even_if_receipt_hash_updated(self):
        saved = legacy.read_json(self.spool(raw_output=b"synthetic raw"))
        saved["receipt"]["raw_output"]["data"] = base64.b64encode(b"other raw").decode()
        saved["receipt_sha256"] = legacy.digest(saved["receipt"])
        self.assert_code("RAW_OUTPUT_BINDING_MISMATCH", evidence.validate_evidence_envelope, saved)

    def test_payload_binding_timestamp_and_adapter_checks(self):
        saved = legacy.read_json(self.spool())
        malformed = copy.deepcopy(saved)
        malformed["payload"]["engine"]["model_id"] = "fixture/forged"
        malformed["payload_sha256"] = legacy.digest(malformed["payload"])
        self.assert_code("EVIDENCE_BINDING_MISMATCH", evidence.validate_evidence_envelope, malformed)
        malformed = copy.deepcopy(saved)
        malformed["receipt"]["created_at"] = "2026-01-01T00:00:00"
        self.assert_code("INVALID_EVIDENCE_TIMESTAMP", evidence.validate_evidence_envelope, malformed)
        malformed = copy.deepcopy(saved)
        malformed["receipt"]["adapter_version"] = True
        self.assert_code("INVALID_EVIDENCE_ADAPTER", evidence.validate_evidence_envelope, malformed)

    def test_payload_must_be_exact_normalized_form_when_read(self):
        saved = legacy.read_json(self.spool())
        del saved["payload"]["status"]
        saved["payload_sha256"] = legacy.digest(saved["payload"])
        saved["receipt"]["payload_sha256"] = saved["payload_sha256"]
        saved["receipt_sha256"] = legacy.digest(saved["receipt"])
        self.assert_code("EVIDENCE_BINDING_MISMATCH", evidence.validate_evidence_envelope, saved)

    def test_store_rules_reject_wrong_evidence_and_credentials_before_spooling(self):
        self.assert_code("INVALID_EVIDENCE_PAYLOAD", self.spool,
                         self.research(evidence_kind="acoustic_detection"))
        self.assert_code("INVALID_EVIDENCE_PAYLOAD", self.spool,
                         self.research(parameters={"api_key": "synthetic secret"}))
        self.assertFalse(self.outbox.exists())

    def test_research_text_import_and_replay_reads_all_pages(self):
        text = "Synthetic 日本語 line.\n" * 1300
        path = self.spool(self.research(text))
        first = self.collect(path)
        self.assertEqual(1, first["imported"])
        self.assertEqual(1, first["acknowledged"])
        self.assertEqual(1, self.collect(path)["replayed"])
        saved = legacy.read_json(path)
        store = ai_outputs.OutputStore(str(self.data))
        manifest = store.get_run(saved["payload"]["work_id"], saved["payload"]["run_id"])
        self.assertEqual(len(text), manifest["text_characters"])
        self.assertEqual({"completed": 1, "failed": 0, "reviews": 0, "acceptances": 0},
                         store.status(saved["payload"]["work_id"])["counts"])

    def test_full_text_readback_detects_late_page_mismatch(self):
        payload = self.research("S" * 18000)
        path = self.spool(payload)
        self.assertEqual(1, self.collect(path)["imported"])
        store = ai_outputs.OutputStore(str(self.data))
        real = store.get_text
        def bad_page(*args, **kwargs):
            result = real(*args, **kwargs)
            if kwargs.get("offset") == 16000:
                result["text"] = "Changed" + result["text"][7:]
            return result
        with mock.patch.object(store, "get_text", side_effect=bad_page):
            self.assert_code("STORE_REPLAY_CONFLICT", collector.collect_one, store, self.outbox, path.name)

    def test_successful_no_detection_scan_imports_with_no_sentinel_cue(self):
        path = self.spool(self.sound(), {"ranges": [], "decoded_sample_count": 480000})
        self.assertEqual(1, self.collect(path)["imported"])
        saved = legacy.read_json(path)["payload"]
        store = ai_outputs.OutputStore(str(self.data))
        self.assertEqual([], store.get_cues(saved["work_id"], saved["run_id"])["cues"])
        self.assertEqual("no_detections", store.get_run(saved["work_id"], saved["run_id"])["coverage"]["outcome"])
        self.assertEqual(1, self.collect(path)["replayed"])

    def test_nonempty_sound_detection_imports_exact_coverage(self):
        path = self.spool(self.sound(detections=True))
        self.assertEqual(1, self.collect(path)["imported"])
        self.assertEqual(1, self.collect(path)["replayed"])

    def test_coverage_only_conflict_stays_pending(self):
        path = self.spool(self.sound(detections=True))
        payload = copy.deepcopy(legacy.read_json(path)["payload"])
        payload["coverage"]["windows_scored"] = 2
        payload["coverage"]["windows_skipped"] = 0
        ai_outputs.OutputStore(str(self.data)).create_run(payload)
        self.assertEqual(1, self.collect(path)["pending"])
        self.assertFalse(path.with_name(path.name.replace(".candidate", ".ack")).exists())

    def test_failure_runs_import_and_verify_failure_metadata(self):
        payload = self.research(status="failed", output={}, failure={"code": "FIXTURE_FAILED", "message": "Synthetic failure"})
        path = self.spool(payload)
        self.assertEqual(1, self.collect(path)["imported"])
        self.assertEqual(1, self.collect(path)["replayed"])
        saved = legacy.read_json(path)["payload"]
        self.assertEqual("failed", ai_outputs.OutputStore(str(self.data)).get_run(saved["work_id"], saved["run_id"])["status"])

    def test_failure_metadata_conflict_not_accepted_by_same_empty_output_hash(self):
        payload = self.research(status="failed", output={}, failure={"code": "FIXTURE_FAILED", "message": "Synthetic failure"})
        path = self.spool(payload)
        saved = copy.deepcopy(legacy.read_json(path)["payload"])
        saved["failure"]["code"] = "OTHER_FAILURE"
        ai_outputs.OutputStore(str(self.data)).create_run(saved)
        self.assertEqual(1, self.collect(path)["pending"])

    def test_v1_and_v2_import_together_and_v1_ack_contract_unchanged(self):
        raw = legacy.build_asr_receipt([{"start": 0, "end": 1, "text": "Synthetic ASR"}],
              audio_sha256="d" * 64, model_id="fixture/whisper", device="cpu", compute_type="int8", details={}, language="ja")
        v1 = legacy.spool_asr_receipt(raw, work_id="Fixture/Nested/Track.MP3", outbox=self.outbox)
        v2 = self.spool()
        result = self.collect(v1, v2)
        self.assertEqual(2, result["imported"])
        self.assertEqual(2, self.collect(v1, v2)["replayed"])
        env = legacy.read_json(v1)
        ack = legacy.read_json(v1.with_name(v1.name.replace(".candidate", ".ack")))
        self.assertEqual({"version": 1, "run_id": raw["receipt_id"], "receipt_sha256": env["receipt_sha256"],
                          "payload_sha256": env["payload_sha256"], "artifact_sha256": legacy.digest(env["payload"]["output"])}, ack)

    def test_crash_after_store_insert_before_ack_is_replayable_for_research(self):
        path = self.spool()
        with mock.patch.object(collector, "immutable_json", side_effect=OSError("synthetic fault")):
            self.assertEqual(1, self.collect(path)["pending"])
        self.assertEqual(1, self.collect(path)["replayed"])

    def test_pending_one_file_does_not_import_unselected_or_block_selected(self):
        first, bad, unselected = self.spool(), self.spool(), self.spool()
        broken = legacy.read_json(bad)
        broken["version"] = 99
        bad.write_bytes(legacy.encoded(broken))
        result = self.collect(first, bad)
        self.assertEqual(1, result["imported"])
        self.assertEqual(1, result["pending"])
        self.assertFalse(unselected.with_name(unselected.name.replace(".candidate", ".ack")).exists())

    def test_cli_research_reports_counters_without_content_or_raw_bytes(self):
        path = self.spool(self.research("Unique synthetic private content"), b"Unique raw response")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = collector.main(["--inbox", str(self.outbox), "--data-root", str(self.data),
                                     "--receipt", path.name, "--synthetic"])
        self.assertEqual(0, status)
        self.assertEqual(1, json.loads(output.getvalue())["imported"])
        for private in ["Unique", "Fixture", "fixture/model", str(self.base), path.stem]:
            self.assertNotIn(private, output.getvalue())


if __name__ == "__main__":
    unittest.main()
