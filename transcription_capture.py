"""Read-only preflight for explicit local transcription candidate capture.

No scans, model imports, catalog opens, or directory creation. The launcher sends
fixed JSON over stdin; owner paths are data, never executable shell fragments.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

from ai_candidate_receipts import CandidateReceiptError, checked_path

MAX_INPUT_BYTES = 2 * 1024 * 1024
MAX_FILES = 10_000


class CaptureError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def runtime_paths():
    import paths
    return paths


def _checked(value, *, missing=False, file=False):
    try:
        if not isinstance(value, (str, os.PathLike)) or any(ord(c) < 32 for c in str(value)):
            raise CaptureError("CAPTURE_PATH_INVALID")
        return checked_path(value, missing=missing, file=file)
    except CandidateReceiptError as exc:
        raise CaptureError("CAPTURE_" + exc.code) from None


def _input(value):
    try:
        return _checked(value, file=True)
    except CaptureError as exc:
        if exc.code != "CAPTURE_REGULAR_FILE_REQUIRED":
            raise
        return _checked(value)


def _id(path):
    return os.path.normcase(os.path.abspath(path))


def _inside(path, parent):
    try:
        return os.path.commonpath((_id(path), _id(parent))) == _id(parent)
    except ValueError:
        return False


def _disjoint(left, right):
    return not _inside(left, right) and not _inside(right, left)


def validate_capture(input_path, catalog_root, outbox, configured_root=None, configured_data=None):
    """Return canonical strings after checking only explicitly supplied paths."""
    if configured_root is None or configured_data is None:
        paths = runtime_paths()
        configured_root = paths.ROOT if configured_root is None else configured_root
        configured_data = paths.DATA if configured_data is None else configured_data
    root = _checked(catalog_root)
    configured = _checked(configured_root)
    data = _checked(configured_data, missing=True)
    if _id(root) != _id(configured):
        raise CaptureError("CAPTURE_CATALOG_ROOT_MISMATCH")
    source = _input(input_path)
    if not _inside(source, root):
        raise CaptureError("CAPTURE_INPUT_OUTSIDE_ROOT")
    destination = _checked(outbox, missing=True)
    if not _disjoint(destination, root):
        raise CaptureError("CAPTURE_OUTBOX_OVERLAPS_MEDIA")
    derived = _checked(data / "derived", missing=True)
    if not _disjoint(destination, derived):
        raise CaptureError("CAPTURE_OUTBOX_OVERLAPS_OUTPUT")
    return {"input_path": str(source.absolute()), "catalog_root": str(root.absolute()),
            "candidate_outbox": str(destination.absolute())}


def validate_output_directory(out_dir, outbox):
    if out_dir is None or out_dir == "":
        return None
    output = _checked(out_dir, missing=True)
    if not _disjoint(output, _checked(outbox, missing=True)):
        raise CaptureError("CAPTURE_OUTBOX_OVERLAPS_OUTPUT")
    return output


def validate_selected(input_path, catalog_root, outbox, files, *, out_dir=None,
                      source_ext="ja.srt", configured_root=None, configured_data=None,
                      artifact_resolver=None):
    result = validate_capture(input_path, catalog_root, outbox, configured_root, configured_data)
    output_dir = validate_output_directory(out_dir, result["candidate_outbox"])
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
        raise CaptureError("CAPTURE_SELECTED_FILES_INVALID")
    if source_ext not in {"ja.srt", "zh.srt"}:
        raise CaptureError("CAPTURE_SOURCE_EXTENSION_INVALID")
    if output_dir is None and artifact_resolver is None:
        paths = runtime_paths()
        # The same resolver will subsequently be called by art-batch.
        if _id(_checked(paths.ROOT)) != _id(result["catalog_root"]):
            raise CaptureError("CAPTURE_CATALOG_ROOT_MISMATCH")
        if configured_data is not None and _id(_checked(paths.DATA, missing=True)) != _id(configured_data):
            raise CaptureError("CAPTURE_DATA_ROOT_MISMATCH")
        artifact_resolver = paths.art
    targets = set()
    seen = set()
    for value in files:
        source = _checked(value, file=True)
        if not _inside(source, result["input_path"]) or not _inside(source, result["catalog_root"]):
            raise CaptureError("CAPTURE_SELECTED_FILE_OUTSIDE_SCOPE")
        if _id(source) in seen:
            raise CaptureError("CAPTURE_SELECTED_FILE_DUPLICATE")
        seen.add(_id(source))
        for extension in (source_ext, "en.srt"):
            path = (output_dir / (source.stem + "." + extension) if output_dir is not None
                    else artifact_resolver(str(source), extension, make=False))
            path = _checked(path, missing=True, file=True)
            if _inside(path, result["candidate_outbox"]) or _id(path) == _id(source):
                raise CaptureError("CAPTURE_OUTBOX_OVERLAPS_OUTPUT")
            if _id(path) in targets:
                raise CaptureError("CAPTURE_CANONICAL_COLLISION")
            targets.add(_id(path))
    return {**result, "selected_count": len(files)}


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise CaptureError("CAPTURE_DUPLICATE_JSON_KEY")
        value[key] = item
    return value


def dispatch(payload):
    if not isinstance(payload, dict):
        raise CaptureError("CAPTURE_FIELDS_INVALID")
    required = {"input_path", "catalog_root", "outbox"}
    optional = {"out_dir", "files", "source_ext"}
    if not required <= set(payload) or set(payload) - required - optional:
        raise CaptureError("CAPTURE_FIELDS_INVALID")
    if "files" in payload:
        return validate_selected(payload["input_path"], payload["catalog_root"], payload["outbox"],
            payload["files"], out_dir=payload.get("out_dir"), source_ext=payload.get("source_ext", "ja.srt"))
    if "source_ext" in payload:
        raise CaptureError("CAPTURE_FIELDS_INVALID")
    result = validate_capture(payload["input_path"], payload["catalog_root"], payload["outbox"])
    validate_output_directory(payload.get("out_dir"), result["candidate_outbox"])
    return result


def main():
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise CaptureError("CAPTURE_REQUEST_TOO_LARGE")
        payload = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_pairs,
                             parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        result = dispatch(payload)
        print(json.dumps({"ok": True, "result": result}, ensure_ascii=False))
        return 0
    except CaptureError as exc:
        code = exc.code
    except Exception:
        code = "CAPTURE_VALIDATION_FAILED"
    print(json.dumps({"ok": False, "error": code}))
    return 2


if __name__ == "__main__":
    sys.exit(main())
