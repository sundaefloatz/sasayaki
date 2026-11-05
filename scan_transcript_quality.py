#!/usr/bin/env python3
r"""
scan_transcript_quality.py -- deterministic ASR-transcript quality heuristics, WITHOUT ground truth.

The problem: grade_transcripts.py needs a ground-truth script (only ~1 creator has one), so the bulk
of the library is unmeasured. "cover" (duration with cues) is high everywhere but is a FALSE comfort
-- Whisper can hallucinate boilerplate or loop the same cue forever and still show ~100% cover.

This is the BARRIER's layer 1: a local script reads each work's JA transcript and emits only SCORES
(counts, ratios, a verdict) to _data/transcript_quality.json -- never the transcript text. The cloud
assistant reads the rollup, not the content. Layer 2 (a local abliterated-model semantic judge) can
later refine the 'review' bucket; this pass alone catches the obvious failures.

Crucial guard: ASMR is legitimately full of onomatopoeia/sound-repetition (ちゅ/れろ/ぺろ/すー). A
work that is mostly sound is NOT a bad transcript -- it's a no-voice work correctly transcribed. So
repetition only counts against a work when it is NOT sound-like (avoids the over-flagging trap).

  python scan_transcript_quality.py            # scan all, write _data/transcript_quality.json
  python scan_transcript_quality.py --creator "Creator04 クリエイター04"
"""
import os, re, sys, json, argparse
from collections import Counter, defaultdict
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

OUT = os.path.join(paths.DATA, "transcript_quality.json")
JUDGE = os.path.join(paths.DATA, "coherence_judge.json")

# Whisper's known hallucinated boilerplate (memorized from YouTube-caption training data).
BOILERPLATE = [
    "amara.org", "字幕", "優優独播", "优优独播", "视聴", "視聴", "ご覧", "ご清聴",
    "thanks for watching", "thank you for watching", "subscribe", "チャンネル登録",
    "please subscribe", "like and subscribe", "next video", "see you next",
    "転載禁止", "無断転載", "yoyo television",
]

KANA = re.compile(r"[ぁ-んァ-ンー]")
KANJI_OR_LATIN = re.compile(r"[一-鿿A-Za-z]")


def cues(srt_path):
    """cue text lines only (drop indices + timestamps). Local read; only counts leave this function."""
    out = []
    for block in re.split(r"\n\s*\n", open(srt_path, encoding="utf-8", errors="ignore").read()):
        lines = [l for l in block.splitlines() if l.strip()]
        if len(lines) < 3:
            continue
        txt = " ".join(lines[2:]).strip()
        # strip a leading "TAB" / "TAB:" tier marker some derived srts carry
        txt = re.sub(r"^TAB[:\t ]*", "", txt).strip()
        if txt:
            out.append(txt)
    return out


def is_sound(cue):
    """True if the cue reads as pure ASMR sound (kana-only, low distinct-char variety = repetition of
    a few sound syllables). This is EXPECTED content, never a defect."""
    core = re.sub(r"[^ぁ-んァ-ンー]", "", cue)
    if not core or KANJI_OR_LATIN.search(cue):
        return False
    if len(core) < 3:
        return False
    return len(set(core)) / len(core) <= 0.45   # e.g. ちゅっちゅっちゅっ -> {ち,ゅ,っ}/9 = .33


def score(cs):
    n = len(cs)
    if n == 0:
        return None
    low = [c.lower() for c in cs]
    uniq = len(set(cs))
    adj_rep = sum(1 for i in range(1, n) if cs[i] == cs[i - 1]) / n
    # longest run of identical consecutive cues (stuck-loop signature)
    max_run = run = 1
    for i in range(1, n):
        run = run + 1 if cs[i] == cs[i - 1] else 1
        max_run = max(max_run, run)
    boiler = sum(1 for c in low if any(b in c for b in BOILERPLATE))
    sound = sum(1 for c in cs if is_sound(c))
    sound_ratio = sound / n
    uniq_ratio = uniq / n

    # verdict -- the sound guard keeps legit no-voice ASMR out of the reprocess bucket
    if boiler > 0 or max_run >= 8 or (uniq_ratio < 0.15 and sound_ratio < 0.5):
        verdict, reason = "reprocess", (
            "boilerplate" if boiler else "stuck-loop" if max_run >= 8 else "low-variety-nonsound")
    elif uniq_ratio < 0.30 and sound_ratio < 0.60:
        verdict, reason = "review", "borderline-repetitive"
    else:
        verdict, reason = "ok", "sound-ok" if sound_ratio >= 0.5 else "coherent"
    return dict(n=n, uniqRatio=round(uniq_ratio, 3), adjRep=round(adj_rep, 3),
               maxRun=max_run, boiler=boiler, soundRatio=round(sound_ratio, 3),
               verdict=verdict, reason=reason)


def load_judge_verdicts():
    """Layer 2 (judge_transcript_coherence.py) rollup, if it's been run: work_key -> 'asr-defect' |
    'genuine-repetition' | 'uncertain'. Barrier holds -- only verdict labels are read here, never
    the judge's one-line reasons or any transcript content."""
    if not os.path.exists(JUDGE):
        return {}
    try:
        d = json.load(open(JUDGE, encoding="utf-8"))
        return {k: v.get("verdict") for k, v in (d.get("verdicts") or {}).items()}
    except Exception:
        return {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--creator", default="")
    a = ap.parse_args()

    judge = load_judge_verdicts()
    judge_cleared = 0
    works, per_creator = {}, defaultdict(lambda: Counter())
    scanned = no_srt = 0
    for audio in paths.iter_works():
        cr = paths.creator_of(audio)
        if a.creator and cr != a.creator:
            continue
        srt = paths.find_sub(audio, "rseg.ja.srt") or paths.find_sub(audio, "ja.srt")
        if not srt:
            no_srt += 1
            continue
        s = score(cues(srt))
        if not s:
            continue
        scanned += 1
        key = paths.work_key(audio)
        # layer-1 heuristics can't tell genuine repeated ASMR vocalization (moans, affectionate
        # phrases) from a real stuck-loop ASR defect -- layer 2 (a local semantic judge) already
        # settled that for every stuck-loop work it's seen. Downgrade heuristic false positives so
        # re-scans stay honest instead of re-flagging the same cleared works every time.
        if s["reason"] == "stuck-loop" and judge.get(key) == "genuine-repetition":
            s = dict(s, verdict="ok", reason="judge-cleared", heuristicReason="stuck-loop")
            judge_cleared += 1
        works[key] = s
        per_creator[cr][s["verdict"]] += 1
        per_creator[cr]["_reason_" + s["reason"]] += 1

    rollup = {}
    for cr, c in per_creator.items():
        tot = c["ok"] + c["review"] + c["reprocess"]
        rollup[cr] = {
            "works": tot, "ok": c["ok"], "review": c["review"], "reprocess": c["reprocess"],
            "reprocessPct": round(100 * c["reprocess"] / tot, 1) if tot else 0.0,
            "reasons": {k[8:]: v for k, v in c.items() if k.startswith("_reason_")},
        }
    rollup = dict(sorted(rollup.items(), key=lambda kv: -kv[1]["reprocessPct"]))

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump({"works": works, "byCreator": rollup, "scanned": scanned, "noSrt": no_srt},
              open(OUT, "w", encoding="utf-8"), ensure_ascii=False)
    tot_rp = sum(1 for w in works.values() if w["verdict"] == "reprocess")
    tot_rv = sum(1 for w in works.values() if w["verdict"] == "review")
    print(f"scanned {scanned} works ({no_srt} without a JA srt) -> "
          f"{tot_rp} reprocess, {tot_rv} review, {scanned - tot_rp - tot_rv} ok"
          + (f"  ({judge_cleared} judge-cleared false positives excluded)" if judge_cleared else ""))
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
