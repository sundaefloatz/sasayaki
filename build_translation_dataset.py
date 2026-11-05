#!/usr/bin/env python3
r"""
build_translation_dataset.py -- THE KEYSTONE (Step 0 of the compute plan).

Aligns the OWNED official DLsite JA<->EN subtitle pairs (the 24k-gold professional translations) into a
JA->EN dataset. JA and EN are segmented differently by the pros, so we align by TIME-OVERLAP (each JA cue is
assigned to the EN cue it most overlaps; the EN cue's JA source = the concatenation of its assigned JA cues) --
index-zip would be wrong. 100% owned content, READ-ONLY on the subs (never modifies the gold).

This one job feeds three tracks:
  - Track D (train):  pairs.jsonl  -- ~tens of thousands of pro JA->EN pairs for a LoRA fine-tune
  - Track B (A/B):    eval.jsonl   -- held-out answer-key (split by WORK, no leakage) to score models against pro EN
  - Track A (calib):  seg_stats.json -- official-EN chars/cue, sec/cue, SFX-rendering style to calibrate resegment

Outputs -> _data/translation_dataset/
  python build_translation_dataset.py            # build everything
  python build_translation_dataset.py --holdout 0.1
"""
import os, sys, re, glob, json, random, argparse, statistics

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

ROOT = paths.ROOT
DL = os.path.join(ROOT, "DLsite")
OUT = os.path.join(paths.DATA, "translation_dataset")
_TS = re.compile(r"(\d\d):(\d\d):(\d\d)[,.](\d\d\d)\s*-->\s*(\d\d):(\d\d):(\d\d)[,.](\d\d\d)")
_SFX = re.compile(r"\*[^*]+\*|【[^】]+】|\([^)]*sound[^)]*\)", re.I)   # how pro EN renders non-verbal sound


def parse_srt(path):
    cues = []
    try:
        raw = open(path, encoding="utf-8", errors="ignore").read()
    except Exception:
        return cues
    for b in re.split(r"\n\s*\n", raw):
        m = _TS.search(b)
        if not m:
            continue
        g = [int(x) for x in m.groups()]
        t0 = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
        t1 = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
        txt = " ".join(l.strip() for l in b.splitlines()
                       if l.strip() and "-->" not in l and not l.strip().isdigit())
        if txt:
            cues.append((t0, t1, txt))
    return cues


def overlap(a0, a1, b0, b1):
    return max(0.0, min(a1, b1) - max(a0, b0))


def align(ja, en):
    """Assign each JA cue to its best-overlap EN cue; EN's JA source = concat of its assigned JA cues."""
    buckets = [[] for _ in en]
    for (j0, j1, jt) in ja:
        best, bestov = -1, 0.0
        for i, (e0, e1, _) in enumerate(en):
            ov = overlap(j0, j1, e0, e1)
            if ov > bestov:
                bestov, best = ov, i
        if best >= 0 and bestov > 0:
            buckets[best].append((j0, jt))
    pairs = []
    for i, (e0, e1, et) in enumerate(en):
        js = " ".join(t for _, t in sorted(buckets[i])).strip()
        et = et.strip()
        if not js or not et:
            continue
        # drop gross misalignments (one side ~empty relative to the other)
        if len(js) > 12 * len(et) or len(et) > 12 * len(js):
            continue
        pairs.append({"ja": js, "en": et, "t0": round(e0, 1), "t1": round(e1, 1)})
    return pairs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--holdout", type=float, default=0.1)
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    os.makedirs(OUT, exist_ok=True)
    works = []
    for e in glob.glob(os.path.join(DL, "**", "*.en.srt"), recursive=True):
        ja = e[:-7] + ".ja.srt"
        if os.path.exists(ja):
            works.append((e, ja))
    random.Random(a.seed).shuffle(works)
    n_eval = max(1, int(len(works) * a.holdout))
    eval_set = set(works[:n_eval])

    en_chars, en_secs, sfx_samples, sfx_cues, total_en_cues = [], [], [], 0, 0
    fine_chars, fine_secs, n_fine, n_coarse = [], [], 0, 0
    ntr = nev = 0
    ftr = open(os.path.join(OUT, "pairs.jsonl"), "w", encoding="utf-8")
    fev = open(os.path.join(OUT, "eval.jsonl"), "w", encoding="utf-8")
    for e, ja in works:
        encues = parse_srt(e)
        jacues = parse_srt(ja)
        if not encues or not jacues:
            continue
        rel = os.path.relpath(e, ROOT)
        work = os.path.basename(e)[:-7]
        # Segmentation-style stats from the OFFICIAL EN. NOTE: ~2/3 of DLsite "official" subs are themselves
        # 30s-windowed (coarse, auto-captioned). The professional TARGET for Track A is the FINE subset
        # (per-work median cue < 8s) -- calibrate to those, not the median dragged up by the coarse majority.
        wdur = [t1 - t0 for (t0, t1, _) in encues]
        fine = statistics.median(wdur) < 8 if wdur else False
        n_fine += int(fine); n_coarse += int(not fine)
        for (t0, t1, txt) in encues:
            total_en_cues += 1
            en_chars.append(len(txt))
            en_secs.append(round(t1 - t0, 2))
            if fine:
                fine_chars.append(len(txt)); fine_secs.append(round(t1 - t0, 2))
            if _SFX.search(txt):
                sfx_cues += 1
                if len(sfx_samples) < 60:
                    sfx_samples.append(txt[:80])
        pairs = align(jacues, encues)
        is_eval = (e, ja) in eval_set
        f = fev if is_eval else ftr
        for p in pairs:
            p["work"] = work
            p["src"] = rel
            p["seg"] = "fine" if fine else "coarse"
            f.write(json.dumps(p, ensure_ascii=False) + "\n")
            if is_eval:
                nev += 1
            else:
                ntr += 1
    ftr.close(); fev.close()

    def stat(x):
        x = sorted(x)
        return {"n": len(x), "median": round(statistics.median(x), 1) if x else 0,
                "p10": x[len(x) // 10] if x else 0, "p90": x[len(x) * 9 // 10] if x else 0,
                "mean": round(statistics.mean(x), 1) if x else 0}
    seg = {"works": len(works), "official_en_cues": total_en_cues,
           "all_chars_per_cue": stat(en_chars), "all_secs_per_cue": stat(en_secs),
           "fine_works": n_fine, "coarse_30s_works": n_coarse,
           "professional_target": {"note": "calibrate Track A resegment to THIS (the fine <8s/cue subset)",
                                    "chars_per_cue": stat(fine_chars), "secs_per_cue": stat(fine_secs)},
           "sfx_cue_pct": round(100 * sfx_cues / max(total_en_cues, 1), 1),
           "sfx_render_samples": sfx_samples}
    json.dump(seg, open(os.path.join(OUT, "seg_stats.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    pt = seg["professional_target"]
    print(f"=== translation dataset -> {OUT} ===")
    print(f"  works: {len(works)}  (train {len(works)-n_eval} / held-out {n_eval})")
    print(f"  pairs: {ntr} train  +  {nev} eval (answer-key)  [provenance: all official]")
    print(f"  segmentation: {n_fine} fine works (<8s/cue) vs {n_coarse} coarse (30s-windowed)")
    print(f"  PROFESSIONAL TARGET (fine subset) -> Track A: median {pt['secs_per_cue']['median']}s/cue, "
          f"{pt['chars_per_cue']['median']} chars/cue (p90 {pt['chars_per_cue']['p90']})")
    print(f"  SFX-rendered cues: {seg['sfx_cue_pct']}%   e.g. {sfx_samples[:2]}")


if __name__ == "__main__":
    main()
