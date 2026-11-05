"""Synthetic trigger coverage/candidate tests; never imports numpy, torch or transformers."""
import contextlib
import hashlib
import importlib.util
import importlib
import io
import json
import math
from pathlib import Path
import struct
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class Array(list):
    def __getitem__(self, key):
        result = super().__getitem__(key)
        return Array(result) if isinstance(key, slice) else result

    def __pow__(self, power):
        return Array(value ** power for value in self)

    def mean(self):
        return sum(self) / len(self)


class FakeNumpy(types.ModuleType):
    float32 = "fake-f32"
    sqrt = staticmethod(math.sqrt)
    log10 = staticmethod(math.log10)

    def __init__(self):
        super().__init__("numpy")
        self.max_buffer_samples = 0

    def zeros(self, count, dtype=None):
        return Array([0.] * count)

    def frombuffer(self, raw, dtype=None):
        return Array(struct.unpack("<" + "f" * (len(raw) // 4), raw))

    def concatenate(self, arrays):
        result = Array(value for array in arrays for value in array)
        self.max_buffer_samples = max(self.max_buffer_samples, len(result))
        return result

    def pad(self, array, counts):
        return Array([0.] * counts[0] + list(array) + [0.] * counts[1])


class ShortRead(io.BytesIO):
    def __init__(self, raw, fragment=0):
        super().__init__(raw)
        self.fragment = fragment

    def read(self, count=-1):
        return super().read(min(count, self.fragment) if self.fragment else count)


class FakeDecoder:
    def __init__(self, samples, *, rc=0, fragment=0, extra=b""):
        raw = struct.pack("<" + "f" * len(samples), *samples) + extra
        self.stdout = ShortRead(raw, fragment)
        self.rc = rc
        self.finished = False
        self.killed = False

    def wait(self, timeout=None):
        self.finished = True
        return self.rc

    def poll(self):
        return self.rc if self.finished else None

    def kill(self):
        self.killed = True
        self.finished = True


def load_subject():
    fake_numpy = FakeNumpy()
    fake_paths = types.ModuleType("paths")
    fake_paths.ROOT = "synthetic-unused-root"
    path = Path(__file__).resolve().parents[1] / "trigger_scan.py"
    spec = importlib.util.spec_from_file_location("trigger_scan_synthetic_test", path)
    subject = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {"numpy": fake_numpy, "paths": fake_paths}):
        spec.loader.exec_module(subject)
    # Small rates make the exact streaming boundary assertions readable.
    subject.SR, subject.WIN_S, subject.HOP_S = 2, 4, 2
    return subject, fake_numpy, fake_paths


class StreamingCoverageTests(unittest.TestCase):
    def setUp(self):
        self.subject, self.numpy, self.paths = load_subject()

    def decoded(self, values, *, rc=0, fragment=0, extra=b"", coverage=None):
        decoder = FakeDecoder(values, rc=rc, fragment=fragment, extra=extra)
        with mock.patch.object(self.subject.subprocess, "Popen", return_value=decoder):
            result = list(self.subject.windows("synthetic-file", coverage))
        return result, decoder

    def scan(self, values, *, rc=0, scores=None, batch=2):
        decoder = FakeDecoder(values, rc=rc)
        calls = []
        def score(windows, *args):
            calls.append(len(windows))
            return [scores or [.9, .1] for _ in windows]
        with mock.patch.object(self.subject.subprocess, "Popen", return_value=decoder), \
                mock.patch.object(self.subject, "score_windows", side_effect=score):
            result = self.subject.scan_one("synthetic-file", object(), object(),
                                           ["tapping", "_talking"], object(), "cpu", batch=batch)
        return result, calls

    def test_partial_bytes_then_nonzero_exit_are_failure(self):
        coverage = {}
        with self.assertRaisesRegex(RuntimeError, "partial output"):
            self.decoded([.5] * 15, rc=2, coverage=coverage)
        self.assertFalse(coverage["decoded_complete"])
        self.assertEqual(coverage["decoded_samples"], 15)

    def test_zero_bytes_are_not_successful_silence(self):
        with self.assertRaisesRegex(RuntimeError, "0 bytes"):
            self.decoded([])

    def test_short_pipe_reads_reassemble_float_samples(self):
        coverage = {}
        result, decoder = self.decoded([.5] * 15, fragment=3, coverage=coverage)
        self.assertTrue(coverage["decoded_complete"])
        self.assertEqual(coverage["decoded_samples"], 15)
        self.assertEqual(coverage["decoded_duration_ms"], 7500)
        self.assertEqual([offset for offset, _ in result], [0., 2., 4.])
        self.assertTrue(decoder.stdout.closed)

    def test_incomplete_float_sample_is_failure(self):
        with self.assertRaisesRegex(RuntimeError, "truncated float32"):
            self.decoded([.5] * 8, extra=b"\x01")

    def test_single_sample_tail_is_counted_and_padded(self):
        coverage = {}
        result, _ = self.decoded([.5], coverage=coverage)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][1], [.5] + [0.] * 7)
        self.assertEqual(coverage["decoded_duration_ms"], 500)

    def test_decoding_buffers_are_bounded_independent_of_duration(self):
        coverage = {}
        result, _ = self.decoded([.5] * 4000, coverage=coverage)
        self.assertGreater(len(result), 500)
        self.assertLessEqual(self.numpy.max_buffer_samples, 8)
        self.assertTrue(all(len(window) == 8 for _, window in result))

    def test_detection_ranges_end_at_actual_samples_not_padding(self):
        result, calls = self.scan([.5] * 15)
        self.assertEqual(result["durSec"], 7.5)
        self.assertEqual(result["decoded_samples"], 15)
        self.assertEqual(result["ranges"], [{"c": "tapping", "t0": 0., "t1": 7.5, "p": .9}])
        self.assertEqual(result["coverage"], {"decoded_complete": True, "decoded_duration_ms": 7500,
                                               "windows_total": 3, "windows_scored": 3,
                                               "windows_skipped": 0, "outcome": "detections"})
        self.assertEqual(calls, [2, 1])
        self.assertIn("uncalibrated", result["score_semantics"])

    def test_gate_uses_real_tail_samples_not_zero_padding(self):
        self.subject.RMS_GATE_DB = -8
        result, calls = self.scan([.5])  # .5 RMS passes; padding would dilute it below this gate.
        self.assertEqual(result["coverage"]["windows_scored"], 1)
        self.assertEqual(result["ranges"][0]["t1"], .5)
        self.assertEqual(calls, [1])

    def test_quiet_complete_audio_has_explicit_no_detection_coverage(self):
        result, calls = self.scan([0.] * 15)
        self.assertEqual(result["ranges"], [])
        self.assertEqual(result["coverage"]["outcome"], "no_detections")
        self.assertEqual(result["coverage"]["windows_scored"], 0)
        self.assertEqual(result["coverage"]["windows_skipped"], 3)
        self.assertEqual(calls, [])

    def test_contrast_winner_is_scored_without_a_detection(self):
        result, _ = self.scan([.5] * 8, scores=[.1, .9])
        self.assertEqual(result["coverage"]["outcome"], "no_detections")
        self.assertEqual(result["coverage"]["windows_scored"], 2)
        self.assertEqual(result["coverage"]["windows_skipped"], 0)

    def test_nonzero_decode_after_inference_still_fails_scan(self):
        with self.assertRaisesRegex(RuntimeError, "decode failed"):
            self.scan([.5] * 30, rc=7, batch=1)

    def test_incomplete_score_batch_is_not_complete_coverage(self):
        decoder = FakeDecoder([.5] * 15)
        with mock.patch.object(self.subject.subprocess, "Popen", return_value=decoder), \
                mock.patch.object(self.subject, "score_windows", return_value=[]), \
                self.assertRaisesRegex(RuntimeError, "every submitted window"):
            self.subject.scan_one("fake", object(), object(), ["tapping"], object(), "cpu", batch=1)

    def test_nonfinite_audio_is_not_recorded_as_a_successful_scan(self):
        with self.assertRaisesRegex(RuntimeError, "non-finite"):
            self.scan([float("nan")] * 8)


class CandidateCaptureTests(unittest.TestCase):
    def setUp(self):
        self.subject, self.numpy, self.paths = load_subject()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.audio = self.root / "media" / "Creator" / "Nested" / "FiLe.wav"
        self.audio.parent.mkdir(parents=True)
        self.audio.write_bytes(b"synthetic input; never decoded by a real runtime")
        self.paths.ROOT = str(self.root / "media")
        self.canonical = self.root / "derived" / "triggers.json"
        self.art_calls = []
        def art(path, kind, make=False):
            self.art_calls.append(make)
            if make:
                self.canonical.parent.mkdir(parents=True, exist_ok=True)
            return str(self.canonical)
        self.paths.art = art
        self.paths.work_key = lambda path: "Creator/FiLe"
        self.paths.iter_works = lambda: [str(self.audio)]
        self.paths.creator_of = lambda path: "Creator"
        self.result = {"version": 2, "model": self.subject.MODEL_ID, "durSec": 1.5,
                       "decoded_samples": 3, "ranges": [{"c": "tapping", "t0": 0., "t1": 1.5, "p": .8}],
                       "profile": {"tapping": 1.5}, "score_semantics": "uncalibrated relative class score",
                       "coverage": {"decoded_complete": True, "decoded_duration_ms": 1500,
                                    "windows_total": 1, "windows_scored": 1, "windows_skipped": 0,
                                    "outcome": "detections"}, "scanned": "synthetic"}
        self.model = types.SimpleNamespace(device="cpu", config=types.SimpleNamespace(_commit_hash="fixture-revision"))
        self.evidence = types.ModuleType("ai_evidence_receipts")
        self.evidence.spool_evidence_candidate = mock.Mock(return_value=self.root / "receipt.json")
        self.fake_torch = types.SimpleNamespace(cuda=types.SimpleNamespace(is_available=lambda: False))
        # Real stdlib provenance helper, operating only on the fresh temporary fixture.
        helper_path = Path(__file__).resolve().parents[1] / "ai_candidate_receipts.py"
        spec = importlib.util.spec_from_file_location("ai_candidate_receipts", helper_path)
        self.helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.helper)

    def run_main(self, *args, scan=None):
        with mock.patch.dict(sys.modules, {"torch": self.fake_torch, "ai_candidate_receipts": self.helper,
                                          "ai_evidence_receipts": self.evidence}), \
                mock.patch.object(self.subject, "load_model", return_value=(self.model, object(), ["tapping"], object())) as load, \
                mock.patch.object(self.subject, "scan_one", side_effect=scan, return_value=self.result), \
                mock.patch.object(sys, "argv", ["trigger_scan.py", "--id", "Creator\\Nested\\FiLe.wav", *args]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            result = self.subject.main()
        return result, load

    def test_capture_precedes_canonical_and_retains_full_identity(self):
        def spool(payload, *, outbox, raw_output):
            self.assertFalse(self.canonical.exists())
            self.assertEqual(payload["work_id"], "Creator/Nested/FiLe.wav")
            self.assertEqual(payload["inputs"][0]["sha256"], hashlib.sha256(self.audio.read_bytes()).hexdigest())
            self.assertEqual(payload["engine"]["model_id"], "laion/clap-htsat-unfused")
            self.assertEqual(payload["engine"]["revision"], "fixture-revision")
            self.assertEqual(payload["coverage"], self.result["coverage"])
            self.assertEqual(raw_output, self.result)
        self.evidence.spool_evidence_candidate.side_effect = spool
        result, load = self.run_main("--candidate-outbox", str(self.root / "outbox"))
        self.assertEqual(result, 0)
        self.assertTrue(self.canonical.exists())
        self.assertEqual(load.call_args.kwargs, {"local_files_only": True})

    def test_candidate_only_keeps_existing_canonical_and_still_scans(self):
        self.canonical.parent.mkdir()
        self.canonical.write_text("original canonical", encoding="utf-8")
        result, _ = self.run_main("--candidate-outbox", str(self.root / "outbox"), "--candidate-only")
        self.assertEqual(result, 0)
        self.assertEqual(self.canonical.read_text(), "original canonical")
        self.assertNotIn(True, self.art_calls)
        self.evidence.spool_evidence_candidate.assert_called_once()

    def test_failed_capture_does_not_publish_canonical(self):
        self.evidence.spool_evidence_candidate.side_effect = ValueError("synthetic outbox full")
        result, _ = self.run_main("--candidate-outbox", str(self.root / "outbox"))
        self.assertEqual(result, 1)
        self.assertFalse(self.canonical.exists())
        self.assertNotIn(True, self.art_calls)

    def test_partial_canonical_write_preserves_prior_file_and_cleans_temp(self):
        self.canonical.parent.mkdir()
        original = b'{"original":"synthetic canonical"}'
        self.canonical.write_bytes(original)
        def interrupted(value, output, **kwargs):
            output.write('{"partial":')
            raise OSError("synthetic disk full")
        with mock.patch.object(self.subject.json, "dump", side_effect=interrupted):
            result, _ = self.run_main("--candidate-outbox", str(self.root / "outbox"), "--force")
        self.assertEqual(result, 1)
        self.assertEqual(self.canonical.read_bytes(), original)
        self.assertEqual(list(self.canonical.parent.glob(".triggers-*.tmp")), [])
        self.evidence.spool_evidence_candidate.assert_called_once()

    def test_failed_atomic_replace_preserves_prior_and_retains_candidate(self):
        self.canonical.parent.mkdir()
        self.canonical.write_text("original synthetic canonical", encoding="utf-8")
        with mock.patch.object(self.subject.os, "replace", side_effect=OSError("synthetic replace failure")):
            result, _ = self.run_main("--candidate-outbox", str(self.root / "outbox"), "--force")
        self.assertEqual(result, 1)
        self.assertEqual(self.canonical.read_text(), "original synthetic canonical")
        self.assertEqual(list(self.canonical.parent.glob(".triggers-*.tmp")), [])
        self.evidence.spool_evidence_candidate.assert_called_once()

    def test_changed_audio_during_scan_does_not_capture_or_publish(self):
        def scan(*args):
            self.audio.write_bytes(b"changed synthetic audio bytes")
            return self.result
        result, _ = self.run_main("--candidate-outbox", str(self.root / "outbox"), scan=scan)
        self.assertEqual(result, 1)
        self.evidence.spool_evidence_candidate.assert_not_called()
        self.assertFalse(self.canonical.exists())

    def test_failed_decoder_does_not_capture_or_publish(self):
        result, _ = self.run_main("--candidate-outbox", str(self.root / "outbox"),
                                  scan=RuntimeError("synthetic decode failure"))
        self.assertEqual(result, 1)
        self.evidence.spool_evidence_candidate.assert_not_called()
        self.assertFalse(self.canonical.exists())

    def test_candidate_only_requires_outbox(self):
        with self.assertRaises(SystemExit) as caught:
            self.run_main("--candidate-only")
        self.assertEqual(caught.exception.code, 2)

    def test_legacy_scan_does_not_capture_and_retains_legacy_model_loading(self):
        result, load = self.run_main()
        self.assertEqual(result, 0)
        self.assertTrue(self.canonical.exists())
        self.evidence.spool_evidence_candidate.assert_not_called()
        self.assertEqual(load.call_args.kwargs, {"local_files_only": False})

    def test_payload_records_versions_prompts_and_unknown_revision(self):
        self.model.config._commit_hash = None
        with mock.patch.object(self.subject.metadata, "version", side_effect=lambda name: "fixture-" + name):
            payload = self.subject.candidate_payload(self.result, work_id="Creator/FiLe.wav",
                                                     audio_sha256="a" * 64, model=self.model, device="cuda")
        self.assertEqual(payload["engine"]["revision"], "unknown")
        self.assertEqual(payload["parameters"]["device"], "cpu")
        self.assertEqual(payload["parameters"]["configured_device"], "cuda")
        self.assertEqual(payload["parameters"]["operation"], "acoustic_scan")
        self.assertEqual(payload["parameters"]["score_aggregation"], "max_window_relative_class_score")
        self.assertEqual(payload["parameters"]["merge_gap_seconds"], self.subject.HOP_S)
        self.assertEqual(payload["parameters"]["runtime_versions"],
                         {"torch": "fixture-torch", "transformers": "fixture-transformers"})
        self.assertRegex(payload["prompt_sha256"], r"^[a-f0-9]{64}$")
        self.assertEqual(payload["evidence_kind"], "acoustic_detection")
        self.assertIn("uncalibrated", payload["output"]["cues"][0]["text"])

    def test_local_only_flag_reaches_both_model_and_processor(self):
        model = mock.MagicMock()
        model.to.return_value = model
        model.eval.return_value = model
        processor = mock.Mock(return_value={})
        transformers = types.SimpleNamespace(ClapModel=types.SimpleNamespace(from_pretrained=mock.Mock(return_value=model)),
                                            ClapProcessor=types.SimpleNamespace(from_pretrained=mock.Mock(return_value=processor)))
        torch = types.SimpleNamespace(no_grad=contextlib.nullcontext, is_tensor=lambda value: True,
                                      stack=mock.Mock(return_value=mock.MagicMock()))
        with mock.patch.dict(sys.modules, {"torch": torch, "transformers": transformers}):
            self.subject.load_model("cpu", local_files_only=True)
        transformers.ClapModel.from_pretrained.assert_called_once_with(self.subject.MODEL_ID, local_files_only=True)
        transformers.ClapProcessor.from_pretrained.assert_called_once_with(self.subject.MODEL_ID, local_files_only=True)

    def import_real_candidate(self):
        self.evidence = importlib.import_module("ai_evidence_receipts")
        result, _ = self.run_main("--candidate-outbox", str(self.root / "outbox"), "--candidate-only")
        self.assertEqual(result, 0)
        envelopes = list((self.root / "outbox").glob("*.candidate.json"))
        self.assertEqual(len(envelopes), 1)
        envelope = self.evidence.validate_evidence_envelope(self.helper.read_json(envelopes[0]))
        data_root = self.root / "isolated-data"
        data_root.mkdir()
        store = importlib.import_module("ai_outputs").OutputStore(str(data_root))
        manifest = store.create_run(envelope["payload"])
        self.assertFalse(self.canonical.exists())
        self.assertEqual(envelope["receipt"]["raw_output"]["data"], self.result)
        self.assertEqual(manifest["work_id"], "Creator/Nested/FiLe.wav")
        return manifest

    def test_real_detected_candidate_spools_and_imports_with_coverage(self):
        manifest = self.import_real_candidate()
        self.assertEqual(manifest["coverage"]["outcome"], "detections")
        self.assertEqual(manifest["cue_count"], 1)
        self.assertEqual(manifest["evidence_kind"], "acoustic_detection")

    def test_real_zero_detection_candidate_is_valid_only_with_complete_coverage(self):
        self.result["ranges"] = []
        self.result["profile"] = {}
        self.result["coverage"].update(outcome="no_detections", windows_scored=0, windows_skipped=1)
        manifest = self.import_real_candidate()
        self.assertEqual(manifest["coverage"]["outcome"], "no_detections")
        self.assertEqual(manifest["cue_count"], 0)
        self.assertTrue(manifest["coverage"]["decoded_complete"])


if __name__ == "__main__":
    unittest.main()
