"""Owner-initiated, local-only translation comparison jobs. No import-time IO.

The HTTP bridge only admits jobs and projects progress. A fixed background worker
runs the checkpointed generator under one host-wide lock; no GET calls a model.
Synthetic mode is an explicit CLI/test seam confined to OS temporary directories.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

VERSION = 1
# The profile route admits at most 16 KiB; leave room for its fixed JSON bridge
# envelope. Individual HTTP routes retain their own smaller historical limits.
MAX_BODY = 20 * 1024
MAX_CUES = 60
DEFAULT_CUES = 24
MAX_SECONDS = 120
MAX_BATCHES = 2
MAX_RETAINED_JOBS = 128
MAX_RETAINED_BYTES = 512 * 1024 * 1024
START_GRACE = 15
HEX32 = re.compile(r"[0-9a-f]{32}\Z")
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+@-]{0,255}\Z")
CODE = re.compile(r"[A-Z][A-Z0-9_]{0,95}\Z")
MEDIA = {".m4a", ".mp3", ".wav", ".flac", ".opus", ".ogg", ".mp4", ".mkv", ".webm", ".aac"}
ACTIVE = {"queued", "running"}
STATES = ACTIVE | {"paused", "completed", "failed", "interrupted"}


class JobError(ValueError):
    def __init__(self, code, status=400):
        self.code, self.status = code, status
        super().__init__(code)


def generator():
    import generate_translation_candidate
    return generate_translation_candidate


def profiles_module():
    import ai_comparison_profiles
    return ai_comparison_profiles


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def checked(value, *, missing=False, file=False):
    try:
        return generator().checked_path(value, missing=missing, file=file)
    except Exception:
        raise JobError("PATH_REFUSED", 403) from None


def temp_path(value, *, missing=False, file=False):
    path = checked(value, missing=missing, file=file).resolve()
    base = Path(tempfile.gettempdir()).resolve()
    if path == base or base not in path.parents:
        raise JobError("SYNTHETIC_TEMP_REQUIRED", 403)
    return path


def load(path, limit=128 * 1024):
    try:
        return generator().read_json(path, limit)
    except Exception:
        raise JobError("JOB_RECORD_INVALID", 409) from None


def write(path, value):
    generator().atomic_json(path, value)
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextmanager
def lock(path, *, wait=0):
    """OS advisory lock. No stale lock-file deletion and no PID ownership guess."""
    checked(path, missing=True, file=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "r+b") as stream:
        if os.fstat(stream.fileno()).st_size == 0:
            stream.write(b"0")
            stream.flush()
        deadline = time.monotonic() + wait
        while True:
            stream.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise JobError("COMPARISON_BUSY", 409) from None
                time.sleep(0.025)
        try:
            yield stream
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def fields(payload, required, optional=()):
    if not isinstance(payload, dict) or not set(required) <= set(payload) or set(payload) - set(required) - set(optional):
        raise JobError("REQUEST_FIELDS_INVALID")


def fixed_code(value, default="COMPARISON_FAILED"):
    return value if isinstance(value, str) and CODE.fullmatch(value) else default


class Manager:
    def __init__(self, data_root, *, root=None, synthetic=False, resolver=None,
                 generator_file=None, launcher=None, wall_seconds=MAX_SECONDS):
        self.synthetic = synthetic
        if synthetic:
            self.data = temp_path(data_root)
            self.root = temp_path(root)
        else:
            if platform.system() != "Linux":
                raise JobError("NAS_LINUX_REQUIRED", 403)
            self.data = checked(data_root)
            self.root = checked(os.environ.get("SASAYAKI_ROOT", ""))
            if not os.environ.get("SASAYAKI_DATA") or checked(os.environ["SASAYAKI_DATA"]) != self.data:
                raise JobError("AUTHORITATIVE_DATA_ROOT_REQUIRED", 403)
            if root is not None or resolver is not None or generator_file is not None or launcher is not None or wall_seconds != MAX_SECONDS:
                raise JobError("TEST_OVERRIDE_REFUSED", 403)
        if not self.data.is_dir() or not self.root.is_dir() or self.root == self.data:
            raise JobError("ROOTS_INVALID", 403)
        self.resolver = resolver
        self.generator_file = (temp_path(generator_file, file=True) if synthetic and generator_file
                               else Path(__file__).with_name("generate_translation_candidate.py"))
        self.launcher = launcher or subprocess.Popen
        self.wall_seconds = wall_seconds
        if type(wall_seconds) not in (int, float) or not 0 < wall_seconds <= MAX_SECONDS:
            raise JobError("TIME_BUDGET_INVALID")
        self.directory = self.data / "ai_comparison_jobs"
        checked(self.directory, missing=True)
        self.directory.mkdir(mode=0o700, exist_ok=True)
        self.index = self.directory / "by-work"
        checked(self.index, missing=True)
        self.index.mkdir(mode=0o700, exist_ok=True)
        self.admission = self.directory / "admission.lock"
        self.execution = self.directory / "execution.lock"
        self.active = self.directory / "active.json"

    def work(self, value):
        if (not isinstance(value, str) or not 1 <= len(value) <= 2048 or "\\" in value
                or ":" in value or value.startswith("/") or any(ord(c) < 32 for c in value)):
            raise JobError("WORK_ID_INVALID")
        pieces = value.split("/")
        if len(pieces) < 2 or any(not p or p.startswith((".", "_")) or p.casefold() in generator().PRIVATE_NAMES
                                   or p.casefold().endswith("_private") for p in pieces):
            raise JobError("WORK_ID_REFUSED", 403)
        audio = checked(self.root.joinpath(*pieces), file=True)
        if self.root not in audio.parents or audio.suffix.lower() not in MEDIA:
            raise JobError("WORK_ID_REFUSED", 403)
        return value, audio

    def source(self, wid, language):
        if not isinstance(language, str) or not generator().LANG.fullmatch(language):
            raise JobError("LANGUAGE_INVALID")
        wid, audio = self.work(wid)
        if self.resolver:
            candidate = self.resolver(audio, language)
        else:
            # Import only after explicit authoritative roots have been checked.
            import paths
            if checked(paths.ROOT) != self.root or checked(paths.DATA) != self.data:
                raise JobError("AUTHORITATIVE_PATHS_MISMATCH", 403)
            candidate = paths.resolve_tier(str(audio), language)
        if not candidate:
            raise JobError("SOURCE_SUBTITLES_UNAVAILABLE", 404)
        source = checked(candidate, file=True)
        if self.root not in source.parents and self.data / "derived" not in source.parents:
            raise JobError("SOURCE_PATH_REFUSED", 403)
        try:
            before = source.stat()
            raw, cues = generator().read_srt(source)
            after = source.stat()
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
                raise JobError("SOURCE_CHANGED", 409)
            return raw, cues
        except generator().GenerationError as exc:
            raise JobError(fixed_code(exc.code)) from None

    def _profile_call(self, action, *args):
        module = profiles_module()
        try:
            return getattr(module.ProfileStore(self.data), action)(*args)
        except module.ProfileError as exc:
            raise JobError(exc.code, exc.status) from None

    def profiles(self, payload):
        fields(payload, set())
        return self._profile_call("read")

    def save_profiles(self, payload):
        fields(payload, {"profiles", "revision"})
        return self._profile_call("save", payload["profiles"], payload["revision"])

    def discover_profile(self, payload):
        return self._profile_call("discover", payload)

    def config(self, profile_id=None):
        if profile_id is not None:
            profile = self._profile_call("get", profile_id)
            module = profiles_module()
            try:
                module.profile_key(profile)  # Never fall back to a global credential.
            except module.ProfileError as exc:
                raise JobError(exc.code, exc.status) from None
            runtime = {"endpoint": profile["endpoint"], "models": [{"id": profile["model"], "label": "Profile"}],
                       "runtime": "unknown", "runtime_version": "unknown", "model_revision": "unknown",
                       "batch_cues": 12, "max_batches": MAX_BATCHES, "max_seconds": MAX_SECONDS,
                       "timeout": 45, "max_output_tokens": 2048, "max_request_bytes": 16000,
                       "version": VERSION, "authenticated": profile["auth"] == "profile",
                       "profile_id": profile_id, "endpoint_id": "profile-" + profile_id,
                       "auth": profile["auth"], "api_key_env": module.key_env(profile_id) if profile["auth"] == "profile" else None}
            return runtime, digest(encoded(runtime))
        path = checked(self.data / "settings.json", file=True)
        config = load(path, 64 * 1024)
        if not isinstance(config, dict):
            raise JobError("SETTINGS_INVALID")
        endpoint = config.get("llmApi")
        try:
            parsed = urlsplit(endpoint)
            if parsed.hostname == "localhost":
                endpoint = urlunsplit((parsed.scheme, "127.0.0.1" + ((":" + str(parsed.port)) if parsed.port else ""), parsed.path, parsed.query, parsed.fragment)) if parsed.username is None and parsed.password is None else endpoint
            endpoint = generator().local_endpoint(endpoint)
        except Exception:
            raise JobError("LOCAL_LITERAL_ENDPOINT_REQUIRED", 403) from None
        models = []
        for key, label in (("llmModel", "Translation"), ("reviseModel", "Revision"), ("zhModel", "Chinese")):
            model = config.get(key)
            if model is None or model == "":
                continue
            if not isinstance(model, str) or not MODEL.fullmatch(model):
                raise JobError("SAVED_MODEL_INVALID")
            if model not in [item["id"] for item in models]:
                models.append({"id": model, "label": label})
        if not models:
            raise JobError("SAVED_MODEL_REQUIRED")
        runtime = {"endpoint": endpoint, "models": models, "runtime": "unknown",
                   "runtime_version": "unknown", "model_revision": "unknown",
                   "batch_cues": 12, "max_batches": MAX_BATCHES, "max_seconds": MAX_SECONDS,
                   "timeout": 45, "max_output_tokens": 2048, "max_request_bytes": 16000,
                   "version": VERSION, "authenticated": bool(os.environ.get("SASAYAKI_CANDIDATE_API_KEY"))}
        return runtime, digest(encoded(runtime))

    def storage_budget(self, *, new=False):
        """Bound metadata scans and retained private evidence. Never auto-delete."""
        count, size, entries = 0, 0, 0
        if new and MAX_RETAINED_JOBS < 1:
            raise JobError("COMPARISON_STORAGE_LIMIT", 409)
        with os.scandir(self.directory) as listing:
            for item in listing:
                if not HEX32.fullmatch(item.name):
                    continue
                directory = checked(item.path)
                if not directory.is_dir():
                    raise JobError("JOB_RECORD_INVALID", 409)
                count += 1
                if count + int(new) > MAX_RETAINED_JOBS:
                    raise JobError("COMPARISON_STORAGE_LIMIT", 409)
                related = self.data / "ai_output_jobs" / ("cmp-" + item.name)
                for folder in (directory, related):
                    if not folder.exists():
                        continue
                    checked(folder)
                    with os.scandir(folder) as files:
                        for file in files:
                            entries += 1
                            if entries > 4096:
                                raise JobError("COMPARISON_STORAGE_LIMIT", 409)
                            size += checked(file.path, file=True).stat().st_size
                            # Leave room for the generator's bounded response journal.
                            allowance = generator().MAX_JOB_RESPONSES if new else 4 * 1024 * 1024
                            if size + allowance > MAX_RETAINED_BYTES:
                                raise JobError("COMPARISON_STORAGE_LIMIT", 409)

    def job_path(self, job_id):
        if not isinstance(job_id, str) or not HEX32.fullmatch(job_id):
            raise JobError("JOB_ID_INVALID")
        return checked(self.directory / job_id, missing=True)

    def record(self, job_id, work_id=None):
        directory = self.job_path(job_id)
        if not (directory / "job.json").exists():
            raise JobError("JOB_NOT_FOUND", 404)
        record = load(directory / "job.json")
        if (not isinstance(record, dict) or record.get("version") != VERSION or record.get("job_id") != job_id
                or record.get("state") not in STATES or work_id is not None and record.get("work_id") != work_id):
            raise JobError("JOB_NOT_FOUND" if work_id is not None else "JOB_RECORD_INVALID", 404 if work_id is not None else 409)
        return record

    def save(self, record):
        write(self.job_path(record["job_id"]) / "job.json", record)

    def checkpoint(self, record):
        path = self.data / "ai_output_jobs" / ("cmp-" + record["job_id"]) / "state.json"
        if not path.exists():
            return None
        state = load(path, 8 * 1024 * 1024)
        identity = state.get("identity", {})
        if (identity.get("work_id") != record["work_id"] or identity.get("source_sha256") != record["request"]["source_sha256"]
                or identity.get("selection") != record["selection"] or state.get("status") not in {"paused", "failed", "completed"}
                or state.get("runtime", {}).get("model_id") != record["model"]
                or state.get("runtime", {}).get("endpoint_sha256") != digest(record["config"]["endpoint"].encode())
                or identity.get("parent_run_id") != record["request"].get("revise_run")
                or not isinstance(state.get("completed"), list) or len(state["completed"]) > 2000
                or not HEX32.fullmatch(state.get("run_id", ""))):
            raise JobError("CHECKPOINT_INVALID", 409)
        return state

    def progress(self, record, *, stopped=False, error=None):
        state = self.checkpoint(record)
        if state:
            record["total_batches"] = len(state["completed"])
            record["completed_batches"] = sum(value is not None for value in state["completed"])
            record["requires_retry_confirmation"] = bool(state.get("inflight")) or state["status"] == "failed"
            pending_retry = record["state"] in ACTIVE and record.get("retry_failed") and state["run_id"] == record.get("previous_run_id")
            if state["status"] in {"completed", "failed"} and not pending_retry:
                # A durable immutable store receipt, not exit code zero, proves finalization.
                try:
                    manifest = generator().OutputStore(self.data).get_run(record["work_id"], state["run_id"])
                    if (manifest["status"] != state["status"] or manifest["artifact_sha256"] != state.get("artifact_sha256")
                            or manifest["work_id"] != record["work_id"] or manifest["role"] != "translation"
                            or manifest["engine"]["model_id"] != record["model"] or manifest["language"] != record["request"]["target_language"]
                            or manifest["parameters"].get("selection") != record["selection"]
                            or {"kind": "subtitles", "sha256": record["request"]["source_sha256"]} not in manifest["inputs"]):
                        raise ValueError()
                except Exception:
                    raise JobError("COMPLETION_RECEIPT_MISMATCH", 409) from None
                record.update(state=state["status"], run_id=state["run_id"])
                if state["status"] == "failed":
                    record["error"] = fixed_code(state.get("failure_code"))
                else:
                    record.pop("error", None)
                    record["requires_retry_confirmation"] = False
            elif stopped:
                record["state"] = "interrupted" if error else "paused"
        elif stopped:
            record["state"] = "interrupted"
        if error and record["state"] != "completed":
            record["error"] = fixed_code(error)
        return record

    def projected(self, record):
        result = {key: record[key] for key in ("job_id", "work_id", "state", "model", "selection", "completed_batches", "total_batches")}
        result["can_resume"] = record["state"] in {"paused", "interrupted", "failed"}
        result["requires_retry_confirmation"] = bool(record.get("requires_retry_confirmation"))
        if record["state"] in {"completed", "failed"} and record.get("run_id"):
            result["run_id"] = record["run_id"]
        if record.get("error"):
            result["error"] = fixed_code(record["error"])
        if record["request"].get("revise_run"):
            result["revise_run"] = record["request"]["revise_run"]
        if record["request"].get("profile_id"):
            result.update(profile_id=record["request"]["profile_id"], profile_label=record["profile_label"])
        return result

    def execution_busy(self):
        try:
            with lock(self.execution):
                return False
        except JobError:
            return True

    def reconcile(self):
        """Caller holds admission lock. Recover abandoned reservations conservatively."""
        if not self.active.exists():
            return None
        active = load(self.active)
        if not isinstance(active, dict) or not HEX32.fullmatch(active.get("job_id", "")):
            raise JobError("RESERVATION_INVALID", 409)
        record = self.record(active["job_id"])
        if self.execution_busy() or time.time() - active.get("reserved_at", 0) < START_GRACE:
            return record
        if record["state"] in ACTIVE:
            try:
                self.progress(record, stopped=True, error="WORKER_INTERRUPTED")
            except JobError as exc:
                record.update(state="interrupted", error=exc.code)
            self.save(record)
        write(self.active, {"job_id": active["job_id"], "released": True, "reserved_at": 0})
        return None

    def free_lane(self):
        active = self.reconcile()
        if active is not None or self.execution_busy():
            raise JobError("COMPARISON_BUSY", 409)

    def recover_unreserved(self, record):
        """Recover a crash between saving queued intent and reserving the lane."""
        if record["state"] not in ACTIVE:
            return record
        active = load(self.active) if self.active.exists() else {}
        bound = (not active.get("released") and active.get("job_id") == record["job_id"]
                 and record.get("launch_token") and active.get("token") == record["launch_token"])
        if not bound and not self.execution_busy():
            try:
                self.progress(record, stopped=True, error="WORKER_INTERRUPTED")
            except JobError as exc:
                record.update(state="interrupted", error=exc.code)
            self.save(record)
        return record

    def launch(self, record, *, retry=False):
        token = uuid4().hex
        record["previous_run_id"] = record.get("run_id") if retry else None
        record.update(state="queued", launch_token=token, retry_failed=retry, queued_at=time.time())
        record.pop("error", None)
        self.save(record)
        write(self.active, {"job_id": record["job_id"], "token": token, "reserved_at": time.time()})
        command = [sys.executable, str(Path(__file__).resolve()), "--data-root", str(self.data),
                   "--worker", record["job_id"], "--token", token]
        if self.synthetic:
            command += ["--synthetic-root", str(self.root), "--synthetic-generator", str(self.generator_file),
                        "--synthetic-wall-seconds", str(self.wall_seconds)]
        env = os.environ.copy()
        env.update(SASAYAKI_ROOT=str(self.root), SASAYAKI_DATA=str(self.data),
                   SASAYAKI_WIKI=str(self.data / "test-wiki") if self.synthetic else os.environ.get("SASAYAKI_WIKI", str(self.data.parent / "_wiki")),
                   SASAYAKI_WIKI_SKILL=str(self.data / "test-skill") if self.synthetic else os.environ.get("SASAYAKI_WIKI_SKILL", ""))
        try:
            self.launcher(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, shell=False, close_fds=True, env=env,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            # Parent must not overwrite the worker's newer record after spawning.
        except Exception:
            record.update(state="failed", error="WORKER_LAUNCH_FAILED", requires_retry_confirmation=False)
            self.save(record)
            write(self.active, {"job_id": record["job_id"], "released": True, "reserved_at": 0})
            raise JobError("WORKER_LAUNCH_FAILED", 503) from None
        return self.projected(record)

    def options(self, payload):
        fields(payload, {"work_id"}, {"source_language"})
        language = payload.get("source_language", "ja")
        raw, cues = self.source(payload["work_id"], language)
        profiles = self.profiles({})["profiles"]
        default_error = None
        try:
            config, _ = self.config()
        except JobError as exc:
            if not profiles:
                raise
            config = {"models": []}
            default_error = exc.code
        result = {"work_id": payload["work_id"], "source_language": language, "source_sha256": digest(raw),
                  "source_total_cues": len(cues), "models": config["models"],
                  "default_model": config["models"][0]["id"] if config["models"] else None,
                  "profiles": profiles,
                  "limits": {"max_cues": MAX_CUES, "default_cues": min(DEFAULT_CUES, len(cues)),
                             "max_seconds": MAX_SECONDS, "max_batches": MAX_BATCHES}}
        if default_error:
            result["default_error"] = default_error
        pointer = self.index / (digest(payload["work_id"].encode("utf-8")) + ".json")
        if pointer.exists():
            latest = load(pointer)
            result["latest_job"] = self.status({"work_id": payload["work_id"], "job_id": latest["job_id"]})
        return result

    def start(self, payload):
        fields(payload, {"work_id", "model", "source_language", "target_language", "source_sha256", "cue_start", "cue_count", "request_id"}, {"revise_run", "profile_id"})
        if "profile_id" in payload and (not isinstance(payload["profile_id"], str) or not HEX32.fullmatch(payload["profile_id"])):
            raise JobError("PROFILE_ID_INVALID")
        if "revise_run" in payload and (not isinstance(payload["revise_run"], str) or not HEX32.fullmatch(payload["revise_run"])):
            raise JobError("REVISION_RUN_INVALID")
        if not isinstance(payload["request_id"], str) or not HEX32.fullmatch(payload["request_id"]):
            raise JobError("REQUEST_ID_INVALID")
        if not isinstance(payload["source_sha256"], str) or not HEX64.fullmatch(payload["source_sha256"]):
            raise JobError("SOURCE_HASH_INVALID")
        if (not isinstance(payload["target_language"], str) or not generator().LANG.fullmatch(payload["target_language"])
                or payload["target_language"] == payload["source_language"]):
            raise JobError("TARGET_LANGUAGE_INVALID")
        if type(payload["cue_count"]) is not int or not 1 <= payload["cue_count"] <= MAX_CUES:
            raise JobError("CUE_SELECTION_INVALID")
        raw, cues = self.source(payload["work_id"], payload["source_language"])
        if digest(raw) != payload["source_sha256"]:
            raise JobError("SOURCE_CHANGED", 409)
        try:
            selected, selection = generator().select_cues(cues, payload["cue_start"], payload["cue_count"])
            if payload.get("revise_run"):
                generator().parent_candidate(generator().OutputStore(self.data), payload["work_id"], payload["revise_run"],
                                             selected, payload["target_language"], selection, digest(raw))
        except generator().GenerationError as exc:
            raise JobError(exc.code) from None
        config, config_hash = self.config(payload.get("profile_id"))
        if payload["model"] not in [item["id"] for item in config["models"]]:
            raise JobError("MODEL_NOT_CONFIGURED", 403)
        profile_label = self._profile_call("get", payload["profile_id"])["label"] if payload.get("profile_id") else None
        with lock(self.admission):
            directory = self.job_path(payload["request_id"])
            if directory.exists():
                record = self.record(payload["request_id"], payload["work_id"])
                if record["request"] != payload or record["config_sha256"] != config_hash:
                    raise JobError("REQUEST_ID_CONFLICT", 409)
                self.reconcile()
                return self.projected(self.recover_unreserved(self.record(record["job_id"])))
            self.free_lane()
            self.storage_budget(new=True)
            directory.mkdir(mode=0o700)
            with open(directory / "source.srt", "xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            record = {"version": VERSION, "job_id": payload["request_id"], "work_id": payload["work_id"],
                      "model": payload["model"], "request": payload, "selection": selection,
                      "config": config, "config_sha256": config_hash, "state": "queued",
                      "completed_batches": 0, "total_batches": 0, "created_at": time.time(),
                      "requires_retry_confirmation": False}
            if payload.get("profile_id"):
                record["profile_label"] = profile_label
            self.save(record)
            write(self.index / (digest(payload["work_id"].encode("utf-8")) + ".json"), {"job_id": record["job_id"]})
            return self.launch(record)

    def status(self, payload):
        fields(payload, {"work_id", "job_id"})
        # Validate identity syntax/containment without reading any subtitle text.
        self.work(payload["work_id"])
        with lock(self.admission):
            self.reconcile()
            record = self.recover_unreserved(self.record(payload["job_id"], payload["work_id"]))
            try:
                # Production is Linux. Windows synthetic readers must not hold a
                # checkpoint handle during os.replace (Windows denies that race).
                if os.name != "nt" or not self.execution_busy():
                    self.progress(record)
            except JobError as exc:
                record["error"] = exc.code
            return self.projected(record)

    def resume(self, payload):
        fields(payload, {"work_id", "job_id"}, {"retry_failed"})
        retry = payload.get("retry_failed", False)
        if type(retry) is not bool:
            raise JobError("RETRY_FLAG_INVALID")
        with lock(self.admission):
            self.reconcile()
            record = self.recover_unreserved(self.record(payload["job_id"], payload["work_id"]))
            if record["state"] in ACTIVE:
                return self.projected(record)
            if record["state"] == "completed":
                raise JobError("COMPLETED_VARIANT_IMMUTABLE", 409)
            config, config_hash = self.config(record["request"].get("profile_id"))
            if config_hash != record["config_sha256"] or config != record["config"]:
                raise JobError("RESUME_SETTINGS_CHANGED", 409)
            raw, _ = self.source(record["work_id"], record["request"]["source_language"])
            snapshot = checked(self.job_path(record["job_id"]) / "source.srt", file=True)
            if digest(raw) != record["request"]["source_sha256"] or digest(snapshot.read_bytes()) != digest(raw):
                raise JobError("RESUME_SOURCE_CHANGED", 409)
            self.progress(record)
            if record.get("requires_retry_confirmation") and not retry:
                raise JobError("EXPLICIT_RETRY_REQUIRED", 409)
            if retry and not record.get("requires_retry_confirmation"):
                raise JobError("RETRY_NOT_NEEDED", 409)
            self.free_lane()
            self.storage_budget()
            return self.launch(record, retry=retry)

    def command(self, record):
        request, config = record["request"], record["config"]
        job = self.data / "ai_output_jobs" / ("cmp-" + record["job_id"])
        command = [sys.executable, str(self.generator_file), "--srt", str(self.job_path(record["job_id"]) / "source.srt"),
                   "--data-root", str(self.data), "--job-dir", str(job), "--work-id", record["work_id"],
                   "--endpoint", config["endpoint"], "--endpoint-id", config.get("endpoint_id", "saved-local"), "--model", record["model"],
                   "--runtime", "unknown", "--runtime-version", "unknown", "--model-revision", "unknown",
                   "--source-language", request["source_language"], "--target-language", request["target_language"],
                   "--cue-start", str(request["cue_start"]), "--cue-count", str(request["cue_count"]),
                   "--max-batches", str(MAX_BATCHES), "--max-seconds", str(MAX_SECONDS), "--timeout", "45"]
        if config["authenticated"]:
            command += ["--api-key-env", config.get("api_key_env", "SASAYAKI_CANDIDATE_API_KEY")]
        if request.get("revise_run"):
            command += ["--revise-run", request["revise_run"]]
        if (job / "state.json").exists():
            command.append("--resume")
            if record.get("retry_failed"):
                command.append("--retry-failed")
        elif job.exists():
            # A crash before the initial checkpoint cannot justify deleting arbitrary state.
            raise JobError("GENERATOR_INITIALIZATION_INCOMPLETE", 409)
        return command

    def worker(self, job_id, token):
        if not isinstance(token, str) or not HEX32.fullmatch(token):
            raise JobError("LAUNCH_TOKEN_INVALID", 403)
        with lock(self.execution) as execution_stream:
            with lock(self.admission, wait=5):
                record = self.record(job_id)
                active = load(self.active)
                if active.get("job_id") != job_id or active.get("token") != token or record.get("launch_token") != token or record["state"] != "queued":
                    raise JobError("LAUNCH_TOKEN_STALE", 409)
                record.update(state="running", worker_pid=os.getpid(), started_at=time.time())
                self.save(record)
            failure = None
            child = None
            try:
                config, config_hash = self.config(record["request"].get("profile_id"))
                if config_hash != record["config_sha256"] or config != record["config"]:
                    raise JobError("RESUME_SETTINGS_CHANGED", 409)
                snapshot = checked(self.job_path(job_id) / "source.srt", file=True)
                raw, _ = generator().read_srt(snapshot)
                if digest(raw) != record["request"]["source_sha256"]:
                    raise JobError("RESUME_SOURCE_CHANGED", 409)
                command = self.command(record)
                result_path = self.job_path(job_id) / ("result-" + token + ".json")
                with open(result_path, "xb") as output:
                    # On production Linux the child retains the same advisory-lock
                    # description if this supervisor is killed. Another job cannot
                    # overlap its still-running request merely because the PID died.
                    inherited = {"pass_fds": (execution_stream.fileno(),)} if os.name == "posix" else {}
                    child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                                             shell=False, close_fds=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **inherited)
                    try:
                        child.wait(timeout=self.wall_seconds)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=10)
                        failure = "WORKER_TIME_BUDGET_REACHED"
                if failure is None:
                    try:
                        summary = load(result_path, 64 * 1024)
                        if not isinstance(summary, dict) or summary.get("state") not in {"completed", "paused", "failed"}:
                            failure = fixed_code(summary.get("error") if isinstance(summary, dict) else None)
                    except JobError:
                        failure = "GENERATOR_RESULT_INVALID"
            except JobError as exc:
                failure = exc.code
            except Exception:
                failure = "COMPARISON_FAILED"
            finally:
                if child is not None and child.poll() is None:
                    child.kill()
                    child.wait(timeout=10)
                with lock(self.admission, wait=5):
                    record = self.record(job_id)
                    try:
                        self.progress(record, stopped=True, error=failure)
                    except JobError as exc:
                        record.update(state="interrupted", error=exc.code)
                    record["finished_at"] = time.time()
                    self.save(record)
                    write(self.active, {"job_id": job_id, "released": True, "reserved_at": 0})
        return self.projected(record)


def dispatch(manager, request):
    try:
        fields(request, {"action", "payload"})
        if request["action"] not in {"options", "start", "status", "resume", "profiles", "save_profiles", "discover_profile"}:
            raise JobError("ACTION_INVALID")
        result = getattr(manager, request["action"])(request["payload"])
        return {"ok": True, "status": 200, "result": result}
    except JobError as exc:
        return {"ok": False, "status": exc.status, "error": exc.code}
    except Exception:
        return {"ok": False, "status": 503, "error": "COMPARISON_UNAVAILABLE"}


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--worker")
    parser.add_argument("--token")
    parser.add_argument("--synthetic-root")
    parser.add_argument("--synthetic-generator")
    parser.add_argument("--synthetic-wall-seconds", type=float, default=MAX_SECONDS)
    try:
        args = parser.parse_args(argv)
        if bool(args.synthetic_root) != bool(args.synthetic_generator):
            raise JobError("SYNTHETIC_OVERRIDES_INCOMPLETE", 403)
        manager = Manager(args.data_root, root=args.synthetic_root, synthetic=bool(args.synthetic_root),
                          generator_file=args.synthetic_generator, wall_seconds=args.synthetic_wall_seconds)
        if args.worker:
            manager.worker(args.worker, args.token)
            return 0
        raw = sys.stdin.buffer.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise JobError("REQUEST_TOO_LARGE", 413)
        try:
            request = generator().strict_json(raw)
        except Exception:
            raise JobError("REQUEST_JSON_INVALID") from None
        response = dispatch(manager, request)
    except JobError as exc:
        response = {"ok": False, "status": exc.status, "error": exc.code}
    except Exception:
        response = {"ok": False, "status": 503, "error": "COMPARISON_UNAVAILABLE"}
    print(json.dumps(response, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
