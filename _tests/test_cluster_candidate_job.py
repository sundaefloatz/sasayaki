"""Invented WAVs and fake workers only; never loads models or opens network sockets."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import shutil
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
import wave

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
import cluster_candidate_job as job
from ai_candidate_receipts import build_asr_receipt


class ClusterJobs(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="synthetic-cluster-candidates-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "library"
        self.source = self.root / "Creator" / "Nested" / "Track.wav"
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b"invented source bytes; extraction is mocked")
        self.outbox = self.base / "outbox"
        self.directory = self.base / "job"
        self.canonical = self.base / "derived" / "ja.srt"
        self.lanes = [{"id": "one", "kind": "remote", "url": "http://127.0.0.1:8009", "model_id": "synthetic/asr-a"}]
        self.calls = []
        self.duration = 4.0

    def extract(self, source, chunk, scratch):
        fd, name = tempfile.mkstemp(prefix="fixture-", suffix=".wav", dir=scratch)
        os.close(fd)
        with wave.open(name, "wb") as output:
            output.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            output.writeframes(b"\0\0" * round((chunk["end"] - chunk["start"]) * 16000))
        return Path(name)

    def response(self, lane, wav, body, *, empty=False):
        with wave.open(str(wav), "rb") as audio:
            duration = audio.getnframes() / 16000
        cues = [] if empty else [{"start": 0, "end": min(1.2, duration), "text": "Repeated synthetic words."}]
        receipt = build_asr_receipt(cues, audio_sha256=hashlib.sha256(body).hexdigest(), model_id=lane["model_id"],
                                    device="cpu", compute_type="int8", details={"decode_completed": True, "decoded_duration": duration},
                                    language="ja", allow_empty=True)
        return {"cues": cues, "candidate_receipt": receipt, "candidate_status": "available_empty" if empty else "available"}

    def worker(self, lane, wav, body):
        self.calls.append(lane["id"])
        return self.response(lane, wav, body)

    def run_job(self, **overrides):
        args = dict(source=self.source, root=self.root, outbox=self.outbox, job_dir=self.directory,
                    lanes=self.lanes, canonical_path=self.canonical, candidate_only=True, chunk_seconds=2,
                    duration_reader=lambda _: self.duration, extractor=self.extract, worker=self.worker)
        args.update(overrides)
        return job.run_job(**args)

    def state(self):
        return json.loads((self.directory / "state.json").read_text())

    def test_complete_candidate_has_full_id_offsets_duplicates_and_no_canonical(self):
        result = self.run_job()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.canonical.exists())
        envelope = json.loads(Path(result["candidate_path"]).read_text())
        payload = envelope["payload"]
        self.assertEqual(payload["work_id"], "Creator/Nested/Track.wav")
        self.assertEqual([c["start_ms"] for c in payload["output"]["cues"]], [0, 2000])
        self.assertEqual([c["text"] for c in payload["output"]["cues"]], ["Repeated synthetic words."] * 2)
        self.assertEqual(payload["inputs"][0]["sha256"], hashlib.sha256(self.source.read_bytes()).hexdigest())
        self.assertEqual(list((self.directory / "scratch").iterdir()), [])
        self.assertIn("#AI_written", (self.directory / "RESUME.md").read_text())
        self.assertFalse(list(self.base.rglob("*.sqlite3")))
        self.assertEqual(self.run_job(resume=True)["run_id"], result["run_id"])
        self.assertEqual(len(self.calls), 2)

    def test_executable_resume_and_monitor_instructions_exist_before_requests(self):
        def inspect(lane, wav, body):
            helper = self.directory / "resume.py"
            compile(helper.read_text(encoding="utf-8"), str(helper), "exec")
            arguments = json.loads((self.directory / "resume-args.json").read_text())
            self.assertTrue(arguments["resume"])
            self.assertEqual(arguments["source"], str(self.source))
            note = (self.directory / "RESUME.md").read_text()
            self.assertIn("python resume.py", note)
            self.assertIn("python -m json.tool state.json", note)
            self.assertIn("python resume.py --retry-uncertain", note)
            return self.response(lane, wav, body)
        self.run_job(worker=inspect)
        prior = (self.directory / "resume.py").read_bytes()
        with self.assertRaises(FileExistsError):
            job.write_resume_files(self.directory, json.loads((self.directory / "resume-args.json").read_text()))
        self.assertEqual((self.directory / "resume.py").read_bytes(), prior)

    def test_verified_empty_chunk_is_preserved_but_whole_empty_is_not_completed(self):
        count = [0]
        def one_empty(lane, wav, body):
            count[0] += 1
            return self.response(lane, wav, body, empty=count[0] == 1)
        result = self.run_job(worker=one_empty)
        envelope = json.loads(Path(result["candidate_path"]).read_text())
        self.assertEqual(envelope["payload"]["parameters"]["zero_cue_chunks"], 1)
        self.directory = self.base / "empty-job"
        with self.assertRaisesRegex(ValueError, "NO_TRANSCRIPTION_OUTPUT"):
            self.run_job(worker=lambda *a: self.response(*a, empty=True))
        self.assertEqual(self.state()["status"], "interrupted")

    def test_failed_request_stops_unstarted_and_explicit_resume_reuses_success(self):
        self.duration = 6.0
        count = [0]
        def flaky(lane, wav, body):
            count[0] += 1
            if count[0] == 2:
                raise TimeoutError("private synthetic detail")
            return self.response(lane, wav, body)
        with self.assertRaisesRegex(job.ClusterJobError, "CHUNK_PROCESSING_FAILED"):
            self.run_job(worker=flaky)
        self.assertEqual(count[0], 2)
        self.assertEqual([c["status"] for c in self.state()["chunks"]], ["completed", "inflight", "pending"])
        self.assertFalse(list(self.outbox.glob("*.candidate.json")))
        self.assertEqual(list((self.directory / "scratch").iterdir()), [])
        with self.assertRaisesRegex(job.ClusterJobError, "UNCERTAIN_CHUNK_REQUIRES_EXPLICIT_RETRY"):
            self.run_job(resume=True, worker=flaky)
        result = self.run_job(resume=True, retry_uncertain=True, worker=flaky)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(count[0], 4)

    def test_receipt_persisted_before_state_crash_recovers_without_retry(self):
        original = job.atomic_json
        crash = [True]
        def atomic(path, value):
            if path.name == "state.json" and any(c["status"] == "completed" for c in value["chunks"]) and crash[0]:
                crash[0] = False
                raise OSError("synthetic interrupted checkpoint")
            return original(path, value)
        with mock.patch.object(job, "atomic_json", side_effect=atomic), self.assertRaises(job.ClusterJobError):
            self.run_job()
        result = self.run_job(resume=True)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(self.calls), 2)

    def test_source_or_model_change_blocks_resume_before_new_calls(self):
        self.run_job()
        self.lanes[0]["model_id"] = "other-model"
        with self.assertRaisesRegex(job.ClusterJobError, "RESUME_INPUT_OR_SETTINGS_CHANGED"):
            self.run_job(resume=True)
        self.lanes[0]["model_id"] = "synthetic/asr-a"
        self.source.write_bytes(b"changed invented source")
        with self.assertRaisesRegex(job.ClusterJobError, "RESUME_INPUT_OR_SETTINGS_CHANGED"):
            self.run_job(resume=True)
        self.assertEqual(len(self.calls), 2)

    def test_source_mutation_during_request_prevents_finalization(self):
        def changed(lane, wav, body):
            reply = self.response(lane, wav, body)
            self.source.write_bytes(b"changed while request was active")
            return reply
        with self.assertRaisesRegex(job.ClusterJobError, "SOURCE_CHANGED_DURING_JOB"):
            self.run_job(worker=changed, candidate_only=False)
        self.assertFalse(self.canonical.exists())
        self.assertFalse(list(self.outbox.glob("*.candidate.json")))

    def test_receipt_mismatch_never_proves_a_chunk(self):
        def wrong(lane, wav, body):
            reply = self.response(lane, wav, body)
            reply["candidate_receipt"]["audio_sha256"] = "0" * 64
            return reply
        with self.assertRaisesRegex(job.ClusterJobError, "CHUNK_RECEIPT_MISMATCH"):
            self.run_job(worker=wrong)
        self.assertEqual(self.state()["chunks"][0]["status"], "inflight")
        self.assertFalse(list(self.directory.glob("chunk-*.json")))

    def test_completed_chunk_file_tampering_is_not_trusted(self):
        self.run_job()
        path = self.directory / "chunk-0000.json"
        value = json.loads(path.read_text())
        value["chunk"]["receipt"]["parameters"]["details"]["synthetic_change"] = True
        value["chunk_sha256"] = job.digest(value["chunk"])
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(job.ClusterJobError, "CHUNK_CHECKPOINT_DIGEST_MISMATCH"):
            self.run_job(resume=True)
        self.assertEqual(len(self.calls), 2)

    def test_orphan_receipt_is_bound_to_inflight_uploaded_audio_digest(self):
        self.run_job()
        state = self.state()
        path = self.directory / "chunk-0000.json"
        envelope = json.loads(path.read_text())
        original_hash = envelope["chunk"]["audio_sha256"]
        state["status"] = "interrupted"
        state["chunks"][0] = {"status": "inflight", "audio_sha256": original_hash}
        job.atomic_json(self.directory / "state.json", state)
        # Model receipt and envelope agree internally, but are for another upload.
        envelope["chunk"]["audio_sha256"] = "a" * 64
        envelope["chunk"]["receipt"]["audio_sha256"] = "a" * 64
        envelope["chunk_sha256"] = job.digest(envelope["chunk"])
        path.write_text(json.dumps(envelope))
        with self.assertRaisesRegex(job.ClusterJobError, "CHUNK_UPLOAD_DIGEST_MISMATCH"):
            self.run_job(resume=True)
        self.assertEqual(len(self.calls), 2)

    def test_matching_orphan_receipt_recovers_without_repeating_upload(self):
        self.run_job()
        state = self.state()
        envelope = json.loads((self.directory / "chunk-0000.json").read_text())
        state["status"] = "interrupted"
        state["chunks"][0] = {"status": "inflight", "audio_sha256": envelope["chunk"]["audio_sha256"]}
        job.atomic_json(self.directory / "state.json", state)
        self.assertEqual(self.run_job(resume=True)["status"], "completed")
        self.assertEqual(len(self.calls), 2)

    def test_one_request_per_lane_and_out_of_order_completion_keeps_plan_order(self):
        self.duration = 8.0
        self.lanes.append({"id": "two", "kind": "remote", "url": "http://127.0.0.1:8010", "model_id": "synthetic/asr-b"})
        active, maxima, order = {}, {}, []
        mutex = threading.Lock()
        first_one_entered, first_two_finished = threading.Event(), threading.Event()
        def concurrent(lane, wav, body):
            name = lane["id"]
            with mutex:
                active[name] = active.get(name, 0) + 1
                maxima[name] = max(maxima.get(name, 0), active[name])
            # Force the intended out-of-order completion independently of CPU
            # scheduling/fsync speed. Both worker callbacks must actually enter.
            if name == "one":
                first_one_entered.set()
                self.assertTrue(first_two_finished.wait(10), 'second lane did not finish')
            else:
                self.assertTrue(first_one_entered.wait(10), 'first lane did not enter')
            response = self.response(lane, wav, body)
            with mutex:
                active[name] -= 1
                order.append(name)
                if name == "two":
                    first_two_finished.set()
            return response
        result = self.run_job(worker=concurrent)
        self.assertEqual(maxima, {"one": 1, "two": 1})
        self.assertEqual(order[0], "two")
        envelope = json.loads(Path(result["candidate_path"]).read_text())
        self.assertEqual([c["start_ms"] for c in envelope["payload"]["output"]["cues"]], [0, 2000, 4000, 6000])

    def test_receipt_precedes_atomic_canonical_and_failed_write_is_resumable(self):
        import fw_transcribe
        self.canonical.parent.mkdir()
        self.canonical.write_text("prior canonical")
        def failed(cues, path):
            self.assertEqual(len(list(self.outbox.glob("*.candidate.json"))), 1)
            raise OSError("synthetic disk failure")
        with mock.patch.object(fw_transcribe, "write_srt_atomic", side_effect=failed), self.assertRaises(OSError):
            self.run_job(candidate_only=False)
        self.assertEqual(self.canonical.read_text(), "prior canonical")
        result = self.run_job(candidate_only=False, resume=True)
        self.assertTrue(result["canonical_changed"])
        self.assertEqual(len(self.calls), 2)
        self.assertIn("Repeated synthetic words.", self.canonical.read_text())

    def test_completed_replay_does_not_overwrite_later_human_edits(self):
        import fw_transcribe
        self.run_job(candidate_only=False)
        with mock.patch.object(fw_transcribe, "write_srt_atomic") as write:
            self.assertFalse(self.run_job(candidate_only=False, resume=True)["canonical_changed"])
            self.canonical.write_text("later human correction")
            with self.assertRaisesRegex(job.ClusterJobError, "CANONICAL_CHANGED_AFTER_COMPLETION"):
                self.run_job(candidate_only=False, resume=True)
            write.assert_not_called()
        self.assertEqual(self.canonical.read_text(), "later human correction")

    def test_canonical_publication_crash_recovers_from_readback_without_rewrite(self):
        import fw_transcribe
        original = job.atomic_json
        crash = [True]
        def atomic(path, value):
            if path.name == "state.json" and value.get("status") == "completed" and crash[0]:
                crash[0] = False
                raise OSError("synthetic final checkpoint failure")
            return original(path, value)
        with mock.patch.object(job, "atomic_json", side_effect=atomic), self.assertRaises(OSError):
            self.run_job(candidate_only=False)
        self.assertTrue(self.canonical.exists())
        with mock.patch.object(fw_transcribe, "write_srt_atomic") as write:
            result = self.run_job(candidate_only=False, resume=True)
            self.assertFalse(result["canonical_changed"])
            write.assert_not_called()
        self.assertEqual(len(self.calls), 2)

    def test_second_job_cannot_replace_destination_changed_since_its_plan(self):
        first_directory = self.directory
        with self.assertRaises(job.ClusterJobError):
            self.run_job(candidate_only=False, worker=mock.Mock(side_effect=TimeoutError()))
        self.directory = self.base / "second-job"
        self.run_job(candidate_only=False)
        published = self.canonical.read_bytes()
        self.directory = first_directory
        with self.assertRaisesRegex(job.ClusterJobError, "CANONICAL_PUBLICATION_CONFLICT"):
            self.run_job(candidate_only=False, resume=True, retry_uncertain=True)
        self.assertEqual(self.canonical.read_bytes(), published)

    def test_uncertain_retry_refuses_changed_reextracted_bytes_before_request(self):
        with self.assertRaises(job.ClusterJobError):
            self.run_job(worker=mock.Mock(side_effect=TimeoutError()))
        previous_hash = self.state()["chunks"][0]["audio_sha256"]
        def changed(source, chunk, scratch):
            path = self.extract(source, chunk, scratch)
            data = bytearray(path.read_bytes())
            data[-1] = 1
            path.write_bytes(data)
            return path
        worker = mock.Mock()
        with self.assertRaisesRegex(job.ClusterJobError, "UNCERTAIN_CHUNK_AUDIO_CHANGED"):
            self.run_job(resume=True, retry_uncertain=True, extractor=changed, worker=worker)
        worker.assert_not_called()
        self.assertEqual(self.state()["chunks"][0]["uncertain_audio_sha256"], previous_hash)

    def test_helper_source_change_blocks_resume(self):
        self.run_job()
        changed = job.source_versions()
        changed["fw_transcribe.py"] = "a" * 64
        with mock.patch.object(job, "source_versions", return_value=changed), self.assertRaisesRegex(job.ClusterJobError, "RESUME_INPUT_OR_SETTINGS_CHANGED"):
            self.run_job(resume=True)
        self.assertEqual(len(self.calls), 2)

    def test_internal_duration_shortfall_stops_before_another_request(self):
        count = [0]
        def short(source, chunk, scratch):
            count[0] += 1
            return self.extract(source, {**chunk, "end": chunk["end"] - .05}, scratch)
        worker = mock.Mock()
        with self.assertRaisesRegex(job.ClusterJobError, "CHUNK_DURATION_MISMATCH"):
            self.run_job(extractor=short, worker=worker)
        worker.assert_not_called()
        self.assertEqual(count[0], 1)

    def test_receipt_budget_failure_is_explicit_and_does_not_publish(self):
        with mock.patch.object(job, "MAX_JOB_RECEIPT_BYTES", 20), self.assertRaisesRegex(job.ClusterJobError, "JOB_RECEIPT_STORAGE_LIMIT"):
            self.run_job()
        self.assertFalse(list(self.outbox.glob("*.candidate.json")))
        self.assertEqual(self.state()["chunks"][0]["status"], "inflight")

    def test_exact_job_lock_refuses_second_coordinator(self):
        self.run_job()
        with job.job_lock(self.directory), self.assertRaisesRegex(job.ClusterJobError, "CLUSTER_JOB_BUSY"):
            self.run_job(resume=True)

    @unittest.skipUnless(os.name == "nt", "Windows case-insensitive path aliases")
    def test_case_aliases_share_one_canonical_target_lock(self):
        self.canonical.parent.mkdir()
        alias = Path(str(self.canonical).upper())
        self.assertEqual(job.canonical_lock_path(self.canonical).name, job.canonical_lock_path(alias).name)
        with job.file_lock(job.canonical_lock_path(self.canonical)), self.assertRaisesRegex(job.ClusterJobError, "CLUSTER_JOB_BUSY"):
            with job.file_lock(job.canonical_lock_path(alias)):
                self.fail("case alias acquired a conflicting target lock")

    def test_extract_nonzero_after_partial_bytes_fails_and_cleans_owned_wav(self):
        scratch = self.base / "scratch"
        scratch.mkdir()
        def command(args, **kwargs):
            Path(args[-1]).write_bytes(b"partial data")
            self.assertEqual(kwargs["timeout"], job.EXTRACT_TIMEOUT)
            return types.SimpleNamespace(returncode=1)
        with mock.patch.object(job.subprocess, "run", side_effect=command), self.assertRaisesRegex(job.ClusterJobError, "CHUNK_EXTRACTION_FAILED"):
            job.extract_wav(self.source, {"start": 0, "end": 2}, scratch)
        self.assertEqual(list(scratch.iterdir()), [])

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed; generated PCM fixture only")
    def test_real_ffmpeg_extracts_generated_final_chunk_at_correct_offset(self):
        with wave.open(str(self.source), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(b"\0\0" * 32000 + struct.pack("<h", 1000) * 8000)
        scratch = self.base / "scratch"
        scratch.mkdir()
        wav = job.extract_wav(self.source, {"start": 2, "end": 2.5}, scratch)
        try:
            body, duration = job.wav_bytes(wav, .5, final=True)
            self.assertAlmostEqual(duration, .5, places=4)
            self.assertEqual(hashlib.sha256(body).hexdigest(), hashlib.sha256(wav.read_bytes()).hexdigest())
            self.assertNotEqual(body, self.source.read_bytes())
            with wave.open(str(wav), "rb") as audio:
                self.assertEqual(audio.getnframes(), 8000)
                self.assertEqual(struct.unpack("<h", audio.readframes(1))[0], 1000)
        finally:
            wav.unlink(missing_ok=True)

    def test_truncated_pcm_and_wrong_duration_are_rejected(self):
        scratch = self.base / "scratch"
        scratch.mkdir()
        wav = self.extract(self.source, {"start": 0, "end": 2}, scratch)
        with self.assertRaisesRegex(job.ClusterJobError, "CHUNK_DURATION_MISMATCH"):
            job.wav_bytes(wav, 3)
        wav.write_bytes(wav.read_bytes()[:-4])
        with self.assertRaisesRegex(job.ClusterJobError, "CHUNK_WAV_INVALID"):
            job.wav_bytes(wav, 2)

    def test_plan_limits_and_endpoint_policy(self):
        for seconds in (0, 901, True):
            with self.assertRaises(job.ClusterJobError):
                job.chunk_plan(10, seconds, self.lanes)
        with self.assertRaisesRegex(job.ClusterJobError, "CHUNK_COUNT_LIMIT"):
            job.chunk_plan(65, 1, self.lanes)
        self.assertEqual(job.chunk_plan(3, 2, self.lanes)[1]["end"], 3)
        with self.assertRaises(ValueError):
            job.validate_lanes([{**self.lanes[0], "url": "https://public.example"}])
        with self.assertRaisesRegex(job.ClusterJobError, "DUPLICATE_WORKER_ENDPOINT"):
            job.validate_lanes(self.lanes + [{**self.lanes[0], "id": "duplicate"}])

    def test_remote_request_opts_into_empty_and_receipt_without_using_proxy_path(self):
        from local_asr_transport import post_transcription
        with mock.patch("local_asr_transport.post_transcription", return_value={}) as send:
            job.request_worker(self.lanes[0], Path("unused.wav"), b"synthetic")
        self.assertEqual(send.call_args.kwargs["timeout"], job.WORKER_TIMEOUT)
        headers = send.call_args.kwargs["headers"]
        self.assertEqual(headers["X-Candidate-Receipt"], "1")
        self.assertEqual(headers["X-Candidate-Empty"], "1")

    def test_local_timeout_cleans_request_and_result(self):
        local_model = self.base / "model"
        local_model.mkdir()
        scratch = self.base / "scratch"
        scratch.mkdir()
        wav = self.extract(self.source, {"start": 0, "end": 2}, scratch)
        lane = {"id": "local", "kind": "local", "url": None, "model_id": str(local_model)}
        with mock.patch.object(job.subprocess, "run", side_effect=subprocess.TimeoutExpired("synthetic", 1)), self.assertRaises(subprocess.TimeoutExpired):
            job.request_worker(lane, wav, wav.read_bytes())
        self.assertEqual(list(scratch.iterdir()), [wav])


class CliBoundary(unittest.TestCase):
    def test_cluster_module_import_does_not_import_paths_or_gpu_runtime(self):
        spec = importlib.util.spec_from_file_location("synthetic_import_only_cluster", APP / "cluster_run.py")
        module = importlib.util.module_from_spec(spec)
        original = __import__
        def guarded(name, *args, **kwargs):
            if name in {"paths", "faster_whisper"}:
                raise AssertionError("Import-only tools must not read runtime defaults")
            return original(name, *args, **kwargs)
        with mock.patch("builtins.__import__", side_effect=guarded):
            spec.loader.exec_module(module)

    def test_capture_refuses_auto_mode_before_roster_or_model(self):
        fake_paths = types.ModuleType("paths")
        fake_paths.ROOT, fake_paths.WIKI = "synthetic-unused", "synthetic-unused"
        spec = importlib.util.spec_from_file_location("synthetic_cluster_cli", APP / "cluster_run.py")
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {"paths": fake_paths}):
            spec.loader.exec_module(module)
        for argv in (["cluster_run.py", "--candidate-only"], ["cluster_run.py", "--candidate-outbox", "unused"]):
            with mock.patch.object(sys, "argv", argv), mock.patch.object(module, "load_roster") as roster, contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                module.main()
            roster.assert_not_called()

    def test_canonical_root_mismatch_fails_before_worker_health_or_path_creation(self):
        with tempfile.TemporaryDirectory(prefix="synthetic-canonical-root-") as name:
            base = Path(name)
            requested, configured = base / "requested", base / "configured"
            requested.mkdir()
            configured.mkdir()
            fake_paths = types.SimpleNamespace(ROOT=str(configured), art=mock.Mock())
            spec = importlib.util.spec_from_file_location("synthetic_root_guard_cluster", APP / "cluster_run.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            argv = ["cluster_run.py", "--mode", "intratask", "--root", str(requested), "--file", str(requested / "Track.wav"),
                    "--candidate-outbox", str(base / "outbox"), "--candidate-worker", "http://127.0.0.1:8009"]
            with mock.patch.object(sys, "argv", argv), mock.patch.object(module, "runtime_paths", return_value=fake_paths), \
                    mock.patch.object(job, "remote_lane") as health, mock.patch.object(job, "run_job") as run, \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                module.main()
            health.assert_not_called()
            run.assert_not_called()
            fake_paths.art.assert_not_called()
            self.assertFalse((base / "outbox").exists())


if __name__ == "__main__":
    unittest.main()
