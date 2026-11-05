#!/usr/bin/env python3
r"""
build_dataset.py -- Layer 0 of the "Sasayaki package": fold everything we know about every work into
ONE versioned corpus (the actual asset; the index + any fine-tune are downstream of this). Joins the
catalog spine with per-work tags, acoustic features, transcripts/translations and per-creator grades.

Stays 100% local. NSFW + copyright mean the corpus is never published -- it's the private substrate
for the creator index (build_creator_index.py) and, later, a LoRA fine-tune.

Outputs (in _data/corpus/):
  corpus.jsonl   -- one row per work: ids, paths, languages, tag list, acoustic features, text sample
  corpus_card.md -- a dataset card (counts, coverage, per-creator rollup) -- safe to read/share shape

  python build_dataset.py                 # full rebuild
  python build_dataset.py --sample 5      # print 5 rows and stop (inspect the schema)
"""
import os, re, json, glob, argparse, sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

ROOT = paths.ROOT   # the library; app no longer lives inside it (2026-09-10)
WIKI = paths.WIKI
OUTDIR = os.path.join(paths.DATA, "corpus")
MEDIA_EXT = (".mp3", ".m4a", ".opus", ".wav", ".flac", ".mp4", ".mkv", ".webm")
SAMPLE_CHARS = 600   # capped transcript sample stored inline; full text stays in the referenced .srt


def load_json(path, default):
    try:
        return json.load(open(path, encoding="utf-8"))
    except Exception:
        return default


def norm_key(p):
    return p.replace("/", "\\").lower().strip()


def srt_text(path):
    """Plain dialogue text + cue count from an .srt/.vtt (timestamps, indices, tags stripped)."""
    if not path or not os.path.exists(path):
        return "", 0
    lines, cues = [], 0
    try:
        for ln in open(path, encoding="utf-8", errors="ignore"):
            s = ln.strip()
            if not s or s.isdigit() or s.upper().startswith("WEBVTT"):
                continue
            if "-->" in s:
                cues += 1
                continue
            lines.append(re.sub(r"<[^>]+>", "", s))
    except Exception:
        pass
    return " ".join(lines).strip(), cues


def find_files(creator, name):
    """Resolve a work's media + JA/EN/raw sub paths, whether it's a folder-work or a loose file."""
    cdir = os.path.join(ROOT, creator)
    workdir = os.path.join(cdir, name)
    base = os.path.join(workdir, name) if os.path.isdir(workdir) else os.path.join(cdir, name)
    out = {"media": "", "ja": "", "en": "", "raw": "", "cover": "", "script": ""}
    for ext in MEDIA_EXT:
        if os.path.exists(base + ext):
            out["media"] = base + ext; break
    for tag, suf in (("ja", ".ja.srt"), ("en", ".en.srt"), ("raw", ".srt"), ("script", ".txt")):
        if os.path.exists(base + suf):
            out[tag] = base + suf
    for cext in (".jpg", ".jpeg", ".png", ".webp"):
        if os.path.exists(base + cext): out["cover"] = base + cext; break
        if os.path.exists(os.path.join(cdir, name + cext)): out["cover"] = os.path.join(cdir, name + cext); break
    return out, (os.path.isdir(workdir))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=0)
    a = ap.parse_args()

    catalog = load_json(os.path.join(WIKI, "catalog.json"), [])
    tags = load_json(os.path.join(WIKI, "tags.json"), {}).get("works", {})
    audio = load_json(os.path.join(WIKI, "audio_index.json"), {})
    grades = load_json(os.path.join(WIKI, "grades.json"), {})
    products = load_json(os.path.join(WIKI, "DLsite", "_products.json"), {}).get("products", [])

    tagk = {norm_key(k): v for k, v in tags.items()}
    audk = {norm_key(k): v for k, v in audio.items()}

    os.makedirs(OUTDIR, exist_ok=True)
    rows, per_creator = [], defaultdict(lambda: {"works": 0, "ja": 0, "en": 0, "tagged": 0, "sec": 0.0})
    for e in catalog:
        creator, name = e.get("creator", ""), e.get("name", "")
        if not creator or not name:
            continue
        f, foldered = find_files(creator, name)
        rel = norm_key(f"{creator}\\{name}\\{name}.mp3" if foldered else f"{creator}\\{name}.mp3")
        feat = audk.get(rel) or {}
        wtags = tagk.get(rel) or []
        # match by basename if the exact .mp3 key missed (m4a / different ext)
        if not feat or not wtags:
            bn = norm_key(f"{name}.")
            for k, v in (audk if not feat else {}).items():
                if k.endswith(bn + "mp3") or (("\\" + bn) in k): feat = feat or v
            for k, v in (tagk if not wtags else {}).items():
                if k.endswith(bn + "mp3") or (("\\" + bn) in k): wtags = wtags or v
        ja_txt, ja_cues = srt_text(f["ja"]) or srt_text(f["raw"])
        en_txt, en_cues = srt_text(f["en"])
        dur = float(feat.get("durationSec") or e.get("dur") or 0)
        row = {
            "id": f"{creator}|{name}",
            "creator": creator,
            "title": name,
            "year": e.get("year", ""),
            "kind": e.get("kind", ""),
            "official": bool(e.get("official")),
            "lang": {"ja": bool(f["ja"] or f["raw"]), "en": bool(f["en"])},
            "ja_cues": ja_cues, "en_cues": en_cues, "ja_chars": len(ja_txt),
            "tags": wtags,
            "acoustic": {k: feat.get(k) for k in ("durationSec", "channels", "rmsDb", "peakDb",
                                                  "dynamicRangeDb", "stereoWidthDb", "silenceRatio",
                                                  "stereoWidth", "binauralWidth") if k in feat},
            "dur_sec": round(dur, 1),
            "paths": {k: (os.path.relpath(v, ROOT) if v else "") for k, v in f.items()},
            "text": (name + " :: " + ja_txt)[:SAMPLE_CHARS],
        }
        rows.append(row)
        pc = per_creator[creator]
        pc["works"] += 1; pc["sec"] += dur
        pc["ja"] += int(row["lang"]["ja"]); pc["en"] += int(row["lang"]["en"]); pc["tagged"] += int(bool(wtags))

    if a.sample:
        for r in rows[:a.sample]:
            print(json.dumps(r, ensure_ascii=False, indent=1))
        print(f"\n({len(rows)} works total; not written -- --sample mode)"); return

    with open(os.path.join(OUTDIR, "corpus.jsonl"), "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    # dataset card (shape only -- no dialogue text)
    tot_h = sum(p["sec"] for p in per_creator.values()) / 3600
    card = [f"# Sasayaki corpus -- dataset card", "",
            f"- works: **{len(rows)}**", f"- creators: **{len(per_creator)}**",
            f"- total audio: **{tot_h:.1f} h**",
            f"- with JA transcript: **{sum(r['lang']['ja'] for r in rows)}**",
            f"- with EN translation: **{sum(r['lang']['en'] for r in rows)}**",
            f"- tagged: **{sum(1 for r in rows if r['tags'])}**",
            f"- DLsite-enriched products: **{len(products)}**", "",
            "## per-creator", "", "| creator | works | hours | JA | EN | tagged |", "|---|--:|--:|--:|--:|--:|"]
    for c, p in sorted(per_creator.items(), key=lambda kv: -kv[1]["works"]):
        card.append(f"| {c} | {p['works']} | {p['sec']/3600:.1f} | {p['ja']} | {p['en']} | {p['tagged']} |")
    card += ["", "## schema (corpus.jsonl, one row per work)", "",
             "`id, creator, title, year, kind, official, lang{ja,en}, ja_cues, en_cues, ja_chars,`",
             "`tags[], acoustic{durationSec,channels,rmsDb,peakDb,dynamicRangeDb,...}, dur_sec, paths{}, text`", "",
             "_Full dialogue stays in the referenced .srt files; `text` is a capped title+JA sample for embedding._",
             "_Local-only: NSFW + copyright -> never published. Feeds build_creator_index.py + future LoRA._"]
    open(os.path.join(OUTDIR, "corpus_card.md"), "w", encoding="utf-8").write("\n".join(card))

    print(f"corpus -> {os.path.join(OUTDIR, 'corpus.jsonl')}  ({len(rows)} works, {len(per_creator)} creators, {tot_h:.1f}h)")
    print(f"card   -> {os.path.join(OUTDIR, 'corpus_card.md')}")


if __name__ == "__main__":
    main()
