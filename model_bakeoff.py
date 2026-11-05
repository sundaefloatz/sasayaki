#!/usr/bin/env python3
"""
model_bakeoff.py -- head-to-head JA->EN translation bake-off across local models,
judged by the project's OWN grader (grade_translations.JUDGE_TR). Picks a small fixed
benchmark set of real .ja.srt cues, has each candidate model translate them with the
real translate pipeline (translate_subs.translate_cues -- never-drop), then a neutral
strong judge scores accuracy/fluency/completeness. Winner is the candidate to promote
as the new translate/research backbone.

100% local (Ollama OpenAI-compat at :11434). GPU-aware: by default it WAITS until the
3090 is idle (so it never contends with a running transcribe/translate job), then runs
the candidates sequentially (Ollama loads/unloads each), so it's safe to launch anytime.

  python model_bakeoff.py                 # wait for GPU, run full bake-off
  python model_bakeoff.py --now           # don't wait for the GPU
  python model_bakeoff.py --files 6 --cues 8
  python model_bakeoff.py --models "huihui_ai/qwen2.5-abliterate:14b,hf.co/mradermacher/shisa-v2-llama3.1-8b-GGUF:Q4_K_M"

Writes _wiki/bakeoff.json (dashboard-readable) + prints a ranked table.
"""
import os, sys, json, time, glob, argparse, subprocess

SUB = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("SASAYAKI_LLM", "http://localhost:11434/v1")   # Ollama, OpenAI-compat
sys.path.insert(0, SUB)
import translate_subs as ts                              # noqa: E402
import grade_translations as gt                          # noqa: E402
import paths                                              # noqa: E402
ROOT = paths.ROOT   # library root via paths.py (app no longer lives inside the library, 2026-09-10)

# (label, ollama model id) -- first is the incumbent backbone
DEFAULT_MODELS = [
    ("qwen2.5-abliterate-14b (incumbent)", "huihui_ai/qwen2.5-abliterate:14b"),
    ("shisa-v2-llama3.1-8b",               "hf.co/mradermacher/shisa-v2-llama3.1-8b-GGUF:Q4_K_M"),
    ("swallow-8b-v0.3",                    "hf.co/mmnga/tokyotech-llm-Llama-3.1-Swallow-8B-Instruct-v0.3-gguf:Q4_K_M"),
]
JUDGE = "qwen2.5:32b"                                    # neutral, strong, NOT a contestant


def gpu_util():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=15).stdout.strip().splitlines()
        return max(int(x) for x in out) if out else 0
    except Exception:
        return 0


def wait_for_gpu(max_min=600, idle=35, need=3):
    """Block until the GPU has been <=idle% for `need` consecutive 20s checks (or timeout)."""
    print(f"[gate] waiting for GPU to drop <= {idle}% (translate/transcribe job to finish)...", flush=True)
    t0, calm = time.time(), 0
    while time.time() - t0 < max_min * 60:
        u = gpu_util()
        calm = calm + 1 if u <= idle else 0
        if calm >= need:
            print(f"[gate] GPU idle ({u}%). Starting bake-off.", flush=True)
            return True
        time.sleep(20)
    print("[gate] timed out waiting for GPU; starting anyway.", flush=True)
    return True


def have_models():
    try:
        return subprocess.run(["ollama", "list"], capture_output=True, text=True, timeout=20).stdout
    except Exception:
        return ""


def benchmark_set(n_files, n_cues):
    """A deterministic spread of real .ja.srt across creators -> [(id, [ja cues])]."""
    jas, seen = [], set()
    for audio in sorted(paths.iter_works(ROOT)):
        p = paths.find_sub(audio, "ja.srt")
        if p and p not in seen and ".subbed." not in os.path.basename(p):
            seen.add(p)
            jas.append((paths.creator_of(audio), p))
    if not jas:
        return []
    step = max(1, len(jas) // n_files)
    picks = jas[::step][:n_files]
    out = []
    for c, p in picks:
        allc = [x for x in gt.cues(p) if x.strip()]
        if len(allc) < 3:
            continue
        st = max(1, len(allc) // n_cues)
        sample = allc[::st][:n_cues]
        out.append((f"{c[:18]}/{os.path.basename(p)[:-7][:24]}", sample))
    return out


def translate_with(model, ja_cues):
    """Use the real never-drop pipeline; fabricate timecodes since we only score text."""
    cues = [(f"00:00:{i:02d},000 --> 00:00:{i:02d},900", t) for i, t in enumerate(ja_cues)]
    return ts.translate_cues(model, cues, chunk=8, api=None, log=lambda *_: None)


def judge(ja_cues, en_cues):
    pairs = [(j, e) for j, e in zip(ja_cues, en_cues) if e and e != ts.PLACEHOLDER]
    if not pairs:
        return None
    block = "\n".join(f"JA: {j}\nEN: {e}" for j, e in pairs)
    try:
        return gt.parse_scores(gt.chat(JUDGE, gt.JUDGE_TR, block))
    except Exception as ex:
        print(f"    ! judge error: {ex!r}", flush=True)
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="", help="comma list of ollama ids (overrides default trio)")
    ap.add_argument("--files", type=int, default=6)
    ap.add_argument("--cues", type=int, default=8)
    ap.add_argument("--now", action="store_true", help="skip the GPU-idle gate")
    ap.add_argument("--max-wait", type=int, default=600, help="minutes to wait for GPU")
    a = ap.parse_args()

    models = ([(m.split("/")[-1], m) for m in [x.strip() for x in a.models.split(",") if x.strip()]]
              if a.models else DEFAULT_MODELS)
    present = have_models()
    bench = benchmark_set(a.files, a.cues)
    if not bench:
        print("no .ja.srt benchmark cues found; aborting.")
        return
    print(f"bake-off: {len(models)} models x {len(bench)} files (~{a.cues} cues each), judge={JUDGE}\n", flush=True)

    if not a.now:
        wait_for_gpu(max_min=a.max_wait)

    results = {}
    for label, mid in models:
        short = mid.split("/")[-1]
        if short.split(":")[0] not in present and mid not in present and short not in present:
            print(f"[skip] {label}: not in `ollama list` yet (still pulling?)", flush=True)
            results[label] = {"model": mid, "status": "missing"}
            continue
        print(f"=== {label}  ({mid}) ===", flush=True)
        per, t0 = [], time.time()
        for fid, ja in bench:
            en = translate_with(mid, ja)
            sc = judge(ja, en)
            if sc:
                per.append(sc)
                print(f"   {fid:46} acc={sc.get('accuracy','?')} flu={sc.get('fluency','?')} cmp={sc.get('completeness','?')}", flush=True)
        if per:
            def avg(k):
                v = [f[k] for f in per if isinstance(f.get(k), (int, float))]
                return round(sum(v) / len(v), 2) if v else None
            ax = [x for x in (avg("accuracy"), avg("fluency"), avg("completeness")) if x is not None]
            results[label] = {"model": mid, "files": len(per), "secs": round(time.time() - t0),
                              "accuracy": avg("accuracy"), "fluency": avg("fluency"),
                              "completeness": avg("completeness"),
                              "overall": round(sum(ax) / len(ax), 2) if ax else None}
        else:
            results[label] = {"model": mid, "status": "no-scores"}

    ranked = sorted((r for r in results.items() if r[1].get("overall") is not None),
                    key=lambda kv: kv[1]["overall"], reverse=True)
    out = {"updated": time.strftime("%Y-%m-%dT%H:%M:%S"), "judge": JUDGE,
           "bench_files": [b[0] for b in bench], "results": results,
           "winner": ranked[0][0] if ranked else None}
    op = os.path.join(paths.WIKI, "bakeoff.json")
    os.makedirs(os.path.dirname(op), exist_ok=True)
    json.dump(out, open(op, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    print("\n=== RESULTS (by overall) ===", flush=True)
    for label, r in ranked:
        print(f"  {r['overall']:5}  {label:38} acc={r['accuracy']} flu={r['fluency']} cmp={r['completeness']}  ({r['secs']}s)", flush=True)
    for label, r in results.items():
        if r.get("overall") is None:
            print(f"   ---   {label:38} {r.get('status','?')}", flush=True)
    if ranked:
        print(f"\nWINNER: {ranked[0][0]}  ->  promote with translate_subs/local_wiki --model '{ranked[0][1]['model']}'", flush=True)
    print(f"wrote {op}", flush=True)


if __name__ == "__main__":
    main()
