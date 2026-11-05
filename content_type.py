#!/usr/bin/env python3
r"""
content_type.py -- classify every work as talking / mixed / no-talking from transcript density
(Japanese chars per minute). Pure-SFX ASMR (ear cleaning, tapping) reads ~0 chars/min; chatty
roleplay/streams read high. Reads _data/corpus/corpus.jsonl; writes _data/content_type.json so the
library can filter by interaction style. No GPU, no audio re-probe.

  python content_type.py
"""
import json, os, sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

ROOT = paths.ROOT
CORPUS = os.path.join(paths.DATA, "corpus", "corpus.jsonl")
OUT = os.path.join(paths.DATA, "content_type.json")


def classify(cpm, cues_per_min):
    if cpm < 15 and cues_per_min < 2:
        return "no-talking"        # pure SFX / ambience
    if cpm < 80:
        return "mixed"             # mostly sounds, some speech
    return "talking"               # roleplay / chat-heavy


def main():
    works = [json.loads(l) for l in open(CORPUS, encoding="utf-8") if l.strip()]
    out = {}
    counts = Counter()
    for w in works:
        dur_min = max((w.get("dur_sec") or 0) / 60, 0.1)
        chars = w.get("ja_chars") or 0
        cues = w.get("ja_cues") or 0
        if chars == 0 and cues == 0:
            ct = "untranscribed"
        else:
            ct = classify(chars / dur_min, cues / dur_min)
        counts[ct] += 1
        out[w["id"]] = {"type": ct, "cpm": round(chars / dur_min, 1), "creator": w["creator"]}
    json.dump({"counts": dict(counts), "works": out}, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"=== content type ({len(works)} works) -> {OUT} ===")
    for k, v in counts.most_common():
        print(f"  {k:14} {v}")


if __name__ == "__main__":
    main()
