"""Additive generated-artifact push. Never synchronizes media or playback state.

Configured locally in DATA/generated_sync.json. The remote side receives this
stdlib-only helper over the existing SSH connection; no installation is needed.
Receipts allow replacement only while the NAS copy still matches the last push.
"""
import argparse
import base64
from contextlib import contextmanager
import hashlib
import gzip
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import zlib

DERIVED = set("claude.en.srt claude.ja.srt cues.json en.srt ja.srt ja.txt official.en.srt official.ja.srt official.ko.srt peaks.json rseg.en.srt rseg.ja.srt script.srt source.json triggers.json work_lang.json".split())
# Not here: STATS.md, catalog.json, stats.json. Each host builds its own library statistics from its
# own media (the NAS rebuilds them every 15 minutes since 2026-10-06), so pushing the PC's copies
# could only collide: every nightly push from 10-07 on reported the same 3 conflicts and "partial".
WIKI_MAPS = set("INDEX.md asmrone_taxonomy.json audio_index.json ensemble.json grades.json tag_i18n.json tags.json tags_i18n.json title_translations.json".split())
DATA_MAPS = set("content_type.json creator_index.json creator_radar.json creator_similar.json creators.json provenance.json radar.json similar_works.json source_platform.json sub_quality.json transcript_quality.json work_index.json".split())
WIKI_JSON = set("_asmrone.json _circles.json _links.json _products.json _profile.meta.json".split())
MAX_FILE = 64 * 1024 * 1024
MAX_MANIFEST = 16 * 1024 * 1024


def allowed(relative):
    """Positive allowlist shared by sender and receiver; no generic data copy."""
    if not isinstance(relative, str) or "\\" in relative or "\0" in relative:
        return False
    parts = PurePosixPath(relative).parts
    if len(parts) < 2 or any(p in (".", "..", "_secrets", "_jobs") or ":" in p for p in parts):
        return False
    if str(PurePosixPath(relative)) != relative or relative.startswith("/"):
        return False
    lower = relative.lower()
    if any(mark in lower for mark in (".sync-conflict-", ".bak", ".tmp", ".contaminated-")):
        return False
    if parts[0] == "_data":
        return ((len(parts) == 2 and parts[1] in DATA_MAPS)
                or (len(parts) >= 4 and parts[1] == "derived" and parts[-1] in DERIVED))
    if parts[0] != "_wiki":
        return False
    if len(parts) == 2:
        return parts[1] in WIKI_MAPS
    if any(p.startswith(".") or p in ("backups", "_trash") for p in parts[1:-1]):
        return False
    if parts[1].startswith("_"):
        return False
    if "_gallery" in parts[2:-1]:
        return False                     # each host collects its own gallery from its own media, like the statistics above
    if parts[1] == "thumbs":
        return len(parts) == 3 and PurePosixPath(parts[-1]).suffix.lower() == ".jpg"
    return (PurePosixPath(parts[-1]).suffix.lower() in (".md", ".txt", ".jpg", ".jpeg", ".png", ".webp")
            or parts[-1] in WIKI_JSON)


def safe_path(root, relative):
    if not allowed(relative):
        raise ValueError("Path is outside the generated-artifact allowlist.")
    root = Path(root).resolve()
    current = root
    for part in PurePosixPath(relative).parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("Artifact paths may not contain symbolic links.")
    if os.path.commonpath((str(root), str(current.resolve()))) != str(root):
        raise ValueError("Artifact path escapes its root.")
    return current


def internal_path(state, relative):
    """Check sync-owned receipt/lock/conflict directories before using them."""
    current = Path(state)
    for part in PurePosixPath(relative).parts:
        if part in (".", "..") or ":" in part:
            raise ValueError("Invalid internal sync path.")
        current = current / part
        if current.is_symlink():
            raise ValueError("Sync state may not use symbolic links.")
    return current


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(value, out, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def inventory(app):
    entries = []
    for section in ("_data", "_wiki"):
        root = Path(app) / section
        if not root.is_dir() or root.is_symlink():
            continue
        for base, dirs, files in os.walk(root, followlinks=False):
            # DATA is only root maps and the derived tree. Never even traverse secrets/state.
            if Path(base) == root and section == "_data":
                dirs[:] = [d for d in dirs if d == "derived"]
            dirs[:] = [d for d in dirs if not (Path(base) / d).is_symlink()]
            for name in files:
                path = Path(base) / name
                relative = path.relative_to(app).as_posix()
                if not allowed(relative):
                    continue
                path = safe_path(app, relative)
                before = path.stat()
                if not stat.S_ISREG(before.st_mode):
                    raise ValueError("Generated artifacts must be regular files.")
                if before.st_size > MAX_FILE:
                    raise ValueError("A generated artifact exceeds the transfer size limit.")
                sha = digest(path)
                after = path.stat()
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    raise RuntimeError("A generated artifact changed during inventory; retry after maintenance.")
                entries.append({"path": relative, "bytes": after.st_size, "sha256": sha})
    return sorted(entries, key=lambda item: item["path"])


def validate_entries(entries):
    if not isinstance(entries, list) or len(entries) > 100000:
        raise ValueError("Invalid artifact manifest.")
    seen = set()
    for entry in entries:
        if (not isinstance(entry, dict) or not allowed(entry.get("path"))
                or not isinstance(entry.get("bytes"), int) or isinstance(entry["bytes"], bool)
                or not 0 <= entry["bytes"] <= MAX_FILE
                or not re.fullmatch(r"[a-f0-9]{64}", str(entry.get("sha256", "")))
                or entry["path"] in seen):
            raise ValueError("Invalid artifact manifest entry.")
        seen.add(entry["path"])
    for relative in seen:
        parents = PurePosixPath(relative).parents
        if any(str(parent) in seen for parent in parents):
            raise ValueError("Manifest artifacts cannot contain one another.")
    return entries


def sync_state(app, source_id):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", source_id):
        raise ValueError("Invalid source id.")
    app = Path(app).resolve()
    if not (app / "Show-SubtitlerLog.ps1").is_file() or not (app / "_data").is_dir():
        raise ValueError("Target is not the configured Sasayaki app directory.")
    state = app / "_data" / "generated_sync" / source_id
    # This state path is intentionally not in the artifact allowlist.
    for p in (app / "_data", app / "_data/generated_sync", state):
        if p.is_symlink():
            raise ValueError("Sync state may not use symbolic links.")
    return state


def read_receipt(state):
    path = internal_path(state, "receipt.json")
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as stream:
        result = json.load(stream)
    if not isinstance(result, dict) or not isinstance(result.get("files"), dict):
        raise ValueError("Invalid sync receipt; no existing artifacts were replaced.")
    files = {}
    for relative, sha in result["files"].items():
        if not isinstance(relative, str) or not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha):
            raise ValueError("Invalid sync receipt; no existing artifacts were replaced.")
        if not allowed(relative):
            # A file that was pushed once and has since left the list (the statistics reports, removed
            # 2026-10-10). It is simply no longer managed: dropping it here cannot cause a write, because
            # writes only ever happen for manifest entries, and those are checked against the list.
            continue
        files[relative] = sha
    return files


def classify(app, entry, receipt):
    target = safe_path(app, entry["path"])
    if not target.exists():
        return "missing"
    if not target.is_file():
        return "conflict"
    current = digest(target)
    if current == entry["sha256"]:
        return "same"
    if current == receipt.get(entry["path"]):
        return "update"
    return "conflict"


def plan(app, source_id, entries):
    validate_entries(entries)
    receipt = read_receipt(sync_state(app, source_id))
    counts = {key: 0 for key in ("missing", "same", "update", "conflict")}
    needed = []
    for entry in entries:
        kind = classify(app, entry, receipt)
        counts[kind] += 1
        if kind != "same":
            needed.append(entry["path"])
    return {"counts": counts, "needed": needed}


@contextmanager
def sync_lock(state):
    state.mkdir(parents=True, exist_ok=True)
    with internal_path(state, "sync.lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.write(b"\0"); stream.flush(); stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            if os.name == "nt":
                stream.seek(0); msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


def create_bundle(app, entries, needed, output):
    validate_entries(entries)
    known = {entry["path"] for entry in entries}
    if not isinstance(needed, list) or any(not isinstance(path, str) or path not in known for path in needed):
        raise ValueError("Invalid requested payload list.")
    wanted = set(needed)
    manifest = json.dumps({"entries": entries, "payload": sorted(wanted)}, separators=(",", ":")).encode()
    if len(manifest) > MAX_MANIFEST:
        raise ValueError("Artifact manifest exceeds the size limit.")
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        info = tarfile.TarInfo("manifest.json"); info.size = len(manifest)
        archive.addfile(info, io.BytesIO(manifest))
        for entry in entries:
            if entry["path"] not in wanted:
                continue
            path = safe_path(app, entry["path"])
            data = path.read_bytes()
            if len(data) != entry["bytes"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
                raise RuntimeError("An artifact changed after inventory; no bundle was sent.")
            info = tarfile.TarInfo("payload/" + entry["path"]); info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


def apply_bundle(app, source_id, input_stream):
    state = sync_state(app, source_id)
    report = {key: 0 for key in ("copied", "updated", "same", "conflicts", "deferred")}
    conflict_paths = []
    with sync_lock(state):
        receipt = read_receipt(state)
        # Stage and validate the COMPLETE incoming bundle before any target changes.
        with tempfile.TemporaryDirectory(prefix="incoming-", dir=state) as temporary:
            staging = Path(temporary)
            with gzip.GzipFile(fileobj=input_stream, mode="rb") as compressed:
                with tarfile.open(fileobj=compressed, mode="r|") as archive:
                    members = iter(archive)
                    first = next(members, None)
                    if first is None or first.name != "manifest.json" or not first.isfile() or first.size > MAX_MANIFEST:
                        raise ValueError("Invalid generated-artifact bundle.")
                    manifest = json.load(archive.extractfile(first))
                    entries = validate_entries(manifest.get("entries"))
                    by_path = {entry["path"]: entry for entry in entries}
                    payload = manifest.get("payload")
                    if not isinstance(payload, list) or any(not isinstance(path, str) for path in payload) or len(set(payload)) != len(payload) or not set(payload) <= by_path.keys():
                        raise ValueError("Invalid bundle payload list.")
                    remaining = set(payload)
                    for member in members:
                        relative = member.name.removeprefix("payload/")
                        if (not member.name.startswith("payload/") or relative not in remaining or not member.isfile()
                                or member.size != by_path[relative]["bytes"]):
                            raise ValueError("Unexpected bundle member.")
                        target = safe_path(staging, relative); target.parent.mkdir(parents=True, exist_ok=True)
                        with archive.extractfile(member) as source, target.open("wb") as output:
                            for block in iter(lambda: source.read(1024 * 1024), b""):
                                output.write(block)
                        if digest(target) != by_path[relative]["sha256"]:
                            raise ValueError("Artifact checksum mismatch.")
                        remaining.remove(relative)
                    if remaining:
                        raise ValueError("Incomplete artifact bundle.")
                # Tar EOF can precede gzip EOF; consume the footer now so corrupt
                # or truncated compressed input cannot publish a partially verified bundle.
                while compressed.read(1024 * 1024):
                    pass
            failure = None
            try:
                for entry in entries:
                    relative = entry["path"]
                    kind = classify(app, entry, receipt)  # Recheck after network transfer.
                    if kind == "same":
                        receipt[relative] = entry["sha256"]; report["same"] += 1
                        continue
                    source = safe_path(staging, relative)
                    if not source.is_file():
                        report["deferred"] += 1
                        continue
                    # A local writer may have changed the NAS file while payloads
                    # were checked/staged. Repeat the receipt guard immediately before publication.
                    kind = classify(app, entry, receipt)
                    if kind == "same":
                        receipt[relative] = entry["sha256"]; report["same"] += 1
                        continue
                    if kind == "conflict":
                        conflict_root = internal_path(state, "conflicts/" + entry["sha256"])
                        target = safe_path(conflict_root, relative)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(source, target)
                        report["conflicts"] += 1; conflict_paths.append(relative)
                        continue
                    target = safe_path(app, relative); target.parent.mkdir(parents=True, exist_ok=True)
                    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o664
                    os.chmod(source, mode)
                    if kind == "missing":
                        try:
                            # Atomic create-if-absent: do not overwrite a new NAS file
                            # that appeared after classification. Staging shares the app filesystem.
                            os.link(source, target)
                            source.unlink()
                        except FileExistsError:
                            conflict_root = internal_path(state, "conflicts/" + entry["sha256"])
                            conflict = safe_path(conflict_root, relative)
                            conflict.parent.mkdir(parents=True, exist_ok=True)
                            os.replace(source, conflict)
                            report["conflicts"] += 1; conflict_paths.append(relative)
                            continue
                    else:
                        os.replace(source, target)
                    receipt[relative] = entry["sha256"]
                    report["copied" if kind == "missing" else "updated"] += 1
            except Exception as exc:
                failure = type(exc).__name__
                raise
            finally:
                try:
                    atomic_json(internal_path(state, "receipt.json"), {"updated": time.time(), "files": receipt})
                except Exception as exc:
                    failure = type(exc).__name__
                    raise
                finally:
                    atomic_json(internal_path(state, "last-result.json"), {"updated": time.time(), **report,
                                "complete": failure is None and not (report["conflicts"] or report["deferred"]),
                                "state": "failed" if failure else ("partial" if report["conflicts"] or report["deferred"] else "completed"),
                                "error": failure, "conflictPaths": conflict_paths})
    return {**report, "complete": not (report["conflicts"] or report["deferred"]),
            "state": "partial" if report["conflicts"] or report["deferred"] else "completed"}


def remote_command(config, operation):
    # Sending the same helper avoids requiring a prior code deployment on the NAS.
    encoded = base64.b64encode(zlib.compress(Path(__file__).read_bytes())).decode("ascii")
    bootstrap = "import base64,zlib;exec(compile(zlib.decompress(base64.b64decode('" + encoded + "')),'generated_sync.py','exec'))"
    remote = shlex.join(["python3", "-c", bootstrap, "--remote", operation, "--app", config["app"], "--source-id", config["sourceId"]])
    return [config.get("ssh", "ssh"), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=yes", config["host"], remote]


def push(app, config, dry_run=False):
    if not isinstance(config.get("host"), str) or not re.fullmatch(r"[A-Za-z0-9_.@-]+", config["host"]) or config["host"].startswith("-"):
        raise ValueError("Invalid configured SSH host.")
    if not str(config.get("app", "")).startswith("/"):
        raise ValueError("A fixed absolute NAS app path is required.")
    entries = inventory(app)
    if not entries:
        raise ValueError("No generated artifacts selected; check the source app path.")
    process = subprocess.run(remote_command(config, "plan"), input=json.dumps(entries).encode(),
                             capture_output=True, timeout=300)
    if process.returncode:
        raise RuntimeError("NAS artifact comparison failed; no files were pushed.")
    proposal = json.loads(process.stdout)
    if dry_run:
        return {"dryRun": True, "files": len(entries), "bytes": sum(e["bytes"] for e in entries), **proposal["counts"]}
    with tempfile.TemporaryFile() as bundle:
        create_bundle(app, entries, proposal["needed"], bundle); bundle.seek(0)
        process = subprocess.run(remote_command(config, "apply"), stdin=bundle,
                                 capture_output=True, timeout=1200)
    if process.returncode:
        raise RuntimeError("NAS push did not complete; inspect its receipt/status before retrying.")
    return json.loads(process.stdout)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--remote", choices=("plan", "apply"))
    parser.add_argument("--app")
    parser.add_argument("--source-id")
    parser.add_argument("--config")
    parser.add_argument("--push", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        if args.remote:
            result = (plan(args.app, args.source_id, json.load(sys.stdin)) if args.remote == "plan"
                      else apply_bundle(args.app, args.source_id, sys.stdin.buffer))
        else:
            import paths
            config_path = Path(args.config or Path(paths.DATA) / "generated_sync.json")
            if not config_path.is_file():
                print(json.dumps({"skipped": "Generated sync is not configured on this device."})); return 0
            config = json.loads(config_path.read_text(encoding="utf-8-sig"))
            if config.get("enabled") is not True:
                print(json.dumps({"skipped": "Generated sync is disabled."})); return 0
            if not args.push and not args.dry_run:
                parser.error("Choose --push or --dry-run.")
            result = push(Path(args.app or paths.APP), config, args.dry_run)
            atomic_json(Path(paths.DATA) / "generated_sync_last.json", {"updated": time.time(), **result})
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        # Do not echo captured subprocess output or private document contents.
        print(json.dumps({"error": type(exc).__name__, "message": str(exc) if isinstance(exc, (ValueError, RuntimeError)) else "Generated-artifact sync failed."}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
