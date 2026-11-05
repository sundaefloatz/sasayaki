#!/usr/bin/env python3
r"""
dedup_scan.py -- FLAG (never delete) likely-duplicate works in the collection. "Immich for audio":
fingerprints every work from its acoustic profile (duration + loudness + stereo width + silence)
and groups near-identical ones, plus exact title collisions across folders. Writes a review report;
a human decides. Reads _data/corpus/corpus.jsonl (acoustic per work).

  python dedup_scan.py
"""
import json, os, re, sys
from collections import defaultdict

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths
CORPUS = os.path.join(paths.DATA, "corpus", "corpus.jsonl")
OUT = os.path.join(paths.DATA, "dedup_report.json")


def norm_title(t):
    t = re.sub(r"^\d{4}[-.]\d{2}[-.]\d{2}\s*", "", t or "")        # strip leading date
    t = re.sub(r"[\s【】\[\]\(\)♡♥、。!！?？・…~〜\-_/⧸]+", "", t.lower())  # strip punctuation/space
    return t


def fp(ac):
    if not ac or not ac.get("durationSec"):
        return None
    dur = ac["durationSec"]
    if abs(dur - 14400) < 1:                               # exactly 4h = analysis cap, not a real dur
        return None
    g = lambda k: (ac.get(k) or 0)
    if g("rmsDb") == 0 and g("peakDb") == 0 and g("stereoWidthDb") == 0:
        return None                                        # all-zero = placeholder/failed analysis
    return (round(dur), round(g("rmsDb"), 1), round(g("peakDb"), 1),
            round(g("stereoWidthDb"), 1), round(g("silenceRatio"), 2))


def main():
    works = [json.loads(l) for l in open(CORPUS, encoding="utf-8") if l.strip()]
    by_fp = defaultdict(list)
    by_title = defaultdict(list)
    by_ct = defaultdict(list)
    for w in works:
        f = fp(w.get("acoustic"))
        if f:
            by_fp[f].append(w)
        nt = norm_title(w.get("title"))
        if len(nt) >= 6:
            by_title[nt].append(w)
            by_ct[(w["creator"], nt)].append(w)

    # same creator + same title alone over-flags creators who reuse ONE templated title (e.g. dated VTuber
    # streams all titled "#Creator04 #ASMR #Vtuber"). Require matching DURATION (<=3s) too -> a genuine re-upload,
    # not just a shared title. Works without acoustic duration are skipped (can't confirm).
    def dur_of(w):
        return round((w.get("acoustic") or {}).get("durationSec", 0))
    exact_dups = []
    for g in by_ct.values():
        if len(g) < 2:
            continue
        clusters = []
        for w in sorted(g, key=dur_of):
            d = dur_of(w)
            if d <= 0:
                continue
            for c in clusters:
                if abs(dur_of(c[0]) - d) <= 3:
                    c.append(w); break
            else:
                clusters.append([w])
        exact_dups += [c for c in clusters if len(c) > 1]                   # same creator + title + duration
    acoustic_dups = [g for g in by_fp.values() if len(g) > 1]
    title_dups = [g for g in by_title.values()
                  if len(g) > 1 and len({w["creator"] for w in g}) > 1]   # same title, different folders

    def slim(g, why):
        return {"why": why, "n": len(g),
                "works": [{"id": w["id"], "creator": w["creator"], "title": w["title"][:70],
                           "dur": round((w.get("acoustic") or {}).get("durationSec", 0)),
                           "media": (w.get("paths") or {}).get("media", "")} for w in g]}

    report = {"exact_reuploads": [slim(g, "same creator + same title (high confidence)") for g in exact_dups],
              "acoustic_duplicates": [slim(g, "near-identical audio fingerprint") for g in acoustic_dups],
              "title_collisions": [slim(g, "same title across different folders") for g in title_dups]}
    json.dump(report, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    e_files = sum(len(g) for g in exact_dups)
    a_files = sum(len(g) for g in acoustic_dups)
    print(f"=== dedup scan ({len(works)} works) -> {OUT} ===")
    print(f"  HIGH-CONFIDENCE exact re-uploads : {len(exact_dups)} groups ({e_files} files, ~{e_files - len(exact_dups)} redundant)")
    print(f"  soft acoustic-fingerprint dups   : {len(acoustic_dups)} groups ({a_files} files)")
    print(f"  cross-folder title clashes       : {len(title_dups)}")
    print("  (FLAGGED for review -- nothing deleted)")
    for g in exact_dups[:10]:
        print(f"  !! re-upload x{len(g)}: {g[0]['creator'][:20]} :: {g[0]['title'][:50]}")


if __name__ == "__main__":
    main()
