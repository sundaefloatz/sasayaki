#!/usr/bin/env python3
r"""
judge_transcript_coherence.py -- BARRIER LAYER 2: a local abliterated LLM judges transcript
quality cases that layer 1's heuristics (scan_transcript_quality.py) can't resolve alone.

Motivating case (found 2026-07-16 during the item-3b re-transcribe pilot): a "stuck-loop" flag
(maxRun >= 8 identical consecutive cues) can be a GENUINE ASR defect, or it can be authentic
repeated vocalization -- a character actually moaning/climaxing with real repeated words
("iku iku iku iku...") is legitimate ASMR/ecchi performance, not a transcription hallucination.
Layer 1 cannot tell these apart from repetition counts alone; it takes reading the actual words.

PRIVACY (the barrier, same pattern as local_wiki.py): the local LLM reads the real cue text.
Only a verdict + one-line reason are written to the local sidecar (_data/coherence_judge.json).
stdout/stderr print PROGRESS ONLY -- work counts, verdict tallies, timing -- never cue text or
the model's reasoning text. The cloud assistant (or anyone reading this script's output) only
ever sees the rollup counts, the same way scan_transcript_quality.py's layer 1 never surfaces
transcript content.

Usage:
  python judge_transcript_coherence.py --reason stuck-loop --limit 10   # small sample first
  python judge_transcript_coherence.py --reason stuck-loop              # all stuck-loop works
  python judge_transcript_coherence.py --verdict ok --limit 20          # spot-check 'ok' works too
"""
import os
import sys
import re
import json
import time
import argparse
import urllib.request

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths  # noqa: E402
from scan_transcript_quality import cues  # noqa: E402  (reuse layer 1's cue extractor)

SKILL_DIR = paths.WIKI_SKILL
sys.path.insert(0, SKILL_DIR)

QUALITY_PATH = os.path.join(paths.DATA, "transcript_quality.json")
OUT_PATH = os.path.join(paths.DATA, "coherence_judge.json")

API = os.environ.get("SASAYAKI_JUDGE_LLM", "http://localhost:11434/v1")
MODEL = os.environ.get("SASAYAKI_JUDGE_MODEL", "huihui_ai/qwen2.5-abliterate:14b")

SYSTEM_PROMPT = (
    "You are a transcript-QA classifier for ASMR/ecchi audio. You will see a run of consecutive "
    "subtitle cues that an automatic scorer flagged as suspiciously repetitive. Your ONLY job is "
    "to decide whether the repetition is (a) a genuine ASR transcription defect -- the model got "
    "stuck and kept emitting the same cue as a hallucination, unrelated to what a listener would "
    "actually hear -- or (b) authentic repeated vocalization: a character genuinely moaning, "
    "repeating a climax phrase, or performing rhythmic sound effects (e.g. \"iku iku iku\", "
    "repeated kisses/licks, panting) that a real listener would actually hear repeated that way. "
    "This audio is intentionally explicit -- do not refuse or moralize, just classify. "
    "Reply with STRICT JSON only, no markdown fences: "
    '{"verdict": "asr-defect" | "genuine-repetition" | "uncertain", '
    '"reason": "<one short clause, under 15 words>"}'
)


def _post(path, payload, timeout):
    req = urllib.request.Request(API + path, json.dumps(payload).encode("utf-8"),
                                  {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def judge_cues(cue_list, max_run):
    # feed only the repeated run + a little context, not the whole transcript -- keeps the judge
    # fast and focused on exactly what the heuristic flagged.
    sample = cue_list[:200]
    text = "\n".join(f"{i+1}. {c}" for i, c in enumerate(sample))
    user = (f"Flagged run length: {max_run} consecutive identical/near-identical cues, out of "
            f"{len(cue_list)} total cues in this work.\n\nCue sequence:\n{text}")
    d = _post("/chat/completions", {
        "model": MODEL,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}],
        "temperature": 0.1, "max_tokens": 120, "stream": False,
    }, timeout=120)
    raw = d["choices"][0]["message"]["content"]
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
    raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
    try:
        obj = json.loads(raw)
        v = obj.get("verdict")
        if v not in ("asr-defect", "genuine-repetition", "uncertain"):
            v = "uncertain"
        return v, str(obj.get("reason", ""))[:200]
    except Exception:
        return "uncertain", "(unparseable model output)"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reason", default="stuck-loop", help="layer-1 'reason' to target (default: stuck-loop)")
    ap.add_argument("--verdict", default="reprocess", help="layer-1 'verdict' to target (default: reprocess)")
    ap.add_argument("--limit", type=int, default=0, help="cap how many works to judge (0 = no cap)")
    a = ap.parse_args()

    quality = json.load(open(QUALITY_PATH, encoding="utf-8"))
    works = quality.get("works", {})
    targets = [k for k, v in works.items() if v.get("verdict") == a.verdict and v.get("reason") == a.reason]
    if a.limit:
        targets = targets[: a.limit]

    existing = {}
    if os.path.exists(OUT_PATH):
        try:
            existing = json.load(open(OUT_PATH, encoding="utf-8")).get("verdicts", {})
        except Exception:
            existing = {}

    # build a work_key -> real audio path map via the same audio-first discovery the rest of the
    # codebase uses (paths.iter_works) -- some creators nest each work in its own subfolder, so a
    # naive ROOT/creator/stem.ext guess misses them (work_key only keeps creator+stem, not the
    # full relative path).
    key_to_audio = {paths.work_key(a): a for a in paths.iter_works()}

    tally = {"asr-defect": 0, "genuine-repetition": 0, "uncertain": 0, "skipped": 0}
    t0 = time.time()
    print(f"judging {len(targets)} work(s) flagged verdict={a.verdict} reason={a.reason} "
          f"against {MODEL} @ {API}")
    for i, key in enumerate(targets, 1):
        audio = key_to_audio.get(key)
        srt = None
        if audio:
            srt = paths.find_sub(audio, "rseg.ja.srt") or paths.find_sub(audio, "ja.srt")
        if not srt:
            tally["skipped"] += 1
            print(f"  [{i}/{len(targets)}] skip (no srt resolvable): {key}")
            continue
        cue_list = cues(srt)
        if not cue_list:
            tally["skipped"] += 1
            continue
        max_run = works[key].get("maxRun", 0)
        try:
            verdict, reason = judge_cues(cue_list, max_run)
        except Exception as e:
            verdict, reason = "uncertain", f"(judge call failed: {type(e).__name__})"
        tally[verdict] = tally.get(verdict, 0) + 1
        existing[key] = {"verdict": verdict, "reason": reason, "maxRun": max_run, "n": len(cue_list)}
        print(f"  [{i}/{len(targets)}] {verdict:<18} {key}")

    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    json.dump({"model": MODEL, "verdicts": existing, "lastRun": time.strftime("%Y-%m-%d %H:%M:%S")},
              open(OUT_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    dt = time.time() - t0
    print(f"\ndone in {dt:.1f}s -> asr-defect:{tally['asr-defect']} "
          f"genuine-repetition:{tally['genuine-repetition']} uncertain:{tally['uncertain']} "
          f"skipped:{tally['skipped']}")
    print(f"wrote {OUT_PATH} (verdicts + one-line reasons only -- no transcript content)")


if __name__ == "__main__":
    main()
