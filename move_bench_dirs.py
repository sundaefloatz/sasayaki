#!/usr/bin/env python3
r"""
move_bench_dirs.py -- move _aw_benchmark / _ab_base / _ab_ft benchmark-output dirs out of the
user's hand-curated creator folders into the app-owned _data\bench\<creator>\<kind> mirror
(paths.bench_dir). These are regenerable ASR/LLM benchmark artifacts, not part of the library.
Readers were already repointed before this runs (paths.hyp_dir: bench_dir first, falling back
to the legacy in-library dir), so nothing breaks on either side of the move.

Reuses migrate_subs_to_mirror.py's safety primitives (SHA1, timestamped-manifest naming, the
_data\migrations\ dir) so this move has the same guarantees: backup zip -> per-file copy+verify
-> delete source; --undo replays the manifest byte-identically.

_NEEDS_REDOWNLOAD is deliberately excluded -- it's a user to-do marker, not a benchmark dir.

  python move_bench_dirs.py                # dry-run (default): print the plan, touch nothing
  python move_bench_dirs.py --apply         # do the move
  python move_bench_dirs.py --undo [--manifest PATH]   # newest bench-move manifest if omitted
"""
import os, sys, json, argparse, zipfile, glob

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths
from migrate_subs_to_mirror import _sha1, MIGRATIONS_DIR, _stamp

APP_DIR = os.path.dirname(os.path.abspath(__file__))
KINDS = {"_aw_benchmark": "aw", "_ab_base": "ab_base", "_ab_ft": "ab_ft"}
SKIP_ROOT = {"_data", "_wiki", "Sasayaki", "_secrets", "_remote", "covers", "models",
             "_font_backup", "fonts", "_backups", "_jobs", "_test", "_NEEDS_REDOWNLOAD"}


def build_plan(root):
    moves = []
    for d in sorted(os.listdir(root)):
        full = os.path.join(root, d)
        if not os.path.isdir(full) or d in SKIP_ROOT or d.startswith("."):
            continue
        creator = d
        for dirpath, dirnames, _fs in os.walk(full):
            base = os.path.basename(dirpath)
            if base not in KINDS:
                continue
            kind = KINDS[base]
            dst_dir = paths.bench_dir(creator, kind)
            # walk INTO the matched dir (handles nested subfolders if any ever appear; today
            # these are flat) rather than assuming one level, preserving relative subpaths.
            for sdp, _sdn, sfs in os.walk(dirpath):
                rel = os.path.relpath(sdp, dirpath)
                out_dir = dst_dir if rel == "." else os.path.join(dst_dir, rel)
                for f in sfs:
                    moves.append({"old": os.path.join(sdp, f), "new": os.path.join(out_dir, f),
                                 "creator": creator, "kind": kind})
            dirnames[:] = []   # already fully handled above -- stop the outer walk descending here
    return moves


def summarize(moves, log=print):
    from collections import Counter
    per = Counter((m["creator"], m["kind"]) for m in moves)
    log(f"planned moves: {len(moves)}")
    for (c, k), n in per.most_common():
        log(f"    {n:5}  {c[:40]:40}  [{k}]")


def apply_plan(moves, log=print):
    stamp = _stamp()
    bdir = os.path.join(APP_DIR, "_backups")
    os.makedirs(bdir, exist_ok=True)
    zpath = os.path.join(bdir, f"bench_move_{stamp}.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for m in moves:
            z.write(m["old"], os.path.relpath(m["old"], paths.ROOT))
    log(f"backup zip: {zpath}  ({len(moves)} files)")

    done = []
    try:
        for m in moves:
            src_sha = _sha1(m["old"])
            os.makedirs(os.path.dirname(m["new"]), exist_ok=True)
            if not (os.path.exists(m["new"]) and _sha1(m["new"]) == src_sha):
                with open(m["old"], "rb") as fin, open(m["new"], "wb") as fout:
                    fout.write(fin.read())
                if _sha1(m["new"]) != src_sha:
                    raise RuntimeError(f"copy verify FAILED: {m['old']}")
            os.remove(m["old"])
            done.append({"old": m["old"], "new": m["new"], "sha1": src_sha})
    except Exception as e:
        log(f"!! apply failed mid-way ({e!r}) -- rolling back what was done")
        _undo_records(done, log)
        raise SystemExit(2)

    removed_dirs = 0
    for d in sorted({os.path.dirname(m["old"]) for m in moves}, key=len, reverse=True):
        try:
            if os.path.isdir(d) and not os.listdir(d):
                os.rmdir(d)
                removed_dirs += 1
        except OSError:
            pass

    manifest = {"stamp": stamp, "backup_zip": zpath, "moves": done, "kind": "bench_move"}
    os.makedirs(MIGRATIONS_DIR, exist_ok=True)
    mpath = os.path.join(MIGRATIONS_DIR, f"bench_move_manifest_{stamp}.json")
    json.dump(manifest, open(mpath, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    log(f"=== applied: {len(done)} moved, {removed_dirs} now-empty dir(s) removed. "
        f"manifest -> {mpath} ===")


def _undo_records(moves, log=print):
    for m in reversed(moves):
        os.makedirs(os.path.dirname(m["old"]), exist_ok=True)
        with open(m["new"], "rb") as fin, open(m["old"], "wb") as fout:
            fout.write(fin.read())
        os.remove(m["new"])
        if _sha1(m["old"]) != m["sha1"]:
            log(f"  !! undo hash mismatch: {m['old']}")
    log(f"undo complete: {len(moves)} restored")


def _latest_bench_manifest():
    candidates = sorted(glob.glob(os.path.join(MIGRATIONS_DIR, "bench_move_manifest_*.json"))) \
        if os.path.isdir(MIGRATIONS_DIR) else []
    return candidates[-1] if candidates else None


def undo(manifest_path=None, log=print):
    mpath = manifest_path or _latest_bench_manifest()
    if not mpath or not os.path.exists(mpath):
        log("no bench-move manifest found to undo")
        raise SystemExit(1)
    man = json.load(open(mpath, encoding="utf-8"))
    log(f"undoing manifest: {mpath}")
    _undo_records(man["moves"], log)


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="(default)")
    ap.add_argument("--manifest", default="", help="--undo: manifest to replay (default: newest)")
    a = ap.parse_args()
    if a.undo:
        undo(a.manifest or None)
        return
    moves = build_plan(paths.ROOT)
    summarize(moves)
    if a.apply:
        apply_plan(moves)
    else:
        print("(dry-run: nothing touched -- use --apply after review)")


if __name__ == "__main__":
    main()
