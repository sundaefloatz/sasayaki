#!/usr/bin/env python3
r"""
unstage_creator.py -- undo an earlier session's "one subfolder per work" staging inside a creator folder,
and (optionally) bring the creator's editor-named raw files onto the same stem as the titled audio.

Target shape: FLAT. One work = one stem; every file of that work shares the stem (differing only by
extension or a ' サンプル' / ' アフタートーク' suffix). No per-work subfolders.

Steps (each reversible via the manifest; --dry-run is the DEFAULT):
  1. un-stage      <creator>\<work>\<file>  ->  <creator>\<file>; rmdir the emptied subfolder.
                   Name collision at top level: identical sha1 -> drop the subfolder copy; else FLAG.
  2. transcripts   <creator>\<stem>.txt (Sasayaki ASR output)  ->  <DERIVED>\<creator>\<stem>\ja.txt
  3. strays        empty subfolders removed; any other subfolder contents FLAGGED (never moved).
  4. --rename-raw  date-keyed raw files whose name is NOT the work title (e.g. '2409結合＆前後カット2.mp4',
                   '2408音声のみ.mp3') are renamed to '<title stem>.<ext>' when the mapping is UNAMBIGUOUS:
                   exactly one titled main stem and exactly one main raw file on that date (same for
                   アフタートーク). Audio additionally requires an ffprobe duration match (±5 s) with
                   the titled audio -- a different recording is never relabelled. The derived-mirror
                   dir (if any) is renamed alongside so artifacts stay attached. Everything else FLAGS.
                   Samples (' サンプル', 'sample', <8 MB audio) are never touched.

  python unstage_creator.py --creator "Creator23 クリエイター23"                # plan
  python unstage_creator.py --creator "Creator23 クリエイター23" --rename-raw   # plan incl. step 4
  python unstage_creator.py --creator "..." --rename-raw --apply
  python unstage_creator.py --undo <manifest.csv>
"""
import os, re, sys, csv, json, time, shutil, hashlib, argparse, subprocess
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

AUD = {".mp3", ".m4a", ".wav", ".flac", ".opus", ".ogg"}
VID = {".mp4", ".m4v", ".mkv", ".webm", ".mov"}
IMG = {".jpg", ".jpeg", ".png", ".webp"}
DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s+(.*)$")
AT_RE = re.compile(r"アフター|after", re.I)
SAMPLE_RE = re.compile(r"サンプル|sample|Mixdown|NG音声|くしゃみ|実食|ボイス|voice_", re.I)
TITLE_HINT = re.compile(r"[【〖♡♥]|ASMR", re.I)          # what a "titled" stem looks like
RAW_HINT = re.compile(r"^\d{4}[_-]|^movie\d|結合|カット|音声のみ|音のみ|otonomi|本編|確定|\d{6}", re.I)


def sha1(p):
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def duration(p):
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", p],
                             capture_output=True, text=True, timeout=60).stdout
        return float(json.loads(out)["format"]["duration"])
    except Exception:
        return None


class Plan:
    def __init__(self):
        self.ops = []      # (kind, src, dst)   kind: move | rename | derived-rename | rmdir
        self.flags = []    # (reason, path, detail)

    def move(self, s, d): self.ops.append(("move", s, d))
    def rename(self, s, d): self.ops.append(("rename", s, d))
    def drename(self, s, d): self.ops.append(("derived-rename", s, d))
    def rmdir(self, d): self.ops.append(("rmdir", d, ""))
    def flag(self, r, p, det=""): self.flags.append((r, p, det))


def build(creator, rename_raw):
    cdir = os.path.join(paths.ROOT, creator)
    ddir = os.path.join(paths.DERIVED, creator)
    P = Plan()
    top_files = {f for f in os.listdir(cdir) if os.path.isfile(os.path.join(cdir, f))}
    virtual_top = set(top_files)                     # what the top level will look like after un-staging

    # ---- 1. un-stage
    for sub in sorted(d for d in os.listdir(cdir) if os.path.isdir(os.path.join(cdir, d))):
        sdir = os.path.join(cdir, sub)
        if sub.startswith(("_", ".")) or sub in ("イラスト",):
            continue                                  # _covers etc. are not staging
        entries = os.listdir(sdir)
        if not entries:
            P.rmdir(sdir); continue
        if any(os.path.isdir(os.path.join(sdir, e)) for e in entries):
            P.flag("subfolder has nested dirs", sdir); continue
        ok = True
        for f in entries:
            s = os.path.join(sdir, f); d = os.path.join(cdir, f)
            if f in virtual_top:
                if os.path.exists(d) and sha1(s) == sha1(d):
                    P.ops.append(("drop-dup", s, d))
                else:
                    P.flag("name collision (different bytes)", s, f"vs top-level {f}"); ok = False
                continue
            P.move(s, d); virtual_top.add(f)
        if ok:
            P.rmdir(sdir)

    # ---- 2. transcripts -> derived
    for f in sorted(virtual_top):
        if f.endswith(".txt") and not f.startswith(("_", ".")) and not f.endswith(".SILENT.txt"):
            stem = f[:-4]
            P.move(os.path.join(cdir, f), os.path.join(ddir, paths._win_safe(stem), "ja.txt"))

    # ---- 4. rename raw -> title stem
    if rename_raw:
        by_date = defaultdict(lambda: {"title_main": [], "title_at": [], "raw_main": [], "raw_at": []})
        for f in virtual_top:
            stem, ext = os.path.splitext(f); ext = ext.lower()
            m = DATE_RE.match(stem)
            if not m or ext not in AUD | VID:
                continue
            full = os.path.join(cdir, f)
            if SAMPLE_RE.search(stem) or (ext in AUD and os.path.exists(full) and os.path.getsize(full) < 8e6):
                continue
            titled = bool(TITLE_HINT.search(m.group(2))) and not RAW_HINT.search(m.group(2))
            is_at = bool(AT_RE.search(stem))
            key = ("title" if titled else "raw") + ("_at" if is_at else "_main")
            by_date[m.group(1)][key].append(f)
        for date, g in sorted(by_date.items()):
            for kind in ("main", "at"):
                titles = sorted({os.path.splitext(f)[0] for f in g[f"title_{kind}"]})
                raws = g[f"raw_{kind}"]
                if not raws:
                    continue
                if len(titles) != 1:
                    for r in raws:
                        P.flag(f"ambiguous {kind}: {len(titles)} titled stems on {date}", os.path.join(cdir, r), " | ".join(titles))
                    continue
                stem = titles[0]
                ref_audio = [f for f in g[f"title_{kind}"] if os.path.splitext(f)[1].lower() in AUD]
                ref_dur = duration(os.path.join(cdir, ref_audio[0])) if ref_audio else None
                by_ext = defaultdict(list)
                for r in raws:
                    by_ext[os.path.splitext(r)[1].lower()].append(r)
                for ext, rs in by_ext.items():
                    if len(rs) != 1:
                        for r in rs: P.flag(f"{len(rs)} raw {ext} files on {date} ({kind})", os.path.join(cdir, r))
                        continue
                    r = rs[0]; src = os.path.join(cdir, r); dst = os.path.join(cdir, stem + ext)
                    if os.path.exists(dst) or (stem + ext) in virtual_top:
                        P.flag("target stem already has this ext", src, stem + ext); continue
                    if ext in AUD:
                        if ref_dur is None:
                            P.flag("no titled audio to duration-check against", src); continue
                        dur = duration(src)
                        if dur is None or abs(dur - ref_dur) > 5:
                            P.flag(f"duration mismatch ({dur and round(dur)}s vs {round(ref_dur)}s) -- different recording?", src, stem); continue
                    P.rename(src, dst)
                    old_d = os.path.join(ddir, paths._win_safe(os.path.splitext(r)[0]))
                    new_d = os.path.join(ddir, paths._win_safe(stem))
                    if os.path.isdir(old_d):
                        if os.path.isdir(new_d):
                            P.flag("derived dir for raw file orphaned (target stem already has artifacts)", old_d, new_d)
                        else:
                            P.drename(old_d, new_d)
    return P


def show(P, creator):
    cdir = os.path.join(paths.ROOT, creator)
    rel = lambda p: os.path.relpath(p, cdir) if p.startswith(cdir) else p.replace(paths.APP, "<app>")
    n = defaultdict(int)
    for k, s, d in P.ops:
        n[k] += 1
        if k == "rmdir": print(f"  [rmdir]   {rel(s)}")
        elif k == "drop-dup": print(f"  [dup]     {rel(s)}  (identical to top-level copy; dropped)")
        elif k == "move": print(f"  [move]    {rel(s)}\n            -> {rel(d)}")
        elif k == "rename": print(f"  [rename]  {rel(s)}\n            -> {rel(d)}")
        elif k == "derived-rename": print(f"  [derived] {rel(s)}\n            -> {rel(d)}")
    print("\n== FLAGS (not touched)")
    for r, p, det in P.flags:
        print(f"  ! {r}\n      {rel(p)}" + (f"\n      {det}" if det else ""))
    print("\n== SUMMARY  " + "  ".join(f"{k}:{v}" for k, v in sorted(n.items())) + f"  flags:{len(P.flags)}")


def apply(P, manifest):
    rows = []
    for k, s, d in P.ops:
        if k == "rmdir":
            continue                                   # after files
        if k == "drop-dup":
            h = sha1(s); os.remove(s); rows.append((k, s, d, h)); continue
        if k in ("rename", "derived-rename"):
            os.rename(s, d); rows.append((k, s, d, "")); continue
        if k == "move":
            os.makedirs(os.path.dirname(d), exist_ok=True)
            same_vol = os.path.splitdrive(s)[0].lower() == os.path.splitdrive(d)[0].lower()
            if same_vol:
                os.rename(s, d); rows.append((k, s, d, ""))
            else:
                h = sha1(s); shutil.copy2(s, d)
                if sha1(d) != h: os.remove(d); raise RuntimeError(f"sha1 mismatch: {s}")
                os.remove(s); rows.append((k, s, d, h))
    for k, s, _ in P.ops:
        if k == "rmdir":
            try: os.rmdir(s); rows.append((k, s, "", ""))
            except OSError as e: print("  ! rmdir failed:", s, e)
    with open(manifest, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f); w.writerow(["op", "src", "dst", "sha1"]); w.writerows(rows)
    return len(rows)


def undo(manifest):
    rows = list(csv.DictReader(open(manifest, encoding="utf-8")))
    n = 0
    for r in reversed(rows):
        k, s, d = r["op"], r["src"], r["dst"]
        if k == "rmdir": os.makedirs(s, exist_ok=True); n += 1
        elif k == "drop-dup": shutil.copy2(d, s); n += 1
        elif k in ("rename", "derived-rename") or (k == "move" and not r["sha1"]):
            os.makedirs(os.path.dirname(s), exist_ok=True); os.rename(d, s); n += 1
        elif k == "move":
            os.makedirs(os.path.dirname(s), exist_ok=True); shutil.copy2(d, s)
            if sha1(s) == r["sha1"]: os.remove(d); n += 1
    print(f"undo: {n}/{len(rows)} reverted")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--creator")
    ap.add_argument("--rename-raw", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--undo", metavar="MANIFEST")
    a = ap.parse_args()
    if a.undo:
        return undo(a.undo)
    if not a.creator:
        ap.error("--creator required")
    P = build(a.creator, a.rename_raw)
    show(P, a.creator)
    if not a.apply:
        print("\n(dry-run: nothing touched -- add --apply)"); return
    m = os.path.join(paths.DATA, f"unstage_manifest_{paths._win_safe(a.creator)[:20]}_{time.strftime('%Y%m%d_%H%M%S')}.csv")
    n = apply(P, m)
    print(f"\nAPPLIED {n} ops. manifest: {m}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
