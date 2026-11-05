#!/usr/bin/env python3
r"""
clean_mirror_junk.py -- remove unresolvable junk that accumulated in the _data\derived mirror
before the 2026-08 cleanup (see translate_subs.py's old en_legacy bug, and vtt output that was
retired 2026-07-03 but kept getting written by a few stragglers). None of these filenames are
reachable via paths.find_sub()/resolve_tier() -- nothing in the app can ever read them.

Categories (each backed up to a zip before deletion):
  *.vtt              -- vtt was retired; the player serves JSON cues, regenerable from srt.
  ja.srt.redo.vtt     -- temp junk from old redo runs, vtt twin of a .redo.new target.
  ja.srt.en.srt       -- the translate_subs.py en_legacy junk-name pattern (see that file's
                          2026-08 fix). If the work has no real en.srt, this is RENAMED to en.srt
                          (its content is a legitimate translation, just misnamed) instead of
                          deleted; if a real en.srt already exists, it's compared by SHA1 and only
                          deleted if identical, else left alone and flagged for manual review.
  *.sync-conflict-*   -- Syncthing conflict copies. Deleted only if byte-identical (SHA1) to the
                          work's real (non-conflict) file of the same kind; otherwise kept and
                          flagged -- a genuinely different conflict copy is not junk, it's a
                          decision for a human.

Defaults to --dry-run (prints what WOULD happen, touches nothing); pass --apply to act.
Reuses migrate_subs_to_mirror.py's SHA1 helper and the _data\migrations\ manifest convention.

  python clean_mirror_junk.py              # dry run
  python clean_mirror_junk.py --apply
  python clean_mirror_junk.py --undo [--manifest PATH]
"""
import os, sys, re, json, argparse, zipfile, glob

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths
from migrate_subs_to_mirror import _sha1, MIGRATIONS_DIR, _stamp

APP_DIR = os.path.dirname(os.path.abspath(__file__))
_SYNC_CONFLICT = re.compile(r"\.sync-conflict-\d{8}-\d{6}-[A-Z0-9]+", re.I)


def _real_kind_for_conflict(fname):
    """'foo.sync-conflict-20260728-120000-ABCDEFG.ja.srt' -> 'ja.srt' (the real kind it's a
    conflict copy OF, so we can find the work's non-conflict file of the same kind)."""
    return _SYNC_CONFLICT.sub("", fname)


def build_plan(derived_root):
    """Returns dict of category -> list of {old, [new], [reason]} dicts. Nothing touched."""
    plan = {"vtt": [], "redo_vtt": [], "ja_en_srt_rename": [], "ja_en_srt_dupe": [],
            "ja_en_srt_flagged": [], "sync_conflict_dupe": [], "sync_conflict_flagged": []}
    for dp, _dn, fs in os.walk(derived_root):
        for f in fs:
            full = os.path.join(dp, f)
            low = f.lower()
            if low == "ja.srt.redo.vtt":
                plan["redo_vtt"].append({"old": full})
            elif low.endswith(".vtt"):
                plan["vtt"].append({"old": full})
            elif low == "ja.srt.en.srt":
                real_en = os.path.join(dp, "en.srt")
                if not os.path.exists(real_en):
                    plan["ja_en_srt_rename"].append({"old": full, "new": real_en})
                elif _sha1(full) == _sha1(real_en):
                    plan["ja_en_srt_dupe"].append({"old": full})
                else:
                    plan["ja_en_srt_flagged"].append({"old": full, "reason": f"differs from {real_en}"})
            elif _SYNC_CONFLICT.search(f):
                real_kind = _real_kind_for_conflict(f)
                real = os.path.join(dp, real_kind)
                if os.path.exists(real) and _sha1(full) == _sha1(real):
                    plan["sync_conflict_dupe"].append({"old": full})
                else:
                    plan["sync_conflict_flagged"].append(
                        {"old": full, "reason": f"no identical '{real_kind}' to compare against" if
                         not os.path.exists(real) else f"differs from {real}"})
    return plan


def summarize(plan, log=print):
    log(f"vtt to remove:              {len(plan['vtt'])}")
    log(f"ja.srt.redo.vtt to remove:  {len(plan['redo_vtt'])}")
    log(f"ja.srt.en.srt -> rename:    {len(plan['ja_en_srt_rename'])}  (no real en.srt exists yet)")
    log(f"ja.srt.en.srt -> dupe-del:  {len(plan['ja_en_srt_dupe'])}  (identical to real en.srt)")
    log(f"ja.srt.en.srt FLAGGED:      {len(plan['ja_en_srt_flagged'])}  (differs -- left alone)")
    log(f"sync-conflict -> dupe-del:  {len(plan['sync_conflict_dupe'])}")
    log(f"sync-conflict FLAGGED:      {len(plan['sync_conflict_flagged'])}  (left alone)")
    for k in ("ja_en_srt_flagged", "sync_conflict_flagged"):
        for e in plan[k][:10]:
            log(f"    !{k}: {os.path.relpath(e['old'], paths.DERIVED)}  ({e['reason']})")


def apply_plan(plan, log=print):
    stamp = _stamp()
    to_backup = (plan["vtt"] + plan["redo_vtt"] + plan["ja_en_srt_dupe"] +
                 plan["sync_conflict_dupe"] + plan["ja_en_srt_rename"])
    bdir = os.path.join(APP_DIR, "_backups")
    os.makedirs(bdir, exist_ok=True)
    zpath = os.path.join(bdir, f"mirror_junk_clean_{stamp}.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for e in to_backup:
            z.write(e["old"], os.path.relpath(e["old"], paths.ROOT))
    log(f"backup zip: {zpath}  ({len(to_backup)} files)")

    done = {"deleted": [], "renamed": []}
    for e in plan["vtt"] + plan["redo_vtt"] + plan["ja_en_srt_dupe"] + plan["sync_conflict_dupe"]:
        sha = _sha1(e["old"])
        os.remove(e["old"])
        done["deleted"].append({"old": e["old"], "sha1": sha})
    for e in plan["ja_en_srt_rename"]:
        sha = _sha1(e["old"])
        os.rename(e["old"], e["new"])
        done["renamed"].append({"old": e["old"], "new": e["new"], "sha1": sha})

    manifest = {"stamp": stamp, "backup_zip": zpath, "deleted": done["deleted"],
                "renamed": done["renamed"], "kind": "mirror_junk_clean"}
    os.makedirs(MIGRATIONS_DIR, exist_ok=True)
    mpath = os.path.join(MIGRATIONS_DIR, f"mirror_junk_clean_manifest_{stamp}.json")
    json.dump(manifest, open(mpath, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    log(f"=== applied: {len(done['deleted'])} deleted, {len(done['renamed'])} renamed. "
        f"manifest -> {mpath} ===")


def _latest_manifest():
    candidates = sorted(glob.glob(os.path.join(MIGRATIONS_DIR, "mirror_junk_clean_manifest_*.json"))) \
        if os.path.isdir(MIGRATIONS_DIR) else []
    return candidates[-1] if candidates else None


def undo(manifest_path=None, log=print):
    mpath = manifest_path or _latest_manifest()
    if not mpath or not os.path.exists(mpath):
        log("no mirror-junk-clean manifest found to undo")
        raise SystemExit(1)
    man = json.load(open(mpath, encoding="utf-8"))
    for r in man.get("renamed", []):
        if os.path.exists(r["new"]):
            os.rename(r["new"], r["old"])
    if man.get("deleted") and os.path.exists(man.get("backup_zip", "")):
        with zipfile.ZipFile(man["backup_zip"]) as z:
            for d in man["deleted"]:
                rel = os.path.relpath(d["old"], paths.ROOT)
                z.extract(rel.replace(os.sep, "/"), paths.ROOT)
                if _sha1(d["old"]) != d["sha1"]:
                    log(f"  !! undo hash mismatch: {d['old']}")
    log(f"undo complete: {len(man.get('deleted', []))} restored, {len(man.get('renamed', []))} un-renamed")


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="(default)")
    ap.add_argument("--manifest", default="")
    a = ap.parse_args()
    if a.undo:
        undo(a.manifest or None)
        return
    plan = build_plan(paths.DERIVED)
    summarize(plan)
    if a.apply:
        apply_plan(plan)
    else:
        print("(dry-run: nothing touched -- use --apply after review)")


if __name__ == "__main__":
    main()
