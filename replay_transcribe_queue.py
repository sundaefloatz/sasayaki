"""Owner-selected, one-row ASR queue replay. Import performs no runtime/catalog IO.

The original JSONL is never rewritten. An immutable intent and private worker
receipt precede canonical subtitle publication; an acknowledgement is the proof
of completion. A lost request is retried only by explicit owner instruction.
"""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
from uuid import uuid4

from ai_candidate_receipts import (CandidateReceiptError, catalog_work_id, checked_path,
    digest, encoded, file_signature, hash_audio, normalized_cues,
    read_json, spool_asr_receipt, validate_envelope)
from cluster_candidate_job import (ClusterJobError, atomic_json, canonical_lock_path,
                                   file_lock, file_snapshot)
from local_asr_transport import LocalASRError, transcription_url

MAX_QUEUE_BYTES = 32 * 1024 * 1024
MAX_ROWS = 10_000
MAX_SOURCE_BYTES = 256 * 1024 * 1024
WORKER_TIMEOUT = 1200
MAX_ATTEMPTS = 32
MAX_INITIAL_STAGING_FILES = 16
MAX_INITIAL_STAGING_FILE_BYTES = 128 * 1024
MAX_INITIAL_STAGING_BYTES = 1024 * 1024
_HASH = re.compile(r"^[a-f0-9]{64}$")
_ID = re.compile(r"^[a-f0-9]{32}$")
_INITIAL_STAGING = re.compile(r"^\.checkpoint-[a-z0-9_]{8}$")


class QueueReplayError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def fail(code):
    raise QueueReplayError(code)


def immutable_json(path, value):
    """Metadata publication under this job's lock, without hard-link crash windows."""
    path = checked_path(path, missing=True, file=True)
    if path.exists():
        if encoded(read_json(path)) != encoded(value):
            fail("IMMUTABLE_METADATA_CONFLICT")
        return path
    atomic_json(path, value)
    if encoded(read_json(path)) != encoded(value):
        fail("METADATA_READBACK_FAILED")
    return path


def _sync_directory(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def runtime_paths():
    import paths
    return paths


def transcribe_remote(*args, **kwargs):
    from autopilot import _transcribe_remote
    # Legacy progress includes filenames. The replay command emits only safe JSON.
    with open(os.devnull, "w", encoding="utf-8") as sink, redirect_stdout(sink):
        return _transcribe_remote(*args, **kwargs)


def write_srt_atomic(cues, destination):
    from fw_transcribe import write_srt_atomic as write
    write(cues, destination)


def code_hashes():
    names = ("replay_transcribe_queue.py", "autopilot.py", "fw_transcribe.py", "paths.py",
             "ai_candidate_receipts.py", "cluster_candidate_job.py", "local_asr_transport.py")
    return {name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
            for name in names}


def identity(path):
    return os.path.normcase(os.path.abspath(path))


def _pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            fail("DUPLICATE_JSON_KEY")
        obj[key] = value
    return obj


def _queue_rows(queue_path):
    path = checked_path(Path(queue_path).absolute(), file=True)
    before = file_signature(path)
    if before[2] > MAX_QUEUE_BYTES:
        fail("QUEUE_TOO_LARGE")
    with path.open("rb") as stream:
        raw = stream.read(MAX_QUEUE_BYTES + 1)
    if len(raw) > MAX_QUEUE_BYTES or file_signature(path) != before:
        fail("QUEUE_CHANGED_OR_TOO_LARGE")
    if raw and not raw.endswith(b"\n"):
        fail("QUEUE_INCOMPLETE_TAIL")
    lines = raw.splitlines(keepends=True)
    if len(lines) > MAX_ROWS:
        fail("QUEUE_TOO_MANY_ROWS")
    result = []
    for number, row_bytes in enumerate(lines, 1):
        # Only LF-delimited records are accepted; bytes.splitlines also sees CR.
        if not row_bytes.endswith(b"\n"):
            fail("INVALID_QUEUE_LINE")
        try:
            row = json.loads(row_bytes.decode("utf-8"), object_pairs_hook=_pairs,
                parse_constant=lambda _: fail("INVALID_QUEUE_JSON"))
        except (ValueError, UnicodeError, RecursionError) as exc:
            if isinstance(exc, QueueReplayError):
                raise
            fail("INVALID_QUEUE_JSON")
        fields = {"audio", "out", "queued", "candidate_outbox", "catalog_root"}
        if (not isinstance(row, dict) or set(row) - fields or not {"audio", "out"} <= set(row)
                or ("candidate_outbox" in row) != ("catalog_root" in row)):
            fail("INVALID_QUEUE_FIELDS")
        for key in ("audio", "out", "candidate_outbox", "catalog_root"):
            if key in row and (not isinstance(row[key], str) or not row[key].strip()
                    or len(row[key]) > 8192 or any(ord(c) < 32 for c in row[key])):
                fail("INVALID_QUEUE_PATH")
        if "queued" in row and (type(row["queued"]) is not int or row["queued"] < 0):
            fail("INVALID_QUEUE_TIMESTAMP")
        row_id = hashlib.sha256(identity(path).encode("utf-8") + b"\0"
                    + str(number).encode("ascii") + b"\0" + row_bytes).hexdigest()
        result.append({"row_id": row_id, "line_number": number,
                       "capture_required": "candidate_outbox" in row,
                       "row": row, "raw": row_bytes, "queue": identity(path)})
    return result


def inspect_queue(queue_path):
    try:
        return [{key: row[key] for key in ("row_id", "line_number", "capture_required")}
                for row in _queue_rows(queue_path)]
    except QueueReplayError:
        raise
    except (CandidateReceiptError, OSError, TypeError, ValueError):
        fail("QUEUE_UNAVAILABLE")


def _immutable_bytes(path, raw, *, verify_only=False):
    """Under-job-lock atomic files for raw input and owner-run helpers."""
    path = checked_path(path, missing=True, file=True)
    if path.exists():
        if path.stat().st_size != len(raw) or path.read_bytes() != raw:
            fail("OWNED_FILE_CONFLICT")
        return
    if verify_only:
        fail("OWNED_FILE_MISSING")
    temporary = path.parent / (".replay-" + uuid4().hex + ".tmp")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        # The caller holds the exact job lock. Existing destinations were checked
        # above; unlike hard-link publication this leaves no extra live alias.
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    _sync_directory(path.parent)


def _resume_files(directory, arguments, *, verify_only=False):
    if verify_only:
        if read_json(directory / "resume-args.json") != arguments:
            fail("RESUME_ARGUMENTS_CHANGED")
    else:
        immutable_json(directory / "resume-args.json", arguments)
    helper = ("# Owner-run entry point. No shell evaluation.\nimport argparse, json, sys\n"
              "from pathlib import Path\n" + "sys.path.insert(0, " + repr(str(Path(__file__).resolve().parent)) + ")\n"
              "from replay_transcribe_queue import replay_row\n"
              "parser = argparse.ArgumentParser()\n"
              "parser.add_argument('--retry-uncertain', action='store_true')\n"
              "options = parser.parse_args()\n"
              "arguments = json.loads(Path(__file__).with_name('resume-args.json').read_text(encoding='utf-8'))\n"
              "if options.retry_uncertain: arguments['retry_uncertain'] = True\n"
              "print(json.dumps(replay_row(**arguments), ensure_ascii=False))\n")
    note = ("# One-row transcription replay\n#AI_written\n\n"
            "Goal: finish the one selected queue row with a verified worker receipt and canonical subtitles.\n\n"
            "From this directory, use the same Python environment as the initial command:\n"
            "```text\npython resume.py\n```\nMonitor the checkpoint:\n"
            "```text\npython -m json.tool state.json\n```\n"
            "Only after deciding to repeat an unconfirmed request:\n"
            "```text\npython resume.py --retry-uncertain\n```\n\n"
            "Fixed source, worker, model, queue row and output paths are in resume-args.json and intent.json. "
            "Attempt receipts stay in attempts/. Capture rows also publish to the original row's outbox. "
            "The source queue is never edited. Completion requires ack.json, a verified private receipt, "
            "any required external candidate and canonical subtitle readback. Completed replays only verify; "
            "they never rewrite subtitles. A retry may repeat work still running remotely.\n")
    _immutable_bytes(directory / "resume.py", helper.encode("utf-8"), verify_only=verify_only)
    _immutable_bytes(directory / "RESUME.md", note.encode("utf-8"), verify_only=verify_only)


def _source_snapshot(source):
    signature = file_signature(source)
    if not 0 < signature[2] <= MAX_SOURCE_BYTES:
        fail("SOURCE_SIZE_UNSUPPORTED")
    return {"signature": list(signature), "sha256": hash_audio(source, expected_signature=signature)}


def _verify_source(source, intent):
    if _source_snapshot(source) != intent["source_snapshot"]:
        fail("SOURCE_CHANGED")


def _save(directory, state):
    atomic_json(directory / "state.json", state)


def _check_initial_directory(directory):
    """Ignore bounded abandoned atomic intent temps; never adopt or delete them.

    Before intent exists no request can have started. A kill can leave an empty
    or partial tempfile, so its reserved name/type/size are checked, not its JSON.
    All later job artifacts and all unknown entries still fail closed.
    """
    count = total = 0
    for path in directory.iterdir():
        if path.name == "job.lock":
            continue
        if not _INITIAL_STAGING.fullmatch(path.name):
            fail("UNOWNED_JOB_DIRECTORY")
        count += 1
        if count > MAX_INITIAL_STAGING_FILES:
            fail("INITIAL_STAGING_LIMIT_EXCEEDED")
        info = checked_path(path, file=True).stat()
        total += info.st_size
        if (info.st_nlink != 1 or info.st_size > MAX_INITIAL_STAGING_FILE_BYTES
                or total > MAX_INITIAL_STAGING_BYTES):
            fail("INITIAL_STAGING_LIMIT_EXCEEDED")


def _state(directory, intent):
    state = read_json(directory / "state.json", maximum=1024 * 1024)
    statuses = {"intent", "inflight", "receipt", "publishing", "completed"}
    if (not isinstance(state, dict) or state.get("intent_sha256") != digest(intent)
            or state.get("status") not in statuses or not isinstance(state.get("attempts"), list)
            or len(state["attempts"]) > MAX_ATTEMPTS
            or any(not isinstance(x, str) or not _ID.fullmatch(x) for x in state["attempts"])
            or len(set(state["attempts"])) != len(state["attempts"])
            or (state["attempts"] and state.get("attempt_id") != state["attempts"][-1])
            or (bool(state["attempts"]) == (state["status"] == "intent"))):
        fail("CHECKPOINT_BINDING_MISMATCH")
    fields = {"intent_sha256", "status", "attempts"}
    if state["status"] != "intent":
        fields.add("attempt_id")
    if state["status"] in {"receipt", "publishing", "completed"}:
        fields.add("receipt")
    if state["status"] in {"publishing", "completed"}:
        fields.add("publication")
    if set(state) != fields:
        fail("CHECKPOINT_BINDING_MISMATCH")
    if "receipt" in state:
        binding = state["receipt"]
        if (not isinstance(binding, dict) or set(binding) != {"file", "envelope_sha256"}
                or not isinstance(binding["envelope_sha256"], str)
                or not _HASH.fullmatch(binding["envelope_sha256"])):
            fail("CHECKPOINT_BINDING_MISMATCH")
    if "publication" in state:
        publication = state["publication"]
        if (not isinstance(publication, dict)
                or set(publication) != {"canonical_sha256", "receipt", "external"}
                or publication["receipt"] != state["receipt"]
                or not isinstance(publication["canonical_sha256"], str)
                or not _HASH.fullmatch(publication["canonical_sha256"])):
            fail("CHECKPOINT_BINDING_MISMATCH")
    return state


def _receipt(directory, state, intent):
    if not state["attempts"]:
        return None
    outbox = checked_path(directory / "attempts" / state["attempt_id"])
    candidates = []
    for entry in outbox.iterdir():
        if entry.name.endswith(".candidate.json"):
            candidates.append(entry)
            if len(candidates) > 1:
                fail("AMBIGUOUS_ATTEMPT_RECEIPTS")
    if not candidates:
        if state["status"] in {"receipt", "publishing", "completed"}:
            fail("RECEIPT_MISSING")
        return None
    path = candidates[0]
    envelope = validate_envelope(read_json(path))
    receipt = envelope["receipt"]
    if (path.name != receipt["receipt_id"] + ".candidate.json"
            or receipt["audio_sha256"] != intent["source_snapshot"]["sha256"]
            or receipt["engine"]["model_id"] != intent["model_id"]
            or receipt["language"] != "ja" or receipt["task"] != "transcription"
            or envelope["payload"]["work_id"] != intent["work_id"]):
        fail("RECEIPT_INTENT_MISMATCH")
    binding = {"file": path.name, "envelope_sha256": digest(envelope)}
    if "receipt" in state and state["receipt"] != binding:
        fail("RECEIPT_CHECKPOINT_MISMATCH")
    return envelope, binding


def _srt_sha256(cues):
    from fw_transcribe import _write_srt_stream
    stream = io.StringIO()
    _write_srt_stream(cues, stream)
    return hashlib.sha256(stream.getvalue().replace("\n", os.linesep).encode("utf-8")).hexdigest()


def _external(envelope, intent, *, verify_only=False):
    if intent["candidate_outbox"] is None:
        return None
    path = Path(intent["candidate_outbox"]) / (envelope["receipt"]["receipt_id"] + ".candidate.json")
    if not verify_only:
        spool_asr_receipt(envelope["receipt"], work_id=intent["work_id"],
                          outbox=intent["candidate_outbox"])
    actual = validate_envelope(read_json(path))
    if actual != envelope:
        fail("EXTERNAL_RECEIPT_MISMATCH")
    return {"file": path.name, "envelope_sha256": digest(actual)}


def _ack_expected(intent, state, external, output_hash):
    return {"version": 1, "row_id": intent["row_id"], "intent_sha256": digest(intent),
            "attempt_id": state["attempt_id"], "receipt": state["receipt"],
            "external": external, "canonical_sha256": output_hash}


def _publish(directory, intent, state, envelope, source, canonical):
    cues = envelope["receipt"]["cues"]
    output_hash = _srt_sha256(cues)
    if state["status"] == "completed":
        external = _external(envelope, intent, verify_only=True)
        if read_json(directory / "ack.json") != _ack_expected(intent, state, external, output_hash):
            fail("ACK_BINDING_MISMATCH")
        if file_snapshot(canonical).get("sha256") != output_hash:
            fail("COMPLETED_CANONICAL_CHANGED")
        return False
    external = _external(envelope, intent)
    publication = {"canonical_sha256": output_hash, "receipt": state["receipt"], "external": external}
    if state.get("publication") not in (None, publication):
        fail("PUBLICATION_BINDING_MISMATCH")
    recovering = state["status"] == "publishing"
    # The existing canonical baseline is still authoritative after candidate spool.
    canonical.parent.mkdir(parents=True, exist_ok=True)
    checked_path(canonical.parent)
    changed = False
    with file_lock(canonical_lock_path(canonical)):
        _verify_source(source, intent)
        current = file_snapshot(canonical)
        if recovering and current.get("sha256") == output_hash:
            pass  # Crash after atomic replacement: readback is enough; no rewrite.
        elif current != intent["canonical_baseline"]:
            fail("CANONICAL_CONFLICT")
        else:
            state.update(status="publishing", publication=publication)
            _save(directory, state)
            write_srt_atomic(cues, canonical)
            changed = True
        if file_snapshot(canonical).get("sha256") != output_hash:
            fail("CANONICAL_READBACK_FAILED")
        _verify_source(source, intent)
        _sync_directory(canonical.parent)
        immutable_json(directory / "ack.json", _ack_expected(intent, state, external, output_hash))
        state.update(status="completed", publication=publication)
        _save(directory, state)
    return changed


def replay_row(*, queue_path, row_id, root, worker_url, model_id, resume=False,
               retry_uncertain=False, replace_existing=False):
    try:
        return _replay_row(queue_path=queue_path, row_id=row_id, root=root,
            worker_url=worker_url, model_id=model_id, resume=resume,
            retry_uncertain=retry_uncertain, replace_existing=replace_existing)
    except QueueReplayError:
        raise
    except ClusterJobError:
        fail("REPLAY_BUSY")
    except LocalASRError:
        fail("LOCAL_WORKER_REQUIRED")
    except CandidateReceiptError as exc:
        raise QueueReplayError(exc.code) from None
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        fail("REPLAY_VALIDATION_FAILED")


def _replay_row(*, queue_path, row_id, root, worker_url, model_id, resume,
                retry_uncertain, replace_existing):
    if (not isinstance(row_id, str) or not _HASH.fullmatch(row_id)
            or any(type(flag) is not bool for flag in (resume, retry_uncertain, replace_existing))
            or (retry_uncertain and not resume)):
        fail("INVALID_REPLAY_OPTIONS")
    if (not isinstance(model_id, str) or not model_id.strip() or len(model_id) > 512
            or any(ord(c) < 32 or ord(c) == 127 for c in model_id)):
        fail("MODEL_ID_REQUIRED")
    worker = transcription_url(worker_url).removesuffix("/transcribe")
    selected = next((row for row in _queue_rows(queue_path) if row["row_id"] == row_id), None)
    if selected is None:
        fail("QUEUE_ROW_NOT_FOUND")
    row = selected["row"]
    root = checked_path(root)
    paths = runtime_paths()
    if identity(root) != identity(checked_path(paths.ROOT)):
        fail("CATALOG_ROOT_MISMATCH")
    data = checked_path(paths.DATA)
    source = checked_path(row["audio"], file=True)
    work_id = catalog_work_id(source, root)
    canonical = checked_path(paths.art(str(source), "ja.srt", make=False), missing=True, file=True)
    if identity(canonical) != identity(checked_path(row["out"], missing=True, file=True)):
        fail("QUEUED_OUTPUT_MISMATCH")
    try:
        canonical.relative_to(data)
    except ValueError:
        fail("CANONICAL_OUTSIDE_DATA")
    external_outbox = None
    if selected["capture_required"]:
        if identity(checked_path(row["catalog_root"])) != identity(root):
            fail("QUEUED_CATALOG_ROOT_MISMATCH")
        external_outbox = str(checked_path(row["candidate_outbox"], missing=True))
    arguments = {"queue_path": selected["queue"], "row_id": row_id, "root": str(root),
                 "worker_url": worker, "model_id": model_id, "resume": True,
                 "retry_uncertain": False, "replace_existing": replace_existing}
    expected = {"version": 1, "row_id": row_id, "queue_path": selected["queue"],
                "line_number": selected["line_number"],
                "row_sha256": hashlib.sha256(selected["raw"]).hexdigest(),
                "source": str(source), "source_snapshot": _source_snapshot(source),
                "work_id": work_id, "root": str(root), "data": str(data),
                "canonical": str(canonical), "candidate_outbox": external_outbox,
                "worker_url": worker, "model_id": model_id, "language": "ja",
                "code_hashes": code_hashes(), "replace_existing": replace_existing,
                "request_timeout": WORKER_TIMEOUT}
    directory = checked_path(data / "_queue" / "replay" / row_id, missing=True)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    checked_path(directory)
    request_made = False
    with file_lock(directory / "job.lock"):
        intent_path = directory / "intent.json"
        existing = intent_path.exists()
        if existing:
            intent = read_json(intent_path)
            if not isinstance(intent, dict) or {key: value for key, value in intent.items()
                    if key != "canonical_baseline"} != expected:
                fail("INTENT_CHANGED")
        else:
            if resume:
                fail("REPLAY_INTENT_MISSING")
            _check_initial_directory(directory)
            baseline = file_snapshot(canonical)
            if baseline["exists"] and not replace_existing:
                fail("CANONICAL_ALREADY_EXISTS")
            intent = dict(expected, canonical_baseline=baseline)
            immutable_json(intent_path, intent)
        state_path = directory / "state.json"
        if not state_path.exists():
            # Intent can survive interruption before the first checkpoint; no request exists yet.
            if (directory / "attempts").exists() or (directory / "ack.json").exists():
                fail("CHECKPOINT_MISSING")
            _save(directory, {"intent_sha256": digest(intent), "status": "intent", "attempts": []})
        state = _state(directory, intent)
        if existing and not resume and state["status"] != "completed":
            fail("RESUME_REQUIRED")
        _immutable_bytes(directory / "row.raw", selected["raw"], verify_only=bool(state["attempts"]))
        _resume_files(directory, arguments, verify_only=state["status"] == "completed")
        recovered = _receipt(directory, state, intent)
        if recovered is None:
            if state["status"] == "inflight" and not retry_uncertain:
                fail("REQUEST_UNCERTAIN_RETRY_REQUIRED")
            if state["status"] not in {"intent", "inflight"}:
                fail("INVALID_CHECKPOINT_STATUS")
            if len(state["attempts"]) >= MAX_ATTEMPTS:
                fail("ATTEMPT_LIMIT_REACHED")
            if file_snapshot(canonical) != intent["canonical_baseline"]:
                fail("CANONICAL_CONFLICT")
            _verify_source(source, intent)
            attempt_id = uuid4().hex
            outbox = checked_path(directory / "attempts" / attempt_id, missing=True)
            outbox.mkdir(parents=True, mode=0o700)
            state.update(status="inflight", attempt_id=attempt_id,
                         attempts=state["attempts"] + [attempt_id])
            _save(directory, state)  # Persist uncertainty before sending the first byte.
            request_made = True
            try:
                returned = transcribe_remote(worker, str(source), candidate_outbox=str(outbox),
                    catalog_root=str(root), timeout=WORKER_TIMEOUT, heartbeat=False,
                    max_audio_bytes=MAX_SOURCE_BYTES)
            except Exception:
                # A receipt written before a caller failure is recovered only on explicit resume.
                fail("REQUEST_UNCERTAIN_RETRY_REQUIRED")
            _verify_source(source, intent)
            recovered = _receipt(directory, state, intent)
            if recovered is None:
                fail("REQUEST_RECEIPT_MISSING")
            if normalized_cues(returned) != recovered[0]["receipt"]["cues"]:
                fail("RETURNED_CUES_MISMATCH")
        envelope, binding = recovered
        _verify_source(source, intent)
        if state["status"] in {"intent", "inflight"}:
            state.update(status="receipt", receipt=binding)
            _save(directory, state)
        changed = _publish(directory, intent, state, envelope, source, canonical)
        return {"row_id": row_id, "status": "completed", "capture_required": selected["capture_required"],
                "canonical_changed": changed, "request_made": request_made}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Inspect or explicitly replay one transcription queue row.")
    sub = parser.add_subparsers(dest="action", required=True)
    inspect = sub.add_parser("inspect")
    inspect.add_argument("--queue", required=True)
    replay = sub.add_parser("replay")
    for name in ("queue", "row-id", "root", "worker-url", "model-id"):
        replay.add_argument("--" + name, required=True)
    for name in ("resume", "retry-uncertain", "replace-existing"):
        replay.add_argument("--" + name, action="store_true")
    options = parser.parse_args(argv)
    try:
        if options.action == "inspect":
            result = inspect_queue(options.queue)
        else:
            result = replay_row(queue_path=options.queue, row_id=options.row_id, root=options.root,
                worker_url=options.worker_url, model_id=options.model_id, resume=options.resume,
                retry_uncertain=options.retry_uncertain, replace_existing=options.replace_existing)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except QueueReplayError as exc:
        print(json.dumps({"error": exc.code}))
        return 2


if __name__ == "__main__":
    sys.exit(main())
