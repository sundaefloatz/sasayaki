"""Stdlib-only ASR receipts for local workers; no catalog, store or model imports.

Raw seconds and the original worker receipt are retained. Spooling never changes
served subtitles, reviews, or acceptance. The explicit outbox is owner-controlled.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
from datetime import datetime, timezone
from uuid import uuid4

VERSION = 1
MAX_BYTES = 16 * 1024 * 1024
MAX_ENVELOPE_BYTES = 40 * 1024 * 1024
MAX_CUES = 100_000
MAX_SECONDS = 2_678_400
_ID = re.compile(r"^[a-f0-9]{32}$")
_HASH = re.compile(r"^[a-f0-9]{64}$")
_LABEL = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_CUE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,96}$")
_PRIVATE = {"owner_private", "family_private", "private_tier"}
_FORBIDDEN = {"api_key", "apikey", "access_token", "auth_token", "authorization",
              "password", "secret", "cookie", "cookies", "token", "credentials",
              "hotwords", "initial_prompt", "prompt", "messages"}


class CandidateReceiptError(ValueError):
    """The code contains no source text, addresses or private filesystem paths."""
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def encoded(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise CandidateReceiptError("INVALID_JSON") from None


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def _object(value, fields, required=None):
    if (not isinstance(value, dict) or set(value) - set(fields)
            or not set(fields if required is None else required) <= set(value)):
        raise CandidateReceiptError("INVALID_FIELDS")
    return value


def _text(value, maximum=256, *, empty=False):
    if (not isinstance(value, str) or len(value) > maximum or "\0" in value
            or (not empty and not value.strip())):
        raise CandidateReceiptError("INVALID_TEXT")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise CandidateReceiptError("INVALID_TEXT") from None
    return value


def _hash(value):
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise CandidateReceiptError("INVALID_DIGEST")
    return value


def endpoint_label(value):
    if value is not None and (not isinstance(value, str) or not _LABEL.fullmatch(value)):
        raise CandidateReceiptError("INVALID_ENDPOINT_LABEL")
    return value


def checked_path(value, *, missing=False, file=False):
    """Reject links/reparse points and deny-listed ancestors before filesystem I/O.

    This is not a defense against a privileged process replacing directories while
    we use them. Inbox/outbox/data directories must be controlled by their owner.
    """
    try:
        path = Path(value)
        if not path.is_absolute() or ".." in path.parts:
            raise CandidateReceiptError("ABSOLUTE_PATH_REQUIRED")
        for current in (*reversed(path.parents), path):
            if current.name.casefold() in _PRIVATE:
                raise CandidateReceiptError("PRIVATE_PATH_DENIED")
            try:
                info = current.lstat()
            except FileNotFoundError:
                if missing:
                    continue
                raise CandidateReceiptError("PATH_MISSING") from None
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise CandidateReceiptError("LINKED_PATH_DENIED")
            if current != path or not file:
                if not stat.S_ISDIR(info.st_mode):
                    raise CandidateReceiptError("DIRECTORY_REQUIRED")
            elif not stat.S_ISREG(info.st_mode):
                raise CandidateReceiptError("REGULAR_FILE_REQUIRED")
        return path
    except (TypeError, OSError, ValueError) as error:
        if isinstance(error, CandidateReceiptError):
            raise
        raise CandidateReceiptError("PATH_UNAVAILABLE") from None


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def file_signature(path):
    path = checked_path(path, file=True)
    try:
        return _signature(path.stat())
    except OSError:
        raise CandidateReceiptError("INPUT_UNAVAILABLE") from None


def hash_audio(path, expected_signature=None):
    path = checked_path(path, file=True)
    before = file_signature(path)
    if expected_signature is not None and tuple(expected_signature) != before:
        raise CandidateReceiptError("INPUT_CHANGED")
    try:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as stream:
            opened = _signature(os.fstat(stream.fileno()))
            # Windows stat/fstat can expose different ctime values for the same
            # untouched file. Compare identity/size/mtime across APIs; still check
            # full ctime-bearing signatures before/after within each API.
            if opened[:4] != before[:4]:
                raise CandidateReceiptError("INPUT_CHANGED")
            result = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                result.update(chunk)
            if _signature(os.fstat(stream.fileno())) != opened:
                raise CandidateReceiptError("INPUT_CHANGED")
        if file_signature(path) != before:
            raise CandidateReceiptError("INPUT_CHANGED")
        return result.hexdigest()
    except OSError:
        raise CandidateReceiptError("INPUT_UNAVAILABLE") from None


def catalog_work_id(input_path, root):
    path = checked_path(input_path, file=True)
    root = checked_path(root)
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise CandidateReceiptError("INPUT_OUTSIDE_LIBRARY") from None
    return normalize_work_id(relative.as_posix())


def normalize_work_id(value):
    value = _text(value, 2048).replace("\\", "/")
    if any(p in ("", ".", "..") or ":" in p or p.casefold() in _PRIVATE
           for p in value.split("/")):
        raise CandidateReceiptError("INVALID_WORK_ID")
    return value


def _details(value, depth=0):
    if depth > 3:
        raise CandidateReceiptError("DETAILS_TOO_DEEP")
    if isinstance(value, dict):
        if len(value) > 35:
            raise CandidateReceiptError("TOO_MANY_DETAILS")
        for key, item in value.items():
            _text(key, 64)
            if key.casefold().replace("-", "_") in _FORBIDDEN:
                raise CandidateReceiptError("PRIVATE_PARAMETER_DENIED")
            _details(item, depth + 1)
    elif isinstance(value, list):
        if len(value) > 100:
            raise CandidateReceiptError("DETAIL_LIST_TOO_LONG")
        for item in value:
            _details(item, depth + 1)
    elif isinstance(value, str):
        _text(value, 1024, empty=True)
        if re.search(r"(?i)(?:https?://|bearer\s+|-----BEGIN .*PRIVATE KEY)", value):
            raise CandidateReceiptError("PRIVATE_PARAMETER_DENIED")
    elif value is not None and type(value) not in (bool, int, float):
        raise CandidateReceiptError("INVALID_DETAIL")
    elif type(value) in (int, float) and (not math.isfinite(value) or abs(value) > 10**18):
        raise CandidateReceiptError("INVALID_DETAIL")


def normalized_cues(cues, *, allow_empty=False):
    if type(allow_empty) is not bool:
        raise CandidateReceiptError("INVALID_EMPTY_OPTION")
    if not isinstance(cues, list) or not (0 if allow_empty else 1) <= len(cues) <= MAX_CUES:
        raise CandidateReceiptError("INVALID_CUE_COUNT")
    result, seen = [], set()
    for ordinal, cue in enumerate(cues, 1):
        if not isinstance(cue, dict) or not {"start", "end", "text"} <= set(cue):
            raise CandidateReceiptError("INVALID_CUE")
        start, end = cue["start"], cue["end"]
        if (type(start) not in (int, float) or type(end) not in (int, float)
                or not math.isfinite(start) or not math.isfinite(end)
                or not 0 <= start < end <= MAX_SECONDS):
            raise CandidateReceiptError("INVALID_TIMING")
        if round(end * 1000) <= round(start * 1000):
            raise CandidateReceiptError("TIMING_BELOW_STORE_PRECISION")
        cue_id = cue.get("cue_id", cue.get("id", str(ordinal)))
        if type(cue_id) is int:
            cue_id = str(cue_id)
        if (not isinstance(cue_id, str) or not _CUE_ID.fullmatch(cue_id)
                or cue_id in seen):
            raise CandidateReceiptError("INVALID_CUE_ID")
        seen.add(cue_id)
        result.append({"cue_id": cue_id, "start": start, "end": end,
                       "text": _text(cue["text"], 8192)})
    return result


def validate_receipt(receipt):
    _object(receipt, ("version", "receipt_id", "task", "created_at", "engine", "parameters",
                      "prompt_sha256", "audio_sha256", "language", "cues"))
    if type(receipt["version"]) is not int or receipt["version"] != VERSION or receipt["task"] != "transcription":
        raise CandidateReceiptError("UNSUPPORTED_RECEIPT")
    if not isinstance(receipt["receipt_id"], str) or not _ID.fullmatch(receipt["receipt_id"]):
        raise CandidateReceiptError("INVALID_RECEIPT_ID")
    timestamp = _text(receipt["created_at"], 40)
    try:
        parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset().total_seconds() != 0:
            raise ValueError()
    except (ValueError, AttributeError):
        raise CandidateReceiptError("INVALID_TIMESTAMP") from None
    engine = _object(receipt["engine"], ("model_id", "runtime", "revision", "endpoint_id"),
                     ("model_id", "runtime", "revision"))
    for key in ("model_id", "runtime", "revision"):
        _text(engine[key])
    if engine["runtime"] != "faster-whisper":
        raise CandidateReceiptError("UNSUPPORTED_RUNTIME")
    if "endpoint_id" in engine:
        endpoint_label(engine["endpoint_id"])
        if engine["endpoint_id"] is None:
            raise CandidateReceiptError("INVALID_ENDPOINT_LABEL")
    params = _object(receipt["parameters"], ("device", "compute_type", "details"))
    _text(params["device"], 128)
    _text(params["compute_type"], 128)
    if not isinstance(params["details"], dict):
        raise CandidateReceiptError("INVALID_DETAILS")
    _details(params["details"])
    if len(encoded(params)) > 12_288:
        raise CandidateReceiptError("DETAILS_TOO_LARGE")
    if receipt["prompt_sha256"] is not None:
        _hash(receipt["prompt_sha256"])
    _hash(receipt["audio_sha256"])
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", _text(receipt["language"], 32)):
        raise CandidateReceiptError("INVALID_LANGUAGE")
    cues = normalized_cues(receipt["cues"], allow_empty=True)
    if not cues:
        duration = params["details"].get("decoded_duration")
        if (params["details"].get("decode_completed") is not True
                or type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0):
            raise CandidateReceiptError("EMPTY_DECODE_NOT_CONFIRMED")
    if any(set(cue) != {"cue_id", "start", "end", "text"} for cue in receipt["cues"]):
        raise CandidateReceiptError("INVALID_RECEIPT_CUE_FIELDS")
    if cues != receipt["cues"]:
        raise CandidateReceiptError("NONCANONICAL_CUES")
    if len(encoded(receipt)) > MAX_BYTES:
        raise CandidateReceiptError("RECEIPT_TOO_LARGE")
    return receipt


def build_asr_receipt(cues, *, audio_sha256, model_id, device, compute_type, details,
                      language, endpoint_id=None, model_revision="unknown", allow_empty=False,
                      receipt_id=None):
    endpoint_label(endpoint_id)
    engine = {"model_id": model_id, "runtime": "faster-whisper", "revision": model_revision}
    if endpoint_id is not None:
        engine["endpoint_id"] = endpoint_id
    receipt = {"version": VERSION, "receipt_id": uuid4().hex if receipt_id is None else receipt_id, "task": "transcription",
               "created_at": datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z"),
               "engine": engine, "parameters": {"device": device, "compute_type": compute_type, "details": details},
               "prompt_sha256": details.get("prompt_sha256") if isinstance(details, dict) else None,
               "audio_sha256": audio_sha256, "language": language, "cues": normalized_cues(cues, allow_empty=allow_empty)}
    validate_receipt(receipt)
    return json.loads(encoded(receipt))  # Detach mutable options/cue inputs from the receipt.


def candidate_payload(receipt, *, work_id, endpoint_id=None):
    validate_receipt(receipt)
    # An empty chunk can prove decode completion to a coordinator. It cannot
    # become a completed full-work transcription in the comparison store.
    if not receipt["cues"]:
        raise CandidateReceiptError("EMPTY_ASR_CANDIDATE_UNSUPPORTED")
    endpoint_label(endpoint_id)
    engine = dict(receipt["engine"])
    if endpoint_id is not None:
        engine["endpoint_id"] = endpoint_id
    cues = []
    for cue in receipt["cues"]:
        start, end = round(cue["start"] * 1000), round(cue["end"] * 1000)
        if end <= start:
            raise CandidateReceiptError("TIMING_BELOW_STORE_PRECISION")
        cues.append({"cue_id": cue["cue_id"], "start_ms": start, "end_ms": end, "text": cue["text"]})
    payload = {"run_id": receipt["receipt_id"], "work_id": normalize_work_id(work_id),
               "role": "transcription", "engine": engine,
               "parameters": {**receipt["parameters"], "adapter": "asr_candidate_receipts",
                              "adapter_version": VERSION, "runtime_claim_source": "worker_reported",
                              "receipt_sha256": digest(receipt), "timing_conversion": "round_seconds_to_ms"},
               "prompt_sha256": receipt["prompt_sha256"],
               "inputs": [{"kind": "audio", "sha256": receipt["audio_sha256"]}],
               "evidence_kind": "acoustic_transcription", "language": receipt["language"],
               "status": "completed", "output": {"cues": cues, "text": ""}}
    if len(encoded(payload)) > MAX_BYTES:
        raise CandidateReceiptError("PAYLOAD_TOO_LARGE")
    return payload


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise CandidateReceiptError("DUPLICATE_JSON_KEY")
        result[key] = value
    return result


def _recover_staging_link(path):
    """Recover only our own exact interrupted link-publication state.

    Never remove an arbitrary hard link. Both names must be in the same checked
    directory and share an inode, with exactly two links in total.
    """
    info = path.stat()
    if info.st_nlink == 1:
        return
    if info.st_nlink != 2 or not re.fullmatch(r"[a-f0-9]{32}\.(?:candidate|ack)\.json", path.name):
        raise CandidateReceiptError("INVALID_RECEIPT_FILE")
    pattern = re.compile(r"\." + re.escape(path.name) + r"\.[a-f0-9]{32}\.tmp")
    matches = []
    for temporary in path.parent.glob("." + path.name + ".*.tmp"):
        if not pattern.fullmatch(temporary.name):
            continue
        checked_path(temporary, file=True)
        candidate = temporary.stat()
        if (candidate.st_dev, candidate.st_ino) == (info.st_dev, info.st_ino):
            matches.append(temporary)
            if len(matches) > 1:
                break
    if len(matches) != 1:
        # A simultaneous publisher may just have removed its own staging name.
        if path.stat().st_nlink == 1:
            return
        raise CandidateReceiptError("INVALID_RECEIPT_FILE")
    temporary = matches[0]
    try:
        checked_path(temporary, file=True)
        current, candidate = path.stat(), temporary.stat()
        if (_signature(current) != _signature(candidate) or current.st_nlink != 2
                or (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)):
            raise CandidateReceiptError("INVALID_RECEIPT_FILE")
        temporary.unlink()
    except FileNotFoundError:
        pass
    if path.stat().st_nlink != 1:
        raise CandidateReceiptError("INVALID_RECEIPT_FILE")
    if os.name != "nt":
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


def read_json(path, maximum=MAX_ENVELOPE_BYTES):
    path = checked_path(path, file=True)
    try:
        _recover_staging_link(path)
        if path.stat().st_nlink != 1 or path.stat().st_size > maximum:
            raise CandidateReceiptError("INVALID_RECEIPT_FILE")
        before = file_signature(path)
        with path.open("rb") as stream:
            raw = stream.read(maximum + 1)
        if len(raw) > maximum or file_signature(path) != before:
            raise CandidateReceiptError("RECEIPT_FILE_CHANGED")
        return json.loads(raw, object_pairs_hook=_unique_pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(CandidateReceiptError("INVALID_JSON")))
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        raise CandidateReceiptError("INVALID_RECEIPT_FILE") from None


def immutable_json(path, value):
    """Publish a complete fsynced file without ever replacing an existing receipt.

    Same-directory hard-link publication is atomic on supported local filesystems.
    Filesystems without this operation fail closed; there is no partial-file fallback.
    """
    path = checked_path(path, missing=True, file=True)
    raw = encoded(value)
    if len(raw) > MAX_ENVELOPE_BYTES:
        raise CandidateReceiptError("ENVELOPE_TOO_LARGE")
    temporary = path.parent / ("." + path.name + "." + uuid4().hex + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        checked_path(path.parent)
        if path.exists():
            if encoded(read_json(path)) != raw:
                raise CandidateReceiptError("IMMUTABLE_FILE_CONFLICT")
            return path
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            if encoded(read_json(path)) != raw:
                raise CandidateReceiptError("IMMUTABLE_FILE_CONFLICT")
        temporary.unlink(missing_ok=True)
        if os.name != "nt":
            directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        if encoded(read_json(path)) != raw:
            raise CandidateReceiptError("PUBLISH_READBACK_FAILED")
        return path
    except OSError:
        raise CandidateReceiptError("OUTBOX_UNAVAILABLE") from None
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def spool_asr_receipt(receipt, *, work_id, outbox, endpoint_id=None):
    payload = candidate_payload(receipt, work_id=work_id, endpoint_id=endpoint_id)
    outbox = checked_path(outbox, missing=True)
    envelope = {"version": VERSION, "receipt": receipt, "receipt_sha256": digest(receipt),
                "payload": payload, "payload_sha256": digest(payload)}
    return immutable_json(outbox / (receipt["receipt_id"] + ".candidate.json"), envelope)


def validate_envelope(envelope):
    _object(envelope, ("version", "receipt", "receipt_sha256", "payload", "payload_sha256"))
    if type(envelope["version"]) is not int or envelope["version"] != VERSION:
        raise CandidateReceiptError("UNSUPPORTED_ENVELOPE")
    receipt = validate_receipt(envelope["receipt"])
    payload = envelope["payload"]
    if not isinstance(payload, dict) or not isinstance(payload.get("engine"), dict):
        raise CandidateReceiptError("INVALID_PAYLOAD")
    expected = candidate_payload(receipt, work_id=payload.get("work_id"),
                                 endpoint_id=payload["engine"].get("endpoint_id"))
    if (encoded(payload) != encoded(expected) or digest(receipt) != envelope["receipt_sha256"]
            or digest(payload) != envelope["payload_sha256"]):
        raise CandidateReceiptError("ENVELOPE_BINDING_MISMATCH")
    return envelope


def spool_remote_asr_response(response, *, audio_sha256, work_id, outbox, endpoint_id=None):
    _hash(audio_sha256)
    if not isinstance(response, dict) or response.get("candidate_status") != "available":
        raise CandidateReceiptError("REMOTE_RECEIPT_UNAVAILABLE")
    receipt = validate_receipt(response.get("candidate_receipt"))
    if receipt["audio_sha256"] != audio_sha256:
        raise CandidateReceiptError("REMOTE_AUDIO_MISMATCH")
    if normalized_cues(response.get("cues")) != receipt["cues"]:
        raise CandidateReceiptError("REMOTE_CUES_MISMATCH")
    return spool_asr_receipt(receipt, work_id=work_id, outbox=outbox, endpoint_id=endpoint_id)
