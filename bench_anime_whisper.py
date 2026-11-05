#!/usr/bin/env python3
"""
bench_anime_whisper.py -- generalization benchmark. Runs anime-whisper on a SAMPLE
of files from several creators and reports whether it actually works on each:
  - coverage  : last-cue end / duration  (≈100% = no truncation)
  - hallucination : many cues but <=2 unique text values (the "Thank you for
                    watching" / single-phrase loop) -> FAIL
  - cues / uniq lines

Writes results into _wiki/grades.json -> transcription[creator]["anime-whisper"].
Creator names contain commas, so --creators uses '|' as the separator.

  python bench_anime_whisper.py --root "D:\\...\\Asmr" --n 3 \
         --creators "Creator19 クリエイター19|Creator07 クリエイター07|..."
"""
import os, sys, re, json, glob, subprocess, tempfile, time, argparse

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths
AUD = (".m4a", ".mp3", ".wav", ".flac", ".opus", ".ogg")
VID = (".mp4", ".mkv", ".webm")


def sample(cdir, n):
    auds = sorted(f for e in AUD for f in glob.glob(os.path.join(cdir, "*" + e)))
    vids = sorted(f for e in VID for f in glob.glob(os.path.join(cdir, "*" + e))
                  if ".subbed." not in os.path.basename(f))
    return (auds or vids)[:n]


def duration(f):
    try:
        return float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                     "-of", "csv=p=0", f], capture_output=True, text=True).stdout.strip())
    except Exception:
        return 0.0


def srt_report(p, dur):
    t = open(p, encoding="utf-8", errors="ignore").read()
    times = re.findall(r"-->\s*(\d\d):(\d\d):(\d\d),(\d\d\d)", t)
    n = t.count("-->")
    txts = [l.strip() for l in t.splitlines() if l.strip() and "-->" not in l and not l.strip().isdigit()]
    uniq = len(set(txts))
    cover = None
    if times and dur:
        h, m, s, ms = times[-1]
        cover = min((int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000) / dur, 1.0)
    return dict(cues=n, uniq=uniq, cover=cover, hallucinated=(n >= 8 and uniq <= 2))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--creators", required=True, help="'|'-separated creator folder names")
    ap.add_argument("--n", type=int, default=3)
    ap.add_argument("--compute", default="int8_float16")
    a = ap.parse_args()

    creators = [c.strip() for c in a.creators.split("|") if c.strip()]
    model = os.path.join(SUB, "models", "anime-whisper-ct2")
    items, meta = [], []
    for c in creators:
        cdir = os.path.join(a.root, c)
        if not os.path.isdir(cdir):
            print(f"  ! not found: {c}"); continue
        outd = paths.bench_dir(c, "aw", make=True)   # app-owned _data\bench, not inside the creator folder
        for f in sample(cdir, a.n):
            base = os.path.splitext(os.path.basename(f))[0]
            srt = os.path.join(outd, base + ".ja.srt")
            items.append({"input": f, "srt_transcribe": srt})
            meta.append((c, f, srt))

    print(f"=== anime-whisper generalization benchmark: {len(items)} files / {len(creators)} creators (compute={a.compute}) ===")
    cfg = {"model": model, "device": "cuda", "compute_type": a.compute, "language": "ja",
           "tasks": ["transcribe"], "vad": False, "word_timestamps": False, "items": items}
    cfgp = os.path.join(tempfile.gettempdir(), "bench_aw_cfg.json")
    json.dump(cfg, open(cfgp, "w", encoding="utf-8"))
    subprocess.run([sys.executable, os.path.join(SUB, "fw_transcribe.py"), cfgp])

    gpath = os.path.join(paths.WIKI, "grades.json")
    os.makedirs(os.path.dirname(gpath), exist_ok=True)
    grades = json.load(open(gpath, encoding="utf-8")) if os.path.exists(gpath) else {}
    tr = grades.setdefault("transcription", {})
    print("\n=== RESULTS ===")
    bycr = {}
    for c, f, srt in meta:
        if not os.path.exists(srt):
            print(f"  {c[:22]:22} {os.path.basename(f)[:34]:34} -> FAILED (no output)")
            continue
        r = srt_report(srt, duration(f))
        bycr.setdefault(c, []).append(r)
        flag = "*** HALLUCINATION LOOP ***" if r["hallucinated"] else ("ok" if (r["cover"] or 0) > 0.9 else "LOW COVERAGE")
        print(f"  {c[:22]:22} {os.path.basename(f)[:34]:34} cues={r['cues']:<4} uniq={r['uniq']:<4} cover={(r['cover'] or 0)*100:3.0f}%  {flag}")
    for c, rows in bycr.items():
        covs = [r["cover"] for r in rows if r["cover"] is not None]
        tr.setdefault(c, {})["anime-whisper"] = dict(
            files=len(rows), sample=True,
            cover=round(sum(covs) / len(covs), 3) if covs else None,
            cues_mean=round(sum(r["cues"] for r in rows) / len(rows), 1),
            hallucinated=sum(1 for r in rows if r["hallucinated"]))
    grades["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    json.dump(grades, open(gpath, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\nwrote {gpath}")


if __name__ == "__main__":
    main()
