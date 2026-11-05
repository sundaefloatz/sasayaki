"""Synthetic fixtures only; never imports paths.py or reads real application data."""
import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ai_outputs import OutputStore, StoreError, dispatch, work_id, MAX_REQUEST_BYTES
import ai_outputs

ROOT = Path(__file__).resolve().parents[1]
WID = "Fixture Creator/Album/Track01.wav"


def sample(**updates):
    value = {"work_id": WID, "role": "transcription",
             "engine": {"model_id": "synthetic/whisper", "runtime": "fixture", "revision": "test-only"},
             "parameters": {"beam_size": 5, "temperature": 0}, "prompt_sha256": None,
             "inputs": [{"kind": "audio", "sha256": "1" * 64}],
             "evidence_kind": "acoustic_transcription", "language": "ja",
             "output": {"cues": [{"cue_id": "1", "start_ms": 0, "end_ms": 1000, "text": "Synthetic sentence."}]}}
    value.update(updates)
    return value


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = OutputStore(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def create(self, **changes):
        return self.store.create_run(sample(**changes))

    def assertBad(self, callback, status=None):
        with self.assertRaises(StoreError) as caught:
            callback()
        if status is not None:
            self.assertEqual(caught.exception.status, status)

    def assessment(self, run, verdict="correct", **extra):
        return self.store.add_review(dict(work_id=WID, kind="assessment", run_id=run["run_id"], verdict=verdict, **extra))

    def accept(self, run, review, **extra):
        return self.store.accept_run(dict(work_id=WID, run_id=run["run_id"], review_id=review["review_id"],
                                          expected_artifact_sha256=run["artifact_sha256"], confirm=True, **extra))

    def test_read_empty_has_no_filesystem_write(self):
        self.assertEqual(self.store.status(WID)["counts"]["completed"], 0)
        self.assertEqual(self.store.list_runs(WID)["runs"], [])
        self.assertEqual(self.store.history(WID)["events"], [])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_full_catalog_id_keeps_subfolders_extensions_and_separators(self):
        a = self.create(work_id="Fixture\\First\\Track01.wav")
        b = self.create(work_id="Fixture/Second/Track01.wav")
        c = self.create(work_id="Fixture/First/Track01.mp3")
        self.assertEqual(a["work_id"], "Fixture/First/Track01.wav")
        self.assertEqual(self.store.list_runs("Fixture\\First\\Track01.wav")["runs"], [a])
        self.assertNotEqual(a["work_id"], b["work_id"])
        self.assertNotEqual(a["work_id"], c["work_id"])

    def test_rejects_unsafe_work_ids(self):
        for value in ("../x", "/x", "C:\\x", "A/../x", "A//x", "A/./x", "\\\\host\\x", "A\0x", "Owner_Private/x"):
            with self.subTest(value=value):
                self.assertBad(lambda: self.create(work_id=value))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_remote_bookmark_id_is_preserved_for_research(self):
        remote = "remote:youtube:fixture_video-01"
        run = self.create(work_id=remote, role="research", evidence_kind="text_derived", output={"text": "Synthetic source research."})
        self.assertEqual(self.store.get_run(remote, run["run_id"])["work_id"], remote)
        for invalid in ("remote:youtube:../x", "remote:youtube:/x", "remote:YouTube:ID", "remote:youtube:"):
            self.assertBad(lambda: work_id(invalid))

    def test_source_text_and_single_cue_lookup_preserve_identity(self):
        data = sample(); data["output"]["cues"][0]["source_text"] = "Original synthetic input."
        run = self.store.create_run(data)
        cue = dispatch(self.store, {"action": "get_cue", "payload": {"work_id": WID, "run_id": run["run_id"], "cue_id": "1"}})
        self.assertEqual(cue["ordinal"], 0)
        self.assertEqual(cue["cue"]["source_text"], "Original synthetic input.")
        self.assertBad(lambda: self.store.get_cue(WID, run["run_id"], "missing"), 404)

    def test_root_requires_absolute_existing_directory(self):
        self.assertBad(lambda: OutputStore("."))
        self.assertBad(lambda: OutputStore(self.root / "missing"))
        f = self.root / "file"; f.write_text("fixture")
        self.assertBad(lambda: OutputStore(f))
        self.assertBad(lambda: OutputStore(self.root / "x" / ".."))

    def test_private_root_rejected_before_content_access(self):
        private = self.root / "Owner_Private"
        self.assertBad(lambda: OutputStore(private), 403)
        self.assertFalse(private.exists())

    def test_symlink_ancestor_and_store_and_db_rejected(self):
        target = self.root / "target"; target.mkdir()
        link = self.root / "link"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("Host does not permit creating synthetic symlinks")
        self.assertBad(lambda: OutputStore(link), 403)
        store_link = self.root / "ai_outputs"; store_link.symlink_to(target, target_is_directory=True)
        self.assertBad(lambda: self.store.status(WID), 403)
        store_link.unlink(); store_link.mkdir()
        real_db = target / "dummy"; real_db.write_text("do not read")
        db_link = store_link / "outputs.sqlite3"; db_link.symlink_to(real_db)
        self.assertBad(lambda: self.create(), 403)
        self.assertEqual(real_db.read_text(), "do not read")

    def test_journal_link_rejected(self):
        self.create()
        target = self.root / "sentinel"; target.write_text("unchanged")
        try:
            (self.root / "ai_outputs" / "outputs.sqlite3-journal").symlink_to(target)
        except OSError:
            self.skipTest("Host does not permit creating synthetic symlinks")
        self.assertBad(lambda: self.create(), 403)
        self.assertEqual(target.read_text(), "unchanged")

    def test_hardlinked_database_rejected(self):
        self.create()
        os.link(self.store.database, self.root / "db-hardlink")
        self.assertBad(lambda: self.store.status(WID), 403)

    @unittest.skipUnless(os.name == "nt", "Windows-specific junction check")
    def test_windows_junction_is_rejected(self):
        target = self.root / "junction-target"; target.mkdir()
        link = self.root / "junction-link"
        # New-Item creates only this synthetic junction. Explicit rmdir below
        # removes the link itself, leaving its verified temp-root target intact.
        quote = lambda p: "'" + str(p).replace("'", "''") + "'"
        script = f"New-Item -ItemType Junction -Path {quote(link)} -Target {quote(target)} -ErrorAction Stop | Out-Null"
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                                capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:
            self.skipTest("Synthetic junction creation unavailable on this host")
        try:
            self.assertBad(lambda: OutputStore(link), 403)
            self.assertTrue(target.exists())
        finally:
            if link.parent == self.root and target.parent == self.root:
                link.rmdir()

    def test_all_roles_remain_distinct(self):
        self.create()
        self.create(role="translation", evidence_kind="text_derived", inputs=[{"kind": "text", "sha256": "2" * 64}])
        self.create(role="research", evidence_kind="text_derived", output={"text": "Synthetic research."})
        self.create(role="sound_cues", evidence_kind="text_inference")
        self.create(role="sound_cues", evidence_kind="acoustic_detection")
        self.assertEqual(len(self.store.list_runs(WID)["runs"]), 5)
        self.assertEqual(len(self.store.list_runs(WID, "sound_cues")["runs"]), 2)
        self.assertEqual({r["role"] for r in self.store.list_runs(WID)["runs"]},
                         {"transcription", "translation", "research", "sound_cues"})

    def test_evidence_cannot_mislabel_text_as_acoustic(self):
        self.assertBad(lambda: self.create(role="sound_cues", evidence_kind="acoustic_detection", inputs=[{"kind": "text", "sha256": "1" * 64}]))
        self.assertBad(lambda: self.create(role="translation", evidence_kind="acoustic_detection"))
        self.assertBad(lambda: self.create(evidence_kind="text_inference"))
        text_run = self.create(role="translation", evidence_kind="text_derived", inputs=[{"kind": "text", "sha256": "2" * 64}])
        self.assertBad(lambda: self.create(role="sound_cues", evidence_kind="acoustic_detection",
                                          inputs=[{"kind": "audio", "source_run_id": text_run["run_id"], "sha256": text_run["artifact_sha256"]}]))

    def test_hash_covers_exact_preserved_output(self):
        original = sample()
        original["output"]["cues"][0]["text"] = "Synthetic  spaces\n新しい 🤍"
        result = self.store.create_run(original)
        cues = self.store.get_cues(WID, result["run_id"])["cues"]
        artifact = {"cues": original["output"]["cues"], "text": ""}
        encoded = json.dumps(artifact, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(result["artifact_sha256"], hashlib.sha256(encoded).hexdigest())
        self.assertEqual(cues, original["output"]["cues"])
        self.assertEqual(result["validation"], "structure_only")

    def test_cues_page_without_truncating_10001_cues(self):
        cues = [{"cue_id": str(i), "start_ms": i * 1000, "end_ms": i * 1000 + 999,
                 "text": f"Synthetic cue {i}"} for i in range(10001)]
        run = self.create(output={"cues": cues})
        first = self.store.get_cues(WID, run["run_id"])
        last = self.store.get_cues(WID, run["run_id"], offset=10000)
        self.assertEqual(len(first["cues"]), 100)
        self.assertEqual(first["next_offset"], 100)
        self.assertEqual(last["cues"], [cues[-1]])
        self.assertIsNone(last["next_offset"])
        self.assertEqual(first["total"], 10001)

    def test_research_text_pagination_including_unicode(self):
        text = "研究🤍" * 6000
        run = self.create(role="research", evidence_kind="text_derived", output={"text": text})
        a = self.store.get_text(WID, run["run_id"])
        b = self.store.get_text(WID, run["run_id"], offset=a["next_offset"])
        c = self.store.get_text(WID, run["run_id"], offset=b["next_offset"])
        self.assertEqual(a["text"] + b["text"] + c["text"], text)
        self.assertIsNone(c["next_offset"])
        self.assertNotIn("text", self.store.get_run(WID, run["run_id"]))

    def test_run_list_pagination(self):
        runs = [self.create() for _ in range(4)]
        a = self.store.list_runs(WID, limit=2)
        b = self.store.list_runs(WID, offset=a["next_offset"], limit=2)
        self.assertEqual([r["run_id"] for r in a["runs"] + b["runs"]], [r["run_id"] for r in reversed(runs)])
        self.assertIsNone(b["next_offset"])

    def test_pagination_limits_are_not_silently_unbounded(self):
        run = self.create()
        for call in (lambda: self.store.get_cues(WID, run["run_id"], limit=101),
                     lambda: self.store.list_runs(WID, limit=0),
                     lambda: self.store.history(WID, limit=1000),
                     lambda: self.store.get_text(WID, run["run_id"], limit=8001),
                     lambda: self.store.list_runs(WID, offset=-1),
                     lambda: self.store.list_runs(WID, limit=True)):
            self.assertBad(call)

    def test_inputs_link_exact_completed_source_run_and_cues(self):
        source = self.create()
        payload = sample(role="translation", evidence_kind="text_derived",
                         inputs=[{"kind": "transcript", "sha256": source["artifact_sha256"], "source_run_id": source["run_id"]}],
                         prompt_sha256="3" * 64)
        payload["output"]["cues"][0]["source_cues"] = [{"run_id": source["run_id"], "cue_id": "1"}]
        candidate = self.store.create_run(payload)
        self.assertEqual(candidate["inputs"][0]["source_run_id"], source["run_id"])
        payload["inputs"][0]["sha256"] = "f" * 64
        self.assertBad(lambda: self.store.create_run(payload), 409)
        payload["inputs"][0]["sha256"] = source["artifact_sha256"]
        payload["output"]["cues"][0]["source_cues"][0]["cue_id"] = "missing"
        self.assertBad(lambda: self.store.create_run(payload), 404)
        self.assertEqual(self.store.status(WID)["counts"]["completed"], 2)

    def test_cross_work_provenance_and_read_rejected(self):
        source = self.create()
        self.assertBad(lambda: self.store.get_run("Other/work.wav", source["run_id"]), 404)
        self.assertBad(lambda: self.create(work_id="Other/work.wav", role="translation", evidence_kind="text_derived", inputs=[{"kind": "transcript", "sha256": source["artifact_sha256"], "source_run_id": source["run_id"]}]), 404)

    def test_invalid_cues_roll_back_whole_run(self):
        bad = sample(); bad["output"]["cues"] *= 2
        self.assertBad(lambda: self.store.create_run(bad))
        bad = sample(); bad["output"]["cues"][0]["end_ms"] = 0
        self.assertBad(lambda: self.store.create_run(bad))
        bad = sample(); bad["output"]["cues"][0]["start_ms"] = float("nan")
        self.assertBad(lambda: self.store.create_run(bad))
        self.assertEqual(self.store.status(WID)["counts"]["completed"], 0)

    def test_invalid_metadata_and_credentials_rejected(self):
        for change in ({"engine": {"model_id": "x"}}, {"prompt_sha256": "incorrect"},
                       {"parameters": {"api_key": "fixture-do-not-store"}}, {"parameters": {"authorization": "fixture"}},
                       {"parameters": {"n": float("inf")}}, {"role": "unknown"}, {"status": "running"},
                       {"output": {"cues": []}}, {"unexpected": True}):
            with self.subTest(change=change):
                self.assertBad(lambda: self.create(**change))
        self.assertEqual(self.store.status(WID)["counts"]["completed"], 0)

    def test_oversize_payload_rejected_before_store_create(self):
        value = sample(parameters={"oversize": "x" * MAX_REQUEST_BYTES})
        self.assertBad(lambda: self.store.create_run(value), 413)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_finalized_failure_has_no_candidate_output(self):
        failure = self.create(status="failed", output={}, failure={"code": "fixture_failure", "message": "Synthetic timeout."})
        self.assertEqual(failure["cue_count"], 0)
        self.assertEqual(self.store.status(WID)["counts"]["failed"], 1)
        self.assertBad(lambda: self.assessment(failure))
        self.assertBad(lambda: self.create(status="failed", failure={"code": "x", "message": "x"}))

    def test_concurrent_creates_are_atomic_and_all_retained(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            runs = list(pool.map(lambda i: self.create(engine={"model_id": f"fixture/model-{i}", "runtime": "fixture"}), range(24)))
        self.assertEqual(len({r["run_id"] for r in runs}), 24)
        self.assertEqual(self.store.status(WID)["counts"]["completed"], 24)
        for run in runs:
            self.assertEqual(len(self.store.get_cues(WID, run["run_id"])["cues"]), 1)

    def test_writer_backlog_retries_then_all_submissions_persist(self):
        self.create()  # Start with a committed store and hold its writer slot.
        with closing(sqlite3.connect(self.store.database, isolation_level=None)) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            with ThreadPoolExecutor(max_workers=8) as pool:
                futures = [pool.submit(self.create, engine={"model_id": f"backlog/{i}", "runtime": "fixture"})
                           for i in range(24)]
                time.sleep(0.20)
                self.assertFalse(any(future.done() for future in futures))
                blocker.rollback()
                runs = [future.result(timeout=10) for future in futures]
        self.assertEqual(len({run["run_id"] for run in runs}), 24)
        self.assertEqual(self.store.status(WID)["counts"]["completed"], 25)

    def test_writer_deadline_is_bounded_and_failed_write_adds_no_rows(self):
        original = self.create()
        with closing(sqlite3.connect(self.store.database, isolation_level=None)) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            with patch.object(ai_outputs, "WRITE_LOCK_SECONDS", 0.06):
                started = time.monotonic()
                self.assertBad(self.create, 503)
                self.assertLess(time.monotonic() - started, 1.0)
            blocker.rollback()
        self.assertEqual(self.store.status(WID)["counts"]["completed"], 1)
        self.assertEqual(self.store.get_run(WID, original["run_id"]), original)

    def test_committed_schema_is_not_initialized_again(self):
        self.create()
        # If a later writer reruns DDL this deliberately invalid schema fails.
        with patch.object(ai_outputs, "_SCHEMA", "NOT VALID SQL;"):
            self.create()
        self.assertEqual(self.store.status(WID)["counts"]["completed"], 2)

    def test_writer_retry_does_not_hide_non_lock_errors(self):
        class BrokenConnection:
            def execute(self, sql):
                if sql == "BEGIN IMMEDIATE":
                    raise sqlite3.OperationalError("synthetic I/O failure")
        with patch.object(ai_outputs.time, "sleep") as sleeper:
            with self.assertRaisesRegex(sqlite3.OperationalError, "synthetic I/O failure"):
                ai_outputs._begin_write(BrokenConnection())
            sleeper.assert_not_called()

    def test_duplicate_run_id_never_overwrites(self):
        rid = "a" * 32
        with ThreadPoolExecutor(max_workers=6) as pool:
            def attempt(i):
                try:
                    return self.create(run_id=rid, engine={"model_id": f"fixture/model-{i}", "runtime": "fixture"})
                except StoreError as e:
                    return e.status
            results = list(pool.map(attempt, range(6)))
        self.assertEqual(sum(isinstance(r, dict) for r in results), 1)
        self.assertEqual(results.count(409), 5)
        self.assertEqual(self.store.status(WID)["counts"]["completed"], 1)

    def test_database_update_and_delete_are_forbidden(self):
        run = self.create()
        with closing(sqlite3.connect(self.store.database)) as conn:
            for sql in ("DELETE FROM runs", "UPDATE cues SET payload='{}'", "UPDATE runs SET status='failed'"):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(sql)
        self.assertEqual(self.store.get_run(WID, run["run_id"]), run)

    def test_independent_assessment_is_not_pair_preference(self):
        a, b = self.create(), self.create()
        ra = self.assessment(a, cue_id="1")
        rb = self.assessment(b, "incorrect", cue_id="1", correction="Synthetic correction.")
        pair = self.store.add_review({"work_id": WID, "kind": "comparison", "run_id": a["run_id"], "other_run_id": b["run_id"],
                                      "cue_id": "1", "other_cue_id": "1", "verdict": "both_wrong"})
        self.assertEqual([e["verdict"] for e in self.store.history(WID)["events"]], ["both_wrong", "incorrect", "correct"])
        self.assertEqual(self.store.get_cues(WID, b["run_id"])["cues"][0]["text"], "Synthetic sentence.")
        self.assertBad(lambda: self.accept(a, ra))
        self.assertBad(lambda: self.accept(b, rb))
        self.assertBad(lambda: self.accept(a, pair))

    def test_invalid_review_references_rejected(self):
        a = self.create()
        research = self.create(role="research", evidence_kind="text_derived", output={"text": "Fixture"})
        self.assertBad(lambda: self.assessment(a, cue_id="missing"), 404)
        self.assertBad(lambda: self.assessment(a, correction="needs a cue"))
        self.assertBad(lambda: self.store.add_review({"work_id": WID, "kind": "comparison", "run_id": a["run_id"], "other_run_id": research["run_id"], "verdict": "prefer_a"}))
        self.assertBad(lambda: self.store.add_review({"work_id": WID, "kind": "comparison", "run_id": a["run_id"], "other_run_id": a["run_id"], "verdict": "prefer_a"}))

    def test_whole_research_comparison_revisions_leave_candidates_and_acceptance_unchanged(self):
        canonical = self.root / "canonical-research.md"
        canonical.write_text("Owner's canonical synthetic research.", encoding="utf-8")
        original = canonical.read_bytes()
        texts = ["Synthetic run A: the invented album has two tracks.",
                 "Synthetic run B: track two needs more source evidence. 研究"]
        runs = [self.create(role="research", evidence_kind="text_derived",
                            engine={"model_id": f"fixture/research-{i}", "runtime": "fixture"},
                            inputs=[{"kind": "text", "sha256": "2" * 64}],
                            output={"text": text}) for i, text in enumerate(texts)]
        a, b = runs
        payload = {"work_id": WID, "kind": "comparison", "run_id": a["run_id"],
                   "other_run_id": b["run_id"], "verdict": "prefer_a",
                   "note": "Compared the entire saved research outputs."}
        first = dispatch(self.store, {"action": "add_review", "payload": payload})
        self.assertNotIn("cue_id", first)
        self.assertNotIn("other_cue_id", first)
        self.assertEqual(self.store.history(WID, "acceptances")["events"], [])
        receipt = self.accept(a, first)

        second = self.store.add_review(dict(payload, verdict="prefer_b", supersedes=first["review_id"]))
        self.assertEqual(second["supersedes"], first["review_id"])
        self.assertBad(lambda: self.store.add_review(dict(payload, supersedes=first["review_id"])), 409)
        self.assertBad(lambda: self.accept(a, first), 409)
        self.assertBad(lambda: self.accept(a, second))
        # A later preference is a new judgment, not an implicit acceptance or a
        # retroactive edit of the owner's earlier explicit acceptance receipt.
        self.assertEqual(self.store.history(WID, "acceptances")["events"], [receipt])
        self.assertEqual(self.store.status(WID)["counts"]["acceptances"], 1)
        page = self.store.history(WID, limit=1)
        older = self.store.history(WID, offset=page["next_offset"], limit=1)
        self.assertEqual(page["events"], [second])
        self.assertEqual(older["events"], [first])
        self.assertIsNone(older["next_offset"])
        for run, text in zip(runs, texts):
            self.assertEqual(self.store.get_run(WID, run["run_id"]), run)
            self.assertEqual(self.store.get_text(WID, run["run_id"])["text"], text)
            self.assertEqual(self.store.get_cues(WID, run["run_id"])["cues"], [])
        self.assertEqual(canonical.read_bytes(), original)
        self.assertFalse(receipt["canonical_changed"])

    def test_whole_sound_comparison_can_prefer_completed_no_detection_run(self):
        coverage = {"decoded_complete": True, "decoded_duration_ms": 3000,
                    "windows_total": 3, "windows_scored": 3, "windows_skipped": 0,
                    "outcome": "no_detections"}
        no_hits = self.create(role="sound_cues", evidence_kind="acoustic_detection",
                              engine={"model_id": "fixture/detector-a", "runtime": "fixture"},
                              coverage=coverage, output={"cues": []})
        cue = {"cue_id": "event-1", "start_ms": 1000, "end_ms": 2000,
               "text": "Synthetic tap detection."}
        detection = self.create(role="sound_cues", evidence_kind="acoustic_detection",
                                engine={"model_id": "fixture/detector-b", "runtime": "fixture"},
                                coverage=dict(coverage, outcome="detections"), output={"cues": [cue]})
        payload = {"work_id": WID, "kind": "comparison", "run_id": no_hits["run_id"],
                   "other_run_id": detection["run_id"], "verdict": "prefer_a",
                   "note": "The synthetic detection is a false positive; the whole quiet run is better."}
        review = self.store.add_review(payload)
        self.assertNotIn("cue_id", review)
        self.assertNotIn("other_cue_id", review)
        self.assertEqual(self.store.status(WID)["counts"]["acceptances"], 0)
        self.assertBad(lambda: self.store.add_review(dict(payload, other_cue_id="event-1")))
        self.assertBad(lambda: self.store.add_review(dict(payload, cue_id="invented", other_cue_id="event-1")), 404)
        self.assertEqual(self.store.history(WID)["events"], [review])
        self.assertBad(lambda: self.accept(detection, review))
        self.assertEqual(self.accept(no_hits, review)["run_id"], no_hits["run_id"])
        self.assertEqual(self.store.get_run(WID, no_hits["run_id"]), no_hits)
        self.assertEqual(self.store.get_run(WID, detection["run_id"]), detection)
        self.assertEqual(self.store.get_cues(WID, no_hits["run_id"])["cues"], [])
        self.assertEqual(self.store.get_cues(WID, detection["run_id"])["cues"], [cue])

    def test_whole_comparison_rejects_incomplete_foreign_or_mixed_scope_without_history_write(self):
        a, b = self.create(), self.create()
        other_work = self.create(work_id="Another Fixture/Track01.wav")
        research = self.create(role="research", evidence_kind="text_derived", output={"text": "Synthetic notes."})
        failed = self.create(status="failed", output={}, failure={"code": "fixture_failure", "message": "Synthetic timeout."})
        payload = {"work_id": WID, "kind": "comparison", "run_id": a["run_id"],
                   "other_run_id": b["run_id"], "verdict": "no_preference"}
        existing = self.store.add_review(payload)
        invalid = [({"other_run_id": a["run_id"]}, 400),
                   ({"other_run_id": other_work["run_id"]}, 404),
                   ({"run_id": other_work["run_id"]}, 404),
                   ({"other_run_id": research["run_id"]}, 400),
                   ({"run_id": failed["run_id"]}, 400),
                   ({"other_run_id": failed["run_id"]}, 400),
                   ({"cue_id": "1"}, 400), ({"other_cue_id": "1"}, 400),
                   ({"cue_id": None, "other_cue_id": None}, 400),
                   ({"cue_id": "", "other_cue_id": ""}, 400)]
        for change, status in invalid:
            with self.subTest(change=change):
                self.assertBad(lambda: self.store.add_review(dict(payload, **change)), status)
                self.assertEqual(self.store.history(WID)["events"], [existing])
        self.assertEqual(self.store.history(other_work["work_id"])["events"], [])
        self.assertEqual(self.store.status(WID)["counts"]["acceptances"], 0)

    def test_whole_comparison_supersession_is_separate_from_cues_and_assessments(self):
        a, b = self.create(), self.create()
        pair = {"work_id": WID, "kind": "comparison", "run_id": a["run_id"],
                "other_run_id": b["run_id"], "verdict": "prefer_a"}
        first = self.store.add_review(pair)
        cue_review = self.store.add_review(dict(pair, cue_id="1", other_cue_id="1", verdict="prefer_b"))
        assessment = self.assessment(a, "incorrect", cue_id="1", correction="Synthetic proposed correction.")
        for event in (cue_review, assessment):
            self.assertNotIn("supersedes", event)
        self.assertBad(lambda: self.store.add_review(dict(pair, supersedes=cue_review["review_id"])))
        self.assertBad(lambda: self.store.add_review(dict(pair, cue_id="1", other_cue_id="1", supersedes=first["review_id"])))
        latest = self.store.add_review(dict(pair, verdict="both_acceptable"))
        self.assertEqual(latest["supersedes"], first["review_id"])
        history = {event["review_id"]: event for event in self.store.history(WID)["events"]}
        self.assertEqual(history, {event["review_id"]: event for event in (first, cue_review, assessment, latest)})
        self.assertBad(lambda: self.accept(a, first), 409)
        self.assertBad(lambda: self.accept(b, cue_review))
        self.assertEqual(self.accept(b, latest)["review_id"], latest["review_id"])
        for run in (a, b):
            self.assertEqual(self.store.get_cues(WID, run["run_id"])["cues"], sample()["output"]["cues"])

    def test_acceptance_is_explicit_digest_checked_and_receipt_only(self):
        canonical = self.root / "derived" / "Fixture" / "en.srt"
        canonical.parent.mkdir(parents=True); canonical.write_text("canonical fixture unchanged")
        a = self.create(); review = self.assessment(a)
        receipt = self.accept(a, review)
        self.assertEqual(receipt["effect"], "receipt_only")
        self.assertFalse(receipt["canonical_changed"])
        self.assertEqual(canonical.read_text(), "canonical fixture unchanged")
        self.assertEqual(self.store.history(WID, "acceptances")["events"], [receipt])
        payload = {"work_id": WID, "run_id": a["run_id"], "review_id": review["review_id"], "expected_artifact_sha256": a["artifact_sha256"], "confirm": False}
        self.assertBad(lambda: self.store.accept_run(payload))
        payload["confirm"] = True; payload["expected_artifact_sha256"] = "e" * 64
        self.assertBad(lambda: self.store.accept_run(payload), 409)

    def test_acceptance_honors_prefer_b_and_rejects_a(self):
        a, b = self.create(), self.create()
        pair = self.store.add_review({"work_id": WID, "kind": "comparison", "run_id": a["run_id"], "other_run_id": b["run_id"], "verdict": "prefer_b"})
        self.assertBad(lambda: self.accept(a, pair))
        self.assertEqual(self.accept(b, pair)["run_id"], b["run_id"])

    def test_revised_rating_is_appended_and_old_approval_cannot_be_reused(self):
        a = self.create()
        first = self.assessment(a)
        second = self.assessment(a, "incorrect", supersedes=first["review_id"])
        self.assertEqual(len(self.store.history(WID)["events"]), 2)
        self.assertEqual(second["supersedes"], first["review_id"])
        self.assertBad(lambda: self.accept(a, first), 409)
        self.assertBad(lambda: self.accept(a, second))

    def test_latest_same_target_review_governs_without_explicit_supersedes(self):
        run = self.create(); first = self.assessment(run)
        latest = self.assessment(run, "incorrect")
        self.assertEqual(latest["supersedes"], first["review_id"])
        self.assertBad(lambda: self.accept(run, first), 409)
        self.assertBad(lambda: self.assessment(run, "correct", supersedes=first["review_id"]), 409)
        current = self.assessment(run, "correct")
        self.assertEqual(self.accept(run, current)["review_id"], current["review_id"])

    def test_history_cannot_be_updated_or_deleted(self):
        a = self.create(); review = self.assessment(a); self.accept(a, review)
        with closing(sqlite3.connect(self.store.database)) as conn:
            for sql in ("DELETE FROM reviews", "DELETE FROM acceptances", "UPDATE reviews SET payload='{}'"):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(sql)

    def test_dispatch_strict_fields(self):
        result = dispatch(self.store, {"action": "status", "payload": {"work_id": WID}})
        self.assertEqual(result["work_id"], WID)
        self.assertBad(lambda: dispatch(self.store, {"action": "delete", "payload": {}}))
        self.assertBad(lambda: dispatch(self.store, {"action": [], "payload": {}}))
        self.assertBad(lambda: dispatch(self.store, {"action": "status", "payload": {"work_id": WID, "path": "../file"}}))

    def test_cli_json_success_and_safe_errors(self):
        def call(body):
            return subprocess.run([sys.executable, str(ROOT / "ai_outputs.py"), "--data-root", str(self.root)],
                                  input=body, capture_output=True, timeout=10)
        response = call(json.dumps({"action": "create_run", "payload": sample()}).encode())
        self.assertEqual(response.returncode, 0, response.stderr)
        self.assertTrue(json.loads(response.stdout)["ok"])
        response = call(b"not JSON")
        self.assertEqual(response.returncode, 1)
        self.assertEqual(json.loads(response.stdout)["status"], 400)
        self.assertEqual(response.stderr, b"")
        for raw in (b'{"action":"status","action":"create_run","payload":{}}',
                    b'{"action":[],"payload":{}}', b'{"action":"create_run","payload":[]}'):
            response = call(raw)
            self.assertEqual(response.returncode, 1)
            self.assertEqual(json.loads(response.stdout)["status"], 400)
            self.assertEqual(response.stderr, b"")

    def test_malformed_types_are_store_errors_not_tracebacks(self):
        for field in ("work_id", "role", "engine", "parameters", "inputs", "evidence_kind", "output"):
            for invalid in (None, [], 42, True):
                with self.subTest(field=field, invalid=invalid):
                    self.assertBad(lambda: self.create(**{field: invalid}))

    def test_large_integer_surrogate_and_endpoint_url_are_clean_errors(self):
        self.assertBad(lambda: self.create(parameters={"seed": 10**1000}))
        self.assertBad(lambda: self.create(engine={"model_id": "\ud800", "runtime": "fixture"}))
        self.assertBad(lambda: self.create(engine={"model_id": "fixture", "runtime": "fixture", "endpoint_id": "http://user:pass@host"}))

    def test_future_database_version_is_not_silently_rewritten(self):
        self.create()
        with closing(sqlite3.connect(self.store.database)) as conn:
            conn.execute("PRAGMA user_version=2")
        self.assertBad(lambda: self.create(), 503)
        self.assertBad(lambda: self.store.status(WID), 503)


if __name__ == "__main__":
    unittest.main()
