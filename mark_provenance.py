#!/usr/bin/env python3
"""mark_provenance.py -- classify every subtitle in the library by WHO made it, so a Sasayaki-ASR
sub is never confused with an official/bundled one.

Verified 2026-07-03: DLsite ships its scripts as 台本 .txt/.pdf (all Japanese), never .srt/.vtt, and
0 subtitle files live in a 字幕/subtitle folder -- every .srt/.vtt under DLsite sits in an audio-track
folder, i.e. it was written by us. So:
  - <track>.ja.srt / .ja.vtt   -> sasayaki-asr         (anime-whisper transcription)
  - <track>.en.srt / .en.vtt   -> sasayaki-translation (translate_subs.py, JA->EN; DLsite ships no EN)
  - 台本 / シナリオ / script .txt -> official-script     (the DLsite-bundled ground truth, NOT ours)

Writes/merges _data/sasayaki_provenance.json. READ-ONLY on the library -- classifies, never deletes
or moves anything (the shipped mp3/wav/txt stay put).

  python mark_provenance.py            # whole library
  python mark_provenance.py --dlsite   # DLsite scope only
"""
import os, sys, json, time, argparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

PROV = os.path.join(paths.DATA, "sasayaki_provenance.json")
SUB_EXT = (".srt", ".vtt")
_SCRIPT_HINTS = ("台本", "シナリオ", "script")


def classify_sub(fname):
    """Classify by filename. Handles BOTH naming styles: legacy sibling (<stem>.ja.srt) and
    mirror-side (derived-layer 2026-07-03: files named exactly ja.srt / rseg.ja.srt / learn.srt /
    script.srt inside the per-work mirror folder).
    Classes: sasayaki-asr | sasayaki-translation | script-timed (early creator-.txt->srt
    conversions; the .txt original stays in the library) | youtube-caption (future grabbed
    reference corpus, tagged .yt. -- benchmark against Sasayaki output, droppable wholesale)."""
    low = fname.lower()
    def lang_of():
        # explicit mid-name tag wins (X.ja.srt, rseg.en.srt -- and the stale old-bug names like
        # ja.en.vtt, where the LAST-STYLE tag '.en.' is the truth, not the leading 'ja.')
        for t in ("ja", "en", "zh"):
            if f".{t}." in low:
                return t
        # exact mirror-style names (derived-layer: files named ja.srt / en.srt in the work folder)
        for t in ("ja", "en", "zh"):
            if low in (f"{t}.srt", f"{t}.vtt"):
                return t
        return "?"
    if ".yt." in low:
        return "youtube-caption", lang_of()
    lang = lang_of()
    if lang == "?" and "learn" not in low and "rseg" not in low:
        return "script-timed", "ja"       # untagged srt/vtt = early creator-.txt->srt conversion
    src = "sasayaki-translation" if lang in ("en", "zh") else "sasayaki-asr"
    return src, lang


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dlsite", action="store_true", help="DLsite scope only")
    a = ap.parse_args()
    roots = [os.path.join(paths.ROOT, "DLsite")] if a.dlsite else [paths.ROOT]

    try:
        prov = json.load(open(PROV, encoding="utf-8"))
    except Exception:
        prov = {"note": "Provenance of every subtitle/script in the library. sasayaki-* = machine-made "
                        "by this pipeline; official-* = shipped with the product.", "subs": {}, "scripts": {}}
    prov.setdefault("subs", {}); prov.setdefault("scripts", {})

    subs = scripts = 0
    from collections import Counter
    tally = Counter()
    for root in roots:
        for dp, dns, fs in os.walk(root):
            # don't walk our own derived mirror or app dir
            dns[:] = [d for d in dns if d not in ("Sasayaki", "_backups", "_font_backup")]
            for f in fs:
                e = os.path.splitext(f)[1].lower()
                full = os.path.join(dp, f)
                rel = os.path.relpath(full, paths.ROOT).replace("\\", "/")
                if e in SUB_EXT:
                    src, lang = classify_sub(f)
                    prov["subs"][rel] = {"source": src, "lang": lang,
                                         "classified": time.strftime("%Y-%m-%d %H:%M")}
                    subs += 1; tally[src] += 1
                elif e == ".txt" and any(h in f for h in _SCRIPT_HINTS):
                    prov["scripts"][rel] = {"source": "official-script",
                                            "classified": time.strftime("%Y-%m-%d %H:%M")}
                    scripts += 1; tally["official-script"] += 1

    prov["updated"] = time.strftime("%Y-%m-%d %H:%M")
    os.makedirs(os.path.dirname(PROV), exist_ok=True)
    json.dump(prov, open(PROV, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"classified {subs} subtitle file(s) + {scripts} official script(s)")
    print("  breakdown:", dict(tally))
    print(f"-> {PROV}")


if __name__ == "__main__":
    main()
