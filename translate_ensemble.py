#!/usr/bin/env python3
r"""
translate_ensemble.py -- battle-test JA->EN models AND fuse them. For a sample of works it translates
every cue with each candidate model (shisa-v2 / Swallow / abliterate-14b), then the local AI JUDGE
(qwen2.5:32b) compares each model's rendering of the cue against the Japanese source and picks the
best one OR writes an improved fusion that best matches meaning, tone and natural dialogue. Outputs a
comparison report (per-model win rate) + the fused best-of lines to _wiki/ensemble.json. Better
translations -> better wiki grounding & descriptions. 100% local.

  python translate_ensemble.py --files 5 --cues 14
  python translate_ensemble.py --wait        # wait for the GPU to free (a running translate lane) first
"""
import os, sys, re, json, time, glob, argparse, subprocess

SUB = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("SASAYAKI_LLM", "http://localhost:11434/v1")
sys.path.insert(0, SUB)
import translate_subs as ts            # noqa: E402
import grade_translations as gt        # noqa: E402
import paths                           # noqa: E402
ROOT = paths.ROOT   # library root via paths.py (app no longer lives inside the library, 2026-09-10)

MODELS = [("shisa-v2", "hf.co/mradermacher/shisa-v2-llama3.1-8b-GGUF:Q4_K_M"),
          ("swallow", "hf.co/mmnga/tokyotech-llm-Llama-3.1-Swallow-8B-Instruct-v0.3-gguf:Q4_K_M"),
          ("abliterate-14b", "huihui_ai/qwen2.5-abliterate:14b")]
JUDGE = "qwen2.5:32b"                   # neutral, strong, not a contestant

FUSE_SYS = ("You are a master Japanese->English subtitle editor for intimate ASMR/voice works. You are "
            "given ONE Japanese line and several candidate English translations from different models. "
            "Pick the single best rendering, OR write an improved fusion that most faithfully matches the "
            "meaning, tone, intimacy and natural spoken dialogue. ASMR onomatopoeia rendered as *italic* "
            "stage directions is good. Do not sanitise. Reply with ONE compact JSON object only: "
            '{"best":"<model name or fused>","text":"<final English line>"}')


def gpu_busy():
    try:
        u = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=10).stdout.strip().splitlines()
        return max(int(x) for x in u) if u else 0
    except Exception:
        return 0


def _norm(s):
    return re.sub(r'\s+', ' ', (s or '').lower()).strip().strip('.*…・,!?。、')


def fuse(ja, cand):
    block = "Japanese: " + ja + "\n" + "\n".join(f"[{m}] {t}" for m, t in cand.items())
    try:
        raw = gt.chat(JUDGE, FUSE_SYS, block, max_tokens=400)
        mt = re.search(r'\{.*\}', raw, re.S)
        if mt:
            d = json.loads(mt.group(0))
            text = str(d.get("text", "")).strip()
            # HONEST attribution: label by which candidate the final text actually matches.
            # If it's (near-)verbatim a model's line, that model "won"; else it's a real synthesis.
            nt = _norm(text)
            for m, t in cand.items():
                if nt and _norm(t) == nt:
                    return m, text
            return "fused", text
    except Exception:
        pass
    best = max(cand.items(), key=lambda kv: len(kv[1] or ""))   # fallback: longest candidate
    return best[0], best[1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--files", type=int, default=5)
    ap.add_argument("--cues", type=int, default=14)
    ap.add_argument("--wait", action="store_true", help="wait for the GPU to free before starting")
    a = ap.parse_args()
    if a.wait:
        print("[gate] waiting for a free GPU (running translate lane to finish)...", flush=True)
        calm = 0
        while calm < 3:
            calm = calm + 1 if gpu_busy() <= 35 else 0
            time.sleep(20)
        print("[gate] GPU free, starting ensemble.", flush=True)

    jas, seen = [], set()
    for audio in sorted(paths.iter_works(ROOT)):
        p = paths.find_sub(audio, "ja.srt")
        if p and p not in seen and ".subbed." not in p.lower():
            seen.add(p)
            jas.append((paths.creator_of(audio), paths.stem_of(audio), p))
    if not jas:
        print("no .ja.srt found"); return
    step = max(1, len(jas) // a.files)
    picks = jas[::step][:a.files]
    present = subprocess.run(["ollama", "list"], capture_output=True, text=True).stdout

    wins = {m: 0 for m, _ in MODELS}; wins["fused"] = 0
    total, report = 0, []
    print(f"ensemble: {len(MODELS)} models x {len(picks)} works (~{a.cues} cues), judge={JUDGE}\n", flush=True)
    for c, base, p in picks:
        allc = [x for x in gt.cues(p) if x.strip()]
        st = max(1, len(allc) // a.cues)
        ja = allc[::st][:a.cues]
        if len(ja) < 3:
            continue
        per = {}
        for label, mid in MODELS:
            if mid.split("/")[-1] not in present and mid not in present:
                per[label] = None; continue
            cues_t = [(f"00:00:{i:02d},000 --> 00:00:{i:02d},900", t) for i, t in enumerate(ja)]
            per[label] = ts.translate_cues(mid, cues_t, chunk=8, api=None, log=lambda *_: None)
        fused = []
        for i, src in enumerate(ja):
            cand = {m: (per[m][i] if per.get(m) and i < len(per[m]) else "") for m, _ in MODELS}
            cand = {m: t for m, t in cand.items() if t and t != ts.PLACEHOLDER}
            if not cand:
                continue
            best, text = fuse(src, cand)
            wins[best] = wins.get(best, 0) + 1
            total += 1
            fused.append((src, text, best))
        report.append({"work": f"{c[:18]}/{base[:30]}", "cues": len(fused),
                       "sample": [{"ja": s, "en": t, "best": b} for s, t, b in fused[:4]]})
        print(f"  {c[:18]:18} {base[:30]:30} {len(fused)} cues fused", flush=True)

    out = {"updated": time.strftime("%Y-%m-%dT%H:%M:%S"), "judge": JUDGE, "models": [m for m, _ in MODELS],
           "totalCues": total, "wins": wins, "works": report}
    op = os.path.join(paths.WIKI, "ensemble.json")
    json.dump(out, open(op, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("\n=== model win rate (cues where each model's line was chosen best) ===", flush=True)
    for m, w in sorted(wins.items(), key=lambda kv: -kv[1]):
        print(f"  {m:16} {w:4}  ({100 * w // max(1, total)}%)", flush=True)
    print(f"wrote {op}", flush=True)


if __name__ == "__main__":
    main()
