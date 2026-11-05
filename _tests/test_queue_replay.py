"""Adversarial replay tests with invented bytes and real synthetic ASR receipts.

No catalog, private/runtime data, model, GPU, or network is accessed. Canonical
paths and the worker are explicitly injected; receipt validation stays real.
"""
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
import replay_transcribe_queue as replay
from ai_candidate_receipts import build_asr_receipt, spool_asr_receipt, validate_envelope


class QueueReplay(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="synthetic-queue-replay-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.root = self.base / "library"
        self.data = self.base / "data"
        self.source = self.root / "Creator" / "Nested" / "Track.wav"
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b"invented audio; synthetic worker never decodes")
        self.queue = self.data / "_queue" / "transcribe.jsonl"
        self.queue.parent.mkdir(parents=True)
        self.outbox = self.base / "selected-row-outbox"
        self.worker_url = "http://127.0.0.1:18009"
        self.model_id = "synthetic/asr-a"
        self.calls = []
        self.worker_behavior = None
        fake_paths = types.SimpleNamespace(ROOT=str(self.root), DATA=str(self.data), art=self.art)
        patcher = mock.patch.object(replay, "runtime_paths", return_value=fake_paths)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(replay, "transcribe_remote", side_effect=self.worker)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.write_rows([self.row()])

    def art(self, audio, name, make=True):
        # Deliberately mirrors the community same-stem collision behavior.
        relative = Path(audio).relative_to(self.root)
        destination = self.data / "derived" / relative.parts[0] / Path(audio).stem / name
        if make:
            destination.parent.mkdir(parents=True, exist_ok=True)
        return str(destination)

    @property
    def canonical(self):
        return Path(self.art(self.source, "ja.srt", make=False))

    def row(self, *, capture=True, audio=None, **changes):
        source = Path(audio or self.source)
        row = {"audio": str(source), "out": self.art(source, "ja.srt", make=False), "queued": 1234}
        if capture:
            row.update(candidate_outbox=str(self.outbox), catalog_root=str(self.root))
        row.update(changes)
        return row

    def write_rows(self, rows):
        self.queue.write_bytes(b"".join(json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n" for row in rows))

    def selected(self, ordinal=0):
        return replay.inspect_queue(self.queue)[ordinal]

    def job_directory(self, row_id=None):
        return self.data / "_queue" / "replay" / (row_id or self.selected()["row_id"])

    def run_row(self, **overrides):
        arguments = dict(queue_path=self.queue, row_id=self.selected()["row_id"], root=self.root,
                         worker_url=self.worker_url, model_id=self.model_id)
        arguments.update(overrides)
        return replay.replay_row(**arguments)

    def receipt(self, audio, candidate_outbox, catalog_root, *, model_id=None, audio_hash=None, work_id=None):
        cues = [{"start": 0.125, "end": 1.25, "text": "Synthetic first cue."},
                {"start": 1.5, "end": 2.75, "text": "Synthetic second cue."}]
        receipt = build_asr_receipt(
            cues, audio_sha256=audio_hash or hashlib.sha256(Path(audio).read_bytes()).hexdigest(),
            model_id=model_id or self.model_id, device="cpu", compute_type="int8",
            details={"decode_completed": True, "decoded_duration": 3.0}, language="ja")
        path = spool_asr_receipt(receipt, work_id=work_id or Path(audio).relative_to(Path(catalog_root)).as_posix(),
                                 outbox=candidate_outbox)
        return cues, Path(path)

    def worker(self, url, audio, *, candidate_outbox=None, catalog_root=None, timeout=None, heartbeat=None,
               max_audio_bytes=None):
        self.assertEqual(url, self.worker_url)
        self.assertEqual(Path(audio), self.source)
        self.assertIsNotNone(candidate_outbox)
        self.assertEqual(Path(catalog_root), self.root)
        self.assertEqual(timeout, 1200)
        self.assertIs(heartbeat, False)
        self.assertEqual(max_audio_bytes, replay.MAX_SOURCE_BYTES)
        self.assertFalse((self.job_directory() / "ack.json").exists())
        self.calls.append(Path(candidate_outbox))
        if self.worker_behavior is not None:
            return self.worker_behavior(audio, candidate_outbox, catalog_root)
        return self.receipt(audio, candidate_outbox, catalog_root)[0]

    def assert_no_ack(self, row_id=None):
        self.assertFalse((self.job_directory(row_id) / "ack.json").exists())

    def assert_refused(self, **kwargs):
        with self.assertRaises(ValueError):
            self.run_row(**kwargs)

    def test_capture_preserves_exact_catalog_identity_and_row_outbox(self):
        before = self.queue.read_bytes()
        result = self.run_row()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(self.calls), 1)
        self.assertNotEqual(self.calls[0], self.outbox)
        self.assertIn("Synthetic first cue.", self.canonical.read_text(encoding="utf-8"))
        files = list(self.outbox.glob("*.candidate.json"))
        self.assertEqual(len(files), 1)
        envelope = json.loads(files[0].read_text(encoding="utf-8"))
        validate_envelope(envelope)
        self.assertEqual(envelope["payload"]["work_id"], "Creator/Nested/Track.wav")
        self.assertEqual(envelope["receipt"]["audio_sha256"], hashlib.sha256(self.source.read_bytes()).hexdigest())
        self.assertTrue((self.job_directory() / "ack.json").is_file())
        self.assertEqual(self.queue.read_bytes(), before)
        self.assertFalse(list(self.base.rglob("*.sqlite3")))

    def test_legacy_row_still_has_durable_private_receipt_but_no_global_candidate(self):
        self.write_rows([self.row(capture=False)])
        before = self.queue.read_bytes()
        self.assertFalse(self.selected()["capture_required"])
        self.assertEqual(self.run_row()["status"], "completed")
        self.assertFalse(self.outbox.exists())
        self.assertTrue(list(self.job_directory().rglob("*.candidate.json")))
        self.assertTrue(self.canonical.is_file())
        self.assertEqual(self.queue.read_bytes(), before)

    def test_completed_repeat_is_read_only_and_does_not_infer(self):
        first = self.run_row()
        snapshot = {p: p.read_bytes() for p in self.job_directory().rglob("*") if p.is_file()}
        canonical = self.canonical.read_bytes()
        self.worker_behavior = lambda *args: self.fail("Completed replay must not call worker")
        second = self.run_row()
        third = self.run_row(resume=True)
        self.assertEqual(second["status"], "completed")
        self.assertEqual(third["status"], "completed")
        self.assertEqual(second.get("run_id"), first.get("run_id"))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.canonical.read_bytes(), canonical)
        self.assertEqual({p: p.read_bytes() for p in self.job_directory().rglob("*") if p.is_file()}, snapshot)

    def test_orphan_receipt_recovers_without_a_second_inference(self):
        def crash_after_receipt(*args):
            self.receipt(*args)
            raise TimeoutError("synthetic lost response after durable receipt")
        self.worker_behavior = crash_after_receipt
        self.assert_refused()
        self.assert_no_ack()
        self.worker_behavior = lambda *args: self.fail("Durable matching receipt must be recovered")
        self.assertEqual(self.run_row(resume=True)["status"], "completed")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(list(self.outbox.glob("*.candidate.json"))), 1)

    def test_uncertain_request_requires_explicit_retry_and_new_attempt(self):
        self.worker_behavior = lambda *args: (_ for _ in ()).throw(TimeoutError("synthetic lost request"))
        self.assert_refused()
        self.assert_no_ack()
        self.assert_refused(resume=True)
        self.assertEqual(len(self.calls), 1)
        self.worker_behavior = None
        self.assertEqual(self.run_row(resume=True, retry_uncertain=True)["status"], "completed")
        self.assertEqual(len(self.calls), 2)
        self.assertNotEqual(self.calls[0], self.calls[1])
        self.assertTrue(self.calls[0].exists())

    def test_corrupt_intent_status_cannot_bypass_uncertain_retry_confirmation(self):
        self.worker_behavior = lambda *args: (_ for _ in ()).throw(TimeoutError("synthetic lost request"))
        self.assert_refused()
        self.assertEqual(len(self.calls), 1)
        checkpoint = self.job_directory() / "state.json"
        state = json.loads(checkpoint.read_text(encoding="utf-8"))
        self.assertTrue(state["attempts"])
        self.assertEqual(state["attempt_id"], state["attempts"][-1])
        state["status"] = "intent"
        checkpoint.write_text(json.dumps(state), encoding="utf-8")
        self.worker_behavior = None
        self.assert_refused(resume=True)
        self.assertEqual(len(self.calls), 1)
        self.assert_no_ack()
        self.assertFalse(self.canonical.exists())

    def test_wrong_actual_model_never_publishes_or_acks(self):
        self.worker_behavior = lambda *args: self.receipt(*args, model_id="synthetic/wrong-model")[0]
        self.assert_refused()
        self.assert_no_ack()
        self.assertFalse(self.canonical.exists())
        self.assertFalse(list(self.outbox.glob("*.candidate.json")))

    def test_wrong_receipt_source_or_identity_cannot_prove_completion(self):
        for changes in ({"audio_hash": "0" * 64}, {"work_id": "Creator/Other.wav"}):
            with self.subTest(changes=changes):
                self.write_rows([self.row(queued=1234 + len(self.calls))])
                self.worker_behavior = lambda *args: self.receipt(*args, **changes)[0]
                self.assert_refused()
                self.assert_no_ack()
                self.assertFalse(self.canonical.exists())

    def test_receipt_and_returned_cues_must_agree(self):
        def mismatch(*args):
            cues, _ = self.receipt(*args)
            return [dict(cues[0], text="Different completion")]
        self.worker_behavior = mismatch
        self.assert_refused()
        self.assert_no_ack()
        self.assertFalse(self.canonical.exists())

    def test_source_change_after_request_blocks_publication(self):
        def changed(*args):
            cues, _ = self.receipt(*args)
            self.source.write_bytes(b"different synthetic bytes after inference")
            return cues
        self.worker_behavior = changed
        self.assert_refused()
        self.assert_no_ack()
        self.assertFalse(self.canonical.exists())
        self.assertFalse(list(self.outbox.glob("*.candidate.json")))

    def test_source_change_before_resume_refuses_without_call(self):
        self.worker_behavior = lambda *args: (_ for _ in ()).throw(TimeoutError("synthetic interruption"))
        self.assert_refused()
        self.source.write_bytes(b"new source cannot inherit old intent")
        self.worker_behavior = None
        self.assert_refused(resume=True, retry_uncertain=True)
        self.assertEqual(len(self.calls), 1)
        self.assert_no_ack()

    def test_resume_expected_model_or_endpoint_drift_is_not_silent(self):
        self.worker_behavior = lambda *args: (_ for _ in ()).throw(TimeoutError("synthetic interruption"))
        self.assert_refused()
        self.worker_behavior = None
        self.assert_refused(resume=True, retry_uncertain=True, model_id="synthetic/another")
        self.assert_refused(resume=True, retry_uncertain=True, worker_url="http://127.0.0.1:18010")
        self.assertEqual(len(self.calls), 1)

    def test_row_change_or_relocation_cannot_reuse_prior_identity(self):
        selected = self.selected()
        self.queue.write_bytes(self.queue.read_bytes().replace(b'1234', b'1235'))
        self.assert_refused(row_id=selected["row_id"])
        self.write_rows([self.row(queued=1), self.row()])
        self.assert_refused(row_id=selected["row_id"])
        self.assertEqual(len(self.calls), 0)

    def test_existing_output_requires_explicit_replacement(self):
        self.canonical.parent.mkdir(parents=True)
        self.canonical.write_text("existing owner subtitle", encoding="utf-8")
        self.assert_refused()
        self.assertEqual(len(self.calls), 0)
        self.assertEqual(self.canonical.read_text(), "existing owner subtitle")
        self.assertEqual(self.run_row(replace_existing=True)["status"], "completed")
        self.assertIn("Synthetic first cue.", self.canonical.read_text())

    def test_edited_completed_output_does_not_reinfer_or_overwrite(self):
        self.run_row()
        self.canonical.write_text("owner edit after completion", encoding="utf-8")
        self.assert_refused(resume=True, replace_existing=True)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.canonical.read_text(), "owner edit after completion")

    def test_output_change_during_request_wins_over_generated_subtitle(self):
        def edited(*args):
            cues, _ = self.receipt(*args)
            self.canonical.parent.mkdir(parents=True, exist_ok=True)
            self.canonical.write_text("concurrent owner output", encoding="utf-8")
            return cues
        self.worker_behavior = edited
        self.assert_refused()
        self.assert_no_ack()
        self.assertEqual(self.canonical.read_text(), "concurrent owner output")

    def test_root_and_queued_destination_mismatch_fail_before_worker(self):
        other = self.base / "other-root"
        other.mkdir()
        self.assert_refused(root=other)
        self.write_rows([self.row(out=str(self.base / "unexpected.srt"))])
        self.assert_refused()
        self.assertEqual(len(self.calls), 0)
        self.assertFalse((self.base / "unexpected.srt").exists())

    def test_capture_fields_are_a_pair_and_catalog_root_is_bound(self):
        invalid = [self.row(candidate_outbox=None), self.row(catalog_root=None),
                   self.row(catalog_root=str(self.base))]
        for row in invalid:
            with self.subTest(row=row):
                self.write_rows([row])
                self.assert_refused()
        self.assertEqual(len(self.calls), 0)

    def test_inspection_is_metadata_only_and_selected_row_is_explicit(self):
        second_outbox = self.base / "not-selected"
        self.write_rows([self.row(), self.row(candidate_outbox=str(second_outbox), queued=2345)])
        before = self.queue.read_bytes()
        rows = replay.inspect_queue(self.queue)
        self.assertEqual([row["line_number"] for row in rows], [1, 2])
        self.assertNotEqual(rows[0]["row_id"], rows[1]["row_id"])
        self.assertTrue(all(row["capture_required"] for row in rows))
        self.assertFalse(list((self.data / "_queue").glob("replay")))
        self.run_row(row_id=rows[1]["row_id"])
        self.assertFalse(self.outbox.exists())
        self.assertEqual(len(list(second_outbox.glob("*.candidate.json"))), 1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.queue.read_bytes(), before)

    def test_duplicate_json_keys_and_incomplete_tail_are_refused(self):
        normal = json.dumps(self.row()).encode()
        for raw in (b'{"audio":"first","audio":"second","out":"third","queued":1}\n', normal):
            with self.subTest(raw=raw[:30]):
                self.queue.write_bytes(raw)
                with self.assertRaises(ValueError):
                    replay.inspect_queue(self.queue)
        self.assertEqual(len(self.calls), 0)

    def test_queue_file_location_is_part_of_row_identity(self):
        first = self.selected()["row_id"]
        copied = self.queue.with_name("copied.jsonl")
        copied.write_bytes(self.queue.read_bytes())
        self.assertNotEqual(first, replay.inspect_queue(copied)[0]["row_id"])

    def test_oversized_queue_is_rejected_before_admission(self):
        with mock.patch.object(replay, "MAX_QUEUE_BYTES", self.queue.stat().st_size - 1):
            with self.assertRaises(ValueError):
                replay.inspect_queue(self.queue)
        self.assertFalse((self.data / "_queue" / "replay").exists())
        self.assertEqual(len(self.calls), 0)

    def test_source_bound_is_checked_before_worker(self):
        with mock.patch.object(replay, "MAX_SOURCE_BYTES", self.source.stat().st_size - 1):
            self.assert_refused()
        self.assertEqual(len(self.calls), 0)
        self.assert_no_ack()

    def test_changed_worker_code_refuses_resume_before_inference(self):
        self.worker_behavior = lambda *args: (_ for _ in ()).throw(TimeoutError("synthetic interruption"))
        with mock.patch.object(replay, "code_hashes", return_value={"synthetic-helper.py": "a" * 64}):
            self.assert_refused()
        self.worker_behavior = None
        with mock.patch.object(replay, "code_hashes", return_value={"synthetic-helper.py": "b" * 64}):
            self.assert_refused(resume=True, retry_uncertain=True)
        self.assertEqual(len(self.calls), 1)
        self.assert_no_ack()

    def test_disk_failure_never_acks_and_resume_reuses_durable_receipt(self):
        with mock.patch.object(replay, "write_srt_atomic", side_effect=OSError("synthetic disk failure")):
            self.assert_refused()
        self.assert_no_ack()
        self.assertFalse(self.canonical.exists())
        self.worker_behavior = lambda *args: self.fail("Resume must use receipt after disk failure")
        self.assertEqual(self.run_row(resume=True)["status"], "completed")
        self.assertEqual(len(self.calls), 1)

    def test_ack_publication_observes_durable_output_and_candidate(self):
        original = replay.immutable_json
        observed = []
        def save(path, value):
            if Path(path).name == "ack.json":
                self.assertTrue(self.canonical.is_file())
                self.assertIn("Synthetic first cue.", self.canonical.read_text())
                candidates = list(self.outbox.glob("*.candidate.json"))
                self.assertEqual(len(candidates), 1)
                validate_envelope(json.loads(candidates[0].read_text()))
                observed.append(True)
            return original(path, value)
        with mock.patch.object(replay, "immutable_json", side_effect=save):
            self.assertEqual(self.run_row()["status"], "completed")
        self.assertEqual(observed, [True])

    def test_crash_after_canonical_before_ack_resumes_without_inference_or_rewrite(self):
        original = replay.immutable_json
        def interrupted_ack(path, value):
            if Path(path).name == "ack.json":
                raise OSError("synthetic loss between canonical publication and acknowledgement")
            return original(path, value)
        with mock.patch.object(replay, "immutable_json", side_effect=interrupted_ack):
            self.assert_refused()
        self.assertTrue(self.canonical.exists())
        self.assert_no_ack()
        before = self.canonical.read_bytes()
        self.worker_behavior = lambda *args: self.fail("Already published work must not infer again")
        with mock.patch.object(replay, "write_srt_atomic", side_effect=AssertionError("Canonical already published")):
            self.assertEqual(self.run_row(resume=True)["status"], "completed")
        self.assertEqual(self.canonical.read_bytes(), before)
        self.assertEqual(len(self.calls), 1)

    def test_orphan_receipt_with_wrong_provenance_never_skips_validation(self):
        def interrupted_wrong_receipt(*args):
            self.receipt(*args, model_id="synthetic/not-the-requested-model")
            raise TimeoutError("synthetic interrupted response")
        self.worker_behavior = interrupted_wrong_receipt
        self.assert_refused()
        self.worker_behavior = lambda *args: self.fail("Wrong saved receipt must require operator resolution")
        self.assert_refused(resume=True)
        self.assert_no_ack()
        self.assertFalse(self.canonical.exists())
        self.assertEqual(len(self.calls), 1)

    def test_same_stem_work_cannot_overwrite_a_newer_canonical_baseline(self):
        # Admit Track.wav while its destination is absent, then another work with
        # the same creator/stem produces an output while the request is pending.
        sibling = self.root / "Creator" / "Other" / "Track.flac"
        sibling.parent.mkdir(parents=True)
        sibling.write_bytes(b"different invented work with same mirrored stem")
        self.assertEqual(self.art(sibling, "ja.srt", make=False), str(self.canonical))
        def collision(*args):
            cues, _ = self.receipt(*args)
            destination = Path(self.art(sibling, "ja.srt"))
            destination.write_text("other work already completed", encoding="utf-8")
            return cues
        self.worker_behavior = collision
        self.assert_refused()
        self.assert_no_ack()
        self.assertEqual(self.canonical.read_text(), "other work already completed")
        self.worker_behavior = None
        self.assert_refused(resume=True, replace_existing=True)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.canonical.read_text(), "other work already completed")

    def test_simultaneous_replay_of_one_row_has_only_one_request(self):
        entered, release = threading.Event(), threading.Event()
        results, failures = [], []
        def slow(*args):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("synthetic test failed to release worker")
            return self.receipt(*args)[0]
        self.worker_behavior = slow
        def execute():
            try:
                results.append(self.run_row())
            except BaseException as error:
                failures.append(error)
        thread = threading.Thread(target=execute, daemon=True)
        thread.start()
        try:
            self.assertTrue(entered.wait(5), "First replay must reach fake worker")
            self.assert_refused(resume=True, retry_uncertain=True)
            self.assertEqual(len(self.calls), 1)
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertFalse(failures)
        self.assertEqual([result["status"] for result in results], ["completed"])

    def test_interrupted_initial_intent_can_restart_without_manual_state_deletion(self):
        original = replay.immutable_json
        def interrupted_intent(path, value):
            if Path(path).name == "intent.json":
                raise OSError("synthetic admission interrupted before immutable intent")
            return original(path, value)
        with mock.patch.object(replay, "immutable_json", side_effect=interrupted_intent):
            self.assert_refused()
        self.assertEqual(len(self.calls), 0)
        self.assert_no_ack()
        self.assertEqual(self.run_row()["status"], "completed")
        self.assertEqual(len(self.calls), 1)

    def _assert_initial_staging_recovery(self, content):
        original = replay.atomic_json
        leftover = self.job_directory() / ".checkpoint-deadbeef"
        def killed_before_replace(path, value):
            if Path(path).name == "intent.json":
                # A real SIGKILL bypasses atomic_json's finally cleanup. Leave its
                # own bounded staging name deliberately, without publishing intent.
                leftover.write_bytes(content)
                raise OSError("synthetic process loss before intent os.replace")
            return original(path, value)
        with mock.patch.object(replay, "atomic_json", side_effect=killed_before_replace):
            self.assert_refused()
        self.assertFalse((self.job_directory() / "intent.json").exists())
        self.assertEqual(len(self.calls), 0)
        self.assertEqual(leftover.read_bytes(), content)
        self.assertEqual(self.run_row()["status"], "completed")
        self.assertEqual(leftover.read_bytes(), content, "Recovery must retain unexplored staging bytes")
        self.assertEqual(len(self.calls), 1)

    def test_empty_initial_atomic_staging_survives_and_does_not_strand_row(self):
        self._assert_initial_staging_recovery(b"")

    def test_partial_initial_atomic_staging_survives_and_does_not_strand_row(self):
        self._assert_initial_staging_recovery(b'{"version":1,"row_id":"partial')

    def test_unknown_initial_leftover_blocks_without_request_or_cleanup(self):
        directory = self.job_directory()
        directory.mkdir(parents=True)
        unknown = directory / "unowned.txt"
        unknown.write_bytes(b"unknown files must not be claimed")
        self.assert_refused()
        self.assertEqual(unknown.read_bytes(), b"unknown files must not be claimed")
        self.assertEqual(len(self.calls), 0)
        self.assert_no_ack()

    def test_oversized_initial_staging_blocks_without_request_or_cleanup(self):
        directory = self.job_directory()
        directory.mkdir(parents=True)
        oversized = directory / ".checkpoint-deadbeef"
        with oversized.open("wb") as stream:
            stream.truncate(replay.MAX_INITIAL_STAGING_FILE_BYTES + 1)
        self.assert_refused()
        self.assertEqual(oversized.stat().st_size, replay.MAX_INITIAL_STAGING_FILE_BYTES + 1)
        self.assertEqual(len(self.calls), 0)
        self.assert_no_ack()

    def test_hardlinked_initial_staging_blocks_without_request_or_cleanup(self):
        directory = self.job_directory()
        directory.mkdir(parents=True)
        original = self.base / "invented-unrelated-bytes"
        original.write_bytes(b"a staging name does not authorize linked data")
        linked = directory / ".checkpoint-deadbeef"
        os.link(original, linked)
        self.assertEqual(linked.stat().st_nlink, 2)
        self.assert_refused()
        self.assertEqual(original.read_bytes(), b"a staging name does not authorize linked data")
        self.assertTrue(linked.exists())
        self.assertEqual(len(self.calls), 0)
        self.assert_no_ack()

    def test_symlinked_initial_staging_blocks_without_request_or_cleanup(self):
        directory = self.job_directory()
        directory.mkdir(parents=True)
        original = self.base / "invented-unrelated-bytes"
        original.write_bytes(b"unrelated synthetic target")
        linked = directory / ".checkpoint-deadbeef"
        try:
            linked.symlink_to(original)
        except OSError:
            self.skipTest("Creating symlinks requires unavailable OS privileges")
        self.assert_refused()
        self.assertTrue(linked.is_symlink())
        self.assertEqual(original.read_bytes(), b"unrelated synthetic target")
        self.assertEqual(len(self.calls), 0)
        self.assert_no_ack()

    def test_directory_disguised_as_initial_staging_is_rejected(self):
        directory = self.job_directory()
        directory.mkdir(parents=True)
        disguised = directory / ".checkpoint-deadbeef"
        disguised.mkdir()
        self.assert_refused()
        self.assertTrue(disguised.is_dir())
        self.assertEqual(len(self.calls), 0)
        self.assert_no_ack()

    def test_source_mutation_during_canonical_write_cannot_receive_ack(self):
        original = replay.write_srt_atomic
        def changed(cues, destination):
            original(cues, destination)
            self.source.write_bytes(b"source replaced during atomic canonical write")
        with mock.patch.object(replay, "write_srt_atomic", side_effect=changed):
            self.assert_refused()
        self.assert_no_ack()
        self.assertEqual(len(self.calls), 1)

    def test_resume_instructions_exist_before_the_first_request(self):
        def inspect(*args):
            directory = self.job_directory()
            self.assertIn("#AI_written", (directory / "RESUME.md").read_text(encoding="utf-8"))
            self.assertIn("python resume.py", (directory / "RESUME.md").read_text(encoding="utf-8"))
            compile((directory / "resume.py").read_text(encoding="utf-8"), "synthetic-resume.py", "exec")
            arguments = json.loads((directory / "resume-args.json").read_text(encoding="utf-8"))
            self.assertEqual(arguments["row_id"], self.selected()["row_id"])
            self.assertTrue(arguments["resume"])
            self.assertFalse(arguments["retry_uncertain"])
            return self.receipt(*args)[0]
        self.worker_behavior = inspect
        self.assertEqual(self.run_row()["status"], "completed")

    def test_published_ack_survives_following_checkpoint_failure(self):
        original = replay.atomic_json
        def interrupted_final_state(path, value):
            if Path(path).name == "state.json" and value.get("status") == "completed":
                raise OSError("synthetic checkpoint interruption after durable acknowledgement")
            return original(path, value)
        with mock.patch.object(replay, "atomic_json", side_effect=interrupted_final_state):
            self.assert_refused()
        ack = self.job_directory() / "ack.json"
        self.assertTrue(ack.is_file())
        before = ack.read_bytes()
        self.worker_behavior = lambda *args: self.fail("Final checkpoint recovery must not infer")
        with mock.patch.object(replay, "write_srt_atomic", side_effect=AssertionError("Already published")):
            self.assertEqual(self.run_row(resume=True)["status"], "completed")
        self.assertEqual(ack.read_bytes(), before)
        self.assertEqual(len(self.calls), 1)

    def test_durable_intent_before_raw_or_helpers_can_resume_after_process_loss(self):
        original = replay.immutable_json
        def published_then_interrupted(path, value):
            result = original(path, value)
            if Path(path).name == "intent.json":
                raise OSError("synthetic loss immediately after durable metadata publication")
            return result
        with mock.patch.object(replay, "immutable_json", side_effect=published_then_interrupted):
            self.assert_refused()
        intent = self.job_directory() / "intent.json"
        self.assertTrue(intent.is_file())
        self.assertEqual(intent.stat().st_nlink, 1)
        before = intent.read_bytes()
        self.assertEqual(len(self.calls), 0)
        self.assertEqual(self.run_row(resume=True)["status"], "completed")
        self.assertEqual(intent.read_bytes(), before)
        self.assertEqual(len(self.calls), 1)

    @unittest.skipUnless(os.name == "posix", "Directory fsync is a POSIX durability contract")
    def test_canonical_parent_is_fsynced_before_acknowledgement(self):
        original_open, original_fsync = os.open, os.fsync
        original_write, original_metadata = replay.write_srt_atomic, replay.immutable_json
        directory_fds = {}
        events = []
        def opened(path, flags, *args, **kwargs):
            descriptor = original_open(path, flags, *args, **kwargs)
            if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                directory_fds[descriptor] = Path(path)
            else:
                directory_fds.pop(descriptor, None)
            return descriptor
        def synced(descriptor):
            result = original_fsync(descriptor)
            if directory_fds.get(descriptor) == self.canonical.parent:
                events.append("canonical-parent-fsync")
            return result
        def written(cues, destination):
            result = original_write(cues, destination)
            events.append("canonical-written")
            return result
        def metadata(path, value):
            if Path(path).name == "ack.json":
                events.append("ack")
            return original_metadata(path, value)
        with mock.patch.object(os, "open", side_effect=opened), mock.patch.object(os, "fsync", side_effect=synced), \
                mock.patch.object(replay, "write_srt_atomic", side_effect=written), \
                mock.patch.object(replay, "immutable_json", side_effect=metadata):
            self.assertEqual(self.run_row()["status"], "completed")
        written_at = events.index("canonical-written")
        ack_at = events.index("ack")
        self.assertIn("canonical-parent-fsync", events[written_at + 1:ack_at])


if __name__ == "__main__":
    unittest.main()
