"""Synthetic coordinator integration: no real library, worker, model or data root."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

STAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(STAGE))


def load(name):
    # Avoid importing paths.py's machine defaults at all.
    fake = types.ModuleType("paths")
    fake.ROOT = str(STAGE / "synthetic-unused-root")
    fake.DATA = str(STAGE / "synthetic-unused-data")
    fake.iter_works = lambda *a: iter(())
    fake.find_sub = lambda *a: None
    fake.art = lambda *a, **kw: "synthetic-unused-output"
    fake.creator_of = lambda p: "Synthetic"
    spec = importlib.util.spec_from_file_location("fixture_" + name, STAGE / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"paths": fake}):
        spec.loader.exec_module(module)
    return module


class Coordinators(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sasayaki-coordinator-synthetic-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.media = self.root / "media"
        self.audio = self.media / "Creator" / "Nested" / "Track.wav"
        self.audio.parent.mkdir(parents=True)
        self.audio.write_bytes(b"invented audio fixture, decoder is mocked")
        self.outbox = self.root / "outbox"
        self.outbox.mkdir()
        self.srt = self.root / "derived" / "ja.srt"
        self.cues = [{"start": 0.0, "end": 1.2, "text": "Synthetic cue."}]
        self.dispatch = load("dispatch_transcribe")
        self.auto = load("autopilot")

    def response(self):
        from ai_candidate_receipts import build_asr_receipt
        receipt = build_asr_receipt(
            self.cues, audio_sha256=hashlib.sha256(self.audio.read_bytes()).hexdigest(),
            model_id="synthetic-whisper", device="cpu", compute_type="int8",
            details={"vad_filter": False}, language="ja")
        return {"cues": self.cues, "count": 1, "secs": 0.1,
                "candidate_status": "available", "candidate_receipt": receipt}

    def drive(self, response, enabled=True):
        config = {"url": "http://127.0.0.1:8009", "items": [
            {"input": str(self.audio), "srt_transcribe": str(self.srt)}]}
        if enabled:
            config.update(candidate_outbox=str(self.outbox), catalog_root=str(self.media))
        path = self.root / "lane.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        observed = []
        def request(req, **kw):
            observed.append(req)
            return io.BytesIO(json.dumps(response).encode())
        def local_request(base, **kw):
            observed.append(self.dispatch.urllib.request.Request(base + "/transcribe", data=kw["data"], headers=kw["headers"]))
            return response
        with patch.object(self.dispatch.urllib.request, "urlopen", side_effect=request), \
                patch("local_asr_transport.post_transcription", side_effect=local_request), \
                contextlib.redirect_stdout(io.StringIO()):
            self.dispatch._remote_drive(str(path))
        return observed

    def test_remote_receipt_precedes_srt_and_preserves_full_identity(self):
        import fw_transcribe
        real_write = fw_transcribe.write_srt_atomic
        receipt_at_write = []
        def writer(cues, path):
            receipt_at_write.extend(self.outbox.glob("*.candidate.json"))
            real_write(cues, path)
        with patch.object(fw_transcribe, "write_srt_atomic", side_effect=writer):
            requests = self.drive(self.response())
        self.assertEqual(len(receipt_at_write), 1)
        self.assertTrue(self.srt.exists())
        self.assertEqual(requests[0].get_header("X-candidate-receipt"), "1")
        envelope = json.loads(receipt_at_write[0].read_text(encoding="utf-8"))
        self.assertIn("Creator/Nested/Track.wav", json.dumps(envelope))
        self.assertFalse(list(self.root.rglob("*.sqlite3")))

    def test_legacy_worker_missing_receipt_cannot_complete_enabled_job(self):
        self.drive({"cues": self.cues, "count": 1})
        self.assertFalse(self.srt.exists())
        self.assertFalse(list(self.outbox.iterdir()))

    def test_wrong_audio_receipt_cannot_complete_job(self):
        result = self.response()
        result["candidate_receipt"]["audio_sha256"] = "0" * 64
        self.drive(result)
        self.assertFalse(self.srt.exists())

    def test_cue_mismatch_cannot_complete_job(self):
        result = self.response()
        result["cues"] = [{"start": 0.0, "end": 1.2, "text": "Different output."}]
        self.drive(result)
        self.assertFalse(self.srt.exists())

    def test_legacy_mode_does_not_require_receipt(self):
        requests = self.drive({"cues": self.cues, "count": 1}, enabled=False)
        self.assertTrue(self.srt.exists())
        self.assertIsNone(requests[0].get_header("X-candidate-receipt"))
        self.assertFalse(list(self.outbox.iterdir()))

    def test_autopilot_remote_returns_only_after_spooling(self):
        response = self.response()
        with patch("local_asr_transport.post_transcription", return_value=response), \
                contextlib.redirect_stdout(io.StringIO()):
            cues = self.auto._transcribe_remote("http://127.0.0.1:8009", str(self.audio),
                    candidate_outbox=str(self.outbox), catalog_root=str(self.media))
        self.assertEqual(cues, self.cues)
        self.assertEqual(len(list(self.outbox.glob("*.candidate.json"))), 1)
        self.assertFalse(list(self.root.rglob("*.sqlite3")))

    def test_autopilot_missing_receipt_queues_without_canonical_write(self):
        self.auto.MODEL_PATH = None
        self.srt.parent.mkdir()
        queued = []
        options = {"candidate_outbox": str(self.outbox), "catalog_root": str(self.media)}
        with patch.object(self.auto, "art", return_value=str(self.srt)), \
                patch.object(self.auto, "_queue_transcribe", side_effect=lambda *a, **k: queued.append(k)), \
                patch("local_asr_transport.post_transcription", return_value={"cues": self.cues}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.auto.run_transcribe([str(self.audio)], ["http://127.0.0.1:8009"], **options)
        self.assertFalse(self.srt.exists())
        self.assertEqual(queued, [options])

    def test_replay_transport_timeout_has_no_heartbeat_side_channel(self):
        with patch("local_asr_transport.post_transcription", return_value=self.response()) as post, \
                patch("threading.Thread") as thread, contextlib.redirect_stdout(io.StringIO()):
            self.auto._transcribe_remote("http://127.0.0.1:8009", str(self.audio),
                candidate_outbox=str(self.outbox), catalog_root=str(self.media),
                timeout=1200, heartbeat=False)
        self.assertEqual(post.call_args.kwargs["timeout"], 1200)
        thread.assert_not_called()

    def test_invalid_replay_transport_options_and_public_url_fail_before_source_read(self):
        for options in ({"timeout": 0}, {"timeout": 3601}, {"timeout": True}, {"heartbeat": "yes"},
                        {"max_audio_bytes": 0}, {"max_audio_bytes": True}):
            with self.subTest(options=options), patch("builtins.open") as source_open, self.assertRaises(ValueError):
                self.auto._transcribe_remote("http://127.0.0.1:8009", str(self.audio), **options)
            source_open.assert_not_called()
        with patch("builtins.open") as source_open, self.assertRaises(ValueError):
            self.auto._transcribe_remote("http://example.com", str(self.audio),
                candidate_outbox=str(self.outbox), catalog_root=str(self.media))
        source_open.assert_not_called()

    def test_growing_audio_cannot_bypass_bounded_read(self):
        with patch.object(self.auto.os.path, "getsize", return_value=1), \
                patch("local_asr_transport.post_transcription") as post, \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(ValueError, "SOURCE_TOO_LARGE"):
            self.auto._transcribe_remote("http://127.0.0.1:8009", str(self.audio),
                candidate_outbox=str(self.outbox), catalog_root=str(self.media),
                timeout=1200, heartbeat=False, max_audio_bytes=4)
        post.assert_not_called()

    def test_autopilot_local_records_cpu_fallback(self):
        import fw_transcribe
        self.auto.MODEL_PATH = str(self.root / "synthetic-model")
        def model(*a, **kw):
            if kw["device"] == "cuda":
                raise RuntimeError("synthetic CUDA unavailable")
            return types.SimpleNamespace(model=types.SimpleNamespace(device="cpu", compute_type="int8"))
        fake_fw = types.ModuleType("faster_whisper")
        fake_fw.WhisperModel = model
        def decode(*a, **kw):
            kw["details"].update(vad_filter=False, detected_language="ja")
            return self.cues
        with patch.dict(sys.modules, {"faster_whisper": fake_fw}), \
                patch.object(fw_transcribe, "run_task", side_effect=decode), \
                contextlib.redirect_stdout(io.StringIO()):
            returned = self.auto._transcribe_local(str(self.audio), candidate_outbox=str(self.outbox),
                                                    catalog_root=str(self.media))
        self.assertEqual(returned, self.cues)
        self.assertEqual(self.auto._LOCAL_MODEL["device"], "cpu")
        saved = json.loads(next(self.outbox.glob("*.candidate.json")).read_text(encoding="utf-8"))
        self.assertIn('"device": "cpu"', json.dumps(saved))
        self.assertIn('"compute_type": "int8"', json.dumps(saved))

    def test_queue_keeps_recording_requirement(self):
        self.auto.QUEUE = str(self.root / "queue" / "transcribe.jsonl")
        self.auto._queue_transcribe(str(self.audio), candidate_outbox=str(self.outbox), catalog_root=str(self.media))
        queued = json.loads(Path(self.auto.QUEUE).read_text())
        self.assertEqual(queued["candidate_outbox"], str(self.outbox))
        self.assertEqual(queued["catalog_root"], str(self.media))


class Transport(unittest.TestCase):
    def test_url_boundary(self):
        from local_asr_transport import transcription_url, LocalASRError
        for url in ("http://127.0.0.1:8009", "https://192.168.1.10/", "http://[::1]:9000", "http://10.0.0.10"):
            self.assertTrue(transcription_url(url).endswith("/transcribe"))
        for url in ("http://example.com", "http://8.8.8.8", "http://10.0.0.10/path", "http://u:p@10.0.0.10",
                    "http://10.0.0.10?x=y", "http://10.0.0.10#fragment", "http://169.254.169.254", "file:///audio.wav"):
            with self.subTest(url=url), self.assertRaises(LocalASRError):
                transcription_url(url)

    def test_no_proxy_redirect_and_bounded_response(self):
        import local_asr_transport as transport
        class Response(io.BytesIO):
            status = 200
        class Opener:
            def open(self, request, timeout):
                return Response(b'{"cues":[]}')
        observed = []
        def builder(*handlers):
            observed.extend(handlers)
            return Opener()
        with patch.object(transport.urllib.request, "build_opener", side_effect=builder):
            self.assertEqual(transport.post_transcription("http://127.0.0.1", data=b"fake", headers={}, timeout=1), {"cues": []})
        self.assertEqual(observed[0].proxies, {})
        with self.assertRaises(transport.LocalASRError):
            observed[1].redirect_request(None, None, 302, None, None, "https://example.com")
        with patch.object(transport.urllib.request, "build_opener", return_value=Opener()), \
                patch.object(transport, "MAX_RESPONSE_BYTES", 2), self.assertRaises(transport.LocalASRError):
            transport.post_transcription("http://127.0.0.1", data=b"fake", headers={}, timeout=1)


if __name__ == "__main__":
    unittest.main()
