"""Synthetic temporary roots only; real process lifecycle, fake model completion."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from uuid import uuid4

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
import ai_comparison_jobs as jobs
import generate_translation_candidate as generator

WID = "Synthetic Creator/Album/Track.wav"


def synthetic_srt(count):
    return "\n\n".join(f"{i * 3 + 1}\n00:00:{i:02d},001 --> 00:00:{i:02d},999\nSynthetic source {i}." for i in range(count)) + "\n"


FAKE_RUNNER = r'''
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, APP_PATH)
import generate_translation_candidate as g
mode_path = Path(__file__).with_name("mode.json")
class FakeClient:
    def __init__(self, *args): pass
    def request(self, body):
        mode = json.loads(mode_path.read_text())
        with open(Path(__file__).with_name("calls"), "a") as f: f.write("request\n")
        if mode.get("crash"): os._exit(9)
        time.sleep(mode.get("sleep", 0))
        body = json.loads(body)
        cues = json.loads(body["messages"][1]["content"])["cues"]
        cues = [{"cue_id": c["cue_id"], "start_ms": c["start_ms"], "end_ms": c["end_ms"], "text": "Synthetic translated " + c["cue_id"]} for c in cues]
        raw = g.encoded({"model": "wrong-model" if mode.get("wrong_model") else body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"cues": cues})}}]})
        return {"raw": raw, "complete": True, "http_status": 200, "transport_code": None}
try:
    result = g.run(g.parser().parse_args(), client_factory=FakeClient)
except g.GenerationError as e:
    result = {"ok": False, "error": e.code}
print(json.dumps(result))
'''


class ComparisonJobsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="synthetic-comparison-jobs-")
        self.base = Path(self.temp.name)
        self.data, self.root = self.base / "data", self.base / "library"
        self.data.mkdir()
        self.root.mkdir()
        self.audio = self.root / WID
        self.audio.parent.mkdir(parents=True)
        self.audio.write_bytes(b"synthetic media placeholder, never decoded")
        self.source = self.audio.with_suffix(".ja.srt")
        self.source.write_text(synthetic_srt(30), encoding="utf-8")
        self.settings = {"llmApi": "http://localhost:8080/v1", "llmModel": "fake/model-a", "reviseModel": "fake/model-b", "zhModel": "fake/model-a"}
        self.save_settings()
        self.fake = self.base / "fake_generator.py"
        self.fake.write_text(FAKE_RUNNER.replace("APP_PATH", repr(str(APP))), encoding="utf-8")
        self.mode = self.base / "mode.json"
        self.mode.write_text("{}")
        self.processes = []
        self.env = mock.patch.dict(os.environ, {"SASAYAKI_ROOT": str(self.root), "SASAYAKI_DATA": str(self.data),
                            "SASAYAKI_WIKI": str(self.base / "wiki"), "SASAYAKI_WIKI_SKILL": str(self.base / "skill"),
                            "SASAYAKI_CANDIDATE_API_KEY": ""})
        self.env.start()
        self.manager = self.new_manager()
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for process in self.processes:
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        self.env.stop()
        self.temp.cleanup()

    def save_settings(self):
        (self.data / "settings.json").write_text(json.dumps(self.settings), encoding="utf-8")

    def launch(self, *args, **kwargs):
        process = subprocess.Popen(*args, **kwargs)
        self.processes.append(process)
        return process

    def new_manager(self, **kwargs):
        return jobs.Manager(self.data, root=self.root, synthetic=True,
                            resolver=lambda audio, lang: audio.with_suffix("." + lang + ".srt"),
                            generator_file=self.fake, launcher=kwargs.pop("launcher", self.launch), **kwargs)

    def payload(self, **kwargs):
        return {"work_id": WID, "model": "fake/model-a", "source_language": "ja", "target_language": "en",
                "source_sha256": jobs.digest(self.source.read_bytes()), "cue_start": 1, "cue_count": 24,
                "request_id": uuid4().hex, **kwargs}

    def wait(self, job_id, states=("completed", "paused", "failed", "interrupted"), seconds=12):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                result = self.manager.status({"work_id": WID, "job_id": job_id})
                if result["state"] in states and not self.manager.execution_busy():
                    return result
            except jobs.JobError as exc:
                if exc.code != "COMPARISON_BUSY":
                    raise
            time.sleep(.03)
        self.fail("Synthetic worker did not reach expected status")

    def assert_code(self, code, fn, *args, **kwargs):
        with self.assertRaises(jobs.JobError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_options_never_spawns_and_reports_saved_models_only(self):
        original = self.source.read_bytes()
        result = self.manager.options({"work_id": WID})
        self.assertEqual(result["source_total_cues"], 30)
        self.assertEqual([m["id"] for m in result["models"]], ["fake/model-a", "fake/model-b"])
        self.assertEqual(result["limits"], {"max_cues": 60, "default_cues": 24, "max_seconds": 120, "max_batches": 2})
        self.assertEqual(self.manager.config()[0]["endpoint"], "http://127.0.0.1:8080/v1")
        self.assertEqual(self.processes, [])
        self.assertFalse((self.base / "calls").exists())
        self.assertEqual(self.source.read_bytes(), original)

    def test_real_subprocess_completes_without_canonical_changes(self):
        original = self.source.read_bytes()
        payload = self.payload(cue_start=3, cue_count=4)
        queued = self.manager.start(payload)
        self.assertEqual(queued["state"], "queued")
        result = self.wait(queued["job_id"])
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["completed_batches"], 1)
        self.assertEqual(result["selection"]["start_ordinal"], 3)
        self.assertFalse(result["selection"]["full_source"])
        self.assertFalse(result["can_resume"])
        self.assertEqual(self.source.read_bytes(), original)
        record = self.manager.record(result["job_id"])
        self.assertEqual((self.manager.job_path(result["job_id"]) / "source.srt").read_bytes(), original)
        self.assertNotIn("--api-key-env", self.manager.command(record))
        manifest = generator.OutputStore(self.data).get_run(WID, result["run_id"])
        self.assertEqual(manifest["engine"]["runtime"], "unknown")
        self.assertEqual(manifest["parameters"]["selection"], result["selection"])
        self.assertEqual(self.manager.options({"work_id": WID})["latest_job"]["job_id"], result["job_id"])
        self.assertNotIn("Synthetic source", json.dumps(result))
        self.assertNotIn(str(self.base), json.dumps(result))

    def test_two_batches_pause_and_explicit_resume_finishes(self):
        result = self.manager.start(self.payload(cue_count=30))
        paused = self.wait(result["job_id"])
        self.assertEqual(paused["state"], "paused")
        self.assertEqual((paused["completed_batches"], paused["total_batches"]), (2, 3))
        self.assertNotIn("run_id", paused)
        self.assertTrue(paused["can_resume"])
        self.manager.resume({"work_id": WID, "job_id": result["job_id"]})
        completed = self.wait(result["job_id"])
        self.assertEqual(completed["state"], "completed")
        self.assertEqual(completed["completed_batches"], 3)
        self.assertEqual((self.base / "calls").read_text().count("request"), 3)

    def test_same_request_id_does_not_spawn_twice_and_changed_intent_conflicts(self):
        payload = self.payload(cue_count=1)
        first = self.manager.start(payload)
        again = self.manager.start(payload)
        self.assertEqual(first["job_id"], again["job_id"])
        self.assertEqual(len(self.processes), 1)
        self.assert_code("REQUEST_ID_CONFLICT", self.manager.start, {**payload, "cue_count": 2})
        self.wait(first["job_id"])
        replay = self.manager.start(payload)
        self.assertEqual(replay["state"], "completed")
        self.assertEqual(len(self.processes), 1)

    def test_one_global_lane_even_for_different_work(self):
        self.mode.write_text('{"sleep":0.8}')
        first = self.manager.start(self.payload(cue_count=1))
        second_audio = self.root / "Another/Track.wav"
        second_audio.parent.mkdir()
        second_audio.write_bytes(b"fake")
        second_audio.with_suffix(".ja.srt").write_bytes(self.source.read_bytes())
        self.assert_code("COMPARISON_BUSY", self.manager.start, self.payload(work_id="Another/Track.wav"))
        self.wait(first["job_id"])

    def test_subprocess_wrong_model_is_failed_candidate_requires_retry(self):
        self.mode.write_text('{"wrong_model":true}')
        first = self.manager.start(self.payload(cue_count=1))
        failed = self.wait(first["job_id"])
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["error"], "RETURNED_MODEL_MISMATCH")
        self.assertTrue(failed["requires_retry_confirmation"])
        self.assert_code("EXPLICIT_RETRY_REQUIRED", self.manager.resume, {"work_id": WID, "job_id": first["job_id"]})
        self.mode.write_text("{}")
        self.manager.resume({"work_id": WID, "job_id": first["job_id"], "retry_failed": True})
        completed = self.wait(first["job_id"])
        self.assertEqual(completed["state"], "completed")
        self.assertNotEqual(completed["run_id"], failed["run_id"])

    def test_crash_with_inflight_requires_explicit_retry(self):
        self.mode.write_text('{"crash":true}')
        first = self.manager.start(self.payload(cue_count=1))
        interrupted = self.wait(first["job_id"])
        self.assertEqual(interrupted["state"], "interrupted")
        self.assertTrue(interrupted["requires_retry_confirmation"])
        self.assert_code("EXPLICIT_RETRY_REQUIRED", self.manager.resume, {"work_id": WID, "job_id": first["job_id"]})
        self.mode.write_text("{}")
        self.manager.resume({"work_id": WID, "job_id": first["job_id"], "retry_failed": True})
        self.assertEqual(self.wait(first["job_id"])["state"], "completed")

    def test_outer_deadline_stops_child_and_retains_uncertain_checkpoint(self):
        self.manager = self.new_manager(wall_seconds=.5)
        self.mode.write_text('{"sleep":5}')
        first = self.manager.start(self.payload(cue_count=1))
        stopped = self.wait(first["job_id"])
        self.assertEqual(stopped["state"], "interrupted")
        self.assertEqual(stopped["error"], "WORKER_TIME_BUDGET_REACHED")
        self.assertTrue(stopped["requires_retry_confirmation"])

    def test_settings_and_source_changes_block_resume(self):
        first = self.manager.start(self.payload(cue_count=30))
        self.wait(first["job_id"])
        self.settings["llmApi"] = "http://127.0.0.1:9999/v1"
        self.save_settings()
        payload = {"work_id": WID, "job_id": first["job_id"]}
        self.assert_code("RESUME_SETTINGS_CHANGED", self.manager.resume, payload)
        self.settings["llmApi"] = "http://localhost:8080/v1"
        self.save_settings()
        self.source.write_text(synthetic_srt(29))
        self.assert_code("RESUME_SOURCE_CHANGED", self.manager.resume, payload)

    def test_revision_parent_is_bound_to_same_source_and_selection(self):
        first = self.manager.start(self.payload(cue_start=3, cue_count=3))
        parent = self.wait(first["job_id"])
        self.assert_code("REVISION_SOURCE_MISMATCH", self.manager.start,
                         self.payload(cue_start=3, cue_count=4, revise_run=parent["run_id"]))
        child = self.manager.start(self.payload(cue_start=3, cue_count=3, model="fake/model-b", revise_run=parent["run_id"]))
        completed = self.wait(child["job_id"])
        self.assertEqual(completed["revise_run"], parent["run_id"])
        manifest = generator.OutputStore(self.data).get_run(WID, completed["run_id"])
        self.assertEqual(manifest["parameters"]["operation"], "revision")

    def test_work_and_endpoint_boundaries(self):
        for value in ("../x.wav", "remote:youtube:abc", "_data/Sandbox/test.wav", "x/.secret/a.wav", "x/Owner_Private/a.wav", "C:/x.wav", "x/../a.wav", "x\\a.wav", "x/file.txt"):
            with self.subTest(value=value), self.assertRaises(jobs.JobError):
                self.manager.options({"work_id": value})
        for value in ("https://example.com/v1", "http://8.8.8.8/v1", "http://localhost.evil/v1", "http://user:pass@localhost/v1", "http://127.0.0.1/v1?secret=x"):
            self.settings["llmApi"] = value
            self.save_settings()
            self.assert_code("LOCAL_LITERAL_ENDPOINT_REQUIRED", self.manager.options, {"work_id": WID})

    def test_symlink_source_and_escape_resolver_refused(self):
        outside = self.base / "outside.srt"
        outside.write_bytes(self.source.read_bytes())
        manager = self.new_manager()
        manager.resolver = lambda *_: outside
        self.assert_code("SOURCE_PATH_REFUSED", manager.options, {"work_id": WID})
        linked = self.root / "linked.srt"
        try:
            linked.symlink_to(self.source)
        except OSError:
            self.skipTest("OS denies symlink creation")
        manager.resolver = lambda *_: linked
        self.assert_code("PATH_REFUSED", manager.options, {"work_id": WID})

    def test_boundaries_and_no_arbitrary_request_fields(self):
        for change in ({"cue_count": 61}, {"cue_count": True}, {"cue_start": 0}, {"cue_start": 29, "cue_count": 4}, {"request_id": "../../foo"}, {"endpoint": "http://127.0.0.1/v1"}, {"revise_run": "bad"}, {"model": "not-saved"}):
            with self.subTest(change=change), self.assertRaises(jobs.JobError):
                self.manager.start(self.payload(**change))
        self.assertEqual(self.processes, [])

    def test_launch_failure_releases_lane_without_false_completion(self):
        failed = self.new_manager(launcher=mock.Mock(side_effect=OSError("private detail")))
        payload = self.payload(cue_count=1)
        self.assert_code("WORKER_LAUNCH_FAILED", failed.start, payload)
        result = failed.status({"work_id": WID, "job_id": payload["request_id"]})
        self.assertEqual(result["error"], "WORKER_LAUNCH_FAILED")
        self.assertNotIn("private detail", json.dumps(result))
        self.assertNotIn("run_id", result)
        self.manager.resume({"work_id": WID, "job_id": payload["request_id"]})
        self.assertEqual(self.wait(payload["request_id"])["state"], "completed")

    def test_stale_queued_reservation_becomes_interrupted_and_resume_safe(self):
        manager = self.new_manager(launcher=mock.Mock())
        payload = self.payload(cue_count=1)
        manager.start(payload)
        active = jobs.load(manager.active)
        active["reserved_at"] = 0
        jobs.write(manager.active, active)
        result = manager.status({"work_id": WID, "job_id": payload["request_id"]})
        self.assertEqual(result["state"], "interrupted")
        self.assertFalse(result["requires_retry_confirmation"])
        self.manager.resume({"work_id": WID, "job_id": payload["request_id"]})
        final = self.wait(payload["request_id"])
        self.assertEqual(final["state"], "completed", final)

    def test_model_key_value_never_in_records_or_public_response(self):
        with mock.patch.dict(os.environ, {"SASAYAKI_CANDIDATE_API_KEY": "synthetic-secret-never-log"}):
            manager = self.new_manager(launcher=mock.Mock())
            payload = self.payload(cue_count=1)
            result = manager.start(payload)
            record = manager.record(result["job_id"])
            self.assertNotIn("synthetic-secret-never-log", json.dumps(record))
            self.assertNotIn("synthetic-secret-never-log", json.dumps(result))
            self.assertIn("--api-key-env", manager.command(record))

    def test_unreserved_queued_intent_does_not_get_stuck_after_crash(self):
        manager = self.new_manager(launcher=mock.Mock())
        payload = self.payload(cue_count=1)
        manager.start(payload)
        # Synthetic crash boundary: the intent exists but reservation does not.
        manager.active.unlink()
        record = manager.record(payload["request_id"])
        record.pop("launch_token")
        manager.save(record)
        result = manager.status({"work_id": WID, "job_id": payload["request_id"]})
        self.assertEqual(result["state"], "interrupted")
        self.manager.resume({"work_id": WID, "job_id": payload["request_id"]})
        self.assertEqual(self.wait(payload["request_id"])["state"], "completed")

    def test_storage_cap_refuses_new_jobs_without_deleting(self):
        manager = self.new_manager(launcher=mock.Mock())
        with mock.patch.object(jobs, "MAX_RETAINED_JOBS", 0):
            self.assert_code("COMPARISON_STORAGE_LIMIT", manager.start, self.payload())
        self.assertFalse(any(jobs.HEX32.fullmatch(p.name) for p in manager.directory.iterdir()))

    def test_bridge_duplicate_json_rejected_and_error_is_fixed(self):
        command = [sys.executable, str(APP / "ai_comparison_jobs.py"), "--data-root", str(self.data),
                   "--synthetic-root", str(self.root), "--synthetic-generator", str(self.fake)]
        completed = subprocess.run(command, input=b'{"action":"options","action":"start","payload":{}}',
                                   capture_output=True, timeout=5, check=True)
        result = json.loads(completed.stdout)
        self.assertEqual(result, {"ok": False, "status": 400, "error": "REQUEST_JSON_INVALID"})
        self.assertEqual(completed.stderr, b"")

    def test_production_requires_linux_and_matching_authoritative_data(self):
        with mock.patch.object(jobs.platform, "system", return_value="Windows"):
            self.assert_code("NAS_LINUX_REQUIRED", jobs.Manager, self.data)
        with mock.patch.object(jobs.platform, "system", return_value="Linux"), mock.patch.dict(os.environ, {"SASAYAKI_DATA": str(self.root)}):
            self.assert_code("AUTHORITATIVE_DATA_ROOT_REQUIRED", jobs.Manager, self.data)

    @unittest.skipUnless(os.name == "posix", "Linux inherited flock lifecycle")
    def test_inherited_execution_lock_survives_supervisor_death(self):
        self.mode.write_text('{"sleep":1.5}')
        first = self.manager.start(self.payload(cue_count=1))
        deadline = time.monotonic() + 5
        while not (self.base / "calls").exists() and time.monotonic() < deadline:
            time.sleep(.025)
        self.assertTrue((self.base / "calls").exists())
        self.processes[0].kill()
        self.processes[0].wait(timeout=5)
        self.assertTrue(self.manager.execution_busy())
        self.assert_code("COMPARISON_BUSY", self.manager.start, self.payload(cue_count=1))
        time.sleep(1.6)
        active = jobs.load(self.manager.active)
        active["reserved_at"] = 0
        jobs.write(self.manager.active, active)
        self.assertEqual(self.wait(first["job_id"])["state"], "completed")


if __name__ == "__main__":
    unittest.main()
