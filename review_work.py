#!/usr/bin/env python3
"""
review_work.py -- the local AI as its OWN reviewer. Beyond the numeric grades,
this has the model act as a senior ASMR-subtitle QA reviewer: it reads a sample of
the generated subtitles (JA, timing, and EN if present), then returns a holistic
verdict (ship / revise / redo), specific strengths & issues, and concrete fixes --
the way a dedicated VTuber-ASMR archivist would judge whether subs are publishable.

Writes _wiki/grades.json -> review[creator]. 100% local (LM Studio).

  python review_work.py --root "D:\\...\\Asmr" --creators "Creator23 クリエイター23" \
         --hyp-subdir _aw_benchmark --sample 14 --limit 4
"""
import os, sys, re, json, glob, argparse, time, subprocess, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

API = os.environ.get("SASAYAKI_LLM", "http://localhost:1234/v1")

RUBRIC = (
    "You are a senior reviewer for a fan ASMR-subtitle archive, in the spirit of dedicated "
    "VTuber-ASMR archivists. Decide whether these AI-generated subtitles are good enough to "
    "publish for fans. Judge by: (1) COMPLETENESS - whole work covered, no truncation/cut-offs; "
    "(2) ASMR FIDELITY - the non-verbal sounds (breaths, kisses, ear-licking, swallowing, "
    "onomatopoeia) ARE the content, so they must be captured, not dropped; (3) ACCURACY - words "
    "and roleplay correct, no hallucinated filler; (4) TIMING/READABILITY - cues well paced, not "
    "30s walls of text; (5) TRANSLATION (only if EN is given) - natural and faithful, keeps the "
    "intimate second-person tone, renders SFX as italic stage directions. Be a constructive "
    "critic: name specific strengths and issues (reference cue text), and give concrete fixes. "
    'Reply with ONE JSON object only: {"score":<1-10>,"verdict":"ship|revise|redo",'
    '"strengths":["..."],"issues":["..."],"fixes":["..."],"summary":"<=16 words"}'
)


def chat(model, system, user, temperature=0.2, max_tokens=2000):
    payload = {"model": model, "temperature": temperature, "max_tokens": max_tokens,
               "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    req = urllib.request.Request(API + "/chat/completions", data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        c = json.load(r)["choices"][0]["message"]["content"]
    return re.sub(r"<think>.*?</think>", "", c, flags=re.S).strip()


def cues(p):
    out = []
    for b in re.split(r"\n\s*\n", open(p, encoding="utf-8", errors="ignore").read().strip()):
        L = b.strip().split("\n")
        ti = next((i for i, l in enumerate(L) if "-->" in l), None)
        if ti is not None:
            out.append((L[ti].split("-->")[0].strip(), "".join(x.strip() for x in L[ti + 1:])))
    return out


def duration(f):
    try:
        return float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                     "-of", "csv=p=0", f], capture_output=True, text=True).stdout.strip())
    except Exception:
        return 0.0


def parse(txt):
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def find_audio(cdir, base):
    for e in (".m4a", ".mp3", ".wav", ".flac", ".opus", ".mp4", ".mkv"):
        p = os.path.join(cdir, base + e)
        if os.path.exists(p):
            return p
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--creators", default="")
    ap.add_argument("--hyp-subdir", default="", help="where the .ja.srt live (e.g. _aw_benchmark)")
    ap.add_argument("--model", default="qwen/qwen3.6-35b-a3b")
    ap.add_argument("--sample", type=int, default=14)
    ap.add_argument("--limit", type=int, default=4, help="works reviewed per creator")
    a = ap.parse_args()

    want = [c.strip() for c in a.creators.split(",") if c.strip()]
    creators = want or [d for d in os.listdir(a.root)
                        if os.path.isdir(os.path.join(a.root, d)) and not d.startswith(("_", "."))]
    gpath = os.path.join(paths.WIKI, "grades.json")
    os.makedirs(os.path.dirname(gpath), exist_ok=True)
    grades = json.load(open(gpath, encoding="utf-8")) if os.path.exists(gpath) else {}
    rsec = grades.setdefault("review", {})

    for c in creators:
        cdir = os.path.join(a.root, c)
        if not os.path.isdir(cdir):
            continue
        if a.hyp_subdir:
            # explicit benchmark-hypothesis override (e.g. --hyp-subdir _aw_benchmark) -- a raw
            # folder the caller pointed at directly, not the production mirror; left as a plain
            # top-level glob exactly as before.
            hdir = os.path.join(cdir, a.hyp_subdir)
            jas = sorted(p for p in glob.glob(os.path.join(hdir, "*.ja.srt")) if ".subbed." not in os.path.basename(p))[:a.limit]
            work_items = [(p, os.path.basename(p)[:-7], None) for p in jas]
        else:
            # production subs: mirror-first via paths.find_sub() -- the old bare glob(cdir/*.ja.srt)
            # only ever saw the legacy creator-folder sibling and goes blind once a work's subs
            # move to the app-data mirror.
            found = []
            for audio in paths.iter_works(cdir):
                jp = paths.find_sub(audio, "ja.srt")
                if jp and ".subbed." not in os.path.basename(jp):
                    found.append((jp, paths.stem_of(audio), audio))
            found.sort(key=lambda w: w[0])
            work_items = found[:a.limit]

        revs = []
        for ja_p, base, audio in work_items:
            ja = cues(ja_p)
            if not ja:
                continue
            if audio is not None:
                en_p = paths.find_sub(audio, "en.srt")
            else:
                en_p = os.path.join(cdir, base + ".en.srt")
                if not os.path.exists(en_p):
                    en_p = os.path.join(hdir, base + ".en.srt")
            en = dict(cues(en_p)) if en_p and os.path.exists(en_p) else {}
            aud = audio or find_audio(cdir, base)
            dur = duration(aud) if aud else 0
            last = ja[-1][0]
            hh, mm, ss = last.split(":")[0], last.split(":")[1], last.split(":")[2].split(",")[0]
            cov = (int(hh) * 3600 + int(mm) * 60 + int(ss)) / dur if dur else None
            step = max(1, len(ja) // a.sample)
            sample = ja[::step][:a.sample]
            lines = []
            for tc, t in sample:
                lines.append(f"[{tc}] JA: {t}" + (f"  EN: {en[tc]}" if en.get(tc) else ""))
            ctx = (f"Creator: {c}\nWork: {base}\nDuration: {int(dur//60)}m  Coverage: "
                   f"{round(cov*100) if cov is not None else '?'}%  Cues: {len(ja)}  "
                   f"EN present: {'yes' if en else 'no'}\n\nSampled cues:\n" + "\n".join(lines))
            try:
                d = parse(chat(a.model, RUBRIC, ctx))
            except Exception as e:
                print(f"  ! {base[:36]}: {e!r}"); continue
            if d:
                d["work"] = base[:54]
                revs.append(d)
                print(f"  {c[:20]:20} {base[:32]:32} score={d.get('score','?')} verdict={d.get('verdict','?')} :: {d.get('summary','')[:50]}")
        if revs:
            scores = [r["score"] for r in revs if isinstance(r.get("score"), (int, float))]
            verds = [r.get("verdict") for r in revs]
            rsec[c] = {
                "model": a.model, "reviewed": len(revs),
                "score": round(sum(scores) / len(scores), 1) if scores else None,
                "verdict": ("ship" if verds.count("ship") > len(verds) / 2 else
                            ("redo" if "redo" in verds else "revise")),
                "ship": verds.count("ship"), "revise": verds.count("revise"), "redo": verds.count("redo"),
                "works": revs,
            }
    grades["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    json.dump(grades, open(gpath, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"wrote {gpath}")


if __name__ == "__main__":
    main()
