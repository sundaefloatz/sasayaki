"""Synthetic-only ASR receipt integration: no model runtime, network or owned media."""
import contextlib
import hashlib
import importlib
import io
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
fw = importlib.import_module("fw_transcribe")
worker = importlib.import_module("asr_worker")


class ReceiptError(ValueError):
    code = "SYNTHETIC_RECEIPT_ERROR"


class FakeReceipts(types.ModuleType):
    """Tests completion ordering; the production helper has its own contract tests."""
    def __init__(self):
        super().__init__("ai_candidate_receipts")
        self.built = []
        self.spooled = []
        self.hashes = []

    def file_signature(self, path):
        stat = Path(path).stat()
        return stat.st_size, stat.st_mtime_ns

    def hash_audio(self, path, expected_signature=None):
        if expected_signature != self.file_signature(path):
            raise ReceiptError("synthetic input changed")
        self.hashes.append(Path(path).read_bytes())
        return hashlib.sha256(self.hashes[-1]).hexdigest()

    def build_asr_receipt(self, cues, **kw):
        if not cues or any(c["end"] <= c["start"] for c in cues):
            raise ReceiptError("synthetic unrepresentable cues")
        value = {"cues": json.loads(json.dumps(cues)), **kw}
        self.built.append(value)
        return value

    def catalog_work_id(self, path, root):
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()

    def spool_asr_receipt(self, receipt, *, work_id, outbox, endpoint_id=None):
        self.spooled.append({"receipt": receipt, "work_id": work_id, "endpoint_id": endpoint_id})
        target = Path(outbox) / "synthetic.candidate.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.spooled[-1]), encoding="utf-8")
        return target


class FakeModel:
    def __init__(self, *, device="cuda", compute_type="int8_float16", passes=None, duration=5):
        self.model = types.SimpleNamespace(device=device, compute_type=compute_type)
        self.calls = []
        self.duration = duration
        self.passes = list(passes or [[(0, 1.5, "これは試験です。")]])

    def transcribe(self, path, **options):
        self.calls.append(options)
        entry = self.passes.pop(0) if len(self.passes) > 1 else self.passes[0]
        if isinstance(entry, Exception):
            raise entry
        segments = [types.SimpleNamespace(start=start, end=end, text=text, words=[])
                    for start, end, text in entry]
        return iter(segments), types.SimpleNamespace(duration=self.duration, language="ja", language_probability=.95)


@contextlib.contextmanager
def quiet():
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        yield


class DecodeDetailsTests(unittest.TestCase):
    def test_legacy_return_is_list_and_options_unchanged(self):
        model = FakeModel()
        with quiet():
            cues = fw.run_task(model, "synthetic", "transcribe", "ja", False)
        self.assertIsInstance(cues, list)
        self.assertEqual(cues[0]["text"], "これは試験です。")
        self.assertNotIn("vad_filter", model.calls[0])

    def test_successful_vad_options_are_recorded(self):
        details = {"stale": True}
        with quiet():
            fw.run_task(FakeModel(), "synthetic", "transcribe", "ja", True, details=details)
        self.assertTrue(details["effective_vad"])
        self.assertFalse(details["vad_fallback"])
        self.assertEqual(details["successful_attempt"], 1)
        self.assertNotIn("stale", details)
        self.assertEqual(details["successful_decode_options"]["vad_parameters"]["threshold"], .2)
        self.assertIs(details["decode_completed"], True)
        self.assertEqual(details["decoded_duration"], 5)

    def test_empty_vad_fallback_records_actual_successful_pass(self):
        model = FakeModel(passes=[[], [(0, 1.5, "試験です。")]])
        details = {}
        with quiet():
            fw.run_task(model, "synthetic", "transcribe", None, True, details=details)
        self.assertEqual(len(model.calls), 2)
        self.assertFalse(details["effective_vad"])
        self.assertTrue(details["vad_fallback"])
        self.assertEqual(details["successful_attempt"], 2)
        self.assertEqual(details["detected_language"], "ja")

    def test_error_vad_fallback_and_hotword_privacy(self):
        hint = "invented private-looking hint"
        model = FakeModel(passes=[RuntimeError("synthetic missing VAD"), [(0, 1.5, "試験です。")]])
        details = {}
        with quiet():
            fw.run_task(model, "synthetic", "transcribe", "ja", True,
                        hotwords=hint, details=details)
        self.assertTrue(details["vad_fallback"])
        self.assertNotIn(hint, json.dumps(details))
        self.assertNotIn("hotwords", details["successful_decode_options"])
        self.assertEqual(details["hotwords_sha256"], hashlib.sha256(hint.encode()).hexdigest())
        self.assertRegex(details["postprocess_source_sha256"], r"^[a-f0-9]{64}$")

    def test_failed_decode_does_not_leave_stale_success_details(self):
        details = {"effective_vad": True}
        with quiet(), self.assertRaises(RuntimeError):
            fw.run_task(FakeModel(passes=[RuntimeError("fake failure")]), "synthetic",
                        "transcribe", "ja", False, details=details)
        self.assertEqual(details, {})

    def test_both_empty_passes_confirm_only_the_completed_final_pass(self):
        model = FakeModel(passes=[[], []], duration=2.75)
        details = {}
        with quiet():
            cues = fw.run_task(model, "synthetic", "transcribe", "ja", True, details=details)
        self.assertEqual(cues, [])
        self.assertEqual(len(model.calls), 2)
        self.assertEqual(details["successful_attempt"], 2)
        self.assertTrue(details["vad_fallback"])
        self.assertIs(details["decode_completed"], True)
        self.assertEqual(details["decoded_duration"], 2.75)

    def test_empty_vad_then_failed_final_decode_never_returns_stale_empty_success(self):
        details = {"decode_completed": True, "decoded_duration": 99}
        model = FakeModel(passes=[[], RuntimeError("synthetic final decode failure")])
        with quiet(), self.assertRaisesRegex(RuntimeError, "final decode failure"):
            fw.run_task(model, "synthetic", "transcribe", "ja", True, details=details)
        self.assertEqual(details, {})
        self.assertEqual(len(model.calls), 2)

    def test_partial_segment_iteration_failure_never_confirms_completion(self):
        class PartialModel(FakeModel):
            def transcribe(self, *args, **kwargs):
                def broken():
                    yield types.SimpleNamespace(start=0, end=1, text="Synthetic partial", words=[])
                    raise RuntimeError("synthetic iterator failure")
                return broken(), types.SimpleNamespace(duration=5, language="ja", language_probability=.9)
        details = {"decode_completed": True}
        with quiet(), self.assertRaisesRegex(RuntimeError, "iterator failure"):
            fw.run_task(PartialModel(), "synthetic", "transcribe", "ja", False, details=details)
        self.assertEqual(details, {})

    def test_cleanup_failure_is_not_a_completed_decode_receipt(self):
        details = {}
        with mock.patch.object(fw, "sanitize_tail", side_effect=RuntimeError("synthetic cleanup failure")), \
                quiet(), self.assertRaisesRegex(RuntimeError, "cleanup failure"):
            fw.run_task(FakeModel(), "synthetic", "transcribe", "ja", False, details=details)
        self.assertEqual(details, {})

    def test_invalid_duration_is_unknown_in_success_details_not_invented(self):
        for duration in (None, 0, -1, True, float("inf"), float("nan")):
            details = {}
            with self.subTest(duration=duration), quiet():
                self.assertEqual(fw.run_task(FakeModel(passes=[[]], duration=duration), "synthetic",
                                            "transcribe", "ja", False, details=details), [])
            self.assertIs(details["decode_completed"], True)
            self.assertIsNone(details["decoded_duration"])

    def test_resolved_runtime_uses_loaded_settings_and_unknown_is_explicit(self):
        self.assertEqual(fw.resolved_execution(FakeModel(device="cpu", compute_type="int8")),
                         ("cpu", "int8"))
        self.assertEqual(fw.resolved_execution(object()), ("unknown", "unknown"))


class LocalBatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.audio = self.root / "media" / "Creator" / "Nested" / "FiLe.wav"
        self.audio.parent.mkdir(parents=True)
        self.audio.write_bytes(b"synthetic-not-real-audio")
        self.destination = self.root / "output.ja.srt"
        self.receipts = FakeReceipts()
        self.cfg = {"model": "synthetic/model", "device": "cuda", "compute_type": "auto",
                    "language": "ja", "tasks": ["transcribe"], "vad": False,
                    "candidate_outbox": str(self.root / "outbox"), "catalog_root": str(self.root / "media"),
                    "candidate_endpoint_id": "synthetic-node",
                    "items": [{"input": str(self.audio), "srt_transcribe": str(self.destination)}]}

    def run_batch(self, factory=None):
        config = self.root / "config.json"
        config.write_text(json.dumps(self.cfg), encoding="utf-8")
        factory = factory or (lambda *a, **kw: FakeModel())
        with mock.patch.dict(sys.modules, {"faster_whisper": types.SimpleNamespace(WhisperModel=factory),
                                          "ai_candidate_receipts": self.receipts}), \
                mock.patch.object(sys, "argv", ["fw_transcribe.py", str(config)]), quiet():
            return fw.main()

    def test_spools_before_canonical_and_retains_exact_catalog_identity(self):
        original = fw.write_srt_atomic
        def write(cues, path):
            self.assertEqual(len(self.receipts.spooled), 1)
            self.assertTrue((self.root / "outbox" / "synthetic.candidate.json").exists())
            return original(cues, path)
        with mock.patch.object(fw, "write_srt_atomic", side_effect=write):
            self.assertEqual(self.run_batch(), 0)
        self.assertEqual(self.receipts.spooled[0]["work_id"], "Creator/Nested/FiLe.wav")
        self.assertEqual(self.receipts.built[0]["audio_sha256"], hashlib.sha256(self.audio.read_bytes()).hexdigest())
        self.assertTrue(self.destination.exists())

    def test_actual_cpu_fallback_settings_are_recorded(self):
        def factory(*args, **kwargs):
            if kwargs["device"] == "cuda":
                raise RuntimeError("synthetic CUDA unavailable")
            return FakeModel(device="cpu", compute_type="int8")
        self.assertEqual(self.run_batch(factory), 0)
        receipt = self.receipts.built[0]
        self.assertEqual((receipt["device"], receipt["compute_type"]), ("cpu", "int8"))
        self.assertEqual(receipt["details"]["configured_device"], "cpu")

    def test_spool_failure_leaves_existing_canonical_untouched_and_returns_failure(self):
        self.destination.write_text("existing canonical", encoding="utf-8")
        self.receipts.spool_asr_receipt = mock.Mock(side_effect=ReceiptError("synthetic disk full"))
        self.assertEqual(self.run_batch(), 1)
        self.assertEqual(self.destination.read_text(), "existing canonical")

    def test_empty_output_has_no_canonical_completion(self):
        self.assertEqual(self.run_batch(lambda *a, **kw: FakeModel(passes=[[]])), 1)
        self.assertFalse(self.destination.exists())
        self.assertEqual(self.receipts.spooled, [])

    def test_changed_audio_is_not_bound_to_successful_receipt(self):
        original = fw.run_task
        def decode(*args, **kwargs):
            result = original(*args, **kwargs)
            self.audio.write_bytes(b"changed synthetic audio body")
            return result
        with mock.patch.object(fw, "run_task", side_effect=decode):
            self.assertEqual(self.run_batch(), 1)
        self.assertFalse(self.destination.exists())
        self.assertFalse(self.receipts.spooled)

    def test_audio_translation_is_not_labeled_transcription(self):
        self.cfg["tasks"] = ["translate"]
        self.cfg["items"][0]["srt_translate"] = str(self.destination)
        self.assertEqual(self.run_batch(), 0)
        self.assertTrue(self.destination.exists())
        self.assertEqual(self.receipts.built, [])

    def test_legacy_batch_does_not_emit_candidates(self):
        del self.cfg["candidate_outbox"]
        del self.cfg["catalog_root"]
        self.assertEqual(self.run_batch(), 0)
        self.assertTrue(self.destination.exists())
        self.assertEqual(self.receipts.built, [])

    def test_half_configured_candidate_mode_fails_before_model_load(self):
        del self.cfg["catalog_root"]
        factory = mock.Mock(side_effect=AssertionError("must not load"))
        with self.assertRaisesRegex(ValueError, "configured together"):
            self.run_batch(factory)
        factory.assert_not_called()

    def test_atomic_srt_failure_keeps_original_and_cleans_temp(self):
        self.destination.write_text("previous", encoding="utf-8")
        with mock.patch.object(fw.os, "replace", side_effect=OSError("synthetic publish failure")):
            self.assertEqual(self.run_batch(), 1)
        self.assertEqual(self.destination.read_text(), "previous")
        self.assertEqual(list(self.root.glob(".srt-*.tmp")), [])
        self.assertEqual(len(self.receipts.spooled), 1)

    def test_real_helper_vad_receipt_imports_into_isolated_store(self):
        self.receipts = importlib.import_module("ai_candidate_receipts")
        self.cfg["vad"] = True
        self.cfg["items"][0]["hotwords"] = "invented identifying prompt hint"
        self.assertEqual(self.run_batch(), 0)
        paths = list((self.root / "outbox").glob("*.candidate.json"))
        self.assertEqual(len(paths), 1)
        envelope = self.receipts.read_json(paths[0])
        self.assertNotIn(self.cfg["items"][0]["hotwords"], paths[0].read_text(encoding="utf-8"))
        payload = envelope["payload"]
        store_module = importlib.import_module("ai_outputs")
        data_root = self.root / "isolated-data"
        data_root.mkdir()
        manifest = store_module.OutputStore(str(data_root)).create_run(payload)
        self.assertEqual(manifest["role"], "transcription")
        self.assertEqual(manifest["work_id"], "Creator/Nested/FiLe.wav")
        self.assertEqual(manifest["cue_count"], 1)
        self.assertTrue(manifest["parameters"]["details"]["effective_vad"])
        self.assertFalse(manifest["canonical_changed"])

    def test_partial_srt_write_never_creates_final_completion_file(self):
        def interrupted(cues, stream):
            stream.write("partial synthetic output")
            raise OSError("synthetic disk full")
        with mock.patch.object(fw, "_write_srt_stream", side_effect=interrupted):
            self.assertEqual(self.run_batch(), 1)
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.root.glob(".srt-*.tmp")), [])
        self.assertEqual(len(self.receipts.spooled), 1)

    def test_confirmed_empty_local_whole_file_still_has_no_candidate_or_canonical(self):
        self.receipts = importlib.import_module("ai_candidate_receipts")
        self.assertEqual(self.run_batch(lambda *a, **kw: FakeModel(passes=[[]])), 1)
        self.assertFalse(self.destination.exists())
        self.assertFalse((self.root / "outbox").exists())


class WorkerReceiptTests(unittest.TestCase):
    def setUp(self):
        self.receipts = FakeReceipts()
        self.model = FakeModel(device="cpu", compute_type="int8")
        self.patch = mock.patch.dict(worker.STATE, {"model": self.model, "name": "synthetic/model",
                                                   "device": "auto", "compute": "auto", "served": 0})
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def request(self, *, task="transcribe", candidate=True, empty=False, body=b"invented audio bytes"):
        handler = object.__new__(worker.H)
        handler.path = "/transcribe"
        handler.headers = {"Content-Length": str(len(body)), "X-Lang": "ja", "X-Task": task,
                           "X-Name": "fixture.wav"}
        if candidate:
            handler.headers["X-Candidate-Receipt"] = "1"
        if empty:
            handler.headers["X-Candidate-Empty"] = "1"
        handler.rfile = io.BytesIO(body)
        responses = []
        handler._send = lambda code, obj: responses.append((code, obj))
        with mock.patch.dict(sys.modules, {"ai_candidate_receipts": self.receipts}), quiet():
            handler.do_POST()
        self.assertEqual(len(responses), 1)
        return responses[0]

    def test_legacy_contract_unchanged(self):
        code, response = self.request(candidate=False)
        self.assertEqual(code, 200)
        self.assertEqual(set(response), {"cues", "srt", "count", "secs"})
        self.assertFalse(self.receipts.hashes)

    def test_receipt_matches_exact_upload_and_same_returned_cues(self):
        raw = b"exact synthetic request bytes"
        code, response = self.request(body=raw)
        self.assertEqual(code, 200)
        self.assertEqual(response["candidate_status"], "available")
        receipt = response["candidate_receipt"]
        self.assertEqual(receipt["audio_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(receipt["cues"], response["cues"])
        self.assertEqual((receipt["device"], receipt["compute_type"]), ("cpu", "int8"))
        self.assertEqual(receipt["model_revision"], "unknown")
        self.assertEqual(self.receipts.spooled, [])

    def test_translation_response_has_no_false_transcription_receipt(self):
        code, response = self.request(task="translate")
        self.assertEqual(code, 200)
        self.assertEqual(response["candidate_status"], "unsupported_task")
        self.assertNotIn("candidate_receipt", response)
        self.assertFalse(self.receipts.hashes)

    def test_empty_output_is_explicit(self):
        worker.STATE["model"] = FakeModel(passes=[[]])
        code, response = self.request()
        self.assertEqual(code, 200)
        self.assertEqual(response["candidate_status"], "empty_output")
        self.assertNotIn("candidate_receipt", response)

    def test_verified_empty_chunk_requires_both_headers_and_preserves_upload_hash(self):
        self.receipts = importlib.import_module("ai_candidate_receipts")
        worker.STATE["model"] = FakeModel(passes=[[]], duration=3.125)
        raw = b"synthetic empty chunk upload"
        code, response = self.request(empty=True, body=raw)
        self.assertEqual(code, 200)
        self.assertEqual(response["candidate_status"], "available_empty")
        self.assertEqual(response["cues"], [])
        self.assertEqual(response["count"], 0)
        receipt = self.receipts.validate_receipt(response["candidate_receipt"])
        self.assertEqual(receipt["cues"], [])
        self.assertEqual(receipt["audio_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertIs(receipt["parameters"]["details"]["decode_completed"], True)
        self.assertEqual(receipt["parameters"]["details"]["decoded_duration"], 3.125)

    def test_empty_opt_in_without_receipt_header_leaves_legacy_response_unchanged(self):
        worker.STATE["model"] = FakeModel(passes=[[]])
        code, response = self.request(candidate=False, empty=True)
        self.assertEqual(code, 200)
        self.assertEqual(set(response), {"cues", "srt", "count", "secs"})
        self.assertFalse(self.receipts.hashes)

    def test_empty_opt_in_does_not_relabel_audio_translation(self):
        worker.STATE["model"] = FakeModel(passes=[[]])
        code, response = self.request(task="translate", empty=True)
        self.assertEqual(code, 200)
        self.assertEqual(response["candidate_status"], "unsupported_task")
        self.assertNotIn("candidate_receipt", response)

    def test_empty_output_without_completion_details_cannot_be_attested(self):
        self.receipts = importlib.import_module("ai_candidate_receipts")
        with mock.patch.object(worker, "run_task", return_value=[]):
            code, response = self.request(empty=True)
        self.assertEqual(code, 200)
        self.assertEqual(response["candidate_status"], "receipt_failed")
        self.assertEqual(response["candidate_error"], "EMPTY_DECODE_NOT_CONFIRMED")
        self.assertNotIn("candidate_receipt", response)

    def test_empty_output_with_unknown_duration_cannot_be_attested(self):
        self.receipts = importlib.import_module("ai_candidate_receipts")
        worker.STATE["model"] = FakeModel(passes=[[]], duration=0)
        code, response = self.request(empty=True)
        self.assertEqual(code, 200)
        self.assertEqual(response["candidate_status"], "receipt_failed")
        self.assertEqual(response["candidate_error"], "EMPTY_DECODE_NOT_CONFIRMED")

    def test_decode_error_never_returns_verified_empty_status(self):
        self.receipts = importlib.import_module("ai_candidate_receipts")
        worker.STATE["model"] = FakeModel(passes=[RuntimeError("synthetic decode failure")])
        code, response = self.request(empty=True)
        self.assertEqual(code, 500)
        self.assertNotIn("candidate_status", response)
        self.assertNotIn("candidate_receipt", response)
        self.assertEqual(worker.STATE["served"], 0)

    def test_nonempty_chunk_opt_in_retains_available_status_and_completion_details(self):
        self.receipts = importlib.import_module("ai_candidate_receipts")
        code, response = self.request(empty=True)
        self.assertEqual(code, 200)
        self.assertEqual(response["candidate_status"], "available")
        details = response["candidate_receipt"]["parameters"]["details"]
        self.assertIs(details["decode_completed"], True)
        self.assertEqual(details["decoded_duration"], 5)

    def test_bad_receipt_never_masquerades_as_success(self):
        self.receipts.build_asr_receipt = mock.Mock(side_effect=ReceiptError("synthetic rejected"))
        code, response = self.request()
        self.assertEqual(code, 200)
        self.assertEqual(response["candidate_status"], "receipt_failed")
        self.assertEqual(response["candidate_error"], "SYNTHETIC_RECEIPT_ERROR")
        self.assertNotIn("candidate_receipt", response)
        self.assertEqual(response["count"], 1)

    def test_shared_input_change_is_not_attested(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "fixture.wav"
            source.write_bytes(b"synthetic initial bytes")
            original = worker.run_task
            def decode(*args, **kwargs):
                value = original(*args, **kwargs)
                source.write_bytes(b"different synthetic audio after decoding")
                return value
            with mock.patch.object(worker, "run_task", side_effect=decode):
                code, response = self.request(body=json.dumps({"input": str(source)}).encode())
        self.assertEqual(code, 200)
        self.assertEqual(response["candidate_status"], "receipt_failed")
        self.assertNotIn("candidate_receipt", response)

    def test_real_helper_accepts_actual_worker_metadata_and_cues(self):
        self.receipts = importlib.import_module("ai_candidate_receipts")
        code, response = self.request(body=b"synthetic worker raw upload")
        self.assertEqual(code, 200)
        self.assertEqual(response["candidate_status"], "available")
        receipt = self.receipts.validate_receipt(response["candidate_receipt"])
        self.assertEqual(receipt["parameters"]["device"], "cpu")
        self.assertEqual(receipt["parameters"]["compute_type"], "int8")
        self.assertEqual(receipt["parameters"]["details"]["configured_device"], "auto")
        self.assertEqual(receipt["audio_sha256"], hashlib.sha256(b"synthetic worker raw upload").hexdigest())
        self.assertEqual(receipt["cues"][0]["text"], response["cues"][0]["text"])

    def test_store_unrepresentable_timing_is_explicit_receipt_failure(self):
        self.receipts = importlib.import_module("ai_candidate_receipts")
        with mock.patch.object(worker, "run_task", return_value=[{"start": 0.0, "end": .0001, "text": "fixture"}]):
            code, response = self.request()
        self.assertEqual(code, 200)
        self.assertEqual(response["candidate_status"], "receipt_failed")
        self.assertEqual(response["candidate_error"], "TIMING_BELOW_STORE_PRECISION")
        self.assertNotIn("candidate_receipt", response)


if __name__ == "__main__":
    unittest.main()
