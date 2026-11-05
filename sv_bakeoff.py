#!/usr/bin/env python3
"""
sv_bakeoff.py -- Whisper-robust speaker-verification bakeoff for Sasayaki.

The creator-ID voiceprint pilot came back WEAK (gap 0.047, held-out 64%) because
ECAPA-voxceleb was trained on normal speech and whispered ASMR voices converge.
This script re-embeds the same 6-creator clip set with whisper-robust models and
better scoring, then reports whether any config clears the 0.10 gap threshold.

Models tested:
  ecapa    -- SpeechBrain ECAPA-TDNN (baseline, apples-to-apples vs pilot)
  wavlm    -- microsoft/wavlm-base-plus-sv (SSL, robust to non-neutral effort)
  redimnet -- IDRnD/ReDimNet-B2 (SOTA whispered-SV, 1.88% EER whisper-to-whisper)

Scoring:
  cosine   -- raw cosine similarity (same as pilot)
  asnorm   -- AS-Norm (cohort = other creators' works; attacks high-inter collapse)

Text fusion:
  Uses per-creator bge-m3 embeddings from _data/segments (already computed by
  embed_segments.py). Sweeps alpha in {0, 0.25, 0.5, 0.75, 1.0} to find best mix.
  Text-ID is partly stylometric so audio-only numbers gate the reorg use case;
  fusion is the upper bound when transcripts exist.

Usage:
  .ov-venv\\Scripts\\python.exe sv_bakeoff.py                          # full overnight
  .ov-venv\\Scripts\\python.exe sv_bakeoff.py --models ecapa,wavlm --limit 2  # smoke
  .ov-venv\\Scripts\\python.exe sv_bakeoff.py --report-only           # rebuild report
"""
import os, sys, json, time, argparse, struct
import numpy as np

# reuse the pilot's infra without reimplementing it
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from voiceprint_pilot import (
    find_works, ffprobe_dur, decode_window, normalize_volume,
    window_offsets, srt_window_offsets, is_stress, safe,
    cos, split_train_holdout,
    DEFAULT_CREATORS, WHISPER_HEAVY,
    SR, WIN, K,
    MODELS_DIR, ROOT,
)
import paths

DATA      = paths.DATA
BAKEOFF   = os.path.join(DATA, "voiceprints", "_bakeoff")
SEG_META  = os.path.join(DATA, "segments", "meta.jsonl")
SEG_VECS  = os.path.join(DATA, "segments", "vecs.f32")
REP_JSON  = os.path.join(DATA, "sv_bakeoff_report.json")
REP_MD    = os.path.join(DATA, "sv_bakeoff_report.md")
VEC_DIM   = 1024   # bge-m3 output dim

ALL_MODELS    = ["ecapa", "wavlm", "redimnet"]
ALL_SCORINGS  = ["cosine", "asnorm"]
FUSION_ALPHAS = [0.0, 0.25, 0.5, 0.75, 1.0]


# ------------------------------------------------------------------ model loaders

def load_ecapa():
    from speechbrain.inference.classifiers import EncoderClassifier
    from speechbrain.utils.fetching import LocalStrategy
    savedir = os.path.join(MODELS_DIR, "ecapa-voxceleb")
    enc = EncoderClassifier.from_hparams(
        source="speechbrain/spkrec-ecapa-voxceleb",
        savedir=savedir,
        run_opts={"device": "cpu"},
        local_strategy=LocalStrategy.COPY,
    )
    enc.eval()
    return enc


def load_wavlm():
    import sys, types
    # speechbrain registers a k2_fsa lazy loader that fails if k2 isn't installed;
    # stub it before importing transformers WavLM to prevent the conflict.
    k2_mod = "speechbrain.integrations.k2_fsa"
    if k2_mod not in sys.modules:
        sys.modules[k2_mod] = types.ModuleType(k2_mod)
    from transformers import Wav2Vec2FeatureExtractor, WavLMForXVector
    name = "microsoft/wavlm-base-plus-sv"
    feat = Wav2Vec2FeatureExtractor.from_pretrained(name)
    model = WavLMForXVector.from_pretrained(name)
    model.eval()
    return feat, model


def load_redimnet():
    import torch
    # ReDimNet-B2: SOTA on whispered-SV (1.88% EER whisper-to-whisper)
    model = torch.hub.load(
        "IDRnD/ReDimNet", "b2", pretrained=True, source="github"
    )
    model.eval()
    return model


# ------------------------------------------------------------------ embed one wav

def embed_ecapa(enc, wav):
    import torch
    t = torch.tensor(wav).unsqueeze(0)
    lens = torch.ones(1)
    with torch.no_grad():
        v = enc.encode_batch(t, lens).squeeze().numpy().astype(np.float32)
    return v / (np.linalg.norm(v) + 1e-9)


def embed_wavlm(feat, model, wav):
    import torch
    inputs = feat(wav, sampling_rate=SR, return_tensors="pt", padding=True)
    with torch.no_grad():
        v = model(**inputs).embeddings.squeeze().numpy().astype(np.float32)
    return v / (np.linalg.norm(v) + 1e-9)


def embed_redimnet(model, wav):
    import torch
    t = torch.tensor(wav).unsqueeze(0)
    with torch.no_grad():
        v = model(t).squeeze().numpy().astype(np.float32)
    return v / (np.linalg.norm(v) + 1e-9)


# ------------------------------------------------------------------ per-creator build

def works_json(model_name, creator):
    d = os.path.join(BAKEOFF, model_name)
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"{safe(creator)}.works.json")


def build_creator_model(model_name, encoder_bundle, creator):
    out_j = works_json(model_name, creator)
    if os.path.exists(out_j):
        print(f"  [skip] {model_name}/{creator} already done", flush=True)
        return json.load(open(out_j, encoding="utf-8"))

    works = find_works(creator)
    print(f"  [{model_name}] {creator}: {len(works)} works", flush=True)
    rows = []
    for i, w in enumerate(works, 1):
        title = os.path.splitext(os.path.basename(w))[0]
        dur = ffprobe_dur(w)
        vecs = []
        for ss in (srt_window_offsets(w, dur) or window_offsets(dur)):
            wav = decode_window(w, ss, WIN)
            if wav is None:
                continue
            wav = normalize_volume(wav)
            try:
                if model_name == "ecapa":
                    v = embed_ecapa(*encoder_bundle, wav)
                elif model_name == "wavlm":
                    v = embed_wavlm(*encoder_bundle, wav)
                elif model_name == "redimnet":
                    v = embed_redimnet(*encoder_bundle, wav)
                else:
                    continue
            except Exception as e:
                print(f"    embed fail @ {ss:.0f}s: {e}", flush=True)
                continue
            vecs.append(v)
        if not vecs:
            continue
        m = np.mean(vecs, axis=0)
        m = m / (np.linalg.norm(m) + 1e-9)
        rows.append({
            "title": title,
            "path": os.path.relpath(w, ROOT),
            "vec": m.tolist(),
            "n": len(vecs),
            "stress": is_stress(title),
        })
        print(f"    ({i}/{len(works)}) {len(vecs)}win  {title[:55]}", flush=True)

    data = {"creator": creator, "whisperHeavy": creator in WHISPER_HEAVY, "works": rows}
    json.dump(data, open(out_j, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return data


# ------------------------------------------------------------------ text embeddings

def load_text_refs(creators):
    """Build per-creator and per-work bge-m3 text references from existing segment index."""
    if not (os.path.exists(SEG_META) and os.path.exists(SEG_VECS)):
        print("  [text] segment index not found — skipping text fusion", flush=True)
        return None, None

    # read all rows + vectors
    rows = [json.loads(l) for l in open(SEG_META, encoding="utf-8")]
    n = len(rows)
    dim = VEC_DIM
    raw = open(SEG_VECS, "rb").read()
    expected = n * dim * 4
    if len(raw) < expected:
        print(f"  [text] vecs.f32 truncated ({len(raw)} < {expected} bytes) — skipping", flush=True)
        return None, None
    all_vecs = np.frombuffer(raw[:expected], dtype="<f4").reshape(n, dim).astype(np.float32)

    creator_set = set(creators)
    by_creator = {c: [] for c in creator_set}
    by_key     = {}
    for i, r in enumerate(rows):
        c = r.get("creator", "")
        if c not in creator_set:
            continue
        v = all_vecs[i]
        by_creator[c].append(v)
        key = r.get("key", "")
        if key not in by_key:
            by_key[key] = []
        by_key[key].append(v)

    creator_text = {}
    for c, vecs in by_creator.items():
        if vecs:
            m = np.mean(vecs, axis=0)
            creator_text[c] = m / (np.linalg.norm(m) + 1e-9)

    work_text = {}
    for key, vecs in by_key.items():
        m = np.mean(vecs, axis=0)
        work_text[key] = m / (np.linalg.norm(m) + 1e-9)

    print(f"  [text] loaded {len(creator_text)} creator refs, {len(work_text)} work refs", flush=True)
    return creator_text, work_text


# ------------------------------------------------------------------ AS-Norm

def asnorm_score(probe_vec, ref_vec, cohort_vecs, top_n=None):
    """AS-Norm: normalize cosine score by each side's cohort statistics.
    Falls back to raw cosine when the cohort is too small or std is degenerate
    (e.g. only 1–2 creators → all cohort scores collapse to the same value)."""
    raw = cos(probe_vec, ref_vec)
    if len(cohort_vecs) < 4:
        return raw
    n = top_n or max(4, len(cohort_vecs) // 2)

    probe_scores = sorted([cos(probe_vec, c) for c in cohort_vecs], reverse=True)[:n]
    ref_scores   = sorted([cos(ref_vec,   c) for c in cohort_vecs], reverse=True)[:n]

    std_a = np.std(probe_scores)
    std_t = np.std(ref_scores)
    if std_a < 0.001 or std_t < 0.001:  # degenerate cohort → fall back
        return raw

    mu_a, mu_t = np.mean(probe_scores), np.mean(ref_scores)
    norm = 0.5 * ((raw - mu_a) / std_a + (raw - mu_t) / std_t)
    return float(norm)


# ------------------------------------------------------------------ evaluation

def evaluate(all_data, creators, model_name, scoring, creator_text, work_text):
    """Run train/holdout eval for one (model, scoring) combo. Returns metrics dict."""
    names = [c for c in creators if c in all_data]

    train_ref = {}
    holdout = {}
    stress_rows = {}
    for c in names:
        rows = all_data[c]["works"]
        tr, ho = split_train_holdout(rows)
        if tr:
            ref = np.mean([np.asarray(r["vec"], np.float32) for r in tr], axis=0)
            train_ref[c] = ref / (np.linalg.norm(ref) + 1e-9)
        holdout[c] = ho
        stress_rows[c] = [r for r in rows if r["stress"]]

    ref_names = [c for c in names if c in train_ref]
    if not ref_names:
        return None

    # cohort vecs per creator (all non-self work vecs, for AS-Norm)
    cohort = {}
    for c in ref_names:
        cohort[c] = [np.asarray(r["vec"], np.float32)
                     for oc in ref_names if oc != c
                     for r in all_data[oc]["works"]]

    def score_pair(probe_v, ref_c):
        if scoring == "asnorm":
            return asnorm_score(probe_v, train_ref[ref_c], cohort[ref_c])
        return cos(probe_v, train_ref[ref_c])

    # intra cohesion
    intra = {}
    for c in ref_names:
        tr, _ = split_train_holdout(all_data[c]["works"])
        scores = [score_pair(np.asarray(r["vec"], np.float32), c) for r in tr]
        intra[c] = round(float(np.mean(scores)), 4) if scores else None

    # inter separation
    matrix = {a: {b: round(score_pair(train_ref[a], b), 4) for b in ref_names} for a in ref_names}
    inter  = {c: round(float(np.mean([matrix[c][o] for o in ref_names if o != c])), 4)
              for c in ref_names}

    mean_intra = round(float(np.mean([v for v in intra.values() if v is not None])), 4)
    mean_inter = round(float(np.mean(list(inter.values()))), 4)
    gap = round(mean_intra - mean_inter, 4)

    # held-out top-1 (audio only)
    ho_total = ho_correct = 0
    ho_detail = []
    for c in ref_names:
        for r in holdout.get(c, []):
            pv = np.asarray(r["vec"], np.float32)
            scores = sorted(((score_pair(pv, o), o) for o in ref_names), reverse=True)
            pred = scores[0][1]
            ok = (pred == c)
            ho_total += 1; ho_correct += int(ok)
            ho_detail.append({"creator": c, "pred": pred, "ok": ok,
                              "score": round(scores[0][0], 3),
                              "title": r["title"][:55]})
    ho_acc = round(ho_correct / ho_total, 3) if ho_total else None

    # whisper degradation flag
    whisper_ok = {}
    for c in ref_names:
        if all_data[c]["whisperHeavy"]:
            gap_c = (intra.get(c) or 0) - inter.get(c, 0)
            whisper_ok[c] = "holds" if gap_c > 0.05 else "degraded"

    # text fusion (if text refs available)
    fusion = {}
    if creator_text and work_text:
        for alpha in FUSION_ALPHAS:
            fho_total = fho_correct = 0
            for c in ref_names:
                ct = creator_text.get(c)
                for r in holdout.get(c, []):
                    pv = np.asarray(r["vec"], np.float32)
                    # match key from title (best-effort: title == key base)
                    wt = work_text.get(r["title"])
                    best_c = None; best_s = -999
                    for o in ref_names:
                        a_score = score_pair(pv, o)
                        ot = creator_text.get(o)
                        t_score = cos(wt, ot) if (wt is not None and ot is not None) else a_score
                        s = alpha * a_score + (1.0 - alpha) * t_score
                        if s > best_s:
                            best_s = s; best_c = o
                    fho_total += 1; fho_correct += int(best_c == c)
            fusion[str(alpha)] = round(fho_correct / fho_total, 3) if fho_total else None
        best_alpha = max(fusion, key=lambda k: fusion[k] or 0)
        best_fusion_acc = fusion[best_alpha]
    else:
        best_alpha = None; best_fusion_acc = None

    return {
        "model": model_name,
        "scoring": scoring,
        "meanIntra": mean_intra,
        "meanInter": mean_inter,
        "gap": gap,
        "verdict": ("PASS" if gap > 0.10 else "WEAK" if gap > 0.03 else "FAILS"),
        "heldOutAcc": ho_acc,
        "heldOutTotal": ho_total,
        "heldOutCorrect": ho_correct,
        "intraCohesion": intra,
        "interSeparation": inter,
        "whisperStatus": whisper_ok,
        "matrix": matrix,
        "heldOutDetail": ho_detail,
        "textFusion": fusion,
        "bestFusionAlpha": best_alpha,
        "bestFusionAcc": best_fusion_acc,
    }


# ------------------------------------------------------------------ report

def write_report(results, creators, all_data_by_model):
    combos = [r for r in results if r is not None]
    if not combos:
        print("no results to report", flush=True)
        return

    # find overall best by held-out acc
    best = max(combos, key=lambda r: r.get("heldOutAcc") or 0)

    rep = {
        "generated": time.strftime("%Y-%m-%d %H:%M"),
        "baseline": {"model": "ecapa", "scoring": "cosine",
                     "gap": 0.047, "heldOutAcc": 0.642, "verdict": "WEAK"},
        "results": combos,
        "bestConfig": {"model": best["model"], "scoring": best["scoring"],
                       "gap": best["gap"], "verdict": best["verdict"],
                       "heldOutAcc": best["heldOutAcc"]},
        "recommendation": (
            f"Use {best['model']}/{best['scoring']} — {best['verdict']}, "
            f"gap {best['gap']}, held-out {best['heldOutAcc']}"
            + (f"; best text fusion alpha={best['bestFusionAlpha']} -> {best['bestFusionAcc']}"
               if best.get("bestFusionAcc") else "")
        ),
    }
    json.dump(rep, open(REP_JSON, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    # markdown
    L = []
    L.append("# Sasayaki — Speaker-ID Bakeoff Verdict\n")
    L.append(f"*{rep['generated']} · whisper-robust SV bakeoff*\n")
    b = rep["bestConfig"]
    L.append(f"## Winner: **{b['model']}/{b['scoring']}** — **{b['verdict']}**")
    L.append(f"- Gap {b['gap']} (>0.10 = PASS), held-out top-1 {b['heldOutAcc']}")
    bl = rep["baseline"]
    L.append(f"- Baseline (ecapa/cosine): gap {bl['gap']}, held-out {bl['heldOutAcc']} — **{bl['verdict']}**")
    L.append(f"\n*{rep['recommendation']}*\n")

    L.append("\n## All configurations")
    L.append("| model | scoring | gap | verdict | held-out top-1 | best fusion α | fusion acc |")
    L.append("|---|---|--:|:--|--:|--:|--:|")
    for r in combos:
        L.append(f"| {r['model']} | {r['scoring']} | {r['gap']} | **{r['verdict']}** | "
                 f"{r['heldOutAcc']} | {r.get('bestFusionAlpha','—')} | {r.get('bestFusionAcc','—')} |")

    # per-creator table for best config
    L.append(f"\n## Per-creator detail — {b['model']}/{b['scoring']}")
    L.append("| Creator | whisper | intra | inter | status |")
    L.append("|---|:--:|--:|--:|:--|")
    for r in combos:
        if r["model"] == b["model"] and r["scoring"] == b["scoring"]:
            for c in creators:
                if c not in r["intraCohesion"]:
                    continue
                wh = "yes" if c in WHISPER_HEAVY else ""
                ws = r["whisperStatus"].get(c, "")
                L.append(f"| {c} | {wh} | {r['intraCohesion'].get(c,'—')} | "
                         f"{r['interSeparation'].get(c,'—')} | {ws} |")

    # whisper robustness summary
    L.append("\n## Whisper robustness — all models")
    L.append("| model/scoring | Creator23 | Creator29 クリエイター29 |")
    L.append("|---|:--|:--|")
    for r in combos:
        ws = r.get("whisperStatus", {})
        creator = ws.get("Creator23 クリエイター23", "n/a")
        Creator29 = ws.get("Creator29 クリエイター29", "n/a")
        L.append(f"| {r['model']}/{r['scoring']} | {sata} | {Creator29} |")

    open(REP_MD, "w", encoding="utf-8").write("\n".join(L) + "\n")
    print(f"\nreport -> {REP_MD}", flush=True)
    print(f"  best: {b['model']}/{b['scoring']} gap={b['gap']} verdict={b['verdict']} "
          f"held-out={b['heldOutAcc']}", flush=True)


# ------------------------------------------------------------------ main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--creators", nargs="*", default=DEFAULT_CREATORS)
    ap.add_argument("--models", default=",".join(ALL_MODELS))
    ap.add_argument("--limit", type=int, default=0,
                    help="process only first N creators (smoke test)")
    ap.add_argument("--report-only", action="store_true")
    ap.add_argument("--force", action="store_true",
                    help="re-embed even if .works.json already exists")
    a = ap.parse_args()

    creators = a.creators
    if a.limit:
        creators = creators[:a.limit]
    model_names = [m.strip() for m in a.models.split(",") if m.strip()]

    os.makedirs(BAKEOFF, exist_ok=True)

    if not a.report_only:
        # load text refs once
        print("loading text embeddings for fusion…", flush=True)
        creator_text, work_text = load_text_refs(creators)

        all_data_by_model = {}
        # load transformers-based models (wavlm, redimnet) BEFORE speechbrain-based (ecapa)
        # so speechbrain's lazy loaders don't interfere with HuggingFace transformers imports
        TRANSFORMERS_FIRST = {"wavlm", "redimnet"}
        ordered_models = (sorted(model_names, key=lambda m: 0 if m in TRANSFORMERS_FIRST else 1))
        for mn in ordered_models:
            print(f"\n=== loading encoder: {mn} ===", flush=True)
            try:
                if mn == "ecapa":
                    bundle = (load_ecapa(),)
                elif mn == "wavlm":
                    bundle = load_wavlm()   # returns (feat, model) tuple
                elif mn == "redimnet":
                    bundle = (load_redimnet(),)
                else:
                    print(f"  unknown model {mn}, skipping", flush=True)
                    continue
            except Exception as e:
                print(f"  failed to load {mn}: {e}", flush=True)
                continue

            data_for_model = {}
            for c in creators:
                t0 = time.time()
                if a.force:
                    p = works_json(mn, c)
                    if os.path.exists(p):
                        os.remove(p)
                data_for_model[c] = build_creator_model(mn, bundle, c)
                print(f"  -> {c} [{mn}] done in {time.time()-t0:.0f}s", flush=True)
            all_data_by_model[mn] = data_for_model
    else:
        # reconstruct from saved files
        creator_text, work_text = load_text_refs(creators)
        all_data_by_model = {}
        for mn in model_names:
            data_for_model = {}
            for c in creators:
                j = works_json(mn, c)
                if os.path.exists(j):
                    data_for_model[c] = json.load(open(j, encoding="utf-8"))
            all_data_by_model[mn] = data_for_model

    # evaluate all combos
    results = []
    for mn in model_names:
        if mn not in all_data_by_model:
            continue
        ad = all_data_by_model[mn]
        for scoring in ALL_SCORINGS:
            print(f"\n--- evaluating {mn}/{scoring} ---", flush=True)
            r = evaluate(ad, creators, mn, scoring, creator_text, work_text)
            if r:
                results.append(r)
                print(f"    gap={r['gap']} verdict={r['verdict']} "
                      f"held-out={r['heldOutAcc']}", flush=True)

    write_report(results, creators, all_data_by_model)


if __name__ == "__main__":
    main()
