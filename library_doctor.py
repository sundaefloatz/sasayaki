#!/usr/bin/env python3
r"""
library_doctor.py -- library integrity checker (stdlib-only, CPU-only, no network).

Verifies the derived state (_wiki/audio_index.json, thumb cache, derived mirror, sidecars)
against what is actually on disk, and repairs the safe subset. Every check below corresponds
to a real drift class this library has hit in production:

  1. stale-index      index keys whose media file no longer exists (caused the "unicode 404"
                      bug -- orphaned entries pointing at renamed/removed files)
  2. mixed-separators the same file indexed under BOTH '\' and '/' keys (happens when a
                      Windows-built index is extended by a Linux run, e.g. PC + NAS)
  3. nonfinite        Infinity/-Infinity/NaN tokens in the index (pre-2026-07-21 analyzer
                      wrote them; they are invalid JSON and corrupt naive consumers)
  4. unindexed        media files on disk the index doesn't know yet (not an error -- they
                      surface as "pending" cards -- but tells the maintainer analyze must run)
  5. zero-byte        0-byte / unreadable media files (report-only: NEVER touches user media)
  6. orphan-derived   _data/derived/<Creator>/<work>/ dirs whose library work is gone
                      (report-only; they may hold the only surviving subtitles)
  7. orphan-thumbs    _wiki/thumbs/ cache entries whose index id no longer exists (cache ->
                      safe to delete)
  8. orphan-sidecars  .source.json files whose media file is gone (report-only)

  python library_doctor.py --root "D:\...\Asmr"            # report + exit code (0 clean, 1 issues)
  python library_doctor.py --root "D:\...\Asmr" --fix      # apply the safe fixes (1,2,3,7)
Writes a machine-readable summary to <root>\_data\doctor_report.json either way.
"""
import os, re, sys, json, glob, hashlib, argparse, tempfile, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import analyze_audio  # reuse targets() + extension sets so "what counts as media" never drifts
import paths

EXAMPLES = 8   # max examples printed per finding


def load_index_tolerant(path):
    """Load audio_index.json accepting legacy Infinity/NaN tokens; count them."""
    raw = open(path, encoding="utf-8").read()
    bad = {"n": 0}

    def _const(_name):
        bad["n"] += 1
        return None

    idx = json.loads(raw, parse_constant=_const)
    return idx, bad["n"]


def atomic_write_json(path, obj):
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix=".doctor_", suffix=".json", dir=d)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)
    paths.make_host_writable(path)


def thumb_hash(work_id):
    """Mirror Get-WorkThumb's cache key: SHA1(id) hex, first 16 chars, uppercase."""
    return hashlib.sha1(work_id.encode("utf-8")).hexdigest()[:16].upper()


def live_thumb_hashes(index_keys):
    """Every cache name a work in the index may have a thumbnail under. The old server keyed the
    cache by the id exactly as stored (backslashes on a Windows-built index); the artwork worker keys
    it by the forward-slash id. Counting only the stored spelling made --fix delete every thumbnail
    the worker had just made (2026-10-03: three made at 20:05 were removed by the 03:15 run)."""
    hashes = set()
    for key in index_keys:
        hashes.update((thumb_hash(key), thumb_hash(key.replace("\\", "/")), thumb_hash(key.replace("/", "\\"))))
    return hashes


def app_work_ids(root, data):
    """Ids the app can ask a thumbnail for that the acoustic index may never hold:
      * everything the catalog lists (catalog_snapshot): it also lists .ts / .avi files and media inside
        "_"-prefixed subfolders, which the analyzer skips, and works the analyzer could not read;
      * the Sandbox realm's works, whose ids are a logical "_data/<site>_ingest/<channel>/<file>".
    Counting only index keys made --fix delete those works' thumbnails every night while the worker's
    status file still said "ready", so the card showed the fallback for a day, then lost it again
    (found by review, 2026-10-11). Raises OSError when a folder cannot be read: the caller must then
    delete nothing, because it can no longer tell an orphan from a live thumbnail."""
    import catalog_snapshot
    # Only the media list is wanted: the derived tree is not walked, so an unreadable derived folder
    # (over-long path) cannot stop the thumbnail sweep.
    ids = list(catalog_snapshot.build_snapshot(root, data, scan_derived=False)["media"])
    if os.path.isdir(data):
        with os.scandir(data) as sites:
            for site in sites:
                if not (site.name.endswith("_ingest") and site.is_dir(follow_symlinks=False)):
                    continue
                with os.scandir(site.path) as channels:
                    for channel in channels:
                        if not channel.is_dir(follow_symlinks=False):
                            continue
                        with os.scandir(channel.path) as files:
                            for f in files:
                                if f.is_file(follow_symlinks=False) and \
                                        os.path.splitext(f.name)[1].lower() in catalog_snapshot.MEDIA_EXTENSIONS:
                                    ids.append(f"_data/{site.name}/{channel.name}/{f.name}")
    return ids


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=analyze_audio.ROOT_DEFAULT)
    ap.add_argument("--fix", action="store_true",
                    help="apply safe fixes: drop stale entries, collapse mixed-separator dupes, "
                         "null out non-finite values, delete orphaned thumb-cache files")
    a = ap.parse_args()
    root = a.root
    sep = os.sep
    foreign = "/" if sep == "\\" else "\\"

    aip = os.path.join(paths.WIKI, "audio_index.json")
    findings = {}
    fixed = {}

    if not os.path.exists(aip):
        print(f"no index at {aip} -- run analyze_audio.py first")
        sys.exit(1)

    idx, nonfinite = load_index_tolerant(aip)
    print(f"index: {len(idx)} entries  ({aip})")

    # --- 1+2: stale entries and mixed-separator duplicates ---------------------------------
    stale, dupes, renames = [], [], []
    norm_seen = {}
    for k in list(idx.keys()):
        norm = k.replace(foreign, sep)
        exists = os.path.exists(os.path.join(root, norm))
        if norm in norm_seen:
            dupes.append(k)          # second sighting of the same real file
            continue
        norm_seen[norm] = k
        if not exists:
            stale.append(k)
        elif k != norm:
            renames.append(k)        # exists but keyed with the foreign separator
    findings["stale_index"] = stale
    findings["mixed_separator_dupes"] = dupes
    findings["foreign_separator_keys"] = renames
    findings["nonfinite_values"] = nonfinite

    # --- 4: unindexed media on disk ---------------------------------------------------------
    known = set(norm_seen.keys())
    unindexed = []
    for p in analyze_audio.targets(root, [], ""):
        rel = os.path.relpath(p, root)
        if rel not in known:
            unindexed.append(rel)
    findings["unindexed_files"] = unindexed

    # --- 5: zero-byte media (report-only) ---------------------------------------------------
    zero = []
    for p in analyze_audio.targets(root, [], ""):
        try:
            if os.path.getsize(p) == 0:
                zero.append(os.path.relpath(p, root))
        except OSError:
            zero.append(os.path.relpath(p, root))
    findings["zero_byte_files"] = zero

    # --- 6: orphaned derived dirs (report-only -- may hold the only surviving subs) ---------
    # Match by (creator, leaf dir name) exactly like process_ledger.build_derived_index does:
    # derived layouts vary (flat works vs self-named per-work subfolders), but the leaf dir is
    # always named after the work's file stem, and creator is always the first path component.
    # Windows silently strips trailing dots/spaces from real dir names -> strip on both sides.
    derived = os.path.join(paths.DATA, "derived")
    pairs = {(norm.split(sep)[0], os.path.splitext(os.path.basename(norm))[0].rstrip(". "))
             for norm in known}
    orphan_derived = []
    if os.path.isdir(derived):
        for dirpath, dirnames, filenames in os.walk(derived):
            if not filenames:
                continue
            rel = os.path.relpath(dirpath, derived)
            parts = rel.split(sep)
            if len(parts) < 2:
                continue   # files sitting at the creator level / derived root: not a work leaf
            key = (parts[0], os.path.basename(rel).rstrip(". "))
            if key not in pairs:
                orphan_derived.append(rel)
    findings["orphan_derived_dirs"] = orphan_derived

    # --- 7: orphaned thumb-cache entries (safe to delete: it's a cache) ---------------------
    thumbs = os.path.join(paths.WIKI, "thumbs")
    live_hashes = live_thumb_hashes(idx)
    sweep_thumbs = True
    try:
        live_hashes |= live_thumb_hashes(app_work_ids(root, paths.DATA))
    except Exception as ex:  # noqa: BLE001
        # not being able to list what the app shows means not knowing which thumbnails are live
        sweep_thumbs = False
        print(f"thumb cache: not swept this run (could not list the app's works: {type(ex).__name__})")
    orphan_thumbs = []
    if sweep_thumbs and os.path.isdir(thumbs):
        for f in os.listdir(thumbs):
            stem, ext = os.path.splitext(f)
            if ext.lower() == ".jpg" and len(stem) == 16 and stem not in live_hashes:
                orphan_thumbs.append(f)
    findings["orphan_thumbs"] = orphan_thumbs

    # --- 8: orphaned .source.json sidecars (report-only) ------------------------------------
    orphan_sidecars = []
    for p in glob.glob(os.path.join(glob.escape(root), "**", "*.source.json"), recursive=True):
        stem = p[:-len(".source.json")]
        if not any(os.path.exists(stem + e) for e in analyze_audio.AUD + analyze_audio.VID):
            orphan_sidecars.append(os.path.relpath(p, root))
    findings["orphan_sidecars"] = orphan_sidecars

    # --- fixes ------------------------------------------------------------------------------
    if a.fix:
        changed = False
        if stale:
            for k in stale:
                del idx[k]
            fixed["stale_index_dropped"] = len(stale); changed = True
        if dupes:
            for k in dupes:
                idx.pop(k, None)
            fixed["separator_dupes_dropped"] = len(dupes); changed = True
        # NOTE: foreign-separator keys are deliberately NOT rewritten. The thumb cache is keyed
        # by SHA1(work_id), so renaming a key silently invalidates that work's cached thumbnail
        # and forces an ffmpeg regeneration -- measured live: "tidying" 1611 keys on the NAS took
        # orphaned thumbs from 97 to 155. Since Resolve-AudioPath and subs_for.py both normalize
        # '\' and '/' already (verified: backslash ids serve /audio at HTTP 206 on Linux), the
        # rewrite buys nothing and costs the cache. Detected and reported as advisory only.
        if nonfinite:
            fixed["nonfinite_nulled"] = nonfinite; changed = True   # nulled at load time
        if changed:
            atomic_write_json(aip, idx)
        if orphan_thumbs:
            for f in orphan_thumbs:
                try:
                    os.remove(os.path.join(thumbs, f))
                except OSError:
                    continue
                # the worker's status file for that name would go on saying "ready" for up to a day and
                # stop the server from asking for the thumbnail again; without it, a thumbnail removed
                # by mistake comes back on the next request
                try:
                    os.remove(os.path.join(paths.DATA, "artwork", "status", os.path.splitext(f)[0] + ".json"))
                except OSError:
                    pass
            fixed["orphan_thumbs_deleted"] = len(orphan_thumbs)

    # --- report ------------------------------------------------------------------------------
    # EXIT-CODE CONTRACT (matters because this drives the nightly Scheduled Task's pass/fail):
    #   ACTIONABLE  -> something is genuinely wrong and a human or --fix must act. Exits 1.
    #   ADVISORY    -> informational; nothing is broken and there is nothing to repair. Exits 0.
    # Getting this wrong makes the nightly job cry wolf every run and trains you to ignore it.
    # orphan_derived_dirs / orphan_sidecars are ADVISORY on purpose: they're deliberately never
    # auto-deleted (a derived dir may hold the only surviving subtitles for a work whose media
    # was renamed or moved away), so their mere presence is a steady-state fact, not a fault.
    ACTIONABLE, ADVISORY = True, False
    LABELS = [
        ("stale_index",            "index entries whose file is GONE",              True,  ACTIONABLE),
        ("mixed_separator_dupes",  "duplicate keys (mixed path separators)",        True,  ACTIONABLE),
        ("nonfinite_values",       "non-finite values in index (Infinity/NaN)",     True,  ACTIONABLE),
        ("zero_byte_files",        "zero-byte/unreadable media files",              False, ACTIONABLE),
        # ADVISORY: _wiki/thumbs is a pure derived cache. An orphan costs a few KB, is regenerated
        # on demand by Get-WorkThumb, and is swept whenever --fix runs -- so nobody has to act on
        # it. It also drifts routinely between a Windows author and a Linux replica whose indexes
        # aren't byte-identical, so treating it as a failure would alert nightly about nothing.
        ("orphan_thumbs",          "orphaned thumb-cache entries",                  True,  ADVISORY),
        # ADVISORY, and deliberately so: this bucket only ever holds keys whose file WAS found
        # (anything unresolvable lands in stale_index instead), and both Resolve-AudioPath and
        # subs_for.py normalize '\' and '/' alike -- verified live on the Linux NAS, where 1336
        # Windows-separator keys serve /audio at HTTP 206. It is also the STEADY STATE of a
        # Windows-PC -> Linux-NAS mirror: the index is authored on Windows and copied verbatim,
        # so calling it a fault would fail the NAS's nightly run forever for no reason. Marked
        # NOT-fixable on purpose -- see the note at the fix site for why rewriting them is harmful.
        ("foreign_separator_keys", "keys using the foreign path separator",         False, ADVISORY),
        ("unindexed_files",        "media on disk not yet indexed (run analyze)",   False, ADVISORY),
        ("orphan_derived_dirs",    "derived dirs with no matching work",            False, ADVISORY),
        ("orphan_sidecars",        "orphaned .source.json sidecars",                False, ADVISORY),
    ]
    print()
    actionable = advisory = 0
    for key, label, fixable, is_actionable in LABELS:
        v = findings[key]
        n = v if isinstance(v, int) else len(v)
        if is_actionable:
            actionable += n
        else:
            advisory += n
        tag = "FIX " if (fixable and a.fix and n) else ("fixable" if fixable and n else
                                                       ("advisory" if n and not is_actionable else ""))
        print(f"  {n:>5}  {label:48} {tag}")
        if isinstance(v, list):
            for ex in v[:EXAMPLES]:
                print(f"         - {ex if len(str(ex)) < 100 else str(ex)[:97] + '...'}")
            if len(v) > EXAMPLES:
                print(f"         ... and {len(v) - EXAMPLES} more")

    summary = {
        "checkedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "root": root, "indexEntries": len(idx),
        "counts": {k: (v if isinstance(v, int) else len(v)) for k, v in findings.items()},
        "actionable": actionable, "advisory": advisory,
        "fixed": fixed,
        # false = the thumbnail sweep did not run (the app's works could not be listed), so
        # "orphan_thumbs: 0" in counts then means "not looked at", not "none found"
        "thumbsSwept": sweep_thumbs,
    }
    rp = os.path.join(paths.DATA, "doctor_report.json")
    os.makedirs(os.path.dirname(rp), exist_ok=True)
    atomic_write_json(rp, summary)

    if fixed:
        print(f"\nfixes applied: {fixed}")
    print(f"\nreport -> {rp}")

    # The counts above are the state as FOUND. When --fix ran we must judge (and exit on) the
    # state as LEFT, or a run that successfully repaired everything still reports failure -- the
    # same cry-wolf trap this contract exists to avoid. Subtract what we actually repaired.
    # Only count repairs to ACTIONABLE findings here -- orphan_thumbs is advisory, so its
    # deletions were never part of the actionable total and must not be subtracted from it.
    repaired = 0
    if a.fix:
        repaired = (fixed.get("stale_index_dropped", 0)
                    + fixed.get("separator_dupes_dropped", 0)
                    + fixed.get("nonfinite_nulled", 0))
    remaining = max(0, actionable - repaired)

    fixable_left = (not a.fix) and any(
        (findings[k] if isinstance(findings[k], int) else len(findings[k]))
        for k, _label, fx, _act in LABELS if fx)
    if remaining == 0:
        bits = []
        if repaired:
            bits.append(f"{repaired} repaired")
        if advisory:
            bits.append(f"{advisory} advisory note(s), nothing to repair")
        print("library is intact" + (f" ({'; '.join(bits)})" if bits else ""))
    else:
        print(f"{remaining} actionable issue(s) remain" +
              (f" after repairing {repaired}" if repaired else "") +
              (f", {advisory} advisory" if advisory else "") +
              ("  (run with --fix to repair the safe subset)" if fixable_left else ""))
    summary["actionableRemaining"] = remaining
    summary["repaired"] = repaired
    atomic_write_json(rp, summary)
    sys.exit(0 if remaining == 0 else 1)


if __name__ == "__main__":
    main()
