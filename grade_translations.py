#!/usr/bin/env python3
"""
grade_translations.py -- local LLM-as-judge for JA->EN subtitle translation quality.

For each work that has both a Japanese sub (.ja.srt) and an English sub (.en.srt),
sample aligned cue pairs and ask the local model (LM Studio) to score the
translation on accuracy / fluency / completeness (1-10) with a one-line note.
Aggregates per creator into _wiki/grades.json -> translation[creator]. The LLM's
prose rationale is summarized to numbers only; nothing leaves the machine.

  python grade_translations.py --root "D:\\...\\Asmr" --creators "Creator07 クリエイター07"

Optionally also judges a TRANSCRIPT against the official .txt script (--judge-transcript
with --hyp-subdir) -- a nuance CER can't capture (it credits valid SFX the script omits).
"""
import os, sys, re, json, glob, argparse, time, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

# Default matches quality_scan.py (ollama), not LM Studio -- the pinned judge qwen2.5:32b
# is an ollama model id, and the buried :1234 default here is the same class of bug as the
# 2026-07-09 translate_subs incident (silent connection-refused per work when LM Studio is
# down, printed unbuffered-late or not at all). $SASAYAKI_LLM still overrides.
API = os.environ.get("SASAYAKI_LLM", "http://127.0.0.1:11434/v1")

# Calibration: ONE pinned judge at temperature 0, so scores are deterministic, test-retest stable,
# and comparable across runs. The audit found 3+ judges (phi4:latest, gemma, qwen3.5, qwen2.5:32b)
# wired inconsistently at temps 0..0.1, which drove tiering artifacts (phi4 rated 120/322 works acc<5
# while qwen2.5:32b + chrF agreed ~7.5). qwen2.5:32b is the evidenced pick.
JUDGE_MODEL = os.environ.get("SASAYAKI_JUDGE_MODEL", "qwen2.5:32b")
JUDGE_TEMP = 0.0

JUDGE_TR = (
    "You are a strict bilingual (Japanese->English) subtitle QA grader. You are given "
    "aligned JA source lines and their EN translations from an ASMR audio. Judge ONLY the "
    "translation quality. Score three axes 1-10 (10=excellent): accuracy (meaning preserved, "
    "no mistranslation), fluency (natural English), completeness (nothing dropped/added). "
    "ASMR onomatopoeia rendered as *lick*, *kiss*, breathy text etc. is GOOD, not an error. "
    'Reply with ONE compact JSON object only: {"accuracy":N,"fluency":N,"completeness":N,"note":"<=12 words"}'
)
JUDGE_TX = (
    "You are a strict Japanese ASR (speech-to-text) grader. You get an official SCRIPT excerpt "
    "and the ASR transcript of the same audio. Judge how well the ASR captured the spoken audio. "
    "Extra onomatopoeia / repeated SFX (ちゅっ, 好き好き...) that the script omits is FAITHFUL capture, "
    "NOT an error; only penalise wrong words, missed dialogue, or hallucinated unrelated text. "
    "Score 1-10: accuracy, completeness, plus 'sfx' (1-10, how well breathy/onomatopoeia captured). "
    'Reply ONE compact JSON only: {"accuracy":N,"completeness":N,"sfx":N,"note":"<=12 words"}'
)


def chat(model, system, user, temperature=JUDGE_TEMP, max_tokens=1500):
    # qwen3.5 reasoning: budget for the think pass + strip it (low caps -> empty output)
    payload = {"model": model, "temperature": temperature, "max_tokens": max_tokens,
               "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    req = urllib.request.Request(API + "/chat/completions",
                                 data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        c = json.load(r)["choices"][0]["message"]["content"]
    return re.sub(r"<think>.*?</think>", "", c, flags=re.S).strip()


def cues(p):
    """list of (text) cue strings from an .srt, in order."""
    out, buf = [], []
    for ln in open(p, encoding="utf-8", errors="ignore"):
        s = ln.strip()
        if s == "" :
            if buf: out.append(" ".join(buf)); buf = []
        elif "-->" in s or s.isdigit():
            continue
        else:
            buf.append(s)
    if buf: out.append(" ".join(buf))
    return out


def parse_scores(txt):
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except Exception:
        return None
    return {k: float(v) for k, v in d.items() if isinstance(v, (int, float))} | (
        {"note": d.get("note", "")} if isinstance(d.get("note"), str) else {})


def sample_pairs(ja, en, n):
    k = min(len(ja), len(en))
    if k == 0:
        return []
    step = max(1, k // n)
    idx = list(range(0, k, step))[:n]
    return [(ja[i], en[i]) for i in idx]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--creators", default="")
    ap.add_argument("--model", default=JUDGE_MODEL,
                    help="pinned judge model (default qwen2.5:32b via $SASAYAKI_JUDGE_MODEL)")
    ap.add_argument("--temperature", type=float, default=JUDGE_TEMP,
                    help="judge temperature (default 0 for deterministic, comparable scores)")
    ap.add_argument("--sample", type=int, default=12, help="cue pairs sampled per file")
    ap.add_argument("--limit", type=int, default=0, help="cap files per creator (0=all)")
    ap.add_argument("--judge-transcript", action="store_true", help="also LLM-grade .ja.srt vs .txt script")
    ap.add_argument("--hyp-subdir", default="", help="for --judge-transcript: where .ja.srt live")
    args = ap.parse_args()

    want = [c.strip() for c in args.creators.split(",") if c.strip()]
    creators = want or [d for d in os.listdir(args.root)
                        if os.path.isdir(os.path.join(args.root, d)) and not d.startswith(("_", "."))]

    gpath = os.path.join(paths.WIKI, "grades.json")
    os.makedirs(os.path.dirname(gpath), exist_ok=True)
    grades = json.load(open(gpath, encoding="utf-8")) if os.path.exists(gpath) else {}
    tsec = grades.setdefault("translation", {})

    for c in creators:
        cdir = os.path.join(args.root, c)
        if not os.path.isdir(cdir):
            continue
        per_file = []
        works = []
        for audio in paths.iter_works(cdir):
            # Tier-aware pair (2026-08-29): grade the machine pair that was DERIVED
            # together -- rseg.ja/rseg.en (the served tier; most works have no base
            # en.srt since the mirror migration), falling back to the legacy base pair.
            # Index-zipped sampling stays valid: each en is derived 1:1 from its own ja.
            jp = ep = None
            for jk, ek in (("rseg.ja.srt", "rseg.en.srt"), ("ja.srt", "en.srt")):
                j = paths.find_sub(audio, jk)
                e = paths.find_sub(audio, ek) if j else None
                if j and e:
                    jp, ep = j, e
                    break
            if jp and ".subbed." not in os.path.basename(jp):
                works.append((jp, ep, paths.stem_of(audio), audio))
        works.sort(key=lambda w: w[0])
        if args.limit:
            works = works[:args.limit]
        for ja_p, en_p, base, audio in works:
            if not en_p:
                continue
            pairs = sample_pairs(cues(ja_p), cues(en_p), args.sample)
            if not pairs:
                continue
            block = "\n".join(f"JA: {j}\nEN: {e}" for j, e in pairs)
            try:
                sc = parse_scores(chat(args.model, JUDGE_TR, block, temperature=args.temperature))
            except Exception as e:
                print(f"  ! {base[:40]}: {e!r}"); continue
            if sc:
                sc["file"] = base[:48]
                per_file.append(sc)
                print(f"  {c[:24]:24} {base[:34]:34} acc={sc.get('accuracy','?')} flu={sc.get('fluency','?')} cmp={sc.get('completeness','?')}")
        if per_file:
            def avg(k):
                v = [f[k] for f in per_file if isinstance(f.get(k), (int, float))]
                return round(sum(v) / len(v), 2) if v else None
            ac, fl, cm = avg("accuracy"), avg("fluency"), avg("completeness")
            # weighted: accuracy matters most (wrong meaning ruins ASMR context),
            # completeness second (dropped SFX = lost content), fluency third
            weights = [(ac, 0.45), (cm, 0.35), (fl, 0.20)]
            wsum = sum(v * w for v, w in weights if v is not None)
            wtot = sum(w for v, w in weights if v is not None)
            tsec[c] = dict(files=len(per_file), model=args.model, judge_temp=args.temperature,
                           accuracy=ac, fluency=fl, completeness=cm,
                           overall=round(wsum / wtot, 2) if wtot else None,
                           worst=sorted(per_file, key=lambda f: f.get("accuracy", 10))[:3])

    grades["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    json.dump(grades, open(gpath, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"wrote {gpath}")


if __name__ == "__main__":
    main()
