#!/usr/bin/env python3
r"""
migrate_subs_to_mirror.py -- the Derived Layer migration (2026-07-03 design).

Moves every Sasayaki-GENERATED subtitle out of the library folders into the derived mirror
(_data/derived/...), so the source tree holds only what the owner and the creators put there.
Deleting the mirror then returns a pristine library. Originals (audio in every shipped format,
creator thumbnails, description/台本 .txt, everything DLsite shipped) are NEVER touched.

Safety model:
  - --dry-run (DEFAULT): prints the full plan -- moves, vtt removals, collisions, conflicts,
    orphans -- and writes the plan manifest. Nothing is touched.
  - --apply: step-0 zip of every file to be moved or removed -> Sasayaki/_backups/; then per
    file copy -> SHA1 verify -> delete sibling. Readers never lose a sub: find_sub() checks the
    mirror FIRST, so from the instant the copy lands it's already the one being read.
  - INVARIANT GATE: the number of works whose ja.srt / en.srt resolves (via find_sub) must be
    IDENTICAL before and after. Any mismatch -> automatic undo + non-zero exit.
  - --undo: replays the manifest in reverse (moves copied back, removed vtt restored from the
    backup zip, mirror copies cleaned) -- byte-identical restoration.
  - --selftest: builds a synthetic mini-library in a temp dir and exercises the REAL code paths
    verbatim by re-invoking this script in a subprocess with SASAYAKI_ROOT/SASAYAKI_DATA
    pointed at the fixture (paths.py reads those at import).

What moves / what doesn't:
  MOVE   *.ja.srt / *.en.srt / *.zh.srt, *.rseg.*, *.learn.srt  -> art(audio, <suffix>)
  MOVE   untagged *.srt (early script->srt conversions of the creator's .txt; the .txt stays)
         -> art(audio, 'script.srt'), provenance class 'script-timed'
  REMOVE *.vtt twins (nothing consumes vtt -- the player serves JSON cues; regenerable from srt)
         backed up in the zip first
  SKIP   collisions (two audios mapping to one mirror dest), conflicts (dest exists with
         different content), orphans (sub with no matching audio) -- all listed, never touched
"""
import os, sys, json, time, argparse, hashlib, zipfile, glob

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

APP_DIR = os.path.dirname(os.path.abspath(__file__))
# Timestamped manifests (one per apply) live under migrations/; the original 2026-07-03 fixed-slot
# file is kept only as a fallback for `--undo` when no timestamped manifest exists yet.
MIGRATIONS_DIR = os.path.join(paths.DATA, "migrations")
LEGACY_MANIFEST = os.path.join(paths.DATA, "migration_manifest.json")

# suffixes we own, longest-first so the greedy strip finds the most specific one. Anything with an
# extra tag (.official./.claude./.s1.) MUST sit above the plain .ja.srt/.en.srt/... entries below
# it, or the greedy match strips only the trailing '.ja.srt' and leaves the tag stuck to the stem
# (this exact bug is why 266 Creator12 .ko.srt files were misfiled as orphans before .ko.srt/.ko.vtt
# were added here: with no entry for them the generic '.srt' catch-all matched first, producing a
# stem of "X.ko" that no audio file owns).
_SUFFIXES = (
    ".rseg.ja.srt", ".rseg.en.srt", ".rseg.zh.srt", ".rseg.ja.vtt", ".rseg.en.vtt",
    ".learn.srt", ".learn.vtt",
    ".official.ja.srt", ".official.en.srt", ".official.ko.srt",
    ".claude.ja.srt", ".claude.en.srt",
    ".s1.ja.srt", ".s1.en.srt",
    ".ja.srt", ".en.srt", ".zh.srt", ".ko.srt", ".ja.vtt", ".en.vtt", ".zh.vtt", ".ko.vtt",
    ".srt", ".vtt",
)
# library-root dirs the walk must skip. NOTE: DLsite is deliberately NOT skipped here
# (unlike iter_works) -- its Sasayaki-made subs migrate too.
_WALK_SKIP_ROOT = {"_data", "_wiki", "Sasayaki", "_secrets", "_remote", "covers", "models",
                   "_font_backup", "fonts", "_backups", "_jobs", "_test", "_cien_staging",
                   "_tools", "_lang_backup"}


def _sha1(p):
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _split_suffix(fname):
    """(stem, suffix) using the longest matching owned suffix, else (None, None)."""
    low = fname.lower()
    for sfx in _SUFFIXES:
        if low.endswith(sfx):
            return fname[: -len(sfx)], sfx
    return None, None


# owning-media lookup: audio exts + video containers the subs were transcribed from
# (.avi = the Cat Cafe multi-language product's videos; not in paths.AUD)
_MEDIA = tuple(paths.AUD) + (".avi", ".ts", ".mov", ".wmv")


def _owning_audio(dirpath, stem):
    """The media file this sub belongs to: same dir, same stem, any known media ext.
    Format twins (same stem, .m4a AND .mp3) share one sub -- any of them works for art()."""
    for ext in _MEDIA:
        cand = os.path.join(dirpath, stem + ext)
        if os.path.exists(cand):
            return cand
    return None


def _iter_library_subs(root):
    """Yield (full_path, stem, suffix) for every owned-suffix file in the library tree.
    Skips: _-prefixed dirs at ANY depth (experiment/staging: _ab_*, _NEEDS_REDOWNLOAD,
    _aw_benchmark -- in-flux by design, left exactly as-is) and '.subbed.' sidecars (they
    belong to the burned .subbed.mp4 renders, which stay with their sidecars for now)."""
    for dp, dns, fs in os.walk(root):
        if os.path.normcase(dp) == os.path.normcase(root):
            dns[:] = [d for d in dns if d not in _WALK_SKIP_ROOT]
        dns[:] = [d for d in dns if not d.startswith((".", "_"))]
        # never walk into the mirror even if reached via an odd path
        if os.path.normcase(dp).startswith(os.path.normcase(paths.DERIVED)):
            continue
        for f in fs:
            if ".subbed." in f.lower():
                continue
            stem, sfx = _split_suffix(f)
            if stem is not None:
                yield os.path.join(dp, f), stem, sfx


def _artifact_name(sfx, creator=None, official_creators=frozenset()):
    """Mirror artifact name for a sibling suffix: '.ja.srt'->'ja.srt', plain '.srt'->'script.srt'.

    Under --official-creators, a BARE '<lang>.srt' sibling (not already .official/.claude/.rseg/.s1
    tagged) is treated as a real creator-authored subtitle track (e.g. yt-dlp --write-subs), not
    app-generated output -- it maps to the official.<lang>.srt serving tier (ground truth, served
    first by subs_for.py) instead of the bare mirror name an app-made transcript would get."""
    if sfx == ".srt":
        return "script.srt"
    if sfx == ".vtt":
        return "script.vtt"
    name = sfx.lstrip(".")
    if creator in official_creators and name in ("ja.srt", "en.srt", "ko.srt", "zh.srt"):
        return "official." + name
    return name


def _serving_tier_resolve(audio, lang):
    """Mirrors subs_for.py's serving-tier precedence: official > claude > rseg > plain (claude/rseg
    are non-DLsite only), each tier itself resolved mirror-first-then-legacy via find_sub. Used by
    the invariant gate instead of a raw find_sub(audio, f"{lang}.srt") check, because an
    --official-creators remap turns a resolvable legacy sibling into a resolvable official.<lang>.srt
    mirror file -- the work is exactly as servable as before, just via a different tier, and a raw
    count would see that as a false drop and trigger a spurious auto-undo."""
    is_dlsite = paths.creator_of(audio) == "DLsite"
    tiers = [f"official.{lang}.srt"]
    if not is_dlsite:
        tiers += [f"claude.{lang}.srt", f"rseg.{lang}.srt"]
    tiers.append(f"{lang}.srt")
    return any(paths.find_sub(audio, kind) for kind in tiers)


def _resolvable_counts(root):
    """Invariant metric: how many works resolve ja/en/ko via the same serving-tier precedence
    subs_for.py uses. Population = community works (iter_works) + all DLsite audio (walked
    directly; iter_works skips it)."""
    audios = list(paths.iter_works(root))
    dla = os.path.join(root, "DLsite")
    if os.path.isdir(dla):
        for dp, _, fs in os.walk(dla):
            for f in fs:
                if os.path.splitext(f)[1].lower() in paths.AUD and ".subbed." not in f:
                    audios.append(os.path.join(dp, f))
    ja = sum(1 for a in audios if _serving_tier_resolve(a, "ja"))
    en = sum(1 for a in audios if _serving_tier_resolve(a, "en"))
    ko = sum(1 for a in audios if _serving_tier_resolve(a, "ko"))
    return {"ja": ja, "en": en, "ko": ko, "audios": len(audios)}


def _stamp():
    """Millisecond-resolution timestamp -- plain second-resolution strftime can collide when two
    applies run back-to-back within the same script invocation (e.g. the selftest)."""
    t = time.time()
    return time.strftime("%Y%m%d_%H%M%S", time.localtime(t)) + f"_{int((t % 1) * 1000):03d}"


def _latest_manifest():
    """Newest timestamped manifest under migrations/, falling back to the pre-upgrade fixed-slot
    file so `--undo` still works against a migration applied before this timestamping change."""
    candidates = sorted(glob.glob(os.path.join(MIGRATIONS_DIR, "migration_manifest_*.json"))) \
        if os.path.isdir(MIGRATIONS_DIR) else []
    if candidates:
        return candidates[-1]
    return LEGACY_MANIFEST if os.path.exists(LEGACY_MANIFEST) else None


def build_plan(root, official_creators=frozenset(), conflict_policy="skip", log=print):
    """Scan the library; return the full migration plan (nothing touched).

    official_creators: '|'-separated-then-split set of creator names whose bare <lang>.srt
      siblings are real creator subs, not app output (see _artifact_name).
    conflict_policy: 'skip' (default) leaves a differing-content destination untouched, listed
      under plan['conflicts']; 'mirror-wins' treats the sibling as stale/superseded -- it's backed
      up and removed (via plan['removals']) instead, and the mirror content is left as-is."""
    moves, removals, orphans = [], [], []
    dest_sources = {}                       # dest -> set of source dirs (collision detection)
    for full, stem, sfx in _iter_library_subs(root):
        low = full.lower()
        if low.endswith((".redo.vtt", ".redo.new")):
            removals.append({"old": full})  # temp junk from redo runs (vtt twins of .redo.new
            continue                        # targets, written before vtt output was retired)
        d = os.path.dirname(full)
        audio = _owning_audio(d, stem)
        if audio is None:
            orphans.append(full)
            continue
        if sfx.endswith(".vtt"):
            removals.append({"old": full})
            continue
        creator = paths.creator_of(audio)
        dest = paths.art(audio, _artifact_name(sfx, creator, official_creators))
        moves.append({"old": full, "new": dest})
        dest_sources.setdefault(os.path.normcase(dest), set()).add(os.path.normcase(full))

    # collisions: two DIFFERENT source files claiming one mirror destination
    collided = {d for d, srcs in dest_sources.items() if len(srcs) > 1}
    collisions = [m for m in moves if os.path.normcase(m["new"]) in collided]
    moves = [m for m in moves if os.path.normcase(m["new"]) not in collided]

    # conflicts: destination already exists with DIFFERENT content (identical -> dedupe-only move)
    conflicts, clean = [], []
    for m in moves:
        if os.path.exists(m["new"]):
            if _sha1(m["new"]) == _sha1(m["old"]):
                m["dedupe"] = True          # mirror already has it; apply just deletes the sibling
                clean.append(m)
            elif conflict_policy == "mirror-wins":
                removals.append({"old": m["old"], "shadowed_by": m["new"]})
            else:
                conflicts.append(m)
        else:
            clean.append(m)
    return {"moves": clean, "removals": removals, "collisions": collisions,
            "conflicts": conflicts, "orphans": orphans}


def summarize(plan, log=print):
    from collections import Counter
    per_creator = Counter()
    for m in plan["moves"]:
        per_creator[os.path.relpath(m["old"], paths.ROOT).split(os.sep)[0]] += 1
    log(f"planned moves:     {len(plan['moves'])}  (of which dedupe-only: "
        f"{sum(1 for m in plan['moves'] if m.get('dedupe'))})")
    log(f"vtt removals:      {len(plan['removals'])}")
    log(f"SKIPPED collisions:{len(plan['collisions'])}  conflicts:{len(plan['conflicts'])}  "
        f"orphans:{len(plan['orphans'])}")
    for c, n in per_creator.most_common():
        log(f"    {n:5}  {c[:45]}")
    for label in ("collisions", "conflicts", "orphans"):
        for e in plan[label][:8]:
            p = e["old"] if isinstance(e, dict) else e
            log(f"    !{label[:-1]}: {os.path.relpath(p, paths.ROOT)[:90]}")


def apply_plan(plan, log=print):
    stamp = _stamp()
    pre = _resolvable_counts(paths.ROOT)
    log(f"invariant pre : {pre}")

    # step-0 backup zip of EVERYTHING about to be moved or removed
    bdir = os.path.join(APP_DIR, "_backups")
    os.makedirs(bdir, exist_ok=True)
    zpath = os.path.join(bdir, f"derived_migration_{stamp}.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for m in plan["moves"]:
            z.write(m["old"], os.path.relpath(m["old"], paths.ROOT))
        for r in plan["removals"]:
            z.write(r["old"], os.path.relpath(r["old"], paths.ROOT))
    log(f"backup zip: {zpath}  ({len(plan['moves']) + len(plan['removals'])} files)")

    done_moves, done_removals = [], []
    try:
        for m in plan["moves"]:
            src_sha = _sha1(m["old"])
            if not m.get("dedupe"):
                os.makedirs(os.path.dirname(m["new"]), exist_ok=True)
                with open(m["old"], "rb") as fin, open(m["new"], "wb") as fout:
                    fout.write(fin.read())
                if _sha1(m["new"]) != src_sha:
                    raise RuntimeError(f"copy verify FAILED: {m['old']}")
            os.remove(m["old"])
            done_moves.append({"old": m["old"], "new": m["new"], "sha1": src_sha,
                               "dedupe": bool(m.get("dedupe"))})
        for r in plan["removals"]:
            sha = _sha1(r["old"])
            os.remove(r["old"])
            rec = {"old": r["old"], "sha1": sha}
            if "shadowed_by" in r:
                rec["shadowed_by"] = r["shadowed_by"]
            done_removals.append(rec)
    except Exception as e:
        log(f"!! apply failed mid-way ({e!r}) -- rolling back what was done")
        _undo_records(done_moves, done_removals, zpath, log)
        raise SystemExit(2)

    post = _resolvable_counts(paths.ROOT)
    log(f"invariant post: {post}")
    manifest = {"stamp": stamp, "backup_zip": zpath, "moves": done_moves,
                "removals": done_removals, "invariant": {"pre": pre, "post": post},
                "skipped": {k: [(e["old"] if isinstance(e, dict) else e) for e in plan[k]]
                            for k in ("collisions", "conflicts", "orphans")}}
    os.makedirs(MIGRATIONS_DIR, exist_ok=True)
    mpath = os.path.join(MIGRATIONS_DIR, f"migration_manifest_{stamp}.json")
    json.dump(manifest, open(mpath, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    if pre["ja"] != post["ja"] or pre["en"] != post["en"] or pre.get("ko", 0) != post.get("ko", 0):
        log("!! INVARIANT VIOLATION -- a work lost its subtitle resolution. AUTO-UNDO.")
        _undo_records(done_moves, done_removals, zpath, log)
        raise SystemExit(3)
    log(f"=== applied: {len(done_moves)} moved, {len(done_removals)} vtt removed. "
        f"manifest -> {mpath} ===")


def _undo_records(moves, removals, zpath, log=print):
    for m in reversed(moves):
        os.makedirs(os.path.dirname(m["old"]), exist_ok=True)
        if m.get("dedupe"):
            # sibling was deleted without copying (mirror already had it) -> restore from mirror
            with open(m["new"], "rb") as fin, open(m["old"], "wb") as fout:
                fout.write(fin.read())
        else:
            with open(m["new"], "rb") as fin, open(m["old"], "wb") as fout:
                fout.write(fin.read())
            os.remove(m["new"])              # restore exact pre-state: mirror copy goes away
        if _sha1(m["old"]) != m["sha1"]:
            log(f"  !! undo hash mismatch: {m['old']}")
    if removals and zpath and os.path.exists(zpath):
        with zipfile.ZipFile(zpath) as z:
            for r in reversed(removals):
                rel = os.path.relpath(r["old"], paths.ROOT)
                z.extract(rel.replace(os.sep, "/"), paths.ROOT)
                if _sha1(r["old"]) != r["sha1"]:
                    log(f"  !! undo hash mismatch: {r['old']}")
    log(f"undo complete: {len(moves)} restored, {len(removals)} vtt restored")


def undo(manifest_path=None, log=print):
    mpath = manifest_path or _latest_manifest()
    if not mpath or not os.path.exists(mpath):
        log("no manifest found to undo (checked migrations/ and the legacy fixed-slot file)")
        raise SystemExit(1)
    man = json.load(open(mpath, encoding="utf-8"))
    log(f"undoing manifest: {mpath}")
    _undo_records(man["moves"], man["removals"], man.get("backup_zip"), log)


# ── selftest: real code paths against a synthetic library via env override ─────────────────────
def _fixture(td):
    def w(rel, body="1\n00:00:01,000 --> 00:00:02,000\nhello\n"):
        p = os.path.join(td, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w", encoding="utf-8").write(body)
        return p
    # foldered work: ja+en srt move, ja vtt removed
    w("CreatorA/work1/work1.mp3", "AUDIO")
    w("CreatorA/work1/work1.ja.srt", "JA-W1")
    w("CreatorA/work1/work1.en.srt", "EN-W1")
    w("CreatorA/work1/work1.ja.vtt", "VTT-W1")
    # loose work
    w("CreatorA/work2.mp3", "AUDIO")
    w("CreatorA/work2.ja.srt", "JA-W2")
    # collision pair: same stem, two subfolders -> both skipped
    w("CreatorA/sub1/dup.mp3", "AUDIO")
    w("CreatorA/sub1/dup.ja.srt", "JA-DUP1")
    w("CreatorA/sub2/dup.mp3", "AUDIO")
    w("CreatorA/sub2/dup.ja.srt", "JA-DUP2")
    # untagged script-timed srt
    w("CreatorA/work3/work3.mp3", "AUDIO")
    w("CreatorA/work3/work3.srt", "SCRIPT-W3")
    # DLsite-shaped: relpath keying
    w("DLsite/Audio/circle/product/mp3/Track01.mp3", "AUDIO")
    w("DLsite/Audio/circle/product/mp3/Track01.ja.srt", "JA-DL")
    # orphan sub (no audio)
    w("CreatorA/orphan.ja.srt", "ORPHAN")
    # ko.srt -- must NOT be misfiled as an orphan via the greedy plain-.srt match (the real bug
    # that hid 266 Creator12 ko.srt files before .ko.srt/.ko.vtt were added to _SUFFIXES)
    w("CreatorA/kowork/kowork.mp4", "AUDIO")
    w("CreatorA/kowork/kowork.ko.srt", "KO-W5")
    # legacy '.official.ja.srt' naming (a pre-existing already-tagged file, not the bare-name case
    # --official-creators targets) -- must route via the dedicated _SUFFIXES entry, not silently
    # get its tag eaten by the plain '.ja.srt' match
    w("CreatorA/offwork/offwork.mp3", "AUDIO")
    w("CreatorA/offwork/offwork.official.ja.srt", "OFFICIAL-JA-W6")
    # --official-creators fixture: real creator-downloaded subs, bare-named
    w("OfficialCreator/ytwork/ytwork.mp4", "AUDIO")
    w("OfficialCreator/ytwork/ytwork.en.srt", "EN-YT")
    w("OfficialCreator/ytwork/ytwork.ja.srt", "JA-YT")
    w("OfficialCreator/ytwork/ytwork.ko.srt", "KO-YT")
    # mirror-wins conflict fixture: a sibling PLUS a pre-existing, different-content mirror file
    w("CreatorA/conflictwork/conflictwork.mp3", "AUDIO")
    w("CreatorA/conflictwork/conflictwork.ja.srt", "JA-SIBLING-STALE")
    mirror_conflict = os.path.join(td, "_data", "derived", "CreatorA", "conflictwork", "ja.srt")
    os.makedirs(os.path.dirname(mirror_conflict), exist_ok=True)
    open(mirror_conflict, "w", encoding="utf-8").write("JA-MIRROR-FRESH")


def selftest():
    import tempfile, subprocess, shutil
    td = tempfile.mkdtemp(prefix="dlmig_")
    ok = True
    try:
        _fixture(td)
        env = {**os.environ, "SASAYAKI_ROOT": td, "SASAYAKI_DATA": os.path.join(td, "_data"),
               "PYTHONIOENCODING": "utf-8"}
        me = os.path.abspath(__file__)
        run = lambda *a: subprocess.run([sys.executable, me, *a], env=env,
                                        capture_output=True, text=True, encoding="utf-8")
        pre_hashes = {}
        for dp, _, fs in os.walk(td):
            for f in fs:
                p = os.path.join(dp, f)
                pre_hashes[p] = _sha1(p)

        oc = ("--official-creators", "OfficialCreator")   # exercises the bare-name -> official.* remap

        r = run("--dry-run", *oc)
        checks = [
            ("dry-run exits 0", r.returncode == 0),
            # 10 = orig 5 (work1 ja/en, work2, work3-script, DLsite Track01) + kowork + offwork
            #    + 3x OfficialCreator/ytwork (en/ja/ko) -- conflictwork is a conflict, not a move
            ("10 moves planned", "planned moves:     10" in r.stdout),
            ("1 vtt removal", "vtt removals:      1" in r.stdout),
            ("2 collisions skipped", "collisions:2" in r.stdout.replace("SKIPPED ", "")),
            ("1 conflict skipped", "conflicts:1" in r.stdout),
            ("1 orphan", "orphans:1" in r.stdout),
        ]
        r2 = run("--apply", *oc)
        mirror_ja = os.path.join(td, "_data", "derived", "CreatorA", "work1", "ja.srt")
        dl_ja = os.path.join(td, "_data", "derived", "DLsite", "Audio", "circle", "product",
                             "mp3", "Track01", "ja.srt")
        script_w3 = os.path.join(td, "_data", "derived", "CreatorA", "work3", "script.srt")
        ko_w5 = os.path.join(td, "_data", "derived", "CreatorA", "kowork", "ko.srt")
        official_legacy_name = os.path.join(td, "_data", "derived", "CreatorA", "offwork", "official.ja.srt")
        yt_official_en = os.path.join(td, "_data", "derived", "OfficialCreator", "ytwork", "official.en.srt")
        yt_official_ja = os.path.join(td, "_data", "derived", "OfficialCreator", "ytwork", "official.ja.srt")
        yt_official_ko = os.path.join(td, "_data", "derived", "OfficialCreator", "ytwork", "official.ko.srt")
        conflict_sibling = os.path.join(td, "CreatorA", "conflictwork", "conflictwork.ja.srt")
        conflict_mirror = os.path.join(td, "_data", "derived", "CreatorA", "conflictwork", "ja.srt")
        checks += [
            ("apply exits 0 (invariant held)", r2.returncode == 0),
            ("work1 ja in mirror", os.path.exists(mirror_ja)),
            ("DLsite relpath keying", os.path.exists(dl_ja)),
            ("script-timed name", os.path.exists(script_w3)),
            ("sibling gone", not os.path.exists(os.path.join(td, "CreatorA", "work1", "work1.ja.srt"))),
            ("vtt removed", not os.path.exists(os.path.join(td, "CreatorA", "work1", "work1.ja.vtt"))),
            ("collision pair untouched", os.path.exists(os.path.join(td, "CreatorA", "sub1", "dup.ja.srt"))
                                     and os.path.exists(os.path.join(td, "CreatorA", "sub2", "dup.ja.srt"))),
            ("orphan untouched", os.path.exists(os.path.join(td, "CreatorA", "orphan.ja.srt"))),
            ("ko.srt not orphaned, in mirror", os.path.exists(ko_w5)),
            ("legacy '.official.ja.srt' name routed correctly", os.path.exists(official_legacy_name)),
            ("official-creators remap: official.en.srt", os.path.exists(yt_official_en)),
            ("official-creators remap: official.ja.srt", os.path.exists(yt_official_ja)),
            ("official-creators remap: official.ko.srt", os.path.exists(yt_official_ko)),
            ("skip-policy: conflict sibling untouched", os.path.exists(conflict_sibling)
                                     and open(conflict_sibling, encoding="utf-8").read() == "JA-SIBLING-STALE"),
            ("skip-policy: conflict mirror untouched", os.path.exists(conflict_mirror)
                                     and open(conflict_mirror, encoding="utf-8").read() == "JA-MIRROR-FRESH"),
        ]
        r3 = run("--undo")
        restored = all(os.path.exists(p) and _sha1(p) == h for p, h in pre_hashes.items())
        checks += [("undo exits 0", r3.returncode == 0),
                   ("undo restores byte-identical", restored)]

        # -- mirror-wins conflict policy + timestamped manifest selection --
        # (conflictwork was never touched by the skip-policy run above, so it's still primed;
        # everything else was fully restored by undo and gets re-migrated here.)
        r4 = run("--apply", "--conflict-policy", "mirror-wins", *oc)
        migrations_dir = os.path.join(td, "_data", "migrations")
        manifests = sorted(glob.glob(os.path.join(migrations_dir, "migration_manifest_*.json"))) \
            if os.path.isdir(migrations_dir) else []
        checks += [
            ("mirror-wins apply exits 0 (invariant held)", r4.returncode == 0),
            ("timestamped manifest written", len(manifests) >= 1),
            ("mirror-wins: stale sibling removed", not os.path.exists(conflict_sibling)),
            ("mirror-wins: mirror content preserved (not overwritten)",
                os.path.exists(conflict_mirror) and open(conflict_mirror, encoding="utf-8").read() == "JA-MIRROR-FRESH"),
        ]
        r5 = run("--undo", "--manifest", manifests[-1]) if manifests else None
        checks += [("explicit --manifest undo exits 0", bool(r5) and r5.returncode == 0)]

        for name, passed in checks:
            ok &= passed
            print(f"  {'OK ' if passed else 'FAIL'} {name}")
        if not ok:
            print("--- dry-run stdout ---\n" + r.stdout[-1500:])
            print("--- apply stdout ---\n" + r2.stdout[-1500:])
            print("--- mirror-wins apply stdout ---\n" + r4.stdout[-1500:])
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print(f"selftest: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--undo", action="store_true")
    g.add_argument("--selftest", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="(default)")
    ap.add_argument("--official-creators", default="", help="'|'-separated creator names whose "
                     "bare <lang>.srt siblings are real creator-authored subs (e.g. downloaded via "
                     "yt-dlp --write-subs), not app output -- migrated to the official.<lang>.srt "
                     "mirror tier instead of the bare <lang>.srt an app-made transcript would get.")
    ap.add_argument("--conflict-policy", choices=["skip", "mirror-wins"], default="skip",
                     help="skip (default): leave a differing-content mirror destination and its "
                     "sibling both untouched, listed under conflicts. mirror-wins: the sibling is "
                     "stale/superseded -- back it up and remove it, the mirror content wins.")
    ap.add_argument("--manifest", default="", help="--undo: manifest to replay "
                     "(default: newest under _data/migrations, else the legacy fixed-slot file)")
    a = ap.parse_args()
    if a.selftest:
        raise SystemExit(selftest())
    if a.undo:
        undo(a.manifest or None)
        return
    official_creators = frozenset(c.strip() for c in a.official_creators.split("|") if c.strip())
    plan = build_plan(paths.ROOT, official_creators=official_creators, conflict_policy=a.conflict_policy)
    summarize(plan)
    if a.apply:
        apply_plan(plan)
    else:
        print("(dry-run: nothing touched -- use --apply after review)")


if __name__ == "__main__":
    main()
