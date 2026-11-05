#!/usr/bin/env python3
r"""
provenance_scan.py -- inventory every subtitle in the collection and label its SOURCE, so official
(bundled / DLsite) subs are unmistakably separated from machine output. Read-only; writes
_data/provenance.json + a protected-works list. The 24k-gold rule, made auditable.

Classification per sub:
  official     -> .ass/.ssa, OR a DLsite folder carrying a matching .en.srt (bundled bilingual)
  machine-asr  -> a .ja.srt we generated (in _aw_benchmark, or a DLsite folder with NO .en)
  machine-mt   -> a .en.srt we generated (in _aw_benchmark)

  python provenance_scan.py
"""
import os, sys, json, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

ROOT = paths.ROOT
OUT = os.path.join(paths.DATA, "provenance.json")
SKIP = {"Sasayaki", "_wiki", "_data", "_secrets", "_remote", "covers", "models", "_font_backup"}


def classify(dp, fname, folder_files, under_dlsite, in_awbench):
    low = fname.lower()
    if low.endswith((".ass", ".ssa")):
        return "official"
    has_en = any(f.lower().endswith(".en.srt") for f in folder_files)
    if low.endswith(".en.srt"):
        return "machine-mt" if in_awbench else ("official" if under_dlsite else "machine-mt")
    if low.endswith(".ja.srt") or low.endswith(".ja.vtt"):
        if under_dlsite and has_en and not in_awbench:
            return "official"          # DLsite bundled bilingual work
        return "machine-asr"
    if low.endswith(".vtt"):
        return "official" if (under_dlsite and has_en and not in_awbench) else "machine-asr"
    return "other"


def classify_mirror(fname):
    """Classify a bare filename found in a work's app-data mirror folder (paths.py <kind> naming,
    e.g. 'official.en.srt', 'ja.srt', 'claude.en.srt', 'rseg.ja.srt') -- same four buckets as
    classify() above, applied to the mirror instead of the legacy creator-folder layout. The
    official.<lang> tier is protected ground truth (yt-dlp --write-subs, written straight into the
    mirror -- it was never visible to the legacy os.walk below, even before this migration); every
    other srt/vtt sitting in the mirror is our own machine output (claude/rseg tiers included --
    they're derived from our own ASR/MT, not creator-authored)."""
    low = fname.lower()
    if not low.endswith((".srt", ".vtt")):
        return "other"
    if low.startswith("official."):
        return "official"
    if ".en." in low:
        return "machine-mt"
    if any(f".{lg}." in low for lg in ("ja", "ko", "zh")):
        return "machine-asr"
    return "other"


def _scan_mirror(works, counts, protected):
    """Second inventory pass over the app-data mirror. Community machine subs used to sit beside
    the audio and were caught by the os.walk(base) loop below; now they live in
    _data/derived/<creator>/<stem>/ instead, which that loop never visits (_data is in SKIP) --
    without this pass provenance_scan would silently undercount to near-zero as more of the
    library finishes migrating. DLsite is walked directly since paths.iter_works() skips it
    (paths.SKIP), same pattern as migrate_subs_to_mirror.py's _resolvable_counts()."""
    audios = list(paths.iter_works(ROOT))
    dla = os.path.join(ROOT, "DLsite")
    if os.path.isdir(dla):
        for dp, _, fs in os.walk(dla):
            for f in fs:
                if os.path.splitext(f)[1].lower() in paths.AUD and ".subbed." not in f:
                    audios.append(os.path.join(dp, f))
    seen_dirs = set()
    for audio in audios:
        d = os.path.dirname(paths.art(audio, "ja.srt"))
        if d in seen_dirs or not os.path.isdir(d):
            continue
        seen_dirs.add(d)
        top = paths.creator_of(audio)
        for f in os.listdir(d):
            src = classify_mirror(f)
            if src == "other":
                continue
            counts[src] += 1
            if src == "official":
                protected.add(d)
            fp = os.path.join(d, f)
            rel = os.path.relpath(fp, ROOT)
            works.setdefault(top, []).append({
                "file": rel, "source": src,
                "mtime": time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(fp))),
                "model": "anime-whisper" if src == "machine-asr" else ("llm" if src == "machine-mt" else "bundled")})


def main():
    works = {}
    counts = {"official": 0, "machine-asr": 0, "machine-mt": 0, "other": 0}
    protected = set()
    for top in os.listdir(ROOT):
        if top in SKIP or top.startswith("_"):
            continue
        base = os.path.join(ROOT, top)
        if not os.path.isdir(base):
            continue
        for dp, _, fs in os.walk(base):
            under_dlsite = "DLsite" in dp
            in_awbench = "_aw_benchmark" in dp
            subs = [f for f in fs if f.lower().endswith((".srt", ".vtt", ".ass", ".ssa"))]
            if not subs:
                continue
            for f in subs:
                src = classify(dp, f, fs, under_dlsite, in_awbench)
                if src == "other":
                    continue
                counts[src] += 1
                if src == "official":
                    protected.add(dp)
                rel = os.path.relpath(os.path.join(dp, f), ROOT)
                works.setdefault(top, []).append({
                    "file": rel, "source": src,
                    "mtime": time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(os.path.join(dp, f)))),
                    "model": "anime-whisper" if src == "machine-asr" else ("llm" if src == "machine-mt" else "bundled")})
    _scan_mirror(works, counts, protected)
    payload = {"updated": time.strftime("%Y-%m-%d %H:%M"), "counts": counts,
               "protected_folders": sorted(os.path.relpath(p, ROOT) for p in protected),
               "by_creator": works}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(payload, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"=== provenance inventory -> {OUT} ===")
    print(f"  OFFICIAL (protected) subs : {counts['official']}   across {len(protected)} folders")
    print(f"  machine ASR (.ja)         : {counts['machine-asr']}")
    print(f"  machine MT  (.en)         : {counts['machine-mt']}")
    print(f"  creators with subs        : {len(works)}")


if __name__ == "__main__":
    main()
