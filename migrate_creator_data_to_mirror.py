#!/usr/bin/env python3
r"""
migrate_creator_data_to_mirror.py -- 2026-08-12 app-folder consolidation, physical migration.

Four independently-gated stages, each --dry-run by DEFAULT (matching migrate_subs_to_mirror.py's
safety model exactly -- nothing is ever touched without an explicit --apply):

  --show-conflicts   read-only. Prints the still-unresolved July sidecar-conflict set (from
                      migrate_subs_to_mirror.py's newest manifest) with both sides' SHA1+mtime for
                      manual review. NEVER auto-resolved -- re-run migrate_subs_to_mirror.py
                      --conflict-policy mirror-wins yourself once you've decided each one.

  --reconcile         archives the pre-existing stale Sasayaki\_wiki\ snapshot and merges any
                      top-level Sasayaki\_data\ file that collides by name with root _data\ (JSON
                      union-merge if safe; otherwise BLOCKS rather than guessing). Must run and be
                      applied before --relocate, since Sasayaki\_data\/_wiki\ already hold
                      pre-existing content on this box.

  (default)           moves app-generated creator-folder sidecars into the mirror: .source.json /
                      .cues.json (per-work, -> paths.art()) and core-realm _avatar.jpg (per-creator,
                      -> <WIKI>/<creator>/_avatar.jpg -- confirmed 2026-08-12: avatars move, app-
                      fetched COVER ART stays beside media, see the plan's classification calls).
                      Same manifest+SHA1-verify+invariant-gate+auto-undo discipline as
                      migrate_subs_to_mirror.py, reusing its primitives directly.

  --relocate          physically moves the _data\/_wiki\ directory TREES into Sasayaki\ (same-
                      volume child-by-child Move-Item -- not copy+verify; this is purely app-owned
                      content with nothing irreplaceable, once --reconcile has cleared the
                      collisions). Writes .layout_migrated as the LAST step, which is what flips
                      every marker-gated reader (paths.py, Show-SubtitlerLog.ps1, resync.sh, the
                      local-wiki skill folder) over to the new location.

Run order: --show-conflicts (informational) -> --reconcile --apply -> (default) --apply ->
--relocate --apply. Each stage's own dry-run output is the review gate before its --apply.

  python migrate_creator_data_to_mirror.py --show-conflicts
  python migrate_creator_data_to_mirror.py --reconcile [--apply]
  python migrate_creator_data_to_mirror.py [--apply] [--include-avatars] [--include-app-covers]
  python migrate_creator_data_to_mirror.py --relocate [--apply]
  python migrate_creator_data_to_mirror.py --undo --stage sidecars|relocate|reconcile [--manifest PATH]
  python migrate_creator_data_to_mirror.py --selftest
"""
import os, sys, re, json, time, argparse, zipfile, glob, shutil

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths
from migrate_subs_to_mirror import (_sha1, MIGRATIONS_DIR, _stamp, _owning_audio,
                                     _latest_manifest as _latest_sub_manifest,
                                     _WALK_SKIP_ROOT as _SUB_WALK_SKIP_ROOT)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
LAYOUT_MARKER = os.path.join(paths.ROOT, "Sasayaki", "_data", ".layout_migrated")

# app-fetched COVER ART is explicitly OUT of scope for this script -- confirmed 2026-08-12: it
# stays beside media (cien_retitle.py --fetch-thumb, booth_thumbs.py, dlsite_covers.py,
# fetch_mahou_thumbs.py output all function as Explorer folder covers, same precedent as
# .subbed.mp4). Only these two sidecar kinds + core-realm avatars are ever in scope here.
_SIDECAR_SUFFIXES = (".source.json", ".cues.json")


# ─────────────────────────────────────────────────────────────────────────────── 5a: conflicts ──
def show_conflicts(log=print):
    """Read-only. Surfaces the still-unresolved July sidecar conflicts for manual review -- the
    same set /health/conflicts.json serves live. Never resolves anything."""
    mpath = _latest_sub_manifest()
    if not mpath:
        log("no migrate_subs_to_mirror.py manifest found under _data/migrations -- nothing to show")
        return []
    man = json.load(open(mpath, encoding="utf-8"))
    conflicts = man.get("skipped", {}).get("conflicts", [])
    log(f"manifest: {mpath}")
    log(f"{len(conflicts)} unresolved conflict(s) -- surfaced for your call, NOT auto-resolved:\n")
    from migrate_subs_to_mirror import _split_suffix, _artifact_name
    rows = []
    for sib in conflicts:
        if not os.path.exists(sib):
            log(f"  (already resolved/moved, skipping: {sib})")
            continue
        fname = os.path.basename(sib)
        stem, sfx = _split_suffix(fname)
        d = os.path.dirname(sib)
        audio = _owning_audio(d, stem) if stem else None
        mirror = paths.art(audio, _artifact_name(sfx, paths.creator_of(audio))) if audio else None
        row = {"sibling": sib, "sibling_sha1": _sha1(sib),
               "sibling_mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(sib)))}
        log(f"  SIBLING  {row['sibling_sha1'][:12]}  {row['sibling_mtime']}  "
            f"{os.path.relpath(sib, paths.ROOT)}")
        if mirror and os.path.exists(mirror):
            row["mirror"] = mirror
            row["mirror_sha1"] = _sha1(mirror)
            row["mirror_mtime"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(mirror)))
            log(f"  MIRROR   {row['mirror_sha1'][:12]}  {row['mirror_mtime']}  "
                f"{os.path.relpath(mirror, paths.DATA)}")
        else:
            row["mirror"] = mirror
            log(f"  MIRROR   (not found at expected path: {mirror})")
        log("")
        rows.append(row)
    log("Resolve one at a time, then re-run: python migrate_subs_to_mirror.py --apply "
        "--conflict-policy mirror-wins  (once you've deleted whichever side you don't want kept).")
    return rows


# ────────────────────────────────────────────────────────────────────────── 5b: reconcile ───────
def build_reconcile_plan(log=print):
    """Diff Sasayaki\\_data\\ and Sasayaki\\_wiki\\'s pre-existing top-level content (this box has
    stray content there predating the migration) against what --relocate will bring in from root
    _data\\/_wiki\\. Generic by name, not hardcoded to any specific file -- whatever collides gets
    handled the same way whenever this runs."""
    plan = {"archive_wiki": None, "merges": [], "dir_merges": [], "blocked": []}
    sasa_wiki = os.path.join(paths.ROOT, "Sasayaki", "_wiki")
    if os.path.isdir(sasa_wiki):
        files = [os.path.join(dp, f) for dp, _, fs in os.walk(sasa_wiki) for f in fs]
        plan["archive_wiki"] = {"path": sasa_wiki, "file_count": len(files),
                                 "sample": [os.path.relpath(p, sasa_wiki) for p in files[:8]]}

    sasa_data = os.path.join(paths.ROOT, "Sasayaki", "_data")
    root_data = os.path.join(paths.ROOT, "_data")
    if os.path.isdir(sasa_data) and os.path.isdir(root_data):
        sasa_names = {n for n in os.listdir(sasa_data) if not n.startswith(".")}
        root_names = {n for n in os.listdir(root_data) if not n.startswith(".")}
        for name in sorted(sasa_names & root_names):
            a, b = os.path.join(sasa_data, name), os.path.join(root_data, name)
            a_isdir, b_isdir = os.path.isdir(a), os.path.isdir(b)
            if a_isdir and b_isdir:
                # both sides are directories of the same name -- safe to merge ONLY if their
                # contents don't overlap by relative path (today's real case: Sasayaki-local
                # logs\ has loose grab/thumb logs, root logs\ only has a listen\ subdir -- zero
                # overlap). A leaf-level path collision falls through to file-by-file handling
                # below via the recursive walk; anything not resolvable there gets blocked.
                a_files = {os.path.relpath(os.path.join(dp, f), a) for dp, _, fs in os.walk(a) for f in fs}
                b_files = {os.path.relpath(os.path.join(dp, f), b) for dp, _, fs in os.walk(b) for f in fs}
                overlap = a_files & b_files
                if not overlap:
                    moves = [{"old": os.path.join(b, rel), "new": os.path.join(a, rel)} for rel in sorted(b_files)]
                    plan["dir_merges"].append({"name": name, "sasayaki_local": a, "root": b, "moves": moves})
                else:
                    plan["blocked"].append({"name": name, "reason": f"directory merge has "
                                            f"{len(overlap)} overlapping relative path(s), e.g. "
                                            f"{sorted(overlap)[0]!r} -- resolve by hand", "a": a, "b": b})
                continue
            if a_isdir or b_isdir:
                plan["blocked"].append({"name": name, "reason": "one side is a directory, the "
                                        "other a file, same name -- resolve by hand", "a": a, "b": b})
                continue
            if _sha1(a) == _sha1(b):
                plan["blocked"].append({"name": name, "reason": "identical content -- dedupe, "
                                        "just delete the Sasayaki-local copy by hand", "a": a, "b": b})
                continue
            merged, ok = _try_json_union_merge(a, b)
            if ok:
                plan["merges"].append({"name": name, "sasayaki_local": a, "root": b, "merged": merged})
            else:
                plan["blocked"].append({"name": name, "reason": "not a safely-mergeable JSON pair "
                                        "(non-JSON, or overlapping keys with different values) -- "
                                        "resolve by hand", "a": a, "b": b})
    return plan


def _try_json_union_merge(path_a, path_b):
    """Union-merge two JSON dicts one level deep: keys unique to either side pass through; a key
    present in both is merged the same way if both values are dicts (recursing exactly one more
    level, since today's known case -- cien_articles.json's per-cien-id date maps -- is two levels
    deep), else it must be identical on both sides. Returns (merged_dict_or_None, ok)."""
    try:
        a = json.load(open(path_a, encoding="utf-8"))
        b = json.load(open(path_b, encoding="utf-8"))
    except Exception:
        return None, False
    if not isinstance(a, dict) or not isinstance(b, dict):
        return None, False

    def merge_level(x, y, depth):
        out = dict(x)
        for k, v in y.items():
            if k not in out:
                out[k] = v
            elif out[k] == v:
                continue
            elif isinstance(out[k], dict) and isinstance(v, dict) and depth > 0:
                merged, ok = merge_level(out[k], v, depth - 1)
                if not ok:
                    return None, False
                out[k] = merged
            else:
                return None, False   # genuine leaf conflict -- do not guess
        return out, True

    return merge_level(a, b, depth=1)


def apply_reconcile(plan, log=print):
    if plan["blocked"]:
        log("!! BLOCKED -- the following need a manual decision before --reconcile can proceed:")
        for b in plan["blocked"]:
            log(f"    {b['name']}: {b['reason']}\n      a: {b['a']}\n      b: {b['b']}")
        raise SystemExit(1)

    stamp = _stamp()
    bdir = os.path.join(APP_DIR, "_backups")
    os.makedirs(bdir, exist_ok=True)
    zpath = os.path.join(bdir, f"reconcile_{stamp}.zip")
    ops = {"stamp": stamp, "backup_zip": zpath, "archived_wiki": None, "merges": [], "dir_merges": []}

    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        if plan["archive_wiki"]:
            wpath = plan["archive_wiki"]["path"]
            for dp, _, fs in os.walk(wpath):
                for f in fs:
                    p = os.path.join(dp, f)
                    z.write(p, os.path.relpath(p, paths.ROOT))
        for m in plan["merges"]:
            z.write(m["sasayaki_local"], os.path.relpath(m["sasayaki_local"], paths.ROOT))
            z.write(m["root"], os.path.relpath(m["root"], paths.ROOT))
        for dm in plan["dir_merges"]:
            for mv in dm["moves"]:
                z.write(mv["old"], os.path.relpath(mv["old"], paths.ROOT))
    log(f"backup zip: {zpath}")

    if plan["archive_wiki"]:
        src = plan["archive_wiki"]["path"]
        dst = os.path.join(paths.ROOT, "Sasayaki", f"_wiki_stale_{stamp}")
        shutil.move(src, dst)
        ops["archived_wiki"] = {"from": src, "to": dst}
        log(f"archived stale wiki snapshot: {src} -> {dst}")

    for m in plan["merges"]:
        json.dump(m["merged"], open(m["root"], "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        os.remove(m["sasayaki_local"])
        ops["merges"].append({"name": m["name"], "sasayaki_local": m["sasayaki_local"], "root": m["root"]})
        log(f"merged: {m['name']}  (union written to root copy, Sasayaki-local copy removed)")

    for dm in plan["dir_merges"]:
        done_moves = []
        for mv in dm["moves"]:
            os.makedirs(os.path.dirname(mv["new"]), exist_ok=True)
            shutil.move(mv["old"], mv["new"])
            done_moves.append(mv)
        # remove now-empty subdirectories left behind on the root side (deepest first)
        emptied = sorted({os.path.dirname(mv["old"]) for mv in dm["moves"]}, key=len, reverse=True)
        for d in emptied:
            try:
                while os.path.isdir(d) and not os.listdir(d) and os.path.normcase(d) != os.path.normcase(dm["root"]):
                    parent = os.path.dirname(d)
                    os.rmdir(d)
                    d = parent
            except OSError:
                pass
        if os.path.isdir(dm["root"]) and not os.listdir(dm["root"]):
            os.rmdir(dm["root"])
        ops["dir_merges"].append({"name": dm["name"], "sasayaki_local": dm["sasayaki_local"],
                                  "root": dm["root"], "moves": done_moves})
        log(f"merged dir: {dm['name']}  ({len(done_moves)} file(s) absorbed from root into "
            f"the Sasayaki-local copy, no overlap -- root's now-empty {dm['name']}\\ removed)")

    os.makedirs(MIGRATIONS_DIR, exist_ok=True)
    mpath = os.path.join(MIGRATIONS_DIR, f"reconcile_manifest_{stamp}.json")
    json.dump(ops, open(mpath, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    log(f"=== reconcile applied. manifest -> {mpath} ===")


def undo_reconcile(manifest_path, log=print):
    man = json.load(open(manifest_path, encoding="utf-8"))
    if man.get("archived_wiki"):
        a = man["archived_wiki"]
        if os.path.isdir(a["to"]) and not os.path.exists(a["from"]):
            shutil.move(a["to"], a["from"])
            log(f"restored: {a['to']} -> {a['from']}")
    zpath = man.get("backup_zip")
    for m in man.get("merges", []):
        if zpath and os.path.exists(zpath):
            with zipfile.ZipFile(zpath) as z:
                z.extract(os.path.relpath(m["sasayaki_local"], paths.ROOT).replace(os.sep, "/"), paths.ROOT)
                z.extract(os.path.relpath(m["root"], paths.ROOT).replace(os.sep, "/"), paths.ROOT)
            log(f"restored both sides of merge: {m['name']}")
    for dm in man.get("dir_merges", []):
        for mv in reversed(dm["moves"]):
            os.makedirs(os.path.dirname(mv["old"]), exist_ok=True)
            shutil.move(mv["new"], mv["old"])
        log(f"restored dir merge: {dm['name']}  ({len(dm['moves'])} file(s) moved back to root)")
    log("reconcile undo complete")


# ────────────────────────────────────────────────────────────────────── 5c: sidecar moves ───────
def _iter_creator_sidecars(root, include_avatars=True):
    """Yield {'old','new','kind'} for every app-generated creator-folder sidecar in scope:
    .source.json/.cues.json (per-work) and, if include_avatars, core-realm _avatar.jpg
    (per-creator). Reuses migrate_subs_to_mirror.py's own root-level skip set for consistency."""
    for dp, dns, fs in os.walk(root):
        if os.path.normcase(dp) == os.path.normcase(root):
            dns[:] = [d for d in dns if d not in _SUB_WALK_SKIP_ROOT]
        dns[:] = [d for d in dns if not d.startswith((".", "_"))]
        if os.path.normcase(dp).startswith(os.path.normcase(paths.DERIVED)):
            continue
        for f in fs:
            for sfx in _SIDECAR_SUFFIXES:
                if f.lower().endswith(sfx):
                    stem = f[: -len(sfx)]
                    audio = _owning_audio(dp, stem)
                    if audio:
                        art_name = sfx.lstrip(".")   # "source.json" / "cues.json"
                        yield {"old": os.path.join(dp, f), "new": paths.art(audio, art_name),
                               "kind": sfx}
                    break
        if include_avatars and os.path.normcase(dp) != os.path.normcase(root) \
           and os.path.dirname(dp) == root and "_avatar.jpg" in fs:
            creator = os.path.basename(dp)
            yield {"old": os.path.join(dp, "_avatar.jpg"),
                   "new": os.path.join(paths.WIKI, creator, "_avatar.jpg"), "kind": "_avatar.jpg"}


def build_sidecar_plan(root, include_avatars=True, log=print):
    moves = []
    for m in _iter_creator_sidecars(root, include_avatars):
        if os.path.exists(m["new"]) and _sha1(m["new"]) == _sha1(m["old"]):
            m["dedupe"] = True
        moves.append(m)
    return moves


def summarize_sidecars(moves, log=print):
    from collections import Counter
    per_kind = Counter(m["kind"] for m in moves)
    log(f"planned sidecar moves: {len(moves)}")
    for k, n in per_kind.most_common():
        log(f"    {n:5}  {k}")


def _find_meta(m):
    """Mirror-first-then-legacy resolution for a sidecar, mirroring paths.find_sub()'s shape --
    used only by this script's own invariant gate."""
    return m["new"] if os.path.exists(m["new"]) else (m["old"] if os.path.exists(m["old"]) else None)


def apply_sidecar_plan(moves, log=print):
    stamp = _stamp()
    pre = sum(1 for m in moves if _find_meta(m))
    bdir = os.path.join(APP_DIR, "_backups")
    os.makedirs(bdir, exist_ok=True)
    zpath = os.path.join(bdir, f"sidecar_migration_{stamp}.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for m in moves:
            z.write(m["old"], os.path.relpath(m["old"], paths.ROOT))
    log(f"backup zip: {zpath}  ({len(moves)} files)")

    done = []
    try:
        for m in moves:
            src_sha = _sha1(m["old"])
            if not m.get("dedupe"):
                os.makedirs(os.path.dirname(m["new"]), exist_ok=True)
                with open(m["old"], "rb") as fin, open(m["new"], "wb") as fout:
                    fout.write(fin.read())
                if _sha1(m["new"]) != src_sha:
                    raise RuntimeError(f"copy verify FAILED: {m['old']}")
            os.remove(m["old"])
            done.append({"old": m["old"], "new": m["new"], "sha1": src_sha,
                        "kind": m["kind"], "dedupe": bool(m.get("dedupe"))})
    except Exception as e:
        log(f"!! apply failed mid-way ({e!r}) -- rolling back what was done")
        _undo_sidecar_records(done, zpath, log)
        raise SystemExit(2)

    post = sum(1 for m in moves if _find_meta(m))
    manifest = {"stamp": stamp, "backup_zip": zpath, "moves": done,
                "invariant": {"pre": pre, "post": post}}
    os.makedirs(MIGRATIONS_DIR, exist_ok=True)
    mpath = os.path.join(MIGRATIONS_DIR, f"sidecar_migration_manifest_{stamp}.json")
    json.dump(manifest, open(mpath, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    if post < pre:
        log(f"!! INVARIANT VIOLATION -- {pre} resolvable before, {post} after. AUTO-UNDO.")
        _undo_sidecar_records(done, zpath, log)
        raise SystemExit(3)
    log(f"=== applied: {len(done)} sidecars moved. manifest -> {mpath} ===")


def _undo_sidecar_records(moves, zpath, log=print):
    for m in reversed(moves):
        os.makedirs(os.path.dirname(m["old"]), exist_ok=True)
        with open(m["new"], "rb") as fin, open(m["old"], "wb") as fout:
            fout.write(fin.read())
        if not m.get("dedupe"):
            os.remove(m["new"])
        if _sha1(m["old"]) != m["sha1"]:
            log(f"  !! undo hash mismatch: {m['old']}")
    log(f"undo complete: {len(moves)} sidecars restored")


def _latest_sidecar_manifest():
    c = sorted(glob.glob(os.path.join(MIGRATIONS_DIR, "sidecar_migration_manifest_*.json")))
    return c[-1] if c else None


# ─────────────────────────────────────────────────────────────────────── 5d: relocate ───────────
def build_relocate_plan(log=print):
    """Plan the _data\\/_wiki\\ directory-tree relocation. Must run AFTER --reconcile --apply has
    cleared any top-level collisions -- refuses to plan if either still exists (see the check in
    apply_relocate)."""
    plan = {"data_children": [], "wiki_children": []}
    root_data = os.path.join(paths.ROOT, "_data")
    root_wiki = os.path.join(paths.ROOT, "_wiki")
    sasa_data = os.path.join(paths.ROOT, "Sasayaki", "_data")
    sasa_wiki = os.path.join(paths.ROOT, "Sasayaki", "_wiki")
    if os.path.isdir(root_data):
        for name in sorted(os.listdir(root_data)):
            plan["data_children"].append({"old": os.path.join(root_data, name),
                                          "new": os.path.join(sasa_data, name)})
    if os.path.isdir(root_wiki):
        for name in sorted(os.listdir(root_wiki)):
            plan["wiki_children"].append({"old": os.path.join(root_wiki, name),
                                          "new": os.path.join(sasa_wiki, name)})
    return plan


def apply_relocate(plan, log=print):
    reconcile = build_reconcile_plan(log=lambda *a: None)
    if reconcile["archive_wiki"] or reconcile["merges"] or reconcile["blocked"]:
        log("!! --reconcile has not been fully applied yet (stale wiki snapshot or a top-level "
            "collision still present) -- run `--reconcile --apply` first, or --relocate would "
            "silently overwrite/clobber pre-existing Sasayaki\\_data\\/_wiki\\ content.")
        raise SystemExit(1)

    stamp = _stamp()
    os.makedirs(os.path.join(paths.ROOT, "Sasayaki", "_data"), exist_ok=True)
    os.makedirs(os.path.join(paths.ROOT, "Sasayaki", "_wiki"), exist_ok=True)
    done = []
    try:
        for m in plan["data_children"] + plan["wiki_children"]:
            if os.path.exists(m["new"]):
                raise RuntimeError(f"destination already exists, refusing to overwrite: {m['new']}")
            shutil.move(m["old"], m["new"])
            done.append(m)
            log(f"moved: {os.path.relpath(m['old'], paths.ROOT)} -> {os.path.relpath(m['new'], paths.ROOT)}")
    except Exception as e:
        log(f"!! relocate failed mid-way ({e!r}) -- rolling back what was done")
        for m in reversed(done):
            shutil.move(m["new"], m["old"])
        raise SystemExit(2)

    # Write this manifest to the NEW location explicitly -- NOT via MIGRATIONS_DIR/paths.DATA,
    # which is marker-gated and still resolves to the OLD (now-empty) root at this point in
    # execution (the marker isn't written until below). Resolving it dynamically here would
    # os.makedirs a fresh, empty _data\migrations\ shell right back at the old root the instant
    # after the move loop just emptied it -- exactly the bug this comment is warning off.
    new_migrations_dir = os.path.join(paths.ROOT, "Sasayaki", "_data", "migrations")
    os.makedirs(new_migrations_dir, exist_ok=True)
    manifest = {"stamp": stamp, "moves": done}
    mpath = os.path.join(new_migrations_dir, f"layout_migration_{stamp}.json")
    json.dump(manifest, open(mpath, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    # remove the now-empty shells (never force-remove a non-empty dir -- if something's still in
    # there, that's a bug in this script, not something to paper over by deleting it)
    for shell in (os.path.join(paths.ROOT, "_data"), os.path.join(paths.ROOT, "_wiki")):
        try:
            if os.path.isdir(shell) and not os.listdir(shell):
                os.rmdir(shell)
        except OSError:
            pass

    # LAST step, only once everything above succeeded: flip the marker every reader is gated on.
    with open(LAYOUT_MARKER, "w", encoding="utf-8") as f:
        f.write(f"migrated {stamp}\n")
    log(f"=== relocate applied: {len(done)} top-level entries moved. "
        f"manifest -> {mpath}. marker written -> {LAYOUT_MARKER} ===")


def undo_relocate(manifest_path, log=print):
    man = json.load(open(manifest_path, encoding="utf-8"))
    if os.path.exists(LAYOUT_MARKER):
        os.remove(LAYOUT_MARKER)
        log(f"removed marker: {LAYOUT_MARKER}")
    os.makedirs(os.path.join(paths.ROOT, "_data"), exist_ok=True)
    os.makedirs(os.path.join(paths.ROOT, "_wiki"), exist_ok=True)
    for m in reversed(man["moves"]):
        shutil.move(m["new"], m["old"])
        log(f"restored: {m['new']} -> {m['old']}")
    log("relocate undo complete")


def _latest_layout_manifest():
    c = sorted(glob.glob(os.path.join(MIGRATIONS_DIR, "layout_migration_*.json")))
    return c[-1] if c else None


# ──────────────────────────────────────────────────────────────────────────── selftest ──────────
def selftest():
    """Offline, synthetic fixture -- exercises the sidecar-move and relocate code paths (not
    reconcile/show-conflicts, which need a real migrate_subs_to_mirror.py manifest to be
    meaningful) against a temp dir via SASAYAKI_ROOT/SASAYAKI_DATA env override, same discipline
    as migrate_subs_to_mirror.py --selftest."""
    import tempfile, subprocess
    td = tempfile.mkdtemp(prefix="datamig_")
    ok = True
    try:
        def w(rel, body="x"):
            p = os.path.join(td, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            open(p, "w", encoding="utf-8").write(body)
            return p
        w("CreatorA/work1/work1.mp3", "AUDIO")
        w("CreatorA/work1/work1.source.json", '{"platform":"fanbox"}')
        w("CreatorA/work1/work1.cues.json", '{"cues":[]}')
        w("CreatorA/_avatar.jpg", "AVATARBYTES")
        w("CreatorA/work1/cover.jpg", "COVER-STAYS")   # NOT a sidecar -- must be left untouched

        env = {**os.environ, "SASAYAKI_ROOT": td, "SASAYAKI_DATA": os.path.join(td, "_data"),
               "PYTHONIOENCODING": "utf-8"}
        me = os.path.abspath(__file__)
        run = lambda *a: subprocess.run([sys.executable, me, *a], env=env,
                                        capture_output=True, text=True, encoding="utf-8")

        r = run("--dry-run")
        checks = [("dry-run exits 0", r.returncode == 0),
                  ("3 sidecar moves planned", "planned sidecar moves: 3" in r.stdout)]

        r2 = run("--apply")
        mirror_src = os.path.join(td, "_data", "derived", "CreatorA", "work1", "source.json")
        mirror_cue = os.path.join(td, "_data", "derived", "CreatorA", "work1", "cues.json")
        mirror_av = os.path.join(td, "_wiki", "CreatorA", "_avatar.jpg")
        cover_untouched = os.path.join(td, "CreatorA", "work1", "cover.jpg")
        checks += [
            ("apply exits 0", r2.returncode == 0),
            ("source.json in mirror", os.path.exists(mirror_src)),
            ("cues.json in mirror", os.path.exists(mirror_cue)),
            ("avatar in wiki mirror", os.path.exists(mirror_av)),
            ("sibling source.json gone", not os.path.exists(os.path.join(td, "CreatorA", "work1", "work1.source.json"))),
            ("sibling avatar gone", not os.path.exists(os.path.join(td, "CreatorA", "_avatar.jpg"))),
            ("cover.jpg untouched (not a sidecar)", os.path.exists(cover_untouched)
                and open(cover_untouched, encoding="utf-8").read() == "COVER-STAYS"),
        ]

        r3 = run("--undo", "--stage", "sidecars")
        checks += [
            ("undo exits 0", r3.returncode == 0),
            ("sibling source.json restored", os.path.exists(os.path.join(td, "CreatorA", "work1", "work1.source.json"))),
            ("sibling avatar restored", os.path.exists(os.path.join(td, "CreatorA", "_avatar.jpg"))),
            ("mirror copy cleaned up", not os.path.exists(mirror_src)),
        ]

        # --relocate exercises paths.py's marker-gated DATA/WIKI resolution, which only works if
        # SASAYAKI_DATA is NOT pinned in the env (an explicit env var always wins over the
        # marker-gated default, by design) -- a separate env/run2 for this section, unlike the
        # sidecar-move checks above which don't touch that logic and can keep SASAYAKI_DATA pinned.
        env2 = {**os.environ, "SASAYAKI_ROOT": td, "PYTHONIOENCODING": "utf-8"}
        env2.pop("SASAYAKI_DATA", None)
        run2 = lambda *a: subprocess.run([sys.executable, me, *a], env=env2,
                                         capture_output=True, text=True, encoding="utf-8")

        # --relocate: needs --reconcile clear first (no stray content in this fixture, so it's a no-op)
        os.makedirs(os.path.join(td, "_data", "somesubdir"), exist_ok=True)
        open(os.path.join(td, "_data", "somesubdir", "f.txt"), "w").write("hi")
        r4 = run2("--relocate", "--dry-run")
        r5 = run2("--relocate", "--apply")
        relocated = os.path.join(td, "Sasayaki", "_data", "somesubdir", "f.txt")
        marker = os.path.join(td, "Sasayaki", "_data", ".layout_migrated")
        checks += [
            ("relocate dry-run exits 0", r4.returncode == 0),
            ("relocate apply exits 0", r5.returncode == 0),
            ("child dir relocated", os.path.exists(relocated)),
            ("old _data shell removed", not os.path.exists(os.path.join(td, "_data"))),
            ("marker written", os.path.exists(marker)),
        ]

        r6 = run2("--undo", "--stage", "relocate")
        checks += [
            ("relocate-undo exits 0", r6.returncode == 0),
            ("child dir restored to root", os.path.exists(os.path.join(td, "_data", "somesubdir", "f.txt"))),
            ("marker removed", not os.path.exists(marker)),
        ]

        for name, passed in checks:
            ok &= passed
            print(f"  {'OK ' if passed else 'FAIL'} {name}")
        if not ok:
            print("--- dry-run stdout ---\n" + r.stdout[-1000:])
            print("--- apply stdout ---\n" + r2.stdout[-1000:])
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print(f"selftest: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


# ──────────────────────────────────────────────────────────────────────────────────── main ──────
def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    g.add_argument("--selftest", action="store_true")
    g.add_argument("--show-conflicts", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="(default)")
    ap.add_argument("--reconcile", action="store_true", help="stage: archive stale Sasayaki\\_wiki\\, merge colliding top-level Sasayaki\\_data\\ files")
    ap.add_argument("--relocate", action="store_true", help="stage: move the _data\\/_wiki\\ directory trees into Sasayaki\\, write the completion marker")
    ap.add_argument("--include-avatars", action="store_true", default=True, help="default: on (2026-08-12 classification call -- avatars move)")
    ap.add_argument("--no-include-avatars", dest="include_avatars", action="store_false")
    ap.add_argument("--include-app-covers", action="store_true", default=False, help="default: off (2026-08-12 classification call -- app-fetched cover art stays beside media)")
    ap.add_argument("--stage", choices=["sidecars", "reconcile", "relocate"], default="sidecars", help="--undo: which stage's newest manifest to replay")
    ap.add_argument("--manifest", default="", help="--undo: explicit manifest path (default: newest for --stage)")
    a = ap.parse_args()

    if a.selftest:
        raise SystemExit(selftest())
    if a.show_conflicts:
        show_conflicts()
        return
    if a.undo:
        mpath = a.manifest or None
        if a.stage == "sidecars":
            mpath = mpath or _latest_sidecar_manifest()
            if not mpath:
                print("no sidecar-migration manifest found"); raise SystemExit(1)
            man = json.load(open(mpath, encoding="utf-8"))
            _undo_sidecar_records(man["moves"], man.get("backup_zip"))
        elif a.stage == "reconcile":
            mpath = mpath or sorted(glob.glob(os.path.join(MIGRATIONS_DIR, "reconcile_manifest_*.json")))[-1:]
            mpath = mpath[0] if isinstance(mpath, list) and mpath else mpath
            if not mpath:
                print("no reconcile manifest found"); raise SystemExit(1)
            undo_reconcile(mpath)
        elif a.stage == "relocate":
            mpath = mpath or _latest_layout_manifest()
            if not mpath:
                print("no layout-migration manifest found"); raise SystemExit(1)
            undo_relocate(mpath)
        return

    if a.reconcile:
        plan = build_reconcile_plan()
        print(f"archive stale wiki: {plan['archive_wiki']}")
        print(f"safe JSON merges: {len(plan['merges'])}")
        for m in plan["merges"]:
            print(f"    {m['name']}")
        print(f"safe directory merges (no overlapping files): {len(plan['dir_merges'])}")
        for dm in plan["dir_merges"]:
            print(f"    {dm['name']}  ({len(dm['moves'])} file(s) to absorb from root)")
        print(f"BLOCKED (need manual resolution): {len(plan['blocked'])}")
        for b in plan["blocked"]:
            print(f"    {b['name']}: {b['reason']}")
        if a.apply:
            apply_reconcile(plan)
        else:
            print("(dry-run: nothing touched -- use --reconcile --apply after review)")
        return

    if a.relocate:
        plan = build_relocate_plan()
        print(f"planned _data children to move: {len(plan['data_children'])}")
        print(f"planned _wiki children to move: {len(plan['wiki_children'])}")
        if a.apply:
            apply_relocate(plan)
        else:
            print("(dry-run: nothing touched -- use --relocate --apply after review)")
        return

    # default stage: creator-folder sidecar moves
    if a.include_app_covers:
        print("NOTE: --include-app-covers has no effect yet -- app-fetched cover art is out of "
              "scope for this script's move logic entirely (confirmed: stays beside media). "
              "This flag exists only to make that an explicit, visible choice in the command line.")
    moves = build_sidecar_plan(paths.ROOT, include_avatars=a.include_avatars)
    summarize_sidecars(moves)
    if a.apply:
        apply_sidecar_plan(moves)
    else:
        print("(dry-run: nothing touched -- use --apply after review)")


if __name__ == "__main__":
    main()
