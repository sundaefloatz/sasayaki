"""Invented sound detections and empty scans; no media/model/runtime access."""
import copy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ai_outputs import OutputStore, StoreError, validate_candidate_payload


def payload(cues=None):
    cues = [] if cues is None else cues
    return {"work_id": "Synthetic/Album/Recording.wav", "role": "sound_cues",
            "engine": {"model_id": "synthetic-clap", "runtime": "fixture"}, "parameters": {},
            "prompt_sha256": None, "inputs": [{"kind": "audio", "sha256": "a" * 64}],
            "evidence_kind": "acoustic_detection", "output": {"cues": cues},
            "coverage": {"decoded_complete": True, "decoded_duration_ms": 10500,
                         "windows_total": 3, "windows_scored": 2, "windows_skipped": 1,
                         "outcome": "detections" if cues else "no_detections"}}


class AcousticCoverageTests(unittest.TestCase):
    def test_pure_validation_opens_nothing_and_retains_optional_absence(self):
        sample = payload()
        with patch("builtins.open", side_effect=AssertionError("No file reads")), \
                patch("ai_outputs.sqlite3.connect", side_effect=AssertionError("No DB")):
            canonical = validate_candidate_payload(sample)
        self.assertEqual(canonical["coverage"], sample["coverage"])
        self.assertEqual(canonical["output"], {"cues": [], "text": ""})
        self.assertEqual(canonical["status"], "completed")
        self.assertNotIn("failure", canonical)
        self.assertNotIn("created_at", canonical)
        self.assertEqual(validate_candidate_payload(canonical), canonical)

    def test_no_hit_scan_can_be_judged_without_fake_cue(self):
        with tempfile.TemporaryDirectory() as directory:
            store = OutputStore(directory)
            run = store.create_run(payload())
            self.assertEqual(run["cue_count"], 0)
            self.assertEqual(run["status"], "completed")
            self.assertEqual(store.get_cues(run["work_id"], run["run_id"])["cues"], [])
            review = store.add_review({"work_id": run["work_id"], "kind": "assessment",
                                       "run_id": run["run_id"], "verdict": "correct"})
            accepted = store.accept_run({"work_id": run["work_id"], "run_id": run["run_id"],
                                        "review_id": review["review_id"], "confirm": True,
                                        "expected_artifact_sha256": run["artifact_sha256"]})
            self.assertFalse(run["canonical_changed"])
            self.assertIsNotNone(accepted)
            self.assertEqual(store.get_run(run["work_id"], run["run_id"])["coverage"], run["coverage"])

    def test_silence_gate_can_skip_every_window(self):
        sample = payload()
        sample["coverage"].update(windows_scored=0, windows_skipped=3)
        self.assertEqual(validate_candidate_payload(sample)["coverage"]["windows_scored"], 0)

    def test_empty_runs_require_matching_completed_acoustic_coverage(self):
        variations = []
        for key, value in (("decoded_complete", False), ("decoded_duration_ms", 0),
                           ("windows_total", 0), ("windows_scored", -1),
                           ("windows_skipped", 2), ("outcome", "detections")):
            sample = payload(); sample["coverage"][key] = value; variations.append(sample)
        for value in (None, {}, {**payload()["coverage"], "extra": 1}):
            sample = payload(); sample["coverage"] = value; variations.append(sample)
        sample = payload(); del sample["coverage"]; variations.append(sample)
        for role, evidence in (("transcription", "acoustic_transcription"),
                               ("translation", "text_derived"), ("research", "text_derived"),
                               ("sound_cues", "text_inference")):
            sample = payload(); sample.update(role=role, evidence_kind=evidence); variations.append(sample)
        sample = payload(); sample.update(status="failed", failure={"code":"fail","message":"Synthetic failure"}); variations.append(sample)
        for sample in variations:
            with self.subTest(sample=sample), self.assertRaises(StoreError):
                validate_candidate_payload(sample)

    def test_detection_ranges_must_fit_audio_and_scored_windows(self):
        cue = {"cue_id": "one", "start_ms": 5000, "end_ms": 10500, "text": "tapping"}
        sample = payload([cue])
        self.assertEqual(validate_candidate_payload(sample)["output"]["cues"], [cue])
        for change in ("overlong", "zero_scored", "wrong_outcome"):
            bad = copy.deepcopy(sample)
            if change == "overlong": bad["output"]["cues"][0]["end_ms"] += 1
            if change == "zero_scored": bad["coverage"].update(windows_scored=0, windows_skipped=3)
            if change == "wrong_outcome": bad["coverage"]["outcome"] = "no_detections"
            with self.subTest(change=change), self.assertRaises(StoreError):
                validate_candidate_payload(bad)

    def test_existing_nonempty_detection_without_coverage_stays_compatible(self):
        sample = payload([{"cue_id":"one","start_ms":0,"end_ms":1000,"text":"tapping"}])
        del sample["coverage"]
        canonical = validate_candidate_payload(sample)
        self.assertNotIn("coverage", canonical)


if __name__ == "__main__":
    unittest.main()
