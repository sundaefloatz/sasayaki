"""Capture one registered console transcription job; import only its selected receipts.

No import-time catalog/model/store access. Canonical transcription remains the
registered skill's behavior; collecting candidates never accepts or promotes them.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

from ai_candidate_receipts import checked_path, encoded, file_signature, hash_audio, read_json

TEMPLATE = ["pwsh", "-NoProfile", "-File", "New-SubtitledVideo.ps1", "-Path", "{root}\\{creator}",
            "-Engine", "animewhisper", "-NoVad", "-SubsOnly", "-AudioOnly", "-Force"]
JOB_ID = re.compile(r"[0-9]{6}-[a-f0-9]{4}\Z")
RECEIPT = re.compile(r"[a-f0-9]{32}\.candidate\.json\Z")
HASH = re.compile(r"[a-f0-9]{64}\Z")
MAX_RECEIPTS = 1000
MAX_ENTRIES = 2100
MAX_RECEIPT_BYTES = 40 * 1024 * 1024
MANIFEST = "selected-receipts.json"


class CaptureError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def fail(code):
    raise CaptureError(code)


def _identity(value):
    return os.path.normcase(os.path.abspath(value))


def _write(path, value, *, text=False):
    path = checked_path(path, missing=True, file=True)
    checked_path(path.parent)
    raw = value.encode("utf-8") if text else encoded(value)
    fd, temporary = tempfile.mkstemp(prefix=".capture-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        if os.name == "posix":
            directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        if path.read_bytes() != raw:
            fail("CAPTURE_STATUS_READBACK_FAILED")
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def build_plan(skill, args, *, job_id, root, data_root, source_dir):
    if (not isinstance(skill, dict) or skill.get("name") != "transcribe"
            or skill.get("capture_candidates") is not True or skill.get("args") != ["creator"]
            or skill.get("cmd") != TEMPLATE):
        fail("CAPTURE_REGISTRY_MISMATCH")
    if not isinstance(args, dict) or set(args) != {"creator"}:
        fail("CAPTURE_ARGUMENTS_INVALID")
    creator = args["creator"]
    if (not isinstance(creator, str) or not creator.strip() or len(creator) > 255
            or creator != creator.strip() or creator.startswith((".", "_", "-"))
            or any(c in creator for c in "/\\:") or any(ord(c) < 32 or ord(c) == 127 for c in creator)
            or creator.endswith((".", " "))):
        fail("CAPTURE_CREATOR_INVALID")
    if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
        fail("CAPTURE_JOB_ID_INVALID")
    root, data_root, source_dir = (checked_path(value) for value in (root, data_root, source_dir))
    selected = checked_path(root / creator)
    script = checked_path(source_dir / "New-SubtitledVideo.ps1", file=True)
    if script.stat().st_size > 2 * 1024 * 1024:
        fail("CAPTURE_SCRIPT_INVALID")
    outbox = data_root / "ai-candidate-inbox" / ("console-" + job_id)
    from transcription_capture import validate_capture
    validated = validate_capture(str(selected), str(root), str(outbox),
                                 configured_root=str(root), configured_data=str(data_root))
    plan = {"version": 1, "job_id": job_id, **validated, "data_root": str(data_root),
            "source_dir": str(source_dir), "script_sha256": hashlib.sha256(script.read_bytes()).hexdigest()}
    command = list(TEMPLATE)
    command[3], command[5] = str(script), validated["input_path"]
    command += ["-CandidateOutbox", validated["candidate_outbox"], "-CatalogRoot", validated["catalog_root"]]
    return command, plan


def _inbox(plan):
    if not isinstance(plan, dict) or plan.get("version") != 1 or not JOB_ID.fullmatch(str(plan.get("job_id", ""))):
        fail("CAPTURE_PLAN_INVALID")
    data = checked_path(plan["data_root"])
    expected = data / "ai-candidate-inbox" / ("console-" + plan["job_id"])
    if _identity(expected) != _identity(plan["candidate_outbox"]):
        fail("CAPTURE_INBOX_MISMATCH")
    return checked_path(expected, missing=True)


def _authority(*, source_dir, data_root, catalog_root):
    return (sys.platform.startswith("linux")
            and str(checked_path(source_dir)) == "/app"
            and str(checked_path(data_root)) == "/app/_data"
            and str(checked_path(catalog_root)) == "/media")


def prepare_job(plan, command, *, console_file, jobs_dir):
    """Create the private resume note before the supervisor or ASR subprocess."""
    inbox = _inbox(plan)
    if inbox.exists():
        fail("CAPTURE_INBOX_ALREADY_EXISTS")
    inbox.mkdir(parents=True, mode=0o700)
    checked_path(inbox)
    jobs_dir = checked_path(jobs_dir)
    note = ("# Console transcription capture\n#AI_written\n\n"
            "Goal: transcribe this one creator and retain every emitted AI candidate for human comparison.\n\n"
            "The normal registered transcription uses -Force and can replace playback subtitles, as before. "
            "Collecting or judging a candidate does not accept it or overwrite playback subtitles.\n\n"
            "Exact original ASR argv (JSON array; no shell evaluation):\n```json\n" +
            json.dumps(command, ensure_ascii=False, indent=2) + "\n```\n\n"
            "The console supervisor launches once using:\n```json\n" +
            json.dumps([sys.executable, str(console_file), "_exec", plan["job_id"]], ensure_ascii=False) +
            "\n```\nDo not repeat ASR while its outcome is uncertain. Review the job and durable receipts first.\n\n"
            "Monitor argv:\n```json\n" + json.dumps([sys.executable, str(console_file), "joblog", plan["job_id"]], ensure_ascii=False) +
            "\n```\nJob metadata: " + str(jobs_dir / (plan["job_id"] + ".json")) +
            "\nCandidate inbox: " + str(inbox) + "\n\n"
            "Completion requires ASR exit 0 and all selected candidate receipts acknowledged after exact NAS store readback. "
            "A failed ASR job remains failed even when earlier candidates import. Windows and other non-authoritative "
            "hosts retain receipts pending NAS import. After ASR, consult capture-status.json and NAS_IMPORT.md.\n")
    _write(inbox / "RESUME.md", note, text=True)
    return str(inbox / "RESUME.md")


def selected_receipts(inbox):
    inbox = checked_path(inbox)
    selected = []
    with os.scandir(inbox) as entries:
        for count, entry in enumerate(entries, 1):
            if count > MAX_ENTRIES:
                fail("CAPTURE_INBOX_ENTRY_LIMIT")
            if not entry.name.endswith(".candidate.json"):
                continue
            if not RECEIPT.fullmatch(entry.name):
                fail("CAPTURE_RECEIPT_NAME_INVALID")
            path = checked_path(inbox / entry.name, file=True)
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= MAX_RECEIPT_BYTES:
                fail("CAPTURE_RECEIPT_FILE_INVALID")
            signature = file_signature(path)
            selected.append({"name": entry.name, "sha256": hash_audio(path, expected_signature=signature)})
            if len(selected) > MAX_RECEIPTS:
                fail("CAPTURE_RECEIPT_LIMIT")
    return sorted(selected, key=lambda item: item["name"])


def _selection(value):
    if (not isinstance(value, dict) or set(value) != {"version", "job_id", "receipts"}
            or type(value["version"]) is not int or value["version"] != 1
            or not isinstance(value["job_id"], str) or not JOB_ID.fullmatch(value["job_id"])
            or not isinstance(value["receipts"], list) or not 1 <= len(value["receipts"]) <= MAX_RECEIPTS):
        fail("CAPTURE_SELECTION_INVALID")
    names = []
    for item in value["receipts"]:
        if (not isinstance(item, dict) or set(item) != {"name", "sha256"}
                or not isinstance(item["name"], str) or not RECEIPT.fullmatch(item["name"])
                or not isinstance(item["sha256"], str) or not HASH.fullmatch(item["sha256"])):
            fail("CAPTURE_SELECTION_INVALID")
        names.append(item["name"])
    if len(set(names)) != len(names):
        fail("CAPTURE_SELECTION_INVALID")
    return names


def _collect_selected(inbox, data, selection):
    names = _selection(selection)
    for item in selection["receipts"]:
        path = checked_path(inbox / item["name"], file=True)
        info = path.stat()
        if info.st_nlink != 1 or not 0 < info.st_size <= MAX_RECEIPT_BYTES or hash_audio(path) != item["sha256"]:
            fail("CAPTURE_SELECTED_RECEIPT_CHANGED")
    from collect_ai_candidates import collect
    result = collect(inbox=inbox, data_root=data, receipts=names)
    keys = {"selected", "imported", "replayed", "acknowledged", "pending"}
    if (not isinstance(result, dict) or set(result) != keys
            or any(type(result[key]) is not int or result[key] < 0 for key in keys)
            or result["selected"] != len(names)
            or result["imported"] + result["replayed"] != result["acknowledged"]
            or result["acknowledged"] + result["pending"] != len(names)):
        fail("CAPTURE_COLLECTOR_RESULT_INVALID")
    return {"state": "imported" if result["pending"] == 0 else "pending_import", **result,
            "collector_canonical_changed": False}


def _instructions(inbox, job_id):
    container_inbox = "/app/_data/ai-candidate-inbox/console-" + job_id
    command = ["docker", "exec", "sasayaki-app", "python", "/app/console_candidate_capture.py", "import",
               "--manifest", container_inbox + "/" + MANIFEST]
    text = ("# Import this console job on the NAS\n#AI_written\n\n"
            "1. Wait for the ASR process to stop. Copy this one folder, including selected-receipts.json "
            "and its candidate files, to the authoritative NAS app-data location mounted inside sasayaki-app as:\n\n" +
            container_inbox + "\n\nLocal source folder: " + str(inbox) +
            "\n\n2. On the NAS Docker host run exactly:\n```text\n" + " ".join(command) +
            "\n```\nThe fixed importer verifies only the selected filenames and hashes, then saves nas-import-status.json. "
            "It must report state imported, pending 0, and acknowledged equal to selected. Existing identical imports "
            "are verified again without duplicate candidates. It never reviews, accepts, or writes playback subtitles. "
            "No copy, job or schedule is started by this note. The original console metadata remains a record of its host's result.\n")
    _write(inbox / "NAS_IMPORT.md", text, text=True)


def finalize(plan, *, asr_exit):
    inbox = _inbox(plan)
    result = {"state": "capture_error", "selected": 0, "imported": 0, "replayed": 0,
              "acknowledged": 0, "pending": 0, "asr_exit": asr_exit, "collector_canonical_changed": False}
    try:
        selection = {"version": 1, "job_id": plan["job_id"], "receipts": selected_receipts(inbox)}
        result["selected"] = result["pending"] = len(selection["receipts"])
        _write(inbox / MANIFEST, selection)
        _instructions(inbox, plan["job_id"])
        if not selection["receipts"]:
            result["state"] = "no_candidates"
        elif _authority(source_dir=plan["source_dir"], data_root=plan["data_root"], catalog_root=plan["catalog_root"]):
            result.update(_collect_selected(inbox, checked_path(plan["data_root"]), selection))
        else:
            result["state"] = "pending_nas_import"
    except Exception as error:
        result.update(state="capture_error", error=getattr(error, "code", "CAPTURE_FINALIZATION_FAILED"))
    _write(inbox / "capture-status.json", result)
    return result


def import_manifest(manifest):
    import paths
    source_dir, data, root = Path(__file__).resolve().parent, checked_path(paths.DATA), checked_path(paths.ROOT)
    if not _authority(source_dir=source_dir, data_root=data, catalog_root=root):
        fail("AUTHORITATIVE_NAS_REQUIRED")
    manifest = checked_path(manifest, file=True)
    selection = read_json(manifest, maximum=256 * 1024)
    _selection(selection)
    inbox = data / "ai-candidate-inbox" / ("console-" + selection["job_id"])
    if manifest != inbox / MANIFEST:
        fail("CAPTURE_MANIFEST_LOCATION_MISMATCH")
    result = _collect_selected(checked_path(inbox), data, selection)
    _write(inbox / "nas-import-status.json", result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    selected = sub.add_parser("import")
    selected.add_argument("--manifest", required=True)
    args = parser.parse_args(argv)
    try:
        result = import_manifest(args.manifest)
    except Exception as error:
        result = {"state": "capture_error", "error": getattr(error, "code", "CAPTURE_IMPORT_FAILED")}
    print(encoded(result).decode("utf-8"))
    return 0 if result["state"] == "imported" else 1


if __name__ == "__main__":
    raise SystemExit(main())
