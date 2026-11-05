"""Invented console jobs and receipts only; no library, model, GPU or network calls."""
import contextlib
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
import ai_candidate_receipts as receipts
import collect_ai_candidates as collector
import console_candidate_capture as capture


class ConsoleCaptureTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="sasayaki-console-fixture-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.root, self.data, self.source = [self.base / x for x in ("library", "data", "app")]
        for directory in (self.root, self.data, self.source):
            directory.mkdir()
        self.creator = "Invented Creator"
        (self.root / self.creator).mkdir()
        (self.source / "New-SubtitledVideo.ps1").write_text("# synthetic registered script", encoding="utf-8")
        self.paths = types.ModuleType("paths")
        self.paths.ROOT = str(self.root)
        self.paths.DATA = str(self.data)
        self.paths.WIKI = self.paths.WIKI_SKILL = str(self.base / "unused-wiki")
        spec = importlib.util.spec_from_file_location("fixture_ai_console", APP / "ai_console.py")
        self.console = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {"paths": self.paths}):
            spec.loader.exec_module(self.console)
        self.console.SUB = str(self.source)
        self.console.JOBS = str(self.source / "_jobs")
        self.skill = {"name": "transcribe", "args": ["creator"], "cmd": list(capture.TEMPLATE),
                      "capture_candidates": True, "desc": "Synthetic transcription", "confirm": True}
        self.registry = {"root": "D:\\intentionally-stale-registry", "skills": [self.skill]}
        self.console.reg = lambda: copy.deepcopy(self.registry)
        self.console._live_api = mock.Mock(return_value=(self.console.API, None))
        self.collect_original = collector.collect

    def build(self, job_id="101010-1234"):
        return capture.build_plan(self.skill, {"creator": self.creator}, job_id=job_id,
                                  root=self.root, data_root=self.data, source_dir=self.source)

    def prepared(self, job_id="101010-1234"):
        command, plan = self.build(job_id)
        Path(self.console.JOBS).mkdir(exist_ok=True)
        capture.prepare_job(plan, command, console_file=APP / "ai_console.py", jobs_dir=self.console.JOBS)
        return command, plan

    def spool(self, inbox):
        raw = receipts.build_asr_receipt([{"start": 0, "end": 1, "text": "Invented fixture words."}],
            audio_sha256="a" * 64, model_id="fixture/whisper", device="cpu", compute_type="int8",
            language="ja", details={"decode_completed": True, "decoded_duration": 2.0})
        return receipts.spool_asr_receipt(raw, work_id=self.creator + "/invented.wav", outbox=inbox)

    def launch(self):
        with mock.patch.object(self.console.subprocess, "Popen") as spawned:
            result = self.console.launch("transcribe", {"creator": self.creator})
        self.assertIn("job_id", result, result)
        self.assertEqual(1, spawned.call_count)
        return result["job_id"], self.meta(result["job_id"])

    def meta(self, job_id):
        return json.loads((Path(self.console.JOBS) / (job_id + ".json")).read_text(encoding="utf-8"))

    def synthetic_collect(self, **kwargs):
        return self.collect_original(**kwargs, synthetic=True)

    def exec_job(self, job_id, *, exit_code=0, emit=True, authoritative=False, fail=False):
        def fake_run(command, **kwargs):
            if emit:
                self.spool(self.meta(job_id)["capture_plan"]["candidate_outbox"])
            if fail:
                raise OSError("synthetic failure")
            return subprocess.CompletedProcess(command, exit_code)
        with mock.patch.object(self.console.subprocess, "run", side_effect=fake_run) as run, \
                mock.patch.object(capture, "_authority", return_value=authoritative), \
                mock.patch.object(collector, "collect", side_effect=self.synthetic_collect) as collect:
            self.console._exec(job_id)
        return self.meta(job_id), run, collect

    def test_import_does_not_create_jobs_and_absent_jobs_are_graceful(self):
        self.assertFalse(Path(self.console.JOBS).exists())
        self.assertEqual([], self.console.list_jobs())
        with mock.patch.object(sys, "argv", ["ai_console.py", "joblog", "101010-1234"]), contextlib.redirect_stdout(io.StringIO()) as out:
            self.console.main()
        self.assertEqual("(no log)", out.getvalue().strip())

    def test_enabled_uses_canonical_platform_join_and_fixed_flags(self):
        command, plan = self.build()
        self.assertEqual(str(self.root / self.creator), command[5])
        self.assertEqual(str(self.source / "New-SubtitledVideo.ps1"), command[3])
        self.assertEqual(["-CandidateOutbox", str(self.data / "ai-candidate-inbox" / "console-101010-1234"),
                          "-CatalogRoot", str(self.root)], command[-4:])
        self.assertNotIn(self.registry["root"], json.dumps(plan))

    def test_disabled_capability_preserves_exact_legacy_command(self):
        self.skill["capture_candidates"] = False
        expected = self.console.fill(self.skill["cmd"], self.registry["root"], {"creator": self.creator})
        with mock.patch.object(self.console.subprocess, "Popen"):
            result = self.console.launch("transcribe", {"creator": self.creator})
        self.assertEqual(expected, result["cmd"])
        self.assertNotIn("capture", result)
        self.assertFalse((self.data / "ai-candidate-inbox").exists())

    def test_registry_enables_only_transcribe(self):
        registry = json.loads((APP / "ai_skills.json").read_text(encoding="utf-8"))
        self.assertEqual(["transcribe"], [s["name"] for s in registry["skills"] if s.get("capture_candidates")])
        self.assertEqual(capture.TEMPLATE, next(s["cmd"] for s in registry["skills"] if s["name"] == "transcribe"))

    def test_bad_creator_and_extra_args_never_start(self):
        for value in ("", " ", ".", "..", "../outside", "a/b", "a\\b", "-Force", "_private", "x:ads", "a\n", 3):
            with self.subTest(value=value), mock.patch.object(self.console.subprocess, "Popen") as process:
                self.assertIn("error", self.console.launch("transcribe", {"creator": value}))
                process.assert_not_called()
        for extra in ("root", "path", "outbox", "extra"):
            with self.subTest(extra=extra), mock.patch.object(self.console.subprocess, "Popen") as process:
                self.assertIn("error", self.console.launch("transcribe", {"creator": self.creator, extra: "ignored?"}))
                process.assert_not_called()

    def test_wrong_script_flags_or_capability_rejected(self):
        for change in (lambda s: s["cmd"].append("-Anything"), lambda s: s.update(name="other"),
                       lambda s: s.update(args=["path"]), lambda s: s.update(capture_candidates="true")):
            modified = copy.deepcopy(self.skill)
            change(modified)
            with self.assertRaises(capture.CaptureError):
                capture.build_plan(modified, {"creator": self.creator}, job_id="101010-1234",
                                   root=self.root, data_root=self.data, source_dir=self.source)

    def test_resume_exists_before_any_subprocess_and_explains_force(self):
        def spawn(*args, **kwargs):
            notes = list((self.data / "ai-candidate-inbox").glob("console-*/RESUME.md"))
            self.assertEqual(1, len(notes))
            text = notes[0].read_text(encoding="utf-8")
            self.assertIn("#AI_written", text)
            self.assertIn("-Force", text)
            self.assertIn("replace playback subtitles", text)
            self.assertIn("joblog", text)
        with mock.patch.object(self.console.subprocess, "Popen", side_effect=spawn):
            result = self.console.launch("transcribe", {"creator": self.creator})
        self.assertIn("resume", result)

    def test_prepare_failure_prevents_supervisor(self):
        with mock.patch.object(capture, "prepare_job", side_effect=OSError("fixture")), \
                mock.patch.object(self.console.subprocess, "Popen") as process:
            self.assertIn("error", self.console.launch("transcribe", {"creator": self.creator}))
        process.assert_not_called()

    def test_supervisor_spawn_failure_is_terminal(self):
        with mock.patch.object(self.console.subprocess, "Popen", side_effect=OSError("fixture")):
            result = self.console.launch("transcribe", {"creator": self.creator})
        self.assertEqual("failed", self.meta(result["job_id"])["status"])
        self.assertEqual("not_started", self.meta(result["job_id"])["capture"]["state"])

    def test_non_authoritative_success_retains_pending_and_visible_tail(self):
        jid, initial = self.launch()
        result, run, collect = self.exec_job(jid)
        self.assertEqual("needs_attention", result["status"])
        self.assertEqual("pending_nas_import", result["capture"]["state"])
        self.assertEqual(1, result["capture"]["selected"])
        collect.assert_not_called()
        self.assertIn("pending NAS import", self.console.list_jobs()[0]["tail"])
        inbox = Path(initial["capture_plan"]["candidate_outbox"])
        self.assertEqual(result["capture"], json.loads((inbox / "capture-status.json").read_text()))
        instructions = (inbox / "NAS_IMPORT.md").read_text()
        self.assertIn("docker exec sasayaki-app python /app/console_candidate_capture.py import --manifest", instructions)
        self.assertIn("#AI_written", instructions)
        self.assertFalse((self.data / "ai_outputs.sqlite3").exists())

    def test_authoritative_success_imports_and_readbacks_without_canonical_change(self):
        jid, initial = self.launch()
        marker = self.data / "canonical.srt"
        marker.write_bytes(b"untouched synthetic canonical")
        result, _, collect = self.exec_job(jid, authoritative=True)
        self.assertEqual("done", result["status"])
        self.assertEqual("imported", result["capture"]["state"])
        self.assertEqual(1, result["capture"]["acknowledged"])
        self.assertEqual(b"untouched synthetic canonical", marker.read_bytes())
        inbox = Path(initial["capture_plan"]["candidate_outbox"])
        self.assertEqual(1, len(list(inbox.glob("*.ack.json"))))
        collect.assert_called_once()

    def test_failed_asr_imports_partial_receipts_but_stays_failed(self):
        jid, _ = self.launch()
        result, _, _ = self.exec_job(jid, exit_code=7, authoritative=True)
        self.assertEqual("failed", result["status"])
        self.assertEqual(7, result["exit"])
        self.assertEqual("imported", result["capture"]["state"])

    def test_asr_exception_still_collects_durable_partial_receipts(self):
        jid, _ = self.launch()
        result, _, _ = self.exec_job(jid, fail=True, authoritative=True)
        self.assertEqual("failed", result["status"])
        self.assertEqual(-1, result["exit"])
        self.assertEqual(1, result["capture"]["acknowledged"])

    def test_success_without_receipts_is_not_completed_capture(self):
        jid, _ = self.launch()
        result, _, collect = self.exec_job(jid, emit=False, authoritative=True)
        self.assertEqual("needs_attention", result["status"])
        self.assertEqual("no_candidates", result["capture"]["state"])
        collect.assert_not_called()

    def test_changed_plan_or_script_refuses_asr(self):
        jid, _ = self.launch()
        (self.source / "New-SubtitledVideo.ps1").write_text("# changed fixture")
        result, run, collect = self.exec_job(jid)
        self.assertEqual("failed", result["status"])
        self.assertEqual("not_started", result["capture"]["state"])
        run.assert_not_called(); collect.assert_not_called()

    def test_duplicate_supervisor_does_not_rerun_uncertain_or_terminal_job(self):
        jid, meta = self.launch()
        (Path(meta["capture_plan"]["candidate_outbox"]) / "supervisor-started.json").write_text("{}")
        with mock.patch.object(self.console.subprocess, "run") as run:
            self.console._exec(jid)
        run.assert_not_called()
        self.assertEqual("running", self.meta(jid)["status"])

    def test_router_separates_canonical_transcription_creators(self):
        seen = []
        def chat(model, system, prompt, endpoint, **kwargs):
            seen.append(system)
            return '{"skill":"transcribe","args":{"creator":"Invented Creator"}}'
        with mock.patch.object(self.console, "_chat_local_route", side_effect=chat):
            result = self.console.route("fixture request")
        self.assertEqual("transcribe", result["skill"])
        self.assertIn("For transcribe ONLY", seen[0])
        self.assertIn(self.creator, seen[0])

    def test_local_router_rejects_public_before_enumeration_or_request(self):
        for endpoint in ("https://example.com/v1", "https://8.8.8.8/v1", "http://user:secret@127.0.0.1/v1",
                         "http://127.0.0.1/v1?token=a", "http://127.0.0.1/v1#fragment", "http://localhost\\evil/v1"):
            self.console._live_api.return_value = (endpoint, None)
            with self.subTest(endpoint=endpoint), mock.patch.object(self.console, "creators") as folders, \
                    mock.patch.object(self.console, "_chat_local_route") as request:
                result = self.console.route("fixture request")
            self.assertEqual({"error": "LOCAL_ROUTER_ENDPOINT_REQUIRED"}, result)
            folders.assert_not_called(); request.assert_not_called()

    def test_local_router_accepts_local_families_and_refuses_ambiguous_hosts(self):
        for endpoint in ("http://localhost:1234/v1", "http://127.0.0.1/v1", "http://10.0.0.10/v1",
                         "http://192.168.1.10/v1", "http://172.16.3.4/v1", "http://100.100.1.2/v1",
                         "http://[::1]:1234/v1", "http://[fd01::1]/v1"):
            self.assertEqual(endpoint, self.console._local_route_endpoint(endpoint))
        for endpoint in ("http://2130706433/v1", "http://127.1/v1", "http://worker.local/v1", "ftp://127.0.0.1/v1",
                         "http://100.128.0.1/v1", "http://192.0.2.1/v1", "http://[fe80::1%eth0]/v1"):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                self.console._local_route_endpoint(endpoint)

    def test_local_router_preserves_local_fallback_model_without_primary_key(self):
        self.console.API = "http://192.168.1.10:11434/v1"
        self.console.API_KEY = "synthetic-primary-secret"
        self.console._live_api.return_value = ("http://localhost:11434/v1", "fixture/fallback")
        with mock.patch.object(self.console, "_chat_local_route", return_value='{"clarify":"fixture"}') as request:
            result = self.console.route("fixture")
        self.assertEqual("fixture/fallback", request.call_args.args[0])
        self.assertEqual("http://localhost:11434/v1", request.call_args.args[3])
        self.assertEqual("", request.call_args.kwargs["api_key"])

    def test_local_request_disables_proxies_redirects_and_bounds_response(self):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.read.return_value = b'{"choices":[{"message":{"content":"fixture response"}}]}'
        opener = mock.Mock()
        opener.open.return_value = response
        with mock.patch.object(self.console.urllib.request, "build_opener", return_value=opener) as builder:
            value = self.console._chat_local_route("fixture/model", "fixture system", "fixture prompt",
                "http://127.0.0.1/v1", api_key="synthetic-key")
        self.assertEqual("fixture response", value)
        handlers = builder.call_args.args
        self.assertEqual({}, handlers[0].proxies)
        with self.assertRaises(ValueError):
            handlers[1].redirect_request(None, None, 302, "redirect", {}, "https://external.invalid")
        request = opener.open.call_args.args[0]
        self.assertEqual("http://127.0.0.1/v1/chat/completions", request.full_url)
        self.assertEqual("Bearer synthetic-key", request.get_header("Authorization"))
        self.assertEqual(25, opener.open.call_args.kwargs["timeout"])
        self.assertEqual(2 * 1024 * 1024 + 1, response.read.call_args.args[0])
        response.read.return_value = b"x" * (2 * 1024 * 1024 + 1)
        with mock.patch.object(self.console.urllib.request, "build_opener", return_value=opener), self.assertRaises(ValueError):
            self.console._chat_local_route("fixture", "s", "p", "http://127.0.0.1/v1")

    def test_captured_ask_uses_only_local_selected_fallback_for_all_calls(self):
        self.console.API_KEY = "synthetic-primary-key"
        self.console._live_api.return_value = ("http://localhost:11434/v1", "fixture/fallback")
        replies = ['{"ask":true}', "rain, 雨", "Invented Creator — Rainy Fixture"]
        with mock.patch.object(self.console, "_chat_local_route", side_effect=replies) as local, \
                mock.patch.object(self.console, "chat") as legacy, \
                mock.patch.object(self.console, "_all_works", return_value=[(self.creator, "rain", "Rainy Fixture")]) as works, \
                mock.patch.object(self.console, "_audio_tags", return_value={}) as tags:
            result = self.console.route("recommend rain")
        self.assertEqual("Invented Creator — Rainy Fixture", result["answer"])
        self.assertEqual(3, local.call_count)
        for call in local.call_args_list:
            self.assertEqual("fixture/fallback", call.args[0])
            self.assertEqual("http://localhost:11434/v1", call.args[3])
            self.assertEqual("", call.kwargs["api_key"])
        self.assertEqual(120, local.call_args_list[1].kwargs["max_tokens"])
        self.assertEqual(1200, local.call_args_list[2].kwargs["max_tokens"])
        works.assert_called_once_with(str(self.root)); tags.assert_called_once_with(str(self.root))
        legacy.assert_not_called()

    def test_captured_dialogue_recommendation_stays_local_and_configured_root(self):
        profiles = [{"creator": self.creator, "avg_words": 123, "works": 2}]
        with mock.patch.object(self.console, "_chat_local_route", side_effect=['{"ask":true}', "Invented Creator has dialogue."]) as local, \
                mock.patch.object(self.console, "chat") as legacy, \
                mock.patch.object(self.console, "creator_profiles", return_value=profiles) as creators, \
                mock.patch.object(self.console, "_all_works") as works:
            result = self.console.route("who has dialogue?")
        self.assertEqual("Invented Creator has dialogue.", result["answer"])
        creators.assert_called_once_with(str(self.root))
        self.assertEqual(2, local.call_count)
        self.assertEqual(self.console.DEFAULT_MODEL, local.call_args.args[0])
        self.assertEqual(1200, local.call_args.kwargs["max_tokens"])
        legacy.assert_not_called(); works.assert_not_called()

    def test_captured_model_failure_keeps_grounded_template_without_cloud_retry(self):
        with mock.patch.object(self.console, "_chat_local_route", side_effect=['{"ask":true}', OSError("synthetic local unavailable"), OSError("synthetic local unavailable")]) as local, \
                mock.patch.object(self.console, "chat") as legacy, \
                mock.patch.object(self.console, "_all_works", return_value=[(self.creator, "rain", "Rainy Fixture")]), \
                mock.patch.object(self.console, "_audio_tags", return_value={}):
            result = self.console.route("recommend rain")
        self.assertIn("Invented Creator — Rainy Fixture", result["answer"])
        self.assertEqual(3, local.call_count)
        legacy.assert_not_called()

    def test_captured_retrieval_failure_uses_fixed_error(self):
        with mock.patch.object(self.console, "_chat_local_route", return_value='{"ask":true}'), \
                mock.patch.object(self.console, "_all_works", side_effect=OSError("synthetic private path details")):
            result = self.console.route("recommend rain")
        self.assertEqual({"error": "LOCAL_RECOMMENDATION_UNAVAILABLE"}, result)

    def test_default_answer_and_terms_preserve_original_client_models_and_root(self):
        with mock.patch.object(self.console, "chat", side_effect=["rain", "Invented Creator — Rainy Fixture"]) as chat, \
                mock.patch.object(self.console, "_all_works", return_value=[(self.creator, "rain", "Rainy Fixture")]) as works, \
                mock.patch.object(self.console, "_audio_tags", return_value={}), \
                mock.patch.object(self.console, "_chat_local_route") as local:
            result = self.console.answer("recommend rain")
        self.assertEqual("Invented Creator — Rainy Fixture", result)
        works.assert_called_once_with(self.registry["root"])
        self.assertEqual(self.console.DEFAULT_MODEL, chat.call_args_list[0].args[0])
        self.assertEqual(self.console.ASK_MODEL, chat.call_args_list[1].args[0])
        local.assert_not_called()

    def test_local_chat_options_and_large_request_rejected_before_network(self):
        with mock.patch.object(self.console.urllib.request, "build_opener") as opener:
            for options in ({"max_tokens": 1501}, {"max_tokens": True}, {"temperature": float("nan")}, {"temperature": 3}):
                with self.subTest(options=options), self.assertRaises(ValueError):
                    self.console._chat_local_route("fixture", "s", "p", "http://localhost/v1", **options)
            with self.assertRaises(ValueError):
                self.console._chat_local_route("fixture", "s" * (256 * 1024), "p", "http://localhost/v1")
        opener.assert_not_called()

    def test_legacy_router_still_calls_original_chat(self):
        self.skill["capture_candidates"] = False
        with mock.patch.object(self.console, "chat", return_value='{"clarify":"fixture"}') as chat, \
                mock.patch.object(self.console, "_chat_local_route") as request:
            self.console.route("fixture")
        chat.assert_called_once(); request.assert_not_called()

    def test_claim_is_durable_before_asr_and_linked_metadata_is_rejected(self):
        jid, initial = self.launch()
        inbox = Path(initial["capture_plan"]["candidate_outbox"])
        def check_claim(*args, **kwargs):
            claim = json.loads((inbox / "supervisor-started.json").read_text())
            self.assertEqual(jid, claim["job_id"])
            return subprocess.CompletedProcess(args[0], 0)
        with mock.patch.object(self.console.subprocess, "run", side_effect=check_claim):
            self.console._exec(jid)
        jid, _ = self.launch()
        os.link(Path(self.console.JOBS) / (jid + ".json"), self.base / "metadata-hardlink")
        with mock.patch.object(self.console.subprocess, "run") as run:
            self.console._exec(jid)
        run.assert_not_called()

    def test_finalization_only_selects_this_job(self):
        _, plan = self.prepared()
        selected = self.spool(plan["candidate_outbox"])
        other = self.data / "ai-candidate-inbox" / "console-111111-abcd"
        self.spool(other)
        with mock.patch.object(capture, "_authority", return_value=True), \
                mock.patch.object(collector, "collect", side_effect=self.synthetic_collect) as collect:
            result = capture.finalize(plan, asr_exit=0)
        self.assertEqual([selected.name], collect.call_args.kwargs["receipts"])
        self.assertEqual(1, result["acknowledged"])
        self.assertEqual([], list(other.glob("*.ack.json")))

    def test_malformed_and_hardlinked_receipts_report_error(self):
        _, plan = self.prepared()
        inbox = Path(plan["candidate_outbox"])
        bad = inbox / "not-valid.candidate.json"
        bad.write_text("{}")
        self.assertEqual("capture_error", capture.finalize(plan, asr_exit=0)["state"])
        bad.unlink()
        original = self.spool(inbox)
        os.link(original, inbox / "unrelated-hardlink")
        self.assertEqual("capture_error", capture.finalize(plan, asr_exit=0)["state"])

    def test_selected_manifest_is_bounded_and_hash_bound(self):
        _, plan = self.prepared()
        path = self.spool(plan["candidate_outbox"])
        with mock.patch.object(capture, "_authority", return_value=False):
            capture.finalize(plan, asr_exit=0)
        manifest = Path(plan["candidate_outbox"]) / capture.MANIFEST
        path.write_text("{}")
        with mock.patch.dict(sys.modules, {"paths": self.paths}), \
                mock.patch.object(capture, "_authority", return_value=True), \
                mock.patch.object(collector, "collect") as collect:
            with self.assertRaises(capture.CaptureError) as caught:
                capture.import_manifest(manifest)
        self.assertEqual("CAPTURE_SELECTED_RECEIPT_CHANGED", caught.exception.code)
        collect.assert_not_called()

    def test_receipt_limit_rejected_before_any_collector(self):
        _, plan = self.prepared()
        self.spool(plan["candidate_outbox"])
        self.spool(plan["candidate_outbox"])
        with mock.patch.object(capture, "MAX_RECEIPTS", 1), mock.patch.object(collector, "collect") as collect:
            result = capture.finalize(plan, asr_exit=0)
        self.assertEqual("capture_error", result["state"])
        self.assertEqual("CAPTURE_RECEIPT_LIMIT", result["error"])
        collect.assert_not_called()

    def test_manual_import_exact_selection_and_idempotent_readback(self):
        _, plan = self.prepared()
        first = self.spool(plan["candidate_outbox"])
        with mock.patch.object(capture, "_authority", return_value=False):
            capture.finalize(plan, asr_exit=0)
        later = self.spool(plan["candidate_outbox"])
        manifest = Path(plan["candidate_outbox"]) / capture.MANIFEST
        with mock.patch.dict(sys.modules, {"paths": self.paths}), \
                mock.patch.object(capture, "_authority", return_value=True), \
                mock.patch.object(collector, "collect", side_effect=self.synthetic_collect):
            imported = capture.import_manifest(manifest)
            replayed = capture.import_manifest(manifest)
        self.assertEqual(1, imported["imported"])
        self.assertEqual(1, replayed["replayed"])
        self.assertEqual(1, replayed["selected"])
        self.assertFalse(later.with_name(later.name.replace(".candidate.", ".ack.")).exists())
        self.assertTrue(first.with_name(first.name.replace(".candidate.", ".ack.")).exists())

    def test_authority_refuses_arbitrary_linux_and_windows_before_import(self):
        for platform in ("win32", "linux"):
            with self.subTest(platform=platform), mock.patch.object(capture.sys, "platform", platform):
                self.assertFalse(capture._authority(source_dir=self.source, data_root=self.data, catalog_root=self.root))
        with mock.patch.dict(sys.modules, {"paths": self.paths}), mock.patch.object(collector, "collect") as collect:
            with self.assertRaises(capture.CaptureError) as caught:
                capture.import_manifest(self.base / "missing.json")
        self.assertEqual("AUTHORITATIVE_NAS_REQUIRED", caught.exception.code)
        collect.assert_not_called()

    def test_invalid_collector_counts_are_not_reported_as_success(self):
        _, plan = self.prepared()
        self.spool(plan["candidate_outbox"])
        with mock.patch.object(capture, "_authority", return_value=True), \
                mock.patch.object(collector, "collect", return_value={"selected": 1, "acknowledged": 1, "imported": 0, "replayed": 0, "pending": 0}):
            result = capture.finalize(plan, asr_exit=0)
        self.assertEqual("capture_error", result["state"])
        self.assertEqual("CAPTURE_COLLECTOR_RESULT_INVALID", result["error"])


if __name__ == "__main__":
    unittest.main()
