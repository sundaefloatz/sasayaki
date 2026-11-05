#!/usr/bin/env python3
"""select_dlsite_untranscribed.py -- find DLsite tracks that have NO subtitle yet and write an
fw_transcribe config, deduping the mp3/wav CONTAINER copies of the same recording (one scan per
unique audio) while keeping the SEあり / SEなし variants SEPARATE (they are different audio, with
different jobs -- SEなし is the clean voice source for ASR; SEあり keeps the sound-effect layer for
SFX-cue work).

Source-selection rules (2026-07-03, per the owner):
  - prefer the UNCOMPRESSED container (wav/flac) over lossy (mp3/m4a) -- via paths.prefer_source;
    the earlier logic ranked mp3 ABOVE wav, which was backwards.
  - SEなし (no-SFX) is the preferred VOICE source; SEあり is its own unit, not collapsed into なし.
  - every sub this pipeline generates is stamped Sasayaki-made in _data/sasayaki_provenance.json so
    it's never confused with an official/bundled sub.

  python select_dlsite_untranscribed.py            # build _jobs/transcribe_dlsite.json + prov plan
"""
import os, json, time, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

SUB = os.path.dirname(os.path.abspath(__file__))
ROOT = paths.ROOT
DLA = os.path.join(ROOT, "DLsite", "Audio")
AUD = (".mp3", ".m4a", ".wav", ".flac", ".opus", ".ogg")
MODEL = os.path.join(SUB, "models", "anime-whisper-ct2")
PROV = os.path.join(paths.DATA, "sasayaki_provenance.json")

_NOSE = ("なし", "無し", "効果音なし", "se無し", "noSE", "no_se")


def product_key(audio):
    rel = os.path.relpath(audio, DLA).split(os.sep)        # circle/product/[variant/]track.ext
    return os.sep.join(rel[:2]) if len(rel) >= 2 else rel[0]


def se_state(path):
    """'nose' if this file lives in a no-SFX variant folder, else 'se'. Keeps SEあり/SEなし apart so
    the container-dedup never collapses two genuinely-different mixes into one."""
    low = path.lower()
    return "nose" if any(m.lower() in low for m in _NOSE) else "se"


def load_prov():
    try:
        return json.load(open(PROV, encoding="utf-8"))
    except Exception:
        return {"note": "Sasayaki-generated ASR subtitles -- NOT official/bundled. Keyed by sub path.",
                "subs": {}}


def main():
    # group by (product, track, SE-state): container copies (mp3/wav) of the SAME mix land together;
    # SEあり vs SEなし stay in separate groups.
    groups = {}
    for dp, _, files in os.walk(DLA):
        for f in files:
            if os.path.splitext(f)[1].lower() in AUD and ".subbed." not in f.lower():
                p = os.path.join(dp, f)
                key = (product_key(p), os.path.splitext(f)[0], se_state(p))
                groups.setdefault(key, []).append(p)

    prov = load_prov()
    items, covered, uniq = [], 0, 0
    for (prod, track, se), files in sorted(groups.items()):
        uniq += 1
        # already covered if ANY container copy of this exact mix has a sub -- as a legacy
        # sibling OR mirror-side (post derived-layer migration, subs live in the mirror)
        if any(os.path.exists(os.path.splitext(p)[0] + ".ja.srt")
               or os.path.exists(paths.art(p, "ja.srt")) for p in files):
            covered += 1
            continue
        pick = paths.prefer_source(files)                  # uncompressed first
        # NEW subs go to the mirror (2026-07-03 derived-layer: never write into the library);
        # art() is DLsite-aware -- relpath keying preserves the shipped product structure.
        srt = paths.art(pick, "ja.srt", make=True)
        items.append({"input": pick.replace("\\", "/"),
                      "srt_transcribe": srt.replace("\\", "/")})
        # record provenance NOW keyed by the sub path fw_transcribe will write (classified Sasayaki-made)
        prov["subs"][os.path.relpath(srt, ROOT).replace("\\", "/")] = {
            "source": "sasayaki-asr", "model": "anime-whisper-ct2",
            "src_audio": os.path.relpath(pick, ROOT).replace("\\", "/"),
            "src_format": os.path.splitext(pick)[1].lower(), "se_variant": se,
            "planned": time.strftime("%Y-%m-%d %H:%M")}

    cfg = {"model": MODEL.replace("\\", "/"), "device": "cuda", "compute_type": "float16",
           "language": "ja", "tasks": ["transcribe"], "vad": False, "word_timestamps": False, "items": items}
    out = os.path.join(SUB, "_jobs", "transcribe_dlsite.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    json.dump(cfg, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.makedirs(os.path.dirname(PROV), exist_ok=True)
    prov["updated"] = time.strftime("%Y-%m-%d %H:%M")
    json.dump(prov, open(PROV, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    fmt = {}
    for it in items:
        e = os.path.splitext(it["input"])[1].lower(); fmt[e] = fmt.get(e, 0) + 1
    print(f"unique (track x SE-variant) units: {uniq}  | already subbed: {covered}  | TO TRANSCRIBE: {len(items)}")
    print(f"  chosen source formats: {fmt}   (uncompressed preferred)")
    print(f"wrote {out}")
    print(f"provenance -> {PROV}  ({len(prov['subs'])} Sasayaki-made subs tracked)")
    for it in items[:6]:
        print("   ", it["input"].split("/")[-1][:70])


if __name__ == "__main__":
    main()
