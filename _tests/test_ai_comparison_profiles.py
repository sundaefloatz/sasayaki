"""Invented profiles, temporary roots and fake clients; no live models/network/data."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock
import urllib.error

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
import ai_comparison_profiles as profiles
import ai_comparison_jobs as jobs
import generate_translation_candidate as generator
import test_ai_comparison_jobs as existing_jobs

FIRST = "1" * 32
SECOND = "2" * 32
THIRD = "3" * 32
ENV_FIRST = "SASAYAKI_CANDIDATE_KEY_" + FIRST.upper()
ENV_SECOND = "SASAYAKI_CANDIDATE_KEY_" + SECOND.upper()
FIELDS = ("id", "label", "endpoint", "model", "auth")


def profile(pid=FIRST, **changes):
    return {"id": pid, "label": "Synthetic first", "endpoint": "http://127.0.0.1:18009/v1",
            "model": "synthetic/shared", "auth": "none", **changes}


def stored(items):
    return [{key: item[key] for key in FIELDS} for item in items]


def discovered(endpoint="http://127.0.0.1:18009/v1", model="synthetic/shared"):
    return {"endpoint": endpoint, "models": [{"id": model}]}


class ProfileStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="synthetic-comparison-profiles-")
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        self.environment = mock.patch.dict(os.environ, {
            "SASAYAKI_CANDIDATE_API_KEY": "synthetic-global-must-not-fallback",
            ENV_FIRST: "", ENV_SECOND: "",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.store = profiles.ProfileStore(self.data)

    def save(self, items, *, store=None, revision=None):
        target = store or self.store
        return target.save(items, target.read()["revision"] if revision is None else revision)

    def assert_code(self, code, fn, *args, **kwargs):
        with self.assertRaises(profiles.ProfileError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_missing_store_has_stable_empty_revision_and_no_discovery(self):
        with mock.patch.object(profiles, "discover_models", side_effect=AssertionError("GET must not discover")):
            first = self.store.read()
            again = profiles.ProfileStore(self.data).read()
        self.assertEqual(first, again)
        self.assertEqual(first["profiles"], [])
        self.assertRegex(first["revision"], r"^[0-9a-f]{64}$")
        canonical = generator.encoded({"version": 1, "profiles": [], "retired_ids": []})
        self.assertEqual(first["revision"], hashlib.sha256(canonical).hexdigest())

    def test_roundtrip_public_metadata_and_raw_get_are_separate(self):
        original = profile(label="Synthetic 日本語 label")
        before = self.store.read()["revision"]
        with mock.patch.object(profiles, "discover_models", side_effect=AssertionError("save must not discover")):
            result = self.save([original])
        self.assertNotEqual(result["revision"], before)
        self.assertEqual(self.store.get(FIRST), original)
        self.assertEqual(stored(result["profiles"]), [original])
        item = result["profiles"][0]
        self.assertEqual(set(item), set(FIELDS) | {"key_env", "key_configured", "usable"})
        self.assertIsNone(item["key_env"])
        self.assertTrue(item["usable"])
        self.assertNotIn("synthetic-global-must-not-fallback", json.dumps(result))

    def test_stale_second_writer_cannot_overwrite_first(self):
        second_store = profiles.ProfileStore(self.data)
        revision = self.store.read()["revision"]
        first = self.save([profile()], revision=revision)
        self.assert_code("PROFILE_REVISION_CONFLICT", second_store.save,
                         [profile(SECOND, label="Stale second writer")], revision)
        self.assertEqual(self.store.read(), first)

    def test_simultaneous_saves_have_one_winner_and_preserve_its_revision(self):
        revision = self.store.read()["revision"]
        barrier = threading.Barrier(2)

        def save_one(pid):
            store = profiles.ProfileStore(self.data)
            barrier.wait(timeout=5)
            try:
                return {"saved": store.save([profile(pid)], revision), "id": pid}
            except profiles.ProfileError as error:
                return {"error": error.code, "status": error.status}

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(save_one, (FIRST, SECOND)))
        winners = [result for result in results if "saved" in result]
        failures = [result for result in results if "error" in result]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["status"], 409)
        self.assertIn(failures[0]["error"], {"PROFILE_BUSY", "PROFILE_REVISION_CONFLICT"})
        self.assertEqual(self.store.read(), winners[0]["saved"])

    def test_endpoint_change_requires_a_new_id_and_deletion_retires_old_id(self):
        self.save([profile()])
        self.assert_code("PROFILE_ENDPOINT_IMMUTABLE", self.save,
                         [profile(endpoint="http://127.0.0.1:18010/v1")])
        self.save([])
        self.assert_code("PROFILE_ID_RETIRED", self.save, [profile()])
        result = self.save([profile(SECOND, endpoint="http://127.0.0.1:18010/v1")])
        self.assertEqual(result["profiles"][0]["id"], SECOND)

    def test_retirement_limit_fails_without_losing_current_profiles(self):
        initial = self.save([profile(), profile(SECOND)])
        with mock.patch.object(profiles, "MAX_RETIRED_IDS", 1):
            self.assert_code("PROFILE_HISTORY_LIMIT", self.save, [])
        self.assertEqual(self.store.read(), initial)

    def test_store_corruption_is_not_treated_as_empty_or_overwritten(self):
        self.save([profile()])
        corrupt = b'{"version":1,"profiles":[],"profiles":[],"retired_ids":[]}'
        self.store.path.write_bytes(corrupt)
        self.assert_code("PROFILE_STORE_INVALID", self.store.read)
        self.assert_code("PROFILE_STORE_INVALID", self.store.save, [], "0" * 64)
        self.assertEqual(self.store.path.read_bytes(), corrupt)

    def test_id_label_model_auth_and_profile_count_bounds(self):
        invalid = [profile(pid="../arbitrary"), profile(pid="A" * 32), profile(label=""),
                   profile(label="x" * 65), profile(model=""), profile(model="x" * 257),
                   profile(model="line\nbreak"), profile(auth="global"), profile(auth=True)]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(profiles.ProfileError):
                self.save([value])
        with self.assertRaises(profiles.ProfileError):
            self.save([profile(), profile()])
        with self.assertRaises(profiles.ProfileError):
            self.save([profile(format(number, "032x")) for number in range(9)])
        result = self.save([profile(format(number + 10, "032x")) for number in range(8)])
        self.assertEqual(len(result["profiles"]), 8)

    def test_secret_fields_and_arbitrary_header_names_are_not_persisted(self):
        for changes in ({"api_key": "synthetic-secret"}, {"headers": {"Authorization": "secret"}},
                        {"key_env": "ARBITRARY_SECRET"}, {"apiKey": "secret"}, {"command": "echo unsafe"}):
            with self.subTest(changes=changes), self.assertRaises(profiles.ProfileError):
                self.save([profile(**changes)])
        self.assertEqual(self.store.read()["profiles"], [])
        self.assertEqual(list(self.data.glob("*.json")), [])

    def test_public_dns_credentials_queries_fragments_and_mapped_addresses_refused(self):
        endpoints = ["https://cloud.example/v1", "http://8.8.8.8/v1", "http://localhost.evil/v1",
                     "http://user:pass@127.0.0.1/v1", "http://127.0.0.1/v1?key=secret",
                     "http://127.0.0.1/v1#secret", "http://[::ffff:127.0.0.1]/v1",
                     "http://100.100.100.200/v1", "http://127.0.0.1:0/v1", "file:///tmp/model"]
        with mock.patch.object(profiles, "discover_models") as discover:
            for endpoint in endpoints:
                with self.subTest(endpoint=endpoint), self.assertRaises(profiles.ProfileError):
                    self.save([profile(endpoint=endpoint)])
            discover.assert_not_called()

    def test_auth_public_flags_change_without_changing_stored_revision(self):
        initial = self.save([profile(auth="profile")])
        public = initial["profiles"][0]
        self.assertEqual(public["key_env"], ENV_FIRST)
        self.assertFalse(public["key_configured"])
        self.assertFalse(public["usable"])
        with mock.patch.dict(os.environ, {ENV_FIRST: "synthetic-profile-secret"}):
            result = self.store.read()
            self.assertEqual(result["revision"], initial["revision"])
            self.assertTrue(result["profiles"][0]["key_configured"])
            self.assertTrue(result["profiles"][0]["usable"])
            self.assertNotIn("synthetic-profile-secret", json.dumps(result))
        for path in self.data.glob("*.json"):
            self.assertNotIn("synthetic-profile-secret", path.read_text())
            self.assertNotIn("synthetic-global-must-not-fallback", path.read_text())

    def test_invalid_keys_stay_unusable_and_never_reach_discovery(self):
        self.save([profile(auth="profile")])
        self.assertEqual(profiles.key_env("abcdef01" * 4), "SASAYAKI_CANDIDATE_KEY_" + "ABCDEF01" * 4)
        with mock.patch.object(profiles, "discover_models") as discover:
            for key in (" ", "\r\nheader", "x" * 4097, "non-ascii-秘密"):
                with self.subTest(key=key[:12]), mock.patch.dict(os.environ, {ENV_FIRST: key}):
                    self.assertFalse(self.store.read()["profiles"][0]["usable"])
                    with self.assertRaises(profiles.ProfileError):
                        self.store.discover({"profile_id": FIRST})
            discover.assert_not_called()

    def test_no_auth_profile_does_not_use_global_or_another_profile_key(self):
        self.save([profile(auth="none"), profile(SECOND, auth="profile", endpoint="http://127.0.0.1:18010/v1")])
        with mock.patch.dict(os.environ, {ENV_FIRST: "synthetic-first-key", ENV_SECOND: "synthetic-second-key"}), \
                mock.patch.object(profiles, "discover_models", return_value=discovered()) as discover:
            result = self.store.discover({"profile_id": FIRST})
            discover.assert_called_once_with("http://127.0.0.1:18009/v1", api_key=None)
        self.assertEqual(result["profile_id"], FIRST)

    def test_saved_discovery_uses_only_selected_profile_key(self):
        self.save([profile(auth="profile"), profile(SECOND, auth="profile", endpoint="http://127.0.0.1:18010/v1")])
        with mock.patch.dict(os.environ, {ENV_FIRST: "synthetic-first-key", ENV_SECOND: "synthetic-second-key"}), \
                mock.patch.object(profiles, "discover_models", return_value=discovered("http://127.0.0.1:18010/v1")) as discover:
            self.store.discover({"profile_id": SECOND})
            discover.assert_called_once_with("http://127.0.0.1:18010/v1", api_key="synthetic-second-key")
        with mock.patch.object(profiles, "discover_models") as discover, self.assertRaises(profiles.ProfileError):
            self.store.discover({"profile_id": FIRST})
        discover.assert_not_called()

    def test_unsaved_discovery_never_borrows_matching_saved_endpoint_auth(self):
        self.save([profile(auth="profile")])
        with mock.patch.dict(os.environ, {ENV_FIRST: "synthetic-first-key"}), \
                mock.patch.object(profiles, "discover_models", return_value=discovered()) as discover:
            result = self.store.discover({"endpoint": "http://127.0.0.1:18009/v1"})
            self.assertEqual(discover.call_args.args, ("http://127.0.0.1:18009/v1",))
            self.assertIsNone(discover.call_args.kwargs.get("api_key"))
        self.assertNotIn("profile_id", result)

    def test_discovery_schema_rejects_secret_or_ambiguous_target_before_network(self):
        self.save([profile()])
        payloads = [{}, {"profile_id": THIRD}, {"endpoint": profile()["endpoint"], "profile_id": FIRST},
                    {"endpoint": profile()["endpoint"], "api_key": "secret"},
                    {"profile_id": FIRST, "endpoint_override": "http://127.0.0.1:18010/v1"}]
        with mock.patch.object(profiles, "discover_models") as discover:
            for payload in payloads:
                with self.subTest(payload=payload), self.assertRaises(profiles.ProfileError):
                    self.store.discover(payload)
            discover.assert_not_called()

    def test_discovery_does_not_change_profile_store(self):
        original = self.save([profile()])
        with mock.patch.object(profiles, "discover_models", return_value=discovered(model="synthetic/other")):
            result = self.store.discover({"profile_id": FIRST})
        self.assertEqual(result["models"], [{"id": "synthetic/other"}])
        self.assertEqual(self.store.read(), original)


class FakeResponse:
    def __init__(self, raw, status=200, headers=None):
        self.raw = io.BytesIO(raw)
        self.status = status
        self.headers = headers or {}
        # urllib's HTTPResponse parses Content-Length into .length before reads.
        self.length = int(self.headers["Content-Length"]) if "Content-Length" in self.headers else None
        self.read_sizes = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read1(self, amount):
        self.read_sizes.append(amount)
        return self.raw.read(amount)

    read = read1


class ProfileDiscoveryTests(unittest.TestCase):
    def fetch(self, raw, *, status=200, headers=None, api_key=None):
        response = FakeResponse(raw, status=status, headers=headers)
        opener = types.SimpleNamespace(open=mock.Mock(return_value=response))
        with mock.patch.object(profiles.urllib.request, "build_opener", return_value=opener) as build:
            result = profiles.discover_models("http://127.0.0.1:18009/v1", api_key=api_key)
        return result, opener, build, response

    def test_one_bounded_get_disables_proxies_redirects_and_strips_unneeded_metadata(self):
        raw = json.dumps({"data": [{"id": "synthetic/a", "owned_by": "invented", "secret": "never-return"},
                                   {"id": "synthetic/a"}, {"id": "synthetic/b"}]}).encode()
        result, opener, build, response = self.fetch(raw, api_key="synthetic-only-key")
        self.assertEqual(result, {"endpoint": "http://127.0.0.1:18009/v1",
                                  "models": [{"id": "synthetic/a"}, {"id": "synthetic/b"}]})
        opener.open.assert_called_once()
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:18009/v1/models")
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Authorization"), "Bearer synthetic-only-key")
        self.assertIsNone(request.data)
        self.assertGreater(opener.open.call_args.kwargs["timeout"], 0)
        self.assertLessEqual(opener.open.call_args.kwargs["timeout"], 5)
        proxy = next(item for item in build.call_args.args if isinstance(item, profiles.urllib.request.ProxyHandler))
        self.assertEqual(proxy.proxies, {})
        redirect = next(item for item in build.call_args.args if isinstance(item, profiles._NoRedirect))
        with self.assertRaises(profiles.ProfileError):
            redirect.redirect_request(request, None, 302, "synthetic redirect", {}, "http://127.0.0.1:18010/v1/models")
        self.assertTrue(all(0 < size <= 65536 for size in response.read_sizes))
        self.assertNotIn("synthetic-only-key", json.dumps(result))

    def test_standalone_unauthenticated_discovery_ignores_global_key(self):
        with mock.patch.dict(os.environ, {"SASAYAKI_CANDIDATE_API_KEY": "synthetic-global-key"}):
            _, opener, _, _ = self.fetch(b'{"data":[]}')
        self.assertIsNone(opener.open.call_args.args[0].get_header("Authorization"))

    def test_response_bytes_models_structure_and_json_are_bounded(self):
        cases = [(b"x" * (profiles.MAX_RESPONSE_BYTES + 1), "PROFILE_DISCOVERY_RESPONSE_TOO_LARGE"),
                 (json.dumps({"data": [{"id": "synthetic/a"}] * 101}).encode(), "PROFILE_DISCOVERY_TOO_MANY_MODELS"),
                 (b'{"data":[{"id":"invalid whitespace"}]}', "PROFILE_DISCOVERY_INVALID_RESPONSE"),
                 (b'{"data":[{"id":"synthetic/a","id":"synthetic/b"}]}', "PROFILE_DISCOVERY_INVALID_RESPONSE"),
                 (b'{"data":[],"value":NaN}', "PROFILE_DISCOVERY_INVALID_RESPONSE"),
                 (b'[]', "PROFILE_DISCOVERY_INVALID_RESPONSE"),
                 (b'{"data":{}}', "PROFILE_DISCOVERY_INVALID_RESPONSE")]
        for raw, expected in cases:
            with self.subTest(expected=expected, bytes=len(raw)), self.assertRaises(profiles.ProfileError) as caught:
                self.fetch(raw)
            self.assertEqual(caught.exception.code, expected)

    def test_declared_truncated_body_never_becomes_success(self):
        with self.assertRaises(profiles.ProfileError):
            self.fetch(b'{"data":[]}', headers={"Content-Length": "999"})

    def test_timeout_during_streaming_is_reported_without_inference(self):
        with mock.patch.object(profiles.time, "monotonic", side_effect=[0, 10]), self.assertRaises(profiles.ProfileError) as caught:
            self.fetch(b'{"data":[]}')
        self.assertEqual(caught.exception.code, "PROFILE_DISCOVERY_TIMEOUT")

    def test_public_target_or_invalid_secret_rejected_before_open(self):
        with mock.patch.object(profiles.urllib.request, "build_opener") as build:
            for endpoint in ("https://public.invalid/v1", "http://169.254.169.254/v1", "http://127.0.0.1/v1?key=secret"):
                with self.subTest(endpoint=endpoint), self.assertRaises(profiles.ProfileError):
                    profiles.discover_models(endpoint, api_key="synthetic-secret")
            for key in ("", "\r\nHeader: injected", "x" * 4097):
                with self.subTest(key=key[:10]), self.assertRaises(profiles.ProfileError):
                    profiles.discover_models("http://127.0.0.1:18009/v1", api_key=key)
            build.assert_not_called()

    def test_auth_and_transport_errors_never_disclose_response_body_or_url_details(self):
        errors = [urllib.error.HTTPError("http://synthetic.invalid/?secret=never-log", 401,
                                       "raw-secret-description", {}, io.BytesIO(b"raw-secret-body")),
                  OSError("private-path-and-secret")]
        for error in errors:
            opener = types.SimpleNamespace(open=mock.Mock(side_effect=error))
            with mock.patch.object(profiles.urllib.request, "build_opener", return_value=opener), \
                    self.assertRaises(profiles.ProfileError) as caught:
                profiles.discover_models("http://127.0.0.1:18009/v1", api_key="synthetic-secret")
            self.assertRegex(str(caught.exception), r"^PROFILE_[A-Z_]+$")
            self.assertNotIn("secret", str(caught.exception))

    def test_module_import_does_not_create_or_read_profile_runtime_state(self):
        # Load the source under a fresh module identity. Importlib owns the code
        # read; application filesystem helpers are all forbidden during execution.
        spec = importlib.util.spec_from_file_location("synthetic_profiles_import_only", APP / "ai_comparison_profiles.py")
        module = importlib.util.module_from_spec(spec)
        with mock.patch.object(Path, "open", side_effect=AssertionError("runtime open during import")), \
                mock.patch.object(Path, "read_bytes", side_effect=AssertionError("runtime read during import")), \
                mock.patch.object(Path, "mkdir", side_effect=AssertionError("runtime mkdir during import")), \
                mock.patch.object(profiles.urllib.request, "build_opener", side_effect=AssertionError("network during import")):
            spec.loader.exec_module(module)
        self.assertTrue(callable(module.ProfileStore))


class ProfileJobsTests(unittest.TestCase):
    # Reuse the existing invented SRT/fake-generator fixture, not its test cases.
    setUp = existing_jobs.ComparisonJobsTests.setUp
    cleanup = existing_jobs.ComparisonJobsTests.cleanup
    save_settings = existing_jobs.ComparisonJobsTests.save_settings
    launch = existing_jobs.ComparisonJobsTests.launch
    new_manager = existing_jobs.ComparisonJobsTests.new_manager
    payload = existing_jobs.ComparisonJobsTests.payload
    wait = existing_jobs.ComparisonJobsTests.wait
    assert_code = existing_jobs.ComparisonJobsTests.assert_code

    def save_profiles(self, items):
        return self.manager.save_profiles({"profiles": items, "revision": self.manager.profiles({})["revision"]})

    def install(self, *, auth="none"):
        return self.save_profiles([profile(auth=auth), profile(SECOND, label="Synthetic second",
            endpoint="http://127.0.0.1:18010/v1")])

    def profile_payload(self, **changes):
        return self.payload(**{"profile_id": FIRST, "model": "synthetic/shared", **changes})

    def test_metadata_methods_and_options_never_discover_or_start(self):
        self.install()
        with mock.patch.object(profiles, "discover_models", side_effect=AssertionError("metadata GET discovered")):
            result = self.manager.options({"work_id": existing_jobs.WID})
            listed = self.manager.profiles({})
        self.assertEqual([item["id"] for item in result["profiles"]], [FIRST, SECOND])
        self.assertEqual(result["profiles"], listed["profiles"])
        self.assertEqual([item["id"] for item in result["models"]], ["fake/model-a", "fake/model-b"])
        self.assertEqual(self.processes, [])

    def test_same_model_name_at_two_providers_uses_selected_endpoint(self):
        self.install()
        result_one = self.manager.start(self.profile_payload(cue_count=2))
        self.wait(result_one["job_id"])
        second_payload = self.payload(profile_id=SECOND, model="synthetic/shared", cue_count=2)
        result_two = self.manager.start(second_payload)
        self.wait(result_two["job_id"])
        first, second = (self.manager.record(value["job_id"]) for value in (result_one, result_two))
        self.assertEqual(first["config"]["endpoint"], "http://127.0.0.1:18009/v1")
        self.assertEqual(second["config"]["endpoint"], "http://127.0.0.1:18010/v1")
        for record, pid, label in ((first, FIRST, "Synthetic first"), (second, SECOND, "Synthetic second")):
            command = self.manager.command(record)
            self.assertEqual(command[command.index("--endpoint") + 1], record["config"]["endpoint"])
            self.assertEqual(command[command.index("--endpoint-id") + 1], "profile-" + pid)
            self.assertEqual(record["profile_label"], label)
            projected = self.manager.status({"work_id": existing_jobs.WID, "job_id": record["job_id"]})
            self.assertEqual(projected["profile_id"], pid)
            self.assertEqual(projected["profile_label"], label)
            artifact = generator.OutputStore(self.data).get_run(existing_jobs.WID, projected["run_id"])
            self.assertEqual(artifact["engine"]["endpoint_id"], "profile-" + pid)

    def test_unknown_profile_and_model_refuse_before_launch(self):
        self.install()
        for value in (self.payload(profile_id=THIRD), self.profile_payload(model="synthetic/not-selected")):
            with self.subTest(value=value), self.assertRaises(jobs.JobError):
                self.manager.start(value)
        self.assertEqual(self.processes, [])

    def test_named_no_auth_does_not_inherit_global_api_key(self):
        self.install()
        with mock.patch.dict(os.environ, {"SASAYAKI_CANDIDATE_API_KEY": "synthetic-global-key"}):
            config, _ = self.manager.config(FIRST)
            result = self.manager.start(self.profile_payload(cue_count=1))
            self.wait(result["job_id"])
            record = self.manager.record(result["job_id"])
        self.assertEqual(config["profile_id"], FIRST)
        self.assertEqual(config["auth"], "none")
        self.assertIsNone(config["api_key_env"])
        self.assertNotIn("--api-key-env", self.manager.command(record))
        self.assertNotIn("synthetic-global-key", json.dumps(record))

    def test_named_auth_uses_derived_key_only_and_missing_key_blocks_start(self):
        self.install(auth="profile")
        with mock.patch.dict(os.environ, {ENV_FIRST: "", "SASAYAKI_CANDIDATE_API_KEY": "synthetic-global-key"}):
            with self.assertRaises(jobs.JobError):
                self.manager.start(self.profile_payload(cue_count=1))
        self.assertEqual(self.processes, [])
        with mock.patch.dict(os.environ, {ENV_FIRST: "synthetic-profile-key"}):
            result = self.manager.start(self.profile_payload(cue_count=1))
            self.wait(result["job_id"])
            record = self.manager.record(result["job_id"])
        command = self.manager.command(record)
        self.assertEqual(command[command.index("--api-key-env") + 1], ENV_FIRST)
        self.assertNotIn("synthetic-profile-key", json.dumps(record))
        self.assertNotIn("synthetic-profile-key", json.dumps(result))

    def test_unrelated_profiles_labels_and_global_settings_do_not_break_pause(self):
        self.install()
        initial_config = self.manager.config(FIRST)
        queued = self.manager.start(self.profile_payload(cue_count=30))
        self.assertEqual(self.wait(queued["job_id"])["state"], "paused")
        self.settings.update(llmApi="https://public.invalid/v1", llmModel="unrelated/model")
        self.save_settings()
        self.save_profiles([profile(label="Renamed label"), profile(SECOND, label="Other changed",
            endpoint="http://127.0.0.1:18010/v1", model="different/other"), profile(THIRD)])
        self.assertEqual(self.manager.config(FIRST), initial_config)
        self.manager.resume({"work_id": existing_jobs.WID, "job_id": queued["job_id"]})
        completed = self.wait(queued["job_id"])
        self.assertEqual(completed["state"], "completed")
        self.assertEqual(completed["profile_label"], "Synthetic first")

    def test_selected_model_auth_or_deletion_blocks_paused_job(self):
        self.install()
        queued = self.manager.start(self.profile_payload(cue_count=30))
        self.wait(queued["job_id"])
        payload = {"work_id": existing_jobs.WID, "job_id": queued["job_id"]}
        self.save_profiles([profile(model="different/selected"), profile(SECOND, endpoint="http://127.0.0.1:18010/v1")])
        with self.assertRaises(jobs.JobError):
            self.manager.resume(payload)
        self.save_profiles([profile(auth="profile"), profile(SECOND, endpoint="http://127.0.0.1:18010/v1")])
        with mock.patch.dict(os.environ, {ENV_FIRST: "synthetic-selected-key"}), self.assertRaises(jobs.JobError):
            self.manager.resume(payload)
        self.save_profiles([profile(SECOND, endpoint="http://127.0.0.1:18010/v1")])
        with self.assertRaises(jobs.JobError):
            self.manager.resume(payload)
        self.assertEqual((self.base / "calls").read_text().count("request"), 2)

    def test_legacy_config_and_command_still_use_default_endpoint_and_auth(self):
        before_config = self.manager.config()
        self.install()
        self.assertEqual(self.manager.config(), before_config)
        with mock.patch.dict(os.environ, {"SASAYAKI_CANDIDATE_API_KEY": "synthetic-legacy-key"}):
            queued = self.manager.start(self.payload(cue_count=1))
            self.wait(queued["job_id"])
            record = self.manager.record(queued["job_id"])
        command = self.manager.command(record)
        self.assertNotIn("profile_id", record["config"])
        self.assertEqual(command[command.index("--endpoint-id") + 1], "saved-local")
        self.assertEqual(command[command.index("--api-key-env") + 1], "SASAYAKI_CANDIDATE_API_KEY")

    def test_dispatch_allows_profile_actions_and_keeps_backend_errors_fixed(self):
        listed = jobs.dispatch(self.manager, {"action": "profiles", "payload": {}})
        self.assertTrue(listed["ok"])
        result = jobs.dispatch(self.manager, {"action": "save_profiles", "payload": {
            "profiles": [profile(api_key="must-never-persist")], "revision": listed["result"]["revision"]}})
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], 400)
        self.assertNotIn("must-never-persist", json.dumps(result))
        self.assertNotIn(str(self.base), json.dumps(result))

    def test_bridge_accepts_profile_payload_above_old_8k_limit_without_model_calls(self):
        command = [sys.executable, str(APP / "ai_comparison_jobs.py"), "--data-root", str(self.data),
                   "--synthetic-root", str(self.root), "--synthetic-generator", str(self.fake)]
        request = {"action": "save_profiles", "payload": {"profiles": [profile()],
                   "revision": self.manager.profiles({})["revision"]}}
        raw = json.dumps(request).encode() + b" " * 9000
        self.assertLess(len(raw), 16384)
        completed = subprocess.run(command, input=raw, capture_output=True, timeout=5, check=True)
        result = json.loads(completed.stdout)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["result"]["profiles"][0]["id"], FIRST)
        self.assertEqual(completed.stderr, b"")
        self.assertFalse((self.base / "calls").exists())


if __name__ == "__main__":
    unittest.main()
