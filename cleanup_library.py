#!/usr/bin/env python3
r"""
cleanup_library.py -- move app/session clutter OUT of the creator folders (2026-09-10 library cleanup).

The library (paths.ROOT) should hold only media, creator-shipped sidecars (covers, descriptions, 台本),
and files the owner put there himself. Everything an agent session left behind gets classified and moved:

  A  app sidecars the pipeline still READS  -> <DATA>\creators\<creator>\      (paths.creator_file)
       _sources.txt  _links_found.json  _glossary.txt  .archive.txt  .Creator04_archive.txt
       .Creator07_downloaded.txt  *.SILENT.txt
  B  session scratch, no readers            -> <APP>\_scratch\<creator>\
       _*.sh  _*_log.txt  _*.log  _dl_*.py  _DOWNLOAD_BLUEPRINT.md  _HERMES_REPORT.md  _INGEST_NOTES.md
       _missing_ids.txt  _manifest_cien.json  _streams.json  _article_scan.json  _cien_youtube_articles.json
       _mellowfan_manifest.json  _openrec_manifest.json  ARCHIVE_LINKS.md  titles-translated.md
       *thumbnails.zip  _backups\  _aw_benchmark\  _bench_heretic_*
  C  secrets                                 -> <APP>\_secrets\cookies\<creator>\
       *cookies*.txt
  D  partial downloads                       -> FLAGGED ONLY (PARTIALS-REPORT.md), never moved
       *.part  *.ytdl  _temp_*  _NEEDS_REDOWNLOAD\
  E  CSVs                                    -> <ROOT>\_csv\<creator>\
       *.csv (incl. inside _NEEDS_REDOWNLOAD)

KEEP (never touched): audio/video, .jpg/.png/.webp, .description, .info.json, .vtt/.srt/.lrc beside
media, per-work .txt (creator descriptions OR Sasayaki transcripts -- a creator's are handled in the
separate un-stage pass), _covers\, イラスト\, any subfolder not named above.

Safety: --dry-run is the DEFAULT and prints the whole plan grouped by creator. --apply does
copy -> SHA1 verify -> delete source, one manifest row per file, and writes
<DATA>\cleanup_manifest_<ts>.csv. --undo <manifest> replays it in reverse (same SHA1 check).
Empty dirs left behind by a move are removed; nothing else is ever deleted.

  python cleanup_library.py                       # plan only
  python cleanup_library.py --creator "Creator10 クリエイター10"
  python cleanup_library.py --apply
  python cleanup_library.py --undo _data\cleanup_manifest_20260911_010203.csv
"""
import os, re, sys, csv, time, shutil, hashlib, argparse
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

APP = paths.APP
ROOT = paths.ROOT
SCRATCH = os.path.join(APP, "_scratch")
SECRETS = os.path.join(APP, "_secrets", "cookies")
CSV_DIR = os.path.join(ROOT, "_csv")
NON_CREATOR = {"_csv", "_cien_staging", "DLsite", "Other (Unidentified)", "the owner 2"}

A_NAMES = {"_sources.txt", "_links_found.json", "_glossary.txt", ".archive.txt",
           ".Creator04_archive.txt", ".Creator07_downloaded.txt",
           "_manifest_cien.json",           # ci_en_*.py dedupe manifest -- losing it = full re-download
           "_openrec_manifest.json", "_mellowfan_manifest.json"}   # source_scan.py provenance
B_NAMES = {"_DOWNLOAD_BLUEPRINT.md", "_HERMES_REPORT.md", "_INGEST_NOTES.md", "_missing_ids.txt",
           "_streams.json", "_article_scan.json", "_cien_youtube_articles.json",
           "ARCHIVE_LINKS.md", "titles-translated.md",
           "_avatar_raw.jpg", "_avatar.png"}   # avatar leftovers; the real ones moved to _wiki on 2026-08-12
B_DIRS = {"_backups", "_aw_benchmark"}
B_RE = re.compile(r"^(_.*\.sh|_.*_log\.txt|_.*\.log|_dl_.*\.py|_bench_heretic_.*|.*thumbnails\.zip)$", re.I)
C_RE = re.compile(r".*cookies.*\.txt$", re.I)
D_RE = re.compile(r".*\.(part|ytdl)$|^_temp_.*", re.I)
D_DIRS_RE = re.compile(r"^(_temp_.*|_NEEDS_REDOWNLOAD)$", re.I)
SILENT_RE = re.compile(r".*\.SILENT\.txt$")


def sha1(p):
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def classify(creator, rel, name):
    """rel = path relative to the creator folder. Returns (bucket, dest_abs) or (None, None) to keep."""
    top = rel.split(os.sep, 1)[0]
    if name.lower().endswith(".csv"):
        return "E", os.path.join(CSV_DIR, paths._win_safe(creator), name)
    if top in B_DIRS:
        return "B", os.path.join(SCRATCH, paths._win_safe(creator), rel)
    if D_DIRS_RE.match(top):
        return "D", None
    if os.sep in rel:                       # inside a subfolder we don't classify -> keep
        return None, None
    if name in A_NAMES or SILENT_RE.match(name):
        return "A", paths.creator_file(creator, name, make=False) if not SILENT_RE.match(name) \
            else os.path.join(paths.CREATORS_DIR, paths._win_safe(creator), name)
    if C_RE.match(name):
        return "C", os.path.join(SECRETS, paths._win_safe(creator), name)
    if D_RE.match(name):
        return "D", None
    if name in B_NAMES or B_RE.match(name):
        return "B", os.path.join(SCRATCH, paths._win_safe(creator), name)
    return None, None


def plan(only=None):
    moves, flags = [], []          # (bucket, creator, src, dst) / (creator, src, size)
    for creator in sorted(os.listdir(ROOT)):
        cdir = os.path.join(ROOT, creator)
        if not os.path.isdir(cdir) or creator in NON_CREATOR or creator.startswith((".", "_")):
            continue
        if only and creator != only:
            continue
        for dp, dn, fn in os.walk(cdir):
            for f in fn:
                src = os.path.join(dp, f)
                rel = os.path.relpath(src, cdir)
                b, dst = classify(creator, rel, f)
                if b == "D":
                    flags.append((creator, src, os.path.getsize(src)))
                elif b:
                    # A-bucket: creator_file() may return the legacy path itself if it exists -> compute mirror explicitly
                    if b == "A" and os.path.abspath(dst) == os.path.abspath(src):
                        dst = os.path.join(paths.CREATORS_DIR, paths._win_safe(creator), f)
                    moves.append((b, creator, src, dst))
    return moves, flags


def write_partials_report(flags, out):
    by = defaultdict(list)
    for c, s, sz in flags:
        by[c].append((s, sz))
    with open(out, "w", encoding="utf-8") as f:
        f.write(f"# Partial downloads -- flagged {time.strftime('%Y-%m-%d %H:%M')}, NOT moved\n\n")
        f.write("Decide per creator: resume (needs the .part beside its target), or delete.\n\n")
        for c in sorted(by):
            f.write(f"## {c}  ({len(by[c])} files, {sum(sz for _, sz in by[c]) / 1e6:.0f} MB)\n")
            for s, sz in sorted(by[c]):
                f.write(f"- `{os.path.relpath(s, ROOT)}`  {sz / 1e6:.1f} MB\n")
            f.write("\n")
    return len(flags)


def move_one(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    h = sha1(src)
    if os.path.exists(dst):
        if sha1(dst) == h:
            os.remove(src)
            return h, "dup-identical"
        base, ext = os.path.splitext(dst)
        dst = f"{base}.from-library-{time.strftime('%Y%m%d')}{ext}"
    shutil.copy2(src, dst)
    if sha1(dst) != h:
        os.remove(dst)
        raise RuntimeError(f"sha1 mismatch after copy: {src}")
    os.remove(src)
    return h, dst


def prune_empty(cdir):
    for dp, dn, fn in os.walk(cdir, topdown=False):
        if dp == cdir:
            continue
        try:
            os.rmdir(dp)
        except OSError:
            pass


def do_apply(moves, manifest):
    rows, n = [], 0
    with open(manifest, "w", newline="", encoding="utf-8") as mf:
        w = csv.writer(mf)
        w.writerow(["bucket", "creator", "src", "dst", "sha1"])
        for b, c, src, dst in moves:
            h, real = move_one(src, dst)
            dst_final = dst if real == "dup-identical" else real
            w.writerow([b, c, src, dst_final, h])
            n += 1
    for c in {c for _, c, _, _ in moves}:
        prune_empty(os.path.join(ROOT, c))
    return n


def do_undo(manifest):
    rows = list(csv.DictReader(open(manifest, encoding="utf-8")))
    n = 0
    for r in reversed(rows):
        src, dst, h = r["src"], r["dst"], r["sha1"]
        if not os.path.exists(dst):
            print("  ! missing (already undone?):", dst)
            continue
        if sha1(dst) != h:
            print("  ! sha1 changed since move, skipping:", dst)
            continue
        os.makedirs(os.path.dirname(src), exist_ok=True)
        shutil.copy2(dst, src)
        if sha1(src) == h:
            os.remove(dst)
            n += 1
    print(f"undo: restored {n}/{len(rows)}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--undo", metavar="MANIFEST")
    ap.add_argument("--creator", help="limit to one creator folder name")
    a = ap.parse_args()
    if a.undo:
        return do_undo(a.undo)

    moves, flags = plan(a.creator)
    by = defaultdict(lambda: defaultdict(list))
    for b, c, src, dst in moves:
        by[c][b].append((src, dst))
    label = {"A": "app sidecar -> _data/creators", "B": "scratch -> _scratch", "C": "cookies -> _secrets",
             "E": "csv -> _csv"}
    tot = defaultdict(int)
    for c in sorted(by):
        print(f"\n== {c}")
        for b in "ACEB":
            for src, dst in sorted(by[c].get(b, [])):
                print(f"  [{b}] {os.path.relpath(src, os.path.join(ROOT, c))}")
                print(f"       -> {os.path.relpath(dst, APP) if dst.startswith(APP) else dst}")
                tot[b] += 1
    fl = defaultdict(int)
    for c, _, _ in flags:
        fl[c] += 1
    print("\n== SUMMARY")
    for b in "ACEB":
        print(f"  {b}  {label[b]:34s} {tot[b]:4d} files")
    print(f"  D  partials FLAGGED (not moved)        {len(flags):4d} files  in {len(fl)} creators: "
          + ", ".join(f"{c} ({n})" for c, n in sorted(fl.items())))
    report = os.path.join(paths.DATA, "PARTIALS-REPORT.md")
    if flags:
        write_partials_report(flags, report)
        print(f"  partials report: {report}")

    if not a.apply:
        print("\n(dry-run: nothing touched -- add --apply)")
        return
    manifest = os.path.join(paths.DATA, f"cleanup_manifest_{time.strftime('%Y%m%d_%H%M%S')}.csv")
    n = do_apply(moves, manifest)
    print(f"\nAPPLIED {n} moves. manifest: {manifest}")


if __name__ == "__main__":
    main()
