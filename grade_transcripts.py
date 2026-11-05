#!/usr/bin/env python3
"""
grade_transcripts.py -- objective ASR grading against ground-truth .txt transcripts.

For each audio file whose folder holds a same-named .txt (the official / manual
full transcript), score an engine's ASR subtitle (.ja.srt) against it:
  - CER  : character error rate vs ground truth (lower better; sim = 1-CER)
  - cover: fraction of the audio duration the cues span (catches truncation)
  - cues : cue count

Results go into _wiki/grades.json under transcription[creator][label], so several
engines can be compared side by side on the dashboard. 100% local, no network.

  python grade_transcripts.py --root "D:\\...\\Asmr" --creators "Creator23 クリエイター23" \
         --hyp-subdir _aw_benchmark --label anime-whisper
"""
import os, re, json, glob, argparse, unicodedata, subprocess, time, statistics
from rapidfuzz.distance import Levenshtein

import sys as _sys
_sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import split_cues as SC
from golden_set import resolve_script
from paths import DATA as _DATA, WIKI as _WIKI, stem_of, find_sub, iter_works

AUD = (".mp3", ".m4a", ".wav", ".flac", ".opus", ".ogg", ".aac", ".wma")
_PUNCT = set("。、，．・…‥！？!?｡｢｣「」『』（）()【】〔〕［］[]｛｝{}～〜ー－-—_＿♪♡♥☆★、,.　 \t\r\n"
                + "：:；;／/＼\\＊*＃#＠@＆&％%＋+＝=｜|＜＞<>＂'\"`^〝〟“”‘’")


def norm(s):
    """NFKC + strip punctuation/space so CER reflects CONTENT, not styling."""
    s = unicodedata.normalize("NFKC", s)
    return "".join(ch for ch in s if ch not in _PUNCT)


def srt_text(p):
    out = []
    for ln in open(p, encoding="utf-8", errors="ignore"):
        ln = ln.rstrip("\n")
        s = ln.strip()
        if not s or "-->" in s or s.isdigit():
            continue
        out.append(s)
    return "".join(out)


def srt_stats(p, dur):
    t = open(p, encoding="utf-8", errors="ignore").read()
    times = re.findall(r"-->\s*(\d\d):(\d\d):(\d\d),(\d\d\d)", t)
    n = t.count("-->")
    cover = None
    if times and dur:
        h, m, s, ms = times[-1]
        cover = min((int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000) / dur, 1.0)
    return n, cover


def duration(f):
    try:
        return float(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", f],
            capture_output=True, text=True).stdout.strip())
    except Exception:
        return 0.0


_SENT_END = re.compile(r"[。！？!?]")


def seg_metrics(hyp_p):
    """Segmentation quality of a hyp .srt: cue count, median secs/cue, median chars/cue."""
    cues = SC.parse_srt(hyp_p)
    if not cues:
        return {"cues": 0, "med_sec": 0.0, "med_chars": 0.0}
    durs = [max(0.0, e - s) for s, e, _ in cues]
    chars = [len(t) for _, _, t in cues]
    return {"cues": len(cues), "med_sec": round(statistics.median(durs), 1),
            "med_chars": round(statistics.median(chars), 1)}


def boundary_ratio(raw_ref, n_cues):
    """hyp cues per ref sentence: ~1.0 = granularity matches the 台本's sentences, >>1 = over-split,
    <<1 = 30s-wall under-split. Cheap boundary proxy needing no timestamp alignment."""
    sents = max(1, len(_SENT_END.findall(raw_ref)))
    return round(n_cues / sents, 2)


def grade_one(audio, ref_p, hyp_p):
    """CER + segmentation + boundary for one (audio, ground-truth script, hyp .srt). None if unusable."""
    raw_ref = open(ref_p, encoding="utf-8", errors="ignore").read()
    ref = norm(raw_ref)
    if not ref:
        return None
    hyp = norm(srt_text(hyp_p))
    cer = Levenshtein.distance(hyp, ref) / len(ref)
    n, cover = srt_stats(hyp_p, duration(audio))
    sm = seg_metrics(hyp_p)
    return dict(cer=round(cer, 4), sim=round(max(0.0, 1 - cer), 4),
                cover=round(cover, 3) if cover is not None else None,
                cues=n, med_sec=sm["med_sec"], med_chars=sm["med_chars"],
                boundary=boundary_ratio(raw_ref, n))


def grade_creator(cdir, hyp_subdir):
    """hyp_subdir given: explicit flat benchmark-hypothesis dir override (e.g. _aw_benchmark) --
    hyp .ja.srt looked up there by basename, unchanged raw-path behavior. hyp_subdir empty
    (production case): resolve mirror-first via find_sub(). Audio discovery is paths.iter_works()
    either way -- the old top-level-only glob(cdir/*ext) missed any work nested in a per-work
    subfolder (the norm for this library), and never saw the mirror at all."""
    hdir = os.path.join(cdir, hyp_subdir) if hyp_subdir else None
    rows = []
    for a in sorted(iter_works(cdir)):
        base = stem_of(a)
        # resolve ground truth via the golden resolver (sibling .txt, then 台本 subfolders)
        ref_p, _how = resolve_script(a)
        if hdir:
            hyp_p = os.path.join(hdir, base + ".ja.srt")
            if not os.path.exists(hyp_p):
                hyp_p = None
        else:
            hyp_p = find_sub(a, "ja.srt")
        if not (ref_p and os.path.exists(ref_p) and hyp_p):
            continue
        m = grade_one(a, ref_p, hyp_p)
        if m is None:
            continue
        rows.append(dict(file=base, **m))
    return rows


def summarize(rows):
    if not rows:
        return dict(files=0)
    cers = [r["cer"] for r in rows]
    covs = [r["cover"] for r in rows if r["cover"] is not None]
    med_secs = [r["med_sec"] for r in rows if r.get("med_sec") is not None]
    med_chars = [r["med_chars"] for r in rows if r.get("med_chars") is not None]
    bnds = [r["boundary"] for r in rows if r.get("boundary") is not None]
    worst = sorted(rows, key=lambda r: -r["cer"])[:5]
    return dict(
        files=len(rows),
        cer=round(sum(cers) / len(cers), 4),
        sim=round(max(0.0, 1 - sum(cers) / len(cers)), 4),
        cover=round(sum(covs) / len(covs), 3) if covs else None,
        cues_mean=round(sum(r["cues"] for r in rows) / len(rows), 1),
        med_sec=round(statistics.median(med_secs), 1) if med_secs else None,
        med_chars=round(statistics.median(med_chars), 1) if med_chars else None,
        boundary=round(statistics.median(bnds), 2) if bnds else None,
        worst=[dict(file=w["file"][:48], cer=w["cer"], cover=w["cover"]) for w in worst],
    )


def grade_golden(root, golden_path, hyp_subdir, log=print):
    """Grade exactly the curated golden.json set; return (rows, by_class). CER-per-class is the
    signal that drives per-creator/acoustic threshold calibration (quiet creators mis-transcribe
    differently than loud ones)."""
    g = json.load(open(golden_path, encoding="utf-8"))
    rows, by_class, skipped_low = [], {}, 0
    for w in g.get("works", []):
        if w.get("low_confidence"):        # ambiguous script match -> not a trustworthy CER anchor
            skipped_low += 1
            continue
        audio = os.path.join(root, w["audio"])
        ref_p = os.path.join(root, w["resolved_script_path"])
        hyp_p = None
        if hyp_subdir:
            cand = os.path.join(os.path.dirname(audio), hyp_subdir, stem_of(audio) + ".ja.srt")
            hyp_p = cand if os.path.exists(cand) else None
        if not hyp_p:
            hyp_p = find_sub(audio, "ja.srt")
        if not (hyp_p and os.path.exists(hyp_p) and os.path.exists(ref_p)):
            continue
        m = grade_one(audio, ref_p, hyp_p)
        if m is None:
            continue
        cls = w.get("acoustic_class", "?")
        row = dict(file=w["work"], acoustic_class=cls, **m)
        rows.append(row)
        by_class.setdefault(cls, []).append(row)
    return rows, by_class, skipped_low


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--creators", default="", help="comma-separated filter; default = all with .txt")
    ap.add_argument("--hyp-subdir", default="", help="where the .ja.srt live (e.g. _aw_benchmark); default = creator folder")
    ap.add_argument("--label", default="", help="engine label; default = hyp-subdir or 'current'")
    ap.add_argument("--golden", action="store_true",
                    help="grade the curated _data/golden.json set and report CER per acoustic class")
    args = ap.parse_args()

    label = args.label or (args.hyp_subdir.strip("_/\\") or "current")
    want = [c.strip() for c in args.creators.split(",") if c.strip()]
    creators = want or [d for d in os.listdir(args.root)
                        if os.path.isdir(os.path.join(args.root, d)) and not d.startswith(("_", "."))]

    gpath = os.path.join(_WIKI, "grades.json")
    os.makedirs(os.path.dirname(gpath), exist_ok=True)
    grades = {}
    if os.path.exists(gpath):
        try:
            grades = json.load(open(gpath, encoding="utf-8"))
        except Exception:
            grades = {}
    tr = grades.setdefault("transcription", {})

    if args.golden:
        golden_path = os.path.join(_DATA, "golden.json")
        if not os.path.exists(golden_path):
            print("no _data/golden.json -- run golden_set.py first")
            return
        all_rows, _bc, skipped_low = grade_golden(args.root, golden_path, args.hyp_subdir)
        if not all_rows:
            print(f"golden set had no gradable confident works ({skipped_low} low-confidence skipped)")
            return
        # CER > 1.0 is impossible for a correct pairing (hyp far longer/different than ref) -> the
        # auto-resolved 台本 is the wrong file. Quarantine those so the calibration number is honest.
        MISPAIR = 1.0
        suspect = [r for r in all_rows if r["cer"] > MISPAIR]
        rows = [r for r in all_rows if r["cer"] <= MISPAIR]
        by_class = {}
        for r in rows:
            by_class.setdefault(r["acoustic_class"], []).append(r)
        print(f"golden grading: {len(rows)} trustworthy works, {len(by_class)} classes  "
              f"({skipped_low} low-confidence, {len(suspect)} suspected-mispair CER>1 quarantined) (label={label})")
        cls_summary = {}
        for cls, rws in sorted(by_class.items()):
            s = summarize(rws)
            cls_summary[cls] = s
            print(f"  {cls:16} n={s['files']:<3} CER={s['cer']:.3f} sim={s['sim']*100:.1f}%  "
                  f"med {s['med_sec']}s/{s['med_chars']}c  bound {s['boundary']}")
        overall = summarize(rows) if rows else dict(files=0)
        if rows:
            print(f"  {'OVERALL':16} n={overall['files']:<3} CER={overall['cer']:.3f} sim={overall['sim']*100:.1f}%")
        if suspect:
            print(f"  -- quarantined (curate/repair the 台本 pairing in golden.json): "
                  f"{', '.join(r['file'][:34] for r in suspect[:8])}{' ...' if len(suspect) > 8 else ''}")
        grades.setdefault("golden", {})[label] = {
            "overall": overall, "by_class": cls_summary,
            "suspected_mispair": [r["file"] for r in suspect],
            "updated": time.strftime("%Y-%m-%dT%H:%M:%S")}
        grades["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        json.dump(grades, open(gpath, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"wrote {gpath}  (golden.{label})")
        return

    print(f"grading transcripts (label={label}, hyp={args.hyp_subdir or '<creator dir>'})")
    for c in creators:
        cdir = os.path.join(args.root, c)
        if not os.path.isdir(cdir):
            continue
        rows = grade_creator(cdir, args.hyp_subdir)
        if not rows:
            continue
        s = summarize(rows)
        tr.setdefault(c, {})[label] = s
        print(f"  {c[:40]:40} n={s['files']:<3} CER={s['cer']:.3f} sim={s['sim']*100:.1f}% cover={(s['cover'] or 0)*100:.0f}%")

    grades["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    json.dump(grades, open(gpath, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"wrote {gpath}")


if __name__ == "__main__":
    main()
