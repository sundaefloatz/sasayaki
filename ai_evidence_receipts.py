"""Immutable local evidence envelopes for finalized research and sound candidates.

No model calls, discovery, catalog access, store creation or canonical writes.
Version 2 envelopes retain normalized store payloads and optional exact raw output.
"""
from __future__ import annotations

import base64
import binascii
from datetime import datetime, timezone
import hashlib
import json
import re
from uuid import uuid4

from ai_candidate_receipts import (CandidateReceiptError, MAX_BYTES, checked_path,
                                   digest, encoded, immutable_json, read_json)

ENVELOPE_VERSION = 2
ADAPTER_VERSION = 1
MAX_RAW_BYTES = 8 * 1024 * 1024
_ID = re.compile(r"^[a-f0-9]{32}$")
_HASH = re.compile(r"^[a-f0-9]{64}$")


def _fields(value, names):
    if not isinstance(value, dict) or set(value) != set(names):
        raise CandidateReceiptError("INVALID_EVIDENCE_FIELDS")
    return value


def _canonical_payload(payload):
    # The pure store validator shares all structural rules without opening a DB.
    from ai_outputs import StoreError, validate_candidate_payload
    if not isinstance(payload, dict) or len(encoded(payload)) > MAX_BYTES:
        raise CandidateReceiptError("INVALID_EVIDENCE_PAYLOAD")
    try:
        normalized = validate_candidate_payload(payload)
    except StoreError:
        raise CandidateReceiptError("INVALID_EVIDENCE_PAYLOAD") from None
    return json.loads(encoded(normalized))


def _raw_output(value):
    if value is None:
        return None, None
    if isinstance(value, bytes):
        if len(value) > MAX_RAW_BYTES:
            raise CandidateReceiptError("RAW_OUTPUT_TOO_LARGE")
        raw = value
        descriptor = {"kind": "bytes", "encoding": "base64", "data": base64.b64encode(raw).decode("ascii")}
    elif isinstance(value, str):
        if len(value) > MAX_RAW_BYTES:
            raise CandidateReceiptError("RAW_OUTPUT_TOO_LARGE")
        try:
            raw = value.encode("utf-8")
        except UnicodeError:
            raise CandidateReceiptError("INVALID_RAW_OUTPUT") from None
        descriptor = {"kind": "text", "encoding": "utf-8", "data": value}
    else:
        raw = encoded(value)
        descriptor = {"kind": "json", "encoding": "canonical-json", "data": json.loads(raw)}
    if len(raw) > MAX_RAW_BYTES:
        raise CandidateReceiptError("RAW_OUTPUT_TOO_LARGE")
    return descriptor, hashlib.sha256(raw).hexdigest()


def _validate_raw(descriptor, expected_hash):
    if descriptor is None:
        if expected_hash is not None:
            raise CandidateReceiptError("RAW_OUTPUT_BINDING_MISMATCH")
        return
    _fields(descriptor, ("kind", "encoding", "data"))
    if not isinstance(expected_hash, str) or not _HASH.fullmatch(expected_hash):
        raise CandidateReceiptError("RAW_OUTPUT_BINDING_MISMATCH")
    kind, encoding, data = descriptor["kind"], descriptor["encoding"], descriptor["data"]
    if kind == "bytes" and encoding == "base64" and isinstance(data, str):
        if len(data) > 4 * ((MAX_RAW_BYTES + 2) // 3):
            raise CandidateReceiptError("RAW_OUTPUT_TOO_LARGE")
        try:
            value = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            raise CandidateReceiptError("INVALID_RAW_OUTPUT") from None
    elif kind == "text" and encoding == "utf-8" and isinstance(data, str):
        value = data
    elif kind == "json" and encoding == "canonical-json" and data is not None:
        # JSON strings are valid JSON raw values, distinct from raw text.
        raw = encoded(data)
        if len(raw) > MAX_RAW_BYTES:
            raise CandidateReceiptError("RAW_OUTPUT_TOO_LARGE")
        if hashlib.sha256(raw).hexdigest() != expected_hash:
            raise CandidateReceiptError("RAW_OUTPUT_BINDING_MISMATCH")
        return
    else:
        raise CandidateReceiptError("INVALID_RAW_OUTPUT")
    rebuilt, actual_hash = _raw_output(value)
    if encoded(rebuilt) != encoded(descriptor) or actual_hash != expected_hash:
        raise CandidateReceiptError("RAW_OUTPUT_BINDING_MISMATCH")


def validate_evidence_envelope(envelope):
    _fields(envelope, ("version", "receipt", "receipt_sha256", "payload", "payload_sha256"))
    if type(envelope["version"]) is not int or envelope["version"] != ENVELOPE_VERSION:
        raise CandidateReceiptError("UNSUPPORTED_EVIDENCE_ENVELOPE")
    receipt = _fields(envelope["receipt"], ("adapter", "adapter_version", "receipt_id", "created_at",
                                           "payload_sha256", "raw_output", "raw_output_sha256"))
    if (receipt["adapter"] != "ai_evidence_receipts" or type(receipt["adapter_version"]) is not int
            or receipt["adapter_version"] != ADAPTER_VERSION
            or not isinstance(receipt["receipt_id"], str) or not _ID.fullmatch(receipt["receipt_id"])):
        raise CandidateReceiptError("INVALID_EVIDENCE_ADAPTER")
    timestamp = receipt["created_at"]
    try:
        if not isinstance(timestamp, str) or len(timestamp) > 40:
            raise ValueError()
        parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset().total_seconds() != 0:
            raise ValueError()
    except (ValueError, AttributeError):
        raise CandidateReceiptError("INVALID_EVIDENCE_TIMESTAMP") from None
    payload = _canonical_payload(envelope["payload"])
    payload_hash = digest(payload)
    if (encoded(payload) != encoded(envelope["payload"])
            or payload["run_id"] != receipt["receipt_id"]
            or payload_hash != envelope["payload_sha256"] or payload_hash != receipt["payload_sha256"]
            or digest(receipt) != envelope["receipt_sha256"]):
        raise CandidateReceiptError("EVIDENCE_BINDING_MISMATCH")
    _validate_raw(receipt["raw_output"], receipt["raw_output_sha256"])
    return envelope


def _matching_existing(path, payload, raw_descriptor, raw_hash):
    existing = validate_evidence_envelope(read_json(path))
    if (encoded(existing["payload"]) != encoded(payload)
            or encoded(existing["receipt"]["raw_output"]) != encoded(raw_descriptor)
            or existing["receipt"]["raw_output_sha256"] != raw_hash):
        raise CandidateReceiptError("IMMUTABLE_FILE_CONFLICT")
    return path


def spool_evidence_candidate(payload, *, outbox, raw_output=None):
    """Save a candidate and its evidence; stable-ID exact retries are idempotent.

    A caller omitting run_id requests a new independent candidate each time. For
    resumable jobs retain a generated ID before inference and supply it here.
    Raw bytes are preserved as base64 with a hash of their original exact bytes.
    """
    if not isinstance(payload, dict):
        raise CandidateReceiptError("INVALID_EVIDENCE_PAYLOAD")
    payload = dict(payload)
    payload.setdefault("run_id", uuid4().hex)
    normalized = _canonical_payload(payload)
    raw_descriptor, raw_hash = _raw_output(raw_output)
    outbox = checked_path(outbox, missing=True)
    path = outbox / (normalized["run_id"] + ".candidate.json")
    checked_path(path, missing=True, file=True)
    if path.exists():
        return _matching_existing(path, normalized, raw_descriptor, raw_hash)
    payload_hash = digest(normalized)
    receipt = {"adapter": "ai_evidence_receipts", "adapter_version": ADAPTER_VERSION,
               "receipt_id": normalized["run_id"],
               "created_at": datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z"),
               "payload_sha256": payload_hash, "raw_output": raw_descriptor, "raw_output_sha256": raw_hash}
    envelope = {"version": ENVELOPE_VERSION, "receipt": receipt, "receipt_sha256": digest(receipt),
                "payload": normalized, "payload_sha256": payload_hash}
    validate_evidence_envelope(envelope)
    try:
        return immutable_json(path, envelope)
    except CandidateReceiptError as error:
        if error.code != "IMMUTABLE_FILE_CONFLICT":
            raise
        # A concurrent identical producer may have published a different timestamp.
        # The first immutable receipt wins only when both payload and raw data match.
        return _matching_existing(path, normalized, raw_descriptor, raw_hash)
