"""Local candidate outputs and human judgments. No model calls or canonical writes.

Only finalized runs are recorded. An acceptance is a receipt of a human decision,
NOT an instruction to modify served subtitles. The caller supplies an existing,
authorized data directory; no media/path discovery occurs in this module.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import sqlite3
import stat
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import uuid4

ROLES = ("transcription", "translation", "research", "sound_cues")
MAX_REQUEST_BYTES = 16 * 1024 * 1024
MAX_CUES = 100_000
MAX_PAGE = 100
MAX_TEXT_PAGE = 8_000
WRITE_LOCK_SECONDS = 6.0  # Leaves headroom inside the HTTP bridge's eight-second cap.
_ID = re.compile(r"^[a-f0-9]{32}$")
_HASH = re.compile(r"^[a-f0-9]{64}$")
_CUE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,96}$")
_PRIVATE = {"owner_private", "family_private", "private_tier"}
_SECRET_KEYS = {"api_key", "apikey", "access_token", "auth_token", "authorization",
                "password", "secret", "cookie", "cookies", "token", "credentials"}


class StoreError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _json(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise StoreError("Payload must contain finite JSON values.") from None


def _digest(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _object(value, allowed, required=()):
    if not isinstance(value, dict) or set(value) - set(allowed) or not set(required) <= set(value):
        raise StoreError("Missing, unknown or invalid object fields.")
    return value


def _string(value, name, maximum=256, empty=False):
    if not isinstance(value, str) or len(value) > maximum or (not value and not empty) or "\0" in value:
        raise StoreError(f"Invalid {name}.")
    # Lone surrogates cannot be encoded in UTF-8 or persisted by sqlite3.
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise StoreError(f"Invalid {name} encoding.") from None
    return value


def _integer(value, name, low=0, high=1_000_000):
    if type(value) is not int or not low <= value <= high:
        raise StoreError(f"Invalid {name}.")
    return value


def _id(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise StoreError("Invalid record ID.")
    return value


def _hash(value):
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise StoreError("Expected a lowercase SHA-256 digest.")
    return value


def work_id(value):
    """Catalog IDs are opaque identities, never converted into filesystem paths."""
    value = _string(value, "work_id", 2048).replace("\\", "/")
    # Existing saved source bookmarks have a separate exact catalog identity.
    # They are research inputs, never converted into /audio or filesystem paths.
    if re.fullmatch(r"remote:[a-z0-9]{1,32}:[A-Za-z0-9_-]{1,128}", value):
        return value
    parts = value.split("/")
    if any(p in ("", ".", "..") or ":" in p or p.casefold() in _PRIVATE for p in parts):
        raise StoreError("work_id must be a safe full root-relative catalog ID.")
    return value


def _params(value, depth=0):
    if depth > 4:
        raise StoreError("Runtime parameters are too deeply nested.")
    if isinstance(value, dict):
        if len(value) > 40:
            raise StoreError("Too many runtime parameters.")
        for key, item in value.items():
            _string(key, "parameter name", 64)
            if key.casefold().replace("-", "_") in _SECRET_KEYS:
                raise StoreError("Credentials must not be stored in run parameters.")
            _params(item, depth + 1)
    elif isinstance(value, list):
        if len(value) > 100:
            raise StoreError("Runtime parameter list is too long.")
        for item in value:
            _params(item, depth + 1)
    elif isinstance(value, str):
        _string(value, "parameter value", 1024, empty=True)
    elif value is not None and type(value) not in (bool, int, float):
        raise StoreError("Invalid runtime parameter value.")
    elif isinstance(value, (float, int)) and (abs(value) > 10**18 or not math.isfinite(value)):
        raise StoreError("Invalid numeric runtime parameter.")


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _check_path(path, allow_missing=False, regular_file=False):
    """Reject symlinks and Windows reparse points on every ancestor before I/O.

    This protects against supplied links, not a privileged local process racing to
    replace directories. The app-data root must be trusted, owner-controlled storage.
    """
    path = Path(os.path.abspath(os.fspath(path)))
    for current in (*reversed(path.parents), path):
        if current.name.casefold() in _PRIVATE:
            raise StoreError("Private-vault paths are not permitted.", 403)
        try:
            info = current.lstat()
        except FileNotFoundError:
            if allow_missing:
                continue
            raise StoreError("The configured app-data directory does not exist.", 503) from None
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise StoreError("Linked or reparse-point storage paths are not permitted.", 403)
        if current != path and not stat.S_ISDIR(info.st_mode):
            raise StoreError("Storage ancestors must be directories.", 403)
        if current == path:
            if regular_file:
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise StoreError("Database files must be ordinary unlinked files.", 403)
            elif not stat.S_ISDIR(info.st_mode):
                raise StoreError("Configured storage must be a directory.", 403)
    return path


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
 id TEXT PRIMARY KEY, work_id TEXT NOT NULL, role TEXT NOT NULL,
 created_at TEXT NOT NULL, status TEXT NOT NULL, artifact_sha256 TEXT NOT NULL,
 manifest TEXT NOT NULL, text_output TEXT NOT NULL, cue_count INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS runs_work_role ON runs(work_id,role,created_at,id);
CREATE INDEX IF NOT EXISTS runs_work ON runs(work_id,created_at,id);
CREATE TABLE IF NOT EXISTS cues (
 run_id TEXT NOT NULL REFERENCES runs(id), ordinal INTEGER NOT NULL,
 cue_id TEXT NOT NULL, payload TEXT NOT NULL,
 PRIMARY KEY(run_id,cue_id), UNIQUE(run_id,ordinal)
);
CREATE TABLE IF NOT EXISTS reviews (
 id TEXT PRIMARY KEY, work_id TEXT NOT NULL, created_at TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reviews_work ON reviews(work_id,created_at,id);
CREATE TABLE IF NOT EXISTS acceptances (
 id TEXT PRIMARY KEY, work_id TEXT NOT NULL, created_at TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS acceptances_work ON acceptances(work_id,created_at,id);
"""


def _begin_write(connection):
    """Acquire the single writer slot with a bounded, desynchronized retry window.

    A long SQLite busy-handler wait can starve behind repeated short submissions
    on slow storage. Retry only lock contention; other SQLite errors remain errors.
    The same deadline limits subsequent SQLite lock waits during this transaction.
    """
    deadline = time.monotonic() + WRITE_LOCK_SECONDS
    connection.execute("PRAGMA busy_timeout=0")
    while True:
        try:
            connection.execute("BEGIN IMMEDIATE")
            break
        except sqlite3.OperationalError as error:
            code = getattr(error, "sqlite_errorcode", None)
            busy = ((code is not None and (code & 0xff) in (5, 6)) or
                    str(error) in ("database is locked", "database table is locked"))
            remaining = deadline - time.monotonic()
            if not busy or remaining <= 0:
                raise
            time.sleep(min(remaining, random.uniform(0.010, 0.050)))
    remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
    connection.execute(f"PRAGMA busy_timeout={remaining_ms}")
    return deadline


def _coverage(value, role, evidence, status, cues):
    """A completed decode may find no events; silence is not a failed inference."""
    if role != "sound_cues" or evidence != "acoustic_detection" or status != "completed":
        raise StoreError("Decode coverage belongs to completed acoustic sound detection.")
    names = ("decoded_complete", "decoded_duration_ms", "windows_total", "windows_scored",
             "windows_skipped", "outcome")
    value = dict(_object(value, names, names))
    if value["decoded_complete"] is not True:
        raise StoreError("Incomplete decode cannot publish completed sound detection.")
    duration = _integer(value["decoded_duration_ms"], "decoded duration", 1, 2_678_400_000)
    total = _integer(value["windows_total"], "total analysis windows", 1, 1_000_000)
    scored = _integer(value["windows_scored"], "scored analysis windows", 0, 1_000_000)
    skipped = _integer(value["windows_skipped"], "skipped analysis windows", 0, 1_000_000)
    if total != scored + skipped:
        raise StoreError("Analysis window coverage counts do not add up.")
    if value["outcome"] != ("detections" if cues else "no_detections"):
        raise StoreError("Detection outcome must match its saved cues.")
    if cues and (scored == 0 or any(cue["end_ms"] > duration for cue in cues)):
        raise StoreError("Sound detections must fit within scored, decoded audio.")
    return value


def _prepare_candidate(payload):
    try:
        payload_size = len(_json(payload).encode("utf-8"))
    except UnicodeError:
        raise StoreError("Payload must contain valid UTF-8 text.") from None
    if payload_size > MAX_REQUEST_BYTES:
        raise StoreError("Run exceeds the 16 MiB submission limit.", 413)
    _object(payload, ("run_id", "work_id", "role", "engine", "parameters", "prompt_sha256",
                      "inputs", "evidence_kind", "language", "output", "status", "failure", "coverage"),
            ("work_id", "role", "engine", "parameters", "prompt_sha256", "inputs", "evidence_kind", "output"))
    wid = work_id(payload["work_id"])
    role = payload["role"]
    if role not in ROLES:
        raise StoreError("Unknown AI work role.")
    evidence = payload["evidence_kind"]
    expected = {"transcription": ("acoustic_transcription",),
                "translation": ("text_derived",), "research": ("text_derived",),
                "sound_cues": ("acoustic_detection", "text_inference")}[role]
    if evidence not in expected:
        raise StoreError("Evidence kind does not match this AI work role.")
    engine = dict(_object(payload["engine"], ("model_id", "runtime", "revision", "endpoint_id"),
                          ("model_id", "runtime")))
    for key, value in engine.items():
        _string(value, f"engine {key}", 256)
    if "endpoint_id" in engine and not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", engine["endpoint_id"]):
        raise StoreError("Use an endpoint label, not a URL or credentials.")
    params = payload["parameters"]
    if not isinstance(params, dict):
        raise StoreError("Runtime parameters must be an object.")
    _params(params)
    if len(_json(params).encode("utf-8")) > 16_384:
        raise StoreError("Runtime parameters exceed 16 KiB.")
    prompt = payload["prompt_sha256"]
    if prompt is not None:
        _hash(prompt)
    inputs = payload["inputs"]
    if not isinstance(inputs, list) or not 1 <= len(inputs) <= 16:
        raise StoreError("Supply between 1 and 16 input provenance records.")
    inputs = [dict(_object(item, ("kind", "sha256", "source_run_id"), ("kind", "sha256"))) for item in inputs]
    for item in inputs:
        if item["kind"] not in ("audio", "transcript", "subtitles", "research", "text", "metadata"):
            raise StoreError("Invalid input provenance kind.")
        _hash(item["sha256"])
        if "source_run_id" in item:
            _id(item["source_run_id"])
            if item["kind"] == "audio":
                raise StoreError("Stored candidate artifacts are text/cues, not raw audio inputs.")
    if evidence in ("acoustic_transcription", "acoustic_detection") and not any(x["kind"] == "audio" for x in inputs):
        raise StoreError("Acoustic work must identify an audio input digest.")
    output = _object(payload["output"], ("cues", "text"))
    raw_cues = output.get("cues", [])
    if not isinstance(raw_cues, list) or len(raw_cues) > MAX_CUES:
        raise StoreError("Output cues must be a list of at most 100000 entries.")
    text = _string(output.get("text", ""), "output text", 1_000_000, empty=True)
    status = payload.get("status", "completed")
    if status not in ("completed", "failed"):
        raise StoreError("Only finalized completed or failed runs may be recorded.")
    failure = payload.get("failure")
    if status == "failed":
        _object(failure, ("code", "message"), ("code", "message"))
        _string(failure["code"], "failure code", 64)
        _string(failure["message"], "failure message", 512)
        if raw_cues or text:
            raise StoreError("Failed runs cannot publish candidate output.")
    elif failure is not None or (not (raw_cues if role != "research" else (raw_cues or text))
            and not (role == "sound_cues" and evidence == "acoustic_detection" and "coverage" in payload)):
        raise StoreError("Completed runs require candidate output and no failure.")
    cues, seen = [], set()
    for raw in raw_cues:
        cue = dict(_object(raw, ("cue_id", "start_ms", "end_ms", "text", "source_cues", "source_text"),
                           ("cue_id", "start_ms", "end_ms", "text")))
        cid = cue["cue_id"]
        if not isinstance(cid, str) or not _CUE_ID.fullmatch(cid) or cid in seen:
            raise StoreError("Cue IDs must be valid and unique within a run.")
        seen.add(cid)
        start = _integer(cue["start_ms"], "cue start", high=2_678_400_000)
        end = _integer(cue["end_ms"], "cue end", high=2_678_400_000)
        if end <= start:
            raise StoreError("Cue end must be after its start.")
        _string(cue["text"], "cue text", 8192)
        if "source_text" in cue:
            _string(cue["source_text"], "preserved source text", 8192, empty=True)
        refs = cue.get("source_cues", [])
        if not isinstance(refs, list) or len(refs) > 32:
            raise StoreError("A cue may link at most 32 source cues.")
        for ref in refs:
            _object(ref, ("run_id", "cue_id"), ("run_id", "cue_id"))
            _id(ref["run_id"])
            if ref["run_id"] not in [item.get("source_run_id") for item in inputs]:
                raise StoreError("Source cues must belong to declared input runs.")
        cues.append(cue)
    language = payload.get("language", "und")
    _string(language, "language", 32)
    run_id = _id(payload["run_id"]) if "run_id" in payload else uuid4().hex
    artifact_sha = _digest({"cues": cues, "text": text})
    manifest = {"schema_version": 1, "run_id": run_id, "work_id": wid, "role": role,
                "created_at": _now(), "status": status, "engine": engine, "parameters": params,
                "prompt_sha256": prompt, "inputs": inputs, "evidence_kind": evidence,
                "language": language, "cue_count": len(cues), "text_characters": len(text),
                "artifact_sha256": artifact_sha, "validation": "structure_only",
                "canonical_changed": False}
    if failure:
        manifest["failure"] = failure
    if "coverage" in payload:
        manifest["coverage"] = _coverage(payload["coverage"], role, evidence, status, cues)
    return manifest, cues, text


def validate_candidate_payload(payload):
    """Canonical structural validation only: no store, filesystem or model access.

    Referenced parent runs/cues are still checked against the store at import time.
    A missing run_id receives one here; receipt producers retain that result.
    """
    manifest, cues, text = _prepare_candidate(payload)
    keys = ("run_id", "work_id", "role", "engine", "parameters", "prompt_sha256",
            "inputs", "evidence_kind", "language", "status")
    result = {key: manifest[key] for key in keys}
    result["output"] = {"cues": cues, "text": text}
    for optional in ("failure", "coverage"):
        if optional in manifest:
            result[optional] = manifest[optional]
    return json.loads(_json(result))


class OutputStore:
    def __init__(self, data_root):
        if not data_root or not Path(data_root).is_absolute():
            raise StoreError("Supply an explicit absolute authorized app-data directory.")
        # Reject traversal in the configured string before normalizing it.
        if ".." in Path(data_root).parts:
            raise StoreError("Parent traversal is not permitted in the data root.")
        self.data_root = _check_path(data_root)
        self.directory = self.data_root / "ai_outputs"
        self.database = self.directory / "outputs.sqlite3"

    @contextmanager
    def _connection(self, write=False):
        _check_path(self.data_root)
        _check_path(self.directory, allow_missing=True)
        if write:
            self.directory.mkdir(mode=0o700, exist_ok=True)
        elif not self.directory.exists():
            yield None
            return
        for suffix in ("", "-journal", "-wal", "-shm"):
            _check_path(Path(str(self.database) + suffix), allow_missing=True, regular_file=True)
        if write:
            try:
                fd = os.open(self.database, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                             getattr(os, "O_NOFOLLOW", 0), 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
        elif not self.database.exists():
            yield None
            return
        _check_path(self.database, regular_file=True)
        connection = None
        try:
            # Avoid WAL: this is one local authoritative database, not a syncable
            # multi-host database. Back up through sqlite's backup API while live.
            connection = sqlite3.connect(self.database if write else self.database.as_uri() + "?mode=ro",
                                         timeout=3, isolation_level=None, uri=not write)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            if write:
                write_deadline = _begin_write(connection)
            else:
                connection.execute("PRAGMA busy_timeout=3000")
            # Check under the acquired writer transaction: concurrent first
            # writers must see the first committed schema before deciding to init.
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise StoreError("Comparison database version is unsupported.", 503)
            if write:
                if version == 0:
                    for statement in _SCHEMA.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    for table in ("runs", "cues", "reviews", "acceptances"):
                        for operation in ("UPDATE", "DELETE"):
                            connection.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_{table}_{operation} "
                                               f"BEFORE {operation} ON {table} BEGIN "
                                               "SELECT RAISE(ABORT, 'append-only comparison history'); END")
                    connection.execute("PRAGMA user_version=1")
            else:
                connection.execute("PRAGMA query_only=ON")
                # A just-created empty DB may be visible before the first commit.
                if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='runs'").fetchone():
                    yield None
                    return
            yield connection
            if write:
                remaining_ms = max(0, int((write_deadline - time.monotonic()) * 1000))
                connection.execute(f"PRAGMA busy_timeout={remaining_ms}")
                connection.commit()
        except sqlite3.IntegrityError:
            raise StoreError("Record already exists or violates immutable history.", 409) from None
        except sqlite3.OperationalError:
            raise StoreError("Comparison storage is unavailable or busy; retry later.", 503) from None
        finally:
            if connection is not None:
                connection.close()  # Rolls back any failed/incomplete write transaction.

    @staticmethod
    def _run(connection, wid, run_id):
        _id(run_id)
        row = None if connection is None else connection.execute(
            "SELECT id,work_id,role,status,artifact_sha256,manifest,cue_count FROM runs WHERE id=? AND work_id=?",
            (run_id, wid)).fetchone()
        if row is None:
            raise StoreError("Run not found for this work.", 404)
        return row

    @staticmethod
    def _cue(connection, run_id, cue_id):
        if not isinstance(cue_id, str) or not _CUE_ID.fullmatch(cue_id):
            raise StoreError("Invalid cue ID.")
        if not connection.execute("SELECT 1 FROM cues WHERE run_id=? AND cue_id=?",
                                  (run_id, cue_id)).fetchone():
            raise StoreError("Cue not found in the referenced run.", 404)

    def create_run(self, payload):
        manifest, cues, text = _prepare_candidate(payload)
        wid, inputs = manifest["work_id"], manifest["inputs"]
        run_id, role, status = manifest["run_id"], manifest["role"], manifest["status"]
        artifact_sha = manifest["artifact_sha256"]
        with self._connection(write=True) as conn:
            for item in inputs:
                if "source_run_id" in item:
                    parent = self._run(conn, wid, item["source_run_id"])
                    if parent["status"] != "completed" or parent["artifact_sha256"] != item["sha256"]:
                        raise StoreError("Input run digest does not match a completed source run.", 409)
            for cue in cues:
                for ref in cue.get("source_cues", []):
                    self._cue(conn, ref["run_id"], ref["cue_id"])
            conn.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?)",
                         (run_id, wid, role, manifest["created_at"], status, artifact_sha,
                          _json(manifest), text, len(cues)))
            conn.executemany("INSERT INTO cues VALUES(?,?,?,?)",
                             ((run_id, i, cue["cue_id"], _json(cue)) for i, cue in enumerate(cues)))
        return manifest

    def get_run(self, wid, run_id):
        wid = work_id(wid)
        with self._connection() as conn:
            return json.loads(self._run(conn, wid, run_id)["manifest"])

    def list_runs(self, wid, role=None, offset=0, limit=50):
        wid = work_id(wid)
        _integer(offset, "offset", high=1_000_000)
        _integer(limit, "limit", 1, MAX_PAGE)
        if role is not None and role not in ROLES:
            raise StoreError("Unknown AI work role.")
        with self._connection() as conn:
            if conn is None:
                return {"runs": [], "offset": offset, "next_offset": None}
            condition = "work_id=?" + (" AND role=?" if role else "")
            args = [wid] + ([role] if role else [])
            rows = conn.execute(f"SELECT manifest FROM runs WHERE {condition} ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?",
                                (*args, limit + 1, offset)).fetchall()
            return {"runs": [json.loads(row[0]) for row in rows[:limit]], "offset": offset,
                    "next_offset": offset + limit if len(rows) > limit else None}

    def get_cues(self, wid, run_id, offset=0, limit=100):
        wid = work_id(wid)
        _integer(offset, "offset", high=MAX_CUES)
        _integer(limit, "limit", 1, MAX_PAGE)
        with self._connection() as conn:
            run = self._run(conn, wid, run_id)
            rows = conn.execute("SELECT payload FROM cues WHERE run_id=? AND ordinal>=? ORDER BY ordinal LIMIT ?",
                                (run_id, offset, limit)).fetchall()
            return {"run_id": run_id, "cues": [json.loads(row[0]) for row in rows],
                    "offset": offset, "total": run["cue_count"],
                    "next_offset": offset + len(rows) if offset + len(rows) < run["cue_count"] else None}

    def get_text(self, wid, run_id, offset=0, limit=MAX_TEXT_PAGE):
        wid = work_id(wid)
        _integer(offset, "offset", high=1_000_000)
        _integer(limit, "limit", 1, MAX_TEXT_PAGE)
        with self._connection() as conn:
            run = self._run(conn, wid, run_id)
            row = conn.execute("SELECT substr(text_output,?,?),length(text_output) FROM runs WHERE id=?",
                               (offset + 1, limit, run["id"])).fetchone()
            return {"run_id": run_id, "text": row[0], "offset": offset, "total": row[1],
                    "next_offset": offset + len(row[0]) if offset + len(row[0]) < row[1] else None}

    def get_cue(self, wid, run_id, cue_id):
        wid = work_id(wid)
        with self._connection() as conn:
            self._run(conn, wid, run_id)
            self._cue(conn, run_id, cue_id)
            row = conn.execute("SELECT ordinal,payload FROM cues WHERE run_id=? AND cue_id=?",
                               (run_id, cue_id)).fetchone()
            return {"run_id": run_id, "ordinal": row[0], "cue": json.loads(row[1])}

    def add_review(self, payload):
        _object(payload, ("work_id", "kind", "run_id", "cue_id", "other_run_id", "other_cue_id",
                          "verdict", "note", "correction", "supersedes"), ("work_id", "kind", "run_id", "verdict"))
        wid = work_id(payload["work_id"])
        event = dict(payload, work_id=wid, review_id=uuid4().hex, created_at=_now(), reviewer="owner")
        if event["kind"] == "assessment":
            if event["verdict"] not in ("correct", "incorrect", "uncertain") or any(k in event for k in ("other_run_id", "other_cue_id")):
                raise StoreError("An assessment judges one candidate independently.")
        elif event["kind"] == "comparison":
            if event["verdict"] not in ("prefer_a", "prefer_b", "both_wrong", "both_acceptable", "no_preference") or "other_run_id" not in event:
                raise StoreError("A comparison requires two runs and a preference verdict.")
            if event["run_id"] == event["other_run_id"]:
                raise StoreError("Choose two different runs to compare.")
            if ("cue_id" in event) != ("other_cue_id" in event):
                raise StoreError("A cue comparison must identify both cue IDs.")
            if "correction" in event:
                raise StoreError("Record a correction against an independent cue assessment.")
        else:
            raise StoreError("Unknown human review kind.")
        for key in ("note", "correction"):
            if key in event:
                _string(event[key], key, 8192 if key == "correction" else 2048, empty=True)
        if "correction" in event and "cue_id" not in event:
            raise StoreError("Corrections must identify a specific cue.")
        with self._connection(write=True) as conn:
            event["created_at"] = _now()
            run = self._run(conn, wid, event["run_id"])
            if run["status"] != "completed":
                raise StoreError("Failed runs have no candidate output to judge.")
            if "cue_id" in event:
                self._cue(conn, event["run_id"], event["cue_id"])
            if event["kind"] == "comparison":
                other = self._run(conn, wid, event["other_run_id"])
                if other["role"] != run["role"] or other["status"] != "completed":
                    raise StoreError("Compare completed runs with the same work role.")
                if "other_cue_id" in event:
                    self._cue(conn, event["other_run_id"], event["other_cue_id"])
            if "supersedes" in event:
                old = conn.execute("SELECT payload FROM reviews WHERE id=? AND work_id=?",
                                   (_id(event["supersedes"]), wid)).fetchone()
                identity = ("kind", "run_id", "cue_id", "other_run_id", "other_cue_id")
                if old is None or any(json.loads(old[0]).get(k) != event.get(k) for k in identity):
                    raise StoreError("A replacement review must refer to the same candidates.")
            latest = self._latest_review(conn, wid, event)
            if latest:
                if "supersedes" in event and event["supersedes"] != latest["review_id"]:
                    raise StoreError("The judgment changed; refresh before replacing it.", 409)
                event["supersedes"] = latest["review_id"]
            conn.execute("INSERT INTO reviews VALUES(?,?,?,?)",
                         (event["review_id"], wid, event["created_at"], _json(event)))
        return event

    @staticmethod
    def _latest_review(conn, wid, event):
        keys = ("kind", "run_id", "cue_id", "other_run_id", "other_cue_id")
        condition = " AND ".join(f"json_extract(payload,'$.{key}') IS ?" for key in keys)
        row = conn.execute("SELECT payload FROM reviews WHERE work_id=? AND " + condition +
                           " ORDER BY rowid DESC LIMIT 1", (wid, *(event.get(key) for key in keys))).fetchone()
        return json.loads(row[0]) if row else None

    def accept_run(self, payload):
        _object(payload, ("work_id", "run_id", "review_id", "expected_artifact_sha256", "confirm"),
                ("work_id", "run_id", "review_id", "expected_artifact_sha256", "confirm"))
        if payload["confirm"] is not True:
            raise StoreError("Explicit confirmation is required to record acceptance.")
        wid = work_id(payload["work_id"])
        with self._connection(write=True) as conn:
            run = self._run(conn, wid, payload["run_id"])
            if run["status"] != "completed" or run["artifact_sha256"] != _hash(payload["expected_artifact_sha256"]):
                raise StoreError("Acceptance must identify the exact completed candidate digest.", 409)
            review = conn.execute("SELECT payload FROM reviews WHERE id=? AND work_id=?",
                                  (_id(payload["review_id"]), wid)).fetchone()
            if review is None:
                raise StoreError("A saved human review is required before acceptance.")
            review = json.loads(review[0])
            if "cue_id" in review:
                raise StoreError("A cue judgment does not establish acceptance of the entire run.")
            approved = ((review["kind"] == "assessment" and review["verdict"] == "correct" and review["run_id"] == run["id"])
                        or (review["kind"] == "comparison" and
                            ((review["verdict"] == "prefer_a" and review["run_id"] == run["id"])
                             or (review["verdict"] == "prefer_b" and review["other_run_id"] == run["id"])
                             or (review["verdict"] == "both_acceptable" and run["id"] in (review["run_id"], review["other_run_id"])))))
            if not approved:
                raise StoreError("The review does not accept this run.")
            latest = self._latest_review(conn, wid, review)
            if latest is None or latest["review_id"] != review["review_id"]:
                raise StoreError("Use the latest human judgment for these candidates.", 409)
            superseded = conn.execute("SELECT 1 FROM reviews WHERE work_id=? AND json_extract(payload,'$.supersedes')=? LIMIT 1",
                                      (wid, review["review_id"])).fetchone()
            if superseded:
                raise StoreError("This review was superseded; use the current human judgment.", 409)
            receipt = {"acceptance_id": uuid4().hex, "work_id": wid, "run_id": run["id"],
                       "review_id": review["review_id"], "artifact_sha256": run["artifact_sha256"],
                       "created_at": _now(), "reviewer": "owner", "effect": "receipt_only",
                       "canonical_changed": False}
            conn.execute("INSERT INTO acceptances VALUES(?,?,?,?)",
                         (receipt["acceptance_id"], wid, receipt["created_at"], _json(receipt)))
        return receipt

    def history(self, wid, kind="reviews", offset=0, limit=100):
        wid = work_id(wid)
        if kind not in ("reviews", "acceptances"):
            raise StoreError("Unknown history type.")
        _integer(offset, "offset", high=1_000_000)
        _integer(limit, "limit", 1, MAX_PAGE)
        with self._connection() as conn:
            rows = [] if conn is None else conn.execute(
                f"SELECT payload FROM {kind} WHERE work_id=? ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?",
                (wid, limit + 1, offset)).fetchall()
            return {"events": [json.loads(row[0]) for row in rows[:limit]], "offset": offset,
                    "next_offset": offset + limit if len(rows) > limit else None}

    def status(self, wid):
        wid = work_id(wid)
        with self._connection() as conn:
            counts = {"completed": 0, "failed": 0, "reviews": 0, "acceptances": 0}
            if conn is not None:
                for row in conn.execute("SELECT status,count(*) FROM runs WHERE work_id=? GROUP BY status", (wid,)):
                    counts[row[0]] = row[1]
                for table in ("reviews", "acceptances"):
                    counts[table] = conn.execute(f"SELECT count(*) FROM {table} WHERE work_id=?", (wid,)).fetchone()[0]
            return {"schema_version": 1, "work_id": wid, "counts": counts,
                    "validation": "structure_only", "canonical_changed": False}


def dispatch(store, request):
    """Bounded route bridge: JSON stdin only, never a command assembled from user text."""
    _object(request, ("action", "payload"), ("action", "payload"))
    action, payload = request["action"], request["payload"]
    _string(action, "action", 32)
    if action in ("create_run", "add_review", "accept_run"):
        return getattr(store, action)(payload)
    fields = {"list_runs": ("work_id", "role", "offset", "limit"),
              "get_run": ("work_id", "run_id"), "get_cues": ("work_id", "run_id", "offset", "limit"),
              "get_cue": ("work_id", "run_id", "cue_id"),
              "get_text": ("work_id", "run_id", "offset", "limit"),
              "history": ("work_id", "kind", "offset", "limit"), "status": ("work_id",)}
    if action not in fields:
        raise StoreError("Unknown comparison action.")
    required = ("work_id", "run_id", "cue_id") if action == "get_cue" else (("work_id", "run_id") if action.startswith("get_") else ("work_id",))
    _object(payload, fields[action], required)
    args = dict(payload)
    args["wid"] = args.pop("work_id")
    return getattr(store, action)(**args)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", required=True)
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
        if len(raw) > MAX_REQUEST_BYTES:
            raise StoreError("Request exceeds 16 MiB.", 413)
        try:
            def unique_keys(pairs):
                value = {}
                for key, item in pairs:
                    if key in value:
                        raise ValueError("duplicate key")
                    value[key] = item
                return value
            request = json.loads(raw, object_pairs_hook=unique_keys)
        except (ValueError, UnicodeError, RecursionError):
            raise StoreError("Request must be UTF-8 JSON.") from None
        result = dispatch(OutputStore(args.data_root), request)
        print(_json({"ok": True, "status": 200, "result": result}))
        return 0
    except StoreError as exc:
        print(_json({"ok": False, "status": exc.status, "error": str(exc)}))
        return 1
    except (OSError, sqlite3.DatabaseError):
        print(_json({"ok": False, "status": 503, "error": "Comparison storage is unavailable."}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
