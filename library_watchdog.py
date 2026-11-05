#!/usr/bin/env python3
"""Verify inputs and generated statistics, rebuilding only when stale.

The builder owns the final receipt; watchdog never certifies a partial build.
Media and relevant metadata use its shared inventory, including DLsite by default.
"""
import argparse
from contextlib import contextmanager
import errno
import hashlib
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths
import library_inventory

ROOT = paths.ROOT
STATS_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "library_stats.py")
ARTIFACTS = ("catalog.json", "stats.json", "STATS.md")
WATCH_LOCK = "catalog.watch.lock"


class WatchdogBusy(OSError):
    """Another watchdog owns this output directory's check/build cycle."""


def media_snapshot(root):
    """Compatibility entry point; now includes relevant metadata, not just media."""
    return library_inventory.snapshot(root)


def _catalog_path(root, inventory=None):
    current = inventory if inventory is not None else media_snapshot(root)
    return os.path.join(current["wiki"], "catalog.json")


@contextmanager
def watchdog_lock(out):
    """OS-held lock; persistent file avoids stale PID and unlink races.

    Builder separately holds catalog.build.lock for direct/manual builds too.
    This lock prevents overlapping watchdog decisions and child launches.
    """
    out = library_inventory.check_path(out, allow_missing=True)
    lock_path = library_inventory.check_path(out / WATCH_LOCK, allow_missing=True, directory=False)
    os.makedirs(out, exist_ok=True)
    library_inventory.check_path(out)
    with open(lock_path, "a+b") as handle:
        if os.fstat(handle.fileno()).st_size == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise WatchdogBusy("Another library watchdog is running") from None
            raise
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _sha256(filename):
    library_inventory.check_path(filename, directory=False)
    digest = hashlib.sha256()
    with open(filename, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _stale(current, catalog, durations=False):
    """Only the builder's final receipt certifies its generated output set."""
    out = library_inventory.check_path(os.path.dirname(os.path.abspath(catalog)), allow_missing=True)
    receipt_path = library_inventory.check_path(out / library_inventory.RECEIPT_NAME,
                                                allow_missing=True, directory=False)
    library_inventory.check_path(catalog, allow_missing=True, directory=False)
    for name in ARTIFACTS:
        library_inventory.check_path(out / name, allow_missing=True, directory=False)
    try:
        with open(receipt_path, encoding="utf-8") as handle:
            receipt = json.load(handle)
    except (OSError, ValueError):
        return True, "no valid build receipt"
    if not isinstance(receipt, dict) or receipt.get("version") != 1:
        return True, "unsupported build receipt"
    if receipt.get("inventory") != current:
        return True, "media or relevant metadata changed"
    options = receipt.get("options")
    if (not isinstance(options, dict) or options.get("include_dlsite") is not True
            or not isinstance(options.get("durations"), bool)
            or (durations and not options["durations"])):
        return True, "build options changed"
    artifacts = receipt.get("artifacts")
    if not isinstance(artifacts, dict) or set(artifacts) != set(ARTIFACTS):
        return True, "incomplete artifact receipt"
    try:
        for name in ARTIFACTS:
            expected = artifacts[name]
            if (not isinstance(expected, str) or len(expected) != 64
                    or any(char not in "0123456789abcdef" for char in expected)
                    or _sha256(os.path.join(out, name)) != expected):
                return True, "generated output changed or is incomplete"
        # Shape checks also reject a malformed output with a matching receipt hash.
        with open(catalog, encoding="utf-8") as handle:
            catalog_rows = json.load(handle)
        with open(os.path.join(out, "stats.json"), encoding="utf-8") as handle:
            stats = json.load(handle)
        if not isinstance(catalog_rows, list) or not isinstance(stats, dict):
            return True, "generated JSON has an invalid shape"
        if not isinstance(stats.get("summary"), dict):
            return True, "generated statistics are incomplete"
    except (OSError, ValueError):
        return True, "generated output missing, unreadable, or corrupt"
    return False, "verified inputs and outputs unchanged"


def is_stale(root, catalog_path=None, durations=False):
    # Validate the mount even when output is missing; unavailable is not empty.
    current = media_snapshot(root)
    return _stale(current, catalog_path or _catalog_path(root, current), durations)


def _rebuild_locked(root, durations, out, before):
    cmd = [sys.executable, STATS_SCRIPT, "--root", os.path.abspath(root), "--out", out]
    if durations:
        cmd.append("--durations")
    try:
        # Raw builder output may contain titles/paths. Keep logs aggregate-only
        # and memory bounded by neither retaining nor replaying that stream.
        result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=600)
    except subprocess.TimeoutExpired:
        print("ERROR: library build timed out; no watchdog certification written")
        return False
    except OSError:
        print("ERROR: library builder could not start; no watchdog certification written")
        return False
    if result.returncode != 0:
        print("ERROR: library build failed or is busy; previous valid receipt retained")
        return False
    after = media_snapshot(root)
    if before != after:
        print("STALE: inputs changed during build; a later pass will reconcile them")
        return False
    stale, reason = _stale(after, os.path.join(out, "catalog.json"), durations)
    if stale:
        print("ERROR: build did not produce a complete verified output set (" + reason + ")")
        return False
    print("Library refreshed: %d media files; outputs verified" % len(after["files"]))
    return True


def rebuild(root, durations=False, out=""):
    """Force a build, retaining the builder's single authoritative receipt."""
    before = media_snapshot(root)
    destination = os.path.abspath(out or before["wiki"])
    with watchdog_lock(destination):
        return _rebuild_locked(root, durations, destination, before)


def check_once(root, durations=False, out=""):
    """Check/build under one watchdog lock; None means a concurrent skip."""
    before = media_snapshot(root)
    destination = os.path.abspath(out or before["wiki"])
    try:
        with watchdog_lock(destination):
            stale, reason = _stale(before, os.path.join(destination, "catalog.json"), durations)
            if not stale:
                print("Library up to date: %d media files; outputs verified" % len(before["files"]))
                return True
            print("Library is stale (" + reason + "); rebuilding")
            return _rebuild_locked(root, durations, destination, before)
    except WatchdogBusy:
        print("SKIP: another library watchdog is running")
        return None


def main():
    parser = argparse.ArgumentParser(description="Verify and refresh library statistics")
    parser.add_argument("--root", default=ROOT)
    parser.add_argument("--daemon", action="store_true", help="loop forever")
    parser.add_argument("--interval", type=int, default=300)
    parser.add_argument("--durations", action="store_true", help="include duration probing")
    parser.add_argument("--out", default="", help="output directory (default: configured wiki)")
    args = parser.parse_args()
    if args.interval < 1:
        parser.error("--interval must be at least one second")
    while True:
        try:
            ok = check_once(args.root, args.durations, args.out)
        except OSError:
            # Raw filesystem errors may contain private titles.
            print("ERROR: library inputs or output storage unavailable; refresh refused")
            ok = False
        if not args.daemon:
            return 1 if ok is False else 0
        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
