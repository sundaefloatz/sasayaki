#!/usr/bin/env python3
r"""
ab_translate.py -- A/B the JA->EN translators against the held-out OFFICIAL DLsite answer-key.

Step 0 built _data/translation_dataset/eval.jsonl: 3,093 professional JA->EN cue pairs from 37 held-out
works (no training leakage). Those official EN lines are GROUND TRUTH. This harness translates the JA
side with each candidate model and scores the candidate's EN against the official EN with TWO metrics:

  chrF   -- deterministic character n-gram F-score vs the reference (free, no GPU). Rewards literal overlap.
  judge  -- a neutral LLM (qwen2.5:32b, NOT a contestant) sees the JA source + the official reference +
            the anonymized candidates and scores each 1-10 for fidelity to the reference's meaning & tone.
            Catches good translations that paraphrase (which chrF unfairly dings).

Contestants:
  baseline   qwen2.5:14b                              (current production translator)
  hunyuan    hunyuan-mt-abliterated:7b-chimera        (Tencent MT specialist, half the size -- NEW)
  ensemble   shisa-v2 + swallow + abliterate-14b, per-cue fused by qwen2.5:32b (the expensive option)

The decision this informs: is the ensemble (a multi-hour library-wide run) worth it over the baseline,
and is the MT specialist a better/cheaper baseline? Runs unattended, model-batched to minimize Ollama
swaps. 100% local, READ-ONLY on the official subs.

  python ab_translate.py --per-work 2 --works 4            # quick smoke test (~8 cues)
  python ab_translate.py --per-work 6                      # full A/B over all 37 held-out works
  python ab_translate.py --per-work 6 --no-ensemble        # baseline vs hunyuan only (fast)
  python ab_translate.py --per-work 6 --no-judge           # chrF only (no LLM judge)
"""
import os, sys, re, json, time, random, argparse
from collections import Counter

SUB = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("SASAYAKI_LLM", "http://localhost:11434/v1")
sys.path.insert(0, SUB)
import paths
ROOT = paths.ROOT   # library root via paths.py (app no longer lives inside the library, 2026-09-10)
import translate_subs as ts          # translate_cues(), PLACEHOLDER
import grade_translations as gt       # chat()
import translate_ensemble as ens      # MODELS, fuse(), JUDGE

EVAL = os.path.join(paths.DATA, "translation_dataset", "eval.jsonl")
OUT = os.path.join(paths.DATA, "ab_translate.json")

BASELINE = ("baseline", "qwen2.5:14b")
HUNYUAN = ("hunyuan", "huihui_ai/hunyuan-mt-abliterated:7b-chimera")
QWEN32B = ("qwen32b", "qwen2.5:32b")   # the strong model as a CHEAP direct translator (no fusion)
JUDGE = "qwen2.5:32b"                  # neutral strong judge, not a contestant

JUDGE_SYS = (
    "You are a strict bilingual (Japanese->English) subtitle QA judge for intimate ASMR / voice works. "
    "You are given a Japanese source line, a PROFESSIONAL reference English translation, and several "
    "anonymized candidate translations labeled [A], [B], ... Score how well EACH candidate conveys the "
    "same meaning, tone and intimacy as the reference, in natural English. ASMR onomatopoeia rendered as "
    "*italic* stage directions (*kiss*, *lick lick*, *soft breath*) is GOOD, not an error. Do not reward "
    "censorship. Score each candidate 1-10 (10 = matches the reference's meaning & tone, fully natural; "
    "1 = wrong, garbled, or empty). Reply with ONE compact JSON object only mapping each label to its "
    'integer score, e.g. {"A":8,"B":6,"C":9}.'
)


# ---------------------------------------------------------------------------
# chrF -- character n-gram F-score (beta=2, sacrebleu-style, whitespace-stripped)
# ---------------------------------------------------------------------------

def _ngrams(s, n):
    return Counter(s[i:i + n] for i in range(len(s) - n + 1))


def chrf(hyp, ref, max_n=6, beta=2.0):
    hyp = re.sub(r"\s+", "", (hyp or "").lower())
    ref = re.sub(r"\s+", "", (ref or "").lower())
    if not hyp or not ref:
        return 0.0
    precs, recs = [], []
    for n in range(1, max_n + 1):
        h, r = _ngrams(hyp, n), _ngrams(ref, n)
        if not h or not r:
            continue
        ov = sum((h & r).values())
        precs.append(ov / max(sum(h.values()), 1))
        recs.append(ov / max(sum(r.values()), 1))
    if not precs:
        return 0.0
    P, R = sum(precs) / len(precs), sum(recs) / len(recs)
    if P + R == 0:
        return 0.0
    b2 = beta * beta
    return round(100 * (1 + b2) * P * R / (b2 * P + R), 2)


# ---------------------------------------------------------------------------
# sampling + translation
# ---------------------------------------------------------------------------

def load_sample(per_work, n_works, seed):
    rows = [json.loads(l) for l in open(EVAL, encoding="utf-8")]
    bywork = {}
    for r in rows:
        if r["ja"].strip() and r["en"].strip():
            bywork.setdefault(r["work"], []).append(r)
    works = sorted(bywork)
    if n_works:
        works = works[:n_works]
    sample = []
    for w in works:
        items = sorted(bywork[w], key=lambda r: r.get("t0", 0))
        if len(items) > per_work:
            step = max(1, len(items) // per_work)
            items = items[::step][:per_work]
        sample.extend(items)
    return sample


def translate_all(model_id, sample, log):
    """Translate every sampled cue with one model, in per-work batches. Returns list aligned to sample."""
    out = [""] * len(sample)
    works = {}
    for i, r in enumerate(sample):
        works.setdefault(r["work"], []).append(i)
    t0 = time.time()
    for w, idxs in works.items():
        cues_t = [(f"00:00:{j:02d},000 --> 00:00:{j:02d},900", sample[i]["ja"]) for j, i in enumerate(idxs)]
        res = ts.translate_cues(model_id, cues_t, chunk=8, api=None, log=lambda *_: None)
        for k, i in enumerate(idxs):
            out[i] = res[k] if k < len(res) else ""
    log(f"    {model_id.split('/')[-1][:34]:34} {len(sample)} cues in {time.time()-t0:.0f}s")
    return out, round(time.time() - t0, 1)


def translate_ensemble_all(sample, log):
    per, secs = {}, 0.0
    for label, mid in ens.MODELS:
        per[label], dt = translate_all(mid, sample, log)
        secs += dt
    out = [""] * len(sample)
    t0 = time.time()
    for i, r in enumerate(sample):
        cand = {m: per[m][i] for m, _ in ens.MODELS if per[m][i] and per[m][i] != ts.PLACEHOLDER}
        if cand:
            _best, out[i] = ens.fuse(r["ja"], cand)
    log(f"    {'fuse (qwen2.5:32b)':34} {len(sample)} cues in {time.time()-t0:.0f}s")
    return out, round(secs + time.time() - t0, 1)


# ---------------------------------------------------------------------------
# LLM judge (reference-aware, anonymized)
# ---------------------------------------------------------------------------

def judge_cue(ja, ref, cands, rnd):
    items = [(nm, tx) for nm, tx in cands.items() if tx and tx != ts.PLACEHOLDER]
    if not items:
        return {}
    rnd.shuffle(items)
    labels = "ABCDE"[:len(items)]
    block = (f"Japanese source: {ja}\n"
             f"Reference (professional) English: {ref}\n\nCandidate translations:\n"
             + "\n".join(f"[{lab}] {tx}" for lab, (_, tx) in zip(labels, items)))
    try:
        raw = gt.chat(JUDGE, JUDGE_SYS, block, max_tokens=300)
        m = re.search(r"\{.*\}", raw, re.S)
        d = json.loads(m.group(0)) if m else {}
    except Exception:
        d = {}
    out = {}
    for lab, (nm, _) in zip(labels, items):
        v = d.get(lab)
        if isinstance(v, (int, float)):
            out[nm] = max(1.0, min(10.0, float(v)))
    return out


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main():
    global JUDGE
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-work", type=int, default=6, help="cues sampled per held-out work")
    ap.add_argument("--works", type=int, default=0, help="cap number of works (0=all 37)")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--no-ensemble", action="store_true", help="skip the (expensive) 3-model ensemble")
    ap.add_argument("--no-hunyuan", action="store_true", help="drop hunyuan (it lost phase 1)")
    ap.add_argument("--add-32b", action="store_true", help="add qwen2.5:32b as a direct-translate contestant")
    ap.add_argument("--reuse-ensemble", action="store_true",
                    help="reuse cached ensemble outputs from the prior run (fix doesn't touch it -> saves the fuse)")
    ap.add_argument("--no-judge", action="store_true", help="chrF only, skip the LLM judge")
    ap.add_argument("--judge-model", default=JUDGE)
    a = ap.parse_args()
    JUDGE = a.judge_model
    rnd = random.Random(a.seed)
    log = lambda s="": print(s, flush=True)

    sample = load_sample(a.per_work, a.works, a.seed)
    n_works = len(set(r["work"] for r in sample))
    log(f"=== ab_translate: {len(sample)} cues / {n_works} held-out works  (answer-key: official DLsite EN) ===")

    contestants = [BASELINE]
    if not a.no_hunyuan:
        contestants.append(HUNYUAN)
    if a.add_32b:
        contestants.append(QWEN32B)
    log("\n[translate] running contestants (model-batched to minimize Ollama swaps):")
    hyps, timings = {}, {}
    for name, mid in contestants:
        log(f"  {name}:")
        hyps[name], timings[name] = translate_all(mid, sample, log)
    if a.reuse_ensemble:
        cached = json.load(open(OUT, encoding="utf-8"))
        crows = cached["rows"]
        if len(crows) != len(sample):
            raise SystemExit(f"reuse-ensemble: cached rows {len(crows)} != sample {len(sample)} "
                             f"(use the SAME --per-work/--works/--seed as the cached run)")
        hyps["ensemble"] = [r["hyp"].get("ensemble", "") for r in crows]
        timings["ensemble"] = cached.get("summary", {}).get("ensemble", {}).get("translate_secs", "(reused)")
        log("  ensemble: reused from cached run (unchanged by the language fix)")
    elif not a.no_ensemble:
        log("  ensemble:")
        hyps["ensemble"], timings["ensemble"] = translate_ensemble_all(sample, log)

    names = list(hyps.keys())

    # --- score: chrF (always) + judge (optional) ---
    log("\n[score] chrF vs reference" + ("" if a.no_judge else " + LLM judge"))
    rows = []
    judge_scores = {n: [] for n in names}
    chrf_scores = {n: [] for n in names}
    for i, r in enumerate(sample):
        ja, ref = r["ja"], r["en"]
        row = {"work": r["work"][:30], "seg": r.get("seg"), "ja": ja, "ref": ref, "hyp": {}, "chrf": {}, "judge": {}}
        for n in names:
            h = hyps[n][i]
            row["hyp"][n] = h
            c = chrf(h, ref)
            row["chrf"][n] = c
            chrf_scores[n].append(c)
        if not a.no_judge:
            cands = {n: hyps[n][i] for n in names}
            js = judge_cue(ja, ref, cands, rnd)
            row["judge"] = js
            for n, v in js.items():
                judge_scores[n].append(v)
            if (i + 1) % 20 == 0:
                log(f"    judged {i+1}/{len(sample)}")
        rows.append(row)

    # --- aggregate ---
    def mean(xs):
        return round(sum(xs) / len(xs), 2) if xs else None

    summary = {}
    for n in names:
        summary[n] = {
            "model": dict(contestants).get(n, "ensemble:shisa+swallow+abliterate / fuse qwen2.5:32b"),
            "chrf": mean(chrf_scores[n]),
            "judge": mean(judge_scores[n]) if not a.no_judge else None,
            "translate_secs": timings[n],
            "n": len(chrf_scores[n]),
        }

    # per-cue winners (by chrf and by judge)
    chrf_wins = {n: 0 for n in names}
    judge_wins = {n: 0 for n in names}
    for row in rows:
        cw = max(names, key=lambda n: row["chrf"].get(n, 0))
        chrf_wins[cw] += 1
        if row["judge"]:
            jw = max(row["judge"], key=lambda n: row["judge"][n])
            judge_wins[jw] += 1

    out = {"updated": time.strftime("%Y-%m-%dT%H:%M:%S"), "cues": len(sample), "works": n_works,
           "judge_model": JUDGE if not a.no_judge else None, "summary": summary,
           "chrf_wins": chrf_wins, "judge_wins": judge_wins, "rows": rows}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    # --- verdict ---
    log("\n" + "=" * 64)
    log(f"  A/B VERDICT  ({len(sample)} cues, {n_works} works, vs official DLsite EN)")
    log("=" * 64)
    hdr = f"  {'contestant':12} {'chrF':>7} {'judge':>7} {'chrF-win':>9} {'judge-win':>10} {'sec':>7}"
    log(hdr)
    log("  " + "-" * 60)
    for n in sorted(names, key=lambda n: -(summary[n]["judge"] or summary[n]["chrf"] or 0)):
        s = summary[n]
        jw = f"{judge_wins[n]}" if not a.no_judge else "-"
        log(f"  {n:12} {s['chrf']:>7} {str(s['judge'] or '-'):>7} "
            f"{chrf_wins[n]:>9} {jw:>10} {s['translate_secs']:>7}")
    log(f"\n  wrote {OUT}")
    # decision hint
    if not a.no_ensemble and "ensemble" in summary:
        base_j = summary["baseline"]["judge"] or summary["baseline"]["chrf"]
        ens_j = summary["ensemble"]["judge"] or summary["ensemble"]["chrf"]
        delta = round((ens_j or 0) - (base_j or 0), 2)
        log(f"  ensemble vs baseline (judge): {delta:+.2f}  -> "
            + ("ensemble WINS, library-wide run justified" if delta >= 0.3
               else "marginal/negative, NOT worth the multi-hour run"))


if __name__ == "__main__":
    main()
