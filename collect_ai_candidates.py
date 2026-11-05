"""Import explicitly selected local AI receipts into the authoritative NAS store.

No inference, catalog scan, subtitle writes, reviews or automatic acceptance.
An acknowledgment follows exact store readback. An interrupted import is replayable.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys
import tempfile

from ai_candidate_receipts import (CandidateReceiptError, checked_path, digest, encoded,
                                   immutable_json, read_json, validate_envelope)

_NAME = re.compile(r"^[a-f0-9]{32}\.candidate\.json$")


def _verify_stored(store, payload):
    manifest = store.get_run(payload["work_id"], payload["run_id"])
    fields = ("run_id", "work_id", "role", "engine", "parameters", "prompt_sha256",
              "inputs", "evidence_kind", "language", "status")
    if (any(encoded(manifest.get(key)) != encoded(payload[key]) for key in fields)
            or manifest.get("canonical_changed") is not False
            or manifest.get("artifact_sha256") != digest(payload["output"])
            or manifest.get("cue_count") != len(payload["output"]["cues"])):
        raise CandidateReceiptError("STORE_REPLAY_CONFLICT")
    for optional in ("coverage", "failure"):
        if ((optional in manifest) != (optional in payload)
                or encoded(manifest.get(optional)) != encoded(payload.get(optional))):
            raise CandidateReceiptError("STORE_REPLAY_CONFLICT")
    expected = payload["output"]["cues"]
    for offset in range(0, max(1, len(expected)), 100):
        page = store.get_cues(payload["work_id"], payload["run_id"], offset=offset, limit=100)
        if (page.get("total") != len(expected)
                or encoded(page["cues"]) != encoded(expected[offset:offset + 100])):
            raise CandidateReceiptError("STORE_REPLAY_CONFLICT")
    expected_text = payload["output"]["text"]
    if manifest.get("text_characters") != len(expected_text):
        raise CandidateReceiptError("STORE_REPLAY_CONFLICT")
    for offset in range(0, max(1, len(expected_text)), 8000):
        text = store.get_text(payload["work_id"], payload["run_id"], offset=offset, limit=8000)
        if text.get("total") != len(expected_text) or text.get("text") != expected_text[offset:offset + 8000]:
            raise CandidateReceiptError("STORE_REPLAY_CONFLICT")
    return manifest


def validated_envelope(value):
    if not isinstance(value, dict) or type(value.get("version")) is not int:
        raise CandidateReceiptError("UNSUPPORTED_ENVELOPE")
    if value["version"] == 1:
        return validate_envelope(value)
    if value["version"] == 2:
        from ai_evidence_receipts import validate_evidence_envelope
        return validate_evidence_envelope(value)
    raise CandidateReceiptError("UNSUPPORTED_ENVELOPE")


def collect_one(store, inbox, name):
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise CandidateReceiptError("INVALID_RECEIPT_SELECTION")
    inbox = checked_path(inbox)
    envelope = validated_envelope(read_json(inbox / name))
    receipt, payload = envelope["receipt"], envelope["payload"]
    if name != receipt["receipt_id"] + ".candidate.json":
        raise CandidateReceiptError("RECEIPT_FILENAME_MISMATCH")
    artifact = digest(payload["output"])
    acknowledgment = {"version": 1, "run_id": payload["run_id"],
                      "receipt_sha256": envelope["receipt_sha256"],
                      "payload_sha256": envelope["payload_sha256"], "artifact_sha256": artifact}
    ack_path = inbox / (receipt["receipt_id"] + ".ack.json")
    checked_path(ack_path, missing=True, file=True)
    if ack_path.exists() and encoded(read_json(ack_path, 4096)) != encoded(acknowledgment):
        raise CandidateReceiptError("ACKNOWLEDGMENT_CONFLICT")
    imported = False
    try:
        _verify_stored(store, payload)
    except Exception as error:
        # Only an explicit missing run permits creating it; all other errors stay pending.
        if getattr(error, "status", None) != 404:
            raise
        try:
            store.create_run(payload)
            imported = True
        except Exception:
            # Another collector may have won the identical insert. Never treat an
            # exception as success without matching every immutable field and cue.
            _verify_stored(store, payload)
    _verify_stored(store, payload)
    immutable_json(ack_path, acknowledgment)
    return "imported" if imported else "replayed"


def collect(*, inbox, data_root, receipts, synthetic=False, store_factory=None):
    inbox = checked_path(inbox)
    data_root = checked_path(data_root)
    if synthetic:
        temp_root = Path(tempfile.gettempdir()).absolute()
        if any(temp_root not in path.parents for path in (inbox, data_root)):
            raise CandidateReceiptError("SYNTHETIC_REQUIRES_TEMP_DIRECTORIES")
    elif not sys.platform.startswith("linux"):
        raise CandidateReceiptError("PRODUCTION_REQUIRES_LINUX")
    if (not isinstance(receipts, list) or not 1 <= len(receipts) <= 1000
            or len(set(receipts)) != len(receipts)
            or any(not isinstance(name, str) or not _NAME.fullmatch(name) for name in receipts)):
        raise CandidateReceiptError("INVALID_RECEIPT_SELECTION")
    if store_factory is None:
        from ai_outputs import OutputStore
        store_factory = OutputStore
    store = store_factory(str(data_root))
    result = {"selected": len(receipts), "imported": 0, "replayed": 0, "acknowledged": 0, "pending": 0}
    for name in receipts:
        try:
            outcome = collect_one(store, inbox, name)
            result[outcome] += 1
            result["acknowledged"] += 1
        except Exception:
            result["pending"] += 1
    return result


class PrivateParser(argparse.ArgumentParser):
    def error(self, message):
        raise CandidateReceiptError("INVALID_ARGUMENTS")


def main(argv=None):
    parser = PrivateParser(description=__doc__)
    parser.add_argument("--inbox", required=True)
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--receipt", action="append", required=True, dest="receipts")
    parser.add_argument("--synthetic", action="store_true", help="Allow isolated temporary test directories on non-Linux hosts.")
    try:
        args = parser.parse_args(argv)
        result = collect(inbox=args.inbox, data_root=args.data_root, receipts=args.receipts, synthetic=args.synthetic)
    except Exception:
        print('{"selected":0,"imported":0,"replayed":0,"acknowledged":0,"pending":0,"configuration_errors":1}')
        return 2
    print(encoded(result).decode("utf-8"))
    return 1 if result["pending"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
