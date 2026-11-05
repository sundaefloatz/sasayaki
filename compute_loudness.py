#!/usr/bin/env python3
r"""
compute_loudness.py -- per-work EBU R128 loudness for playback gain: a tiny loudness.json
{"i": integrated LUFS, "tp": true peak dBTP, "lra": loudness range LU, "_sig": "<size>:<mtime>"}
from one ffmpeg ebur128 pass over the FULL file (integrated loudness needs the whole work, unlike
analyze_audio.py's 90 s sample). Written to the derived mirror (paths.art), never beside the media.
Idempotent -- skips a work whose loudness.json carries the audio file's current size:mtime
signature, so a killed/resumed run picks up where it left off. The player (app.html) turns "i"
into a volume ceiling: gain = 10^((-23 - i)/20) clamped to [0.1, 1] -- loud works are turned down,
quiet works are left at full level, never boosted. Silent works get i=null and the player skips them.

  python compute_loudness.py                      # all works, resumable
  python compute_loudness.py --limit 20            # smoke-test a handful
  python compute_loudness.py --creator "Creator23 クリエイター23"
  python compute_loudness.py --force                # recompute everything
"""
import os, sys, json, re, subprocess, argparse, time

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths

TARGET_LUFS = -23.0     # EBU R128 programme loudness
MIN_GAIN = 0.1          # floor of the ceiling: never turn a work down by more than 20 dB
SILENCE_LUFS = -70.0    # ffmpeg's ebur128 floor: a work reporting this (or -inf) is silent

_RE_I = re.compile(r"^\s*I:\s+(-?[\d.]+|-inf)\s+LUFS", re.M)
_RE_LRA = re.compile(r"^\s*LRA:\s+(-?[\d.]+|-inf)\s+LU\b", re.M)
_RE_PEAK = re.compile(r"^\s*Peak:\s+(-?[\d.]+|-inf)\s+dBFS", re.M)


def _num(s):
    try:
        v = float(s)
    except (TypeError, ValueError):
        return None
    return None if v != v or v in (float("inf"), float("-inf")) else round(v, 1)


def parse_ebur128(stderr_text):
    """The three summary numbers out of ffmpeg's ebur128 stderr, or None when there is no summary.
    Only the 'Summary:' block is read (the per-100ms progress lines above it also say 'I:'), so
    everything before it is dropped first. A silent work (I at ffmpeg's -70 floor, or -inf) gets
    i=None: the player treats that as "no data" rather than boosting into noise."""
    if not stderr_text:
        return None
    tail = stderr_text[stderr_text.rfind("Summary:"):] if "Summary:" in stderr_text else ""
    mi, ml, mp = _RE_I.search(tail), _RE_LRA.search(tail), _RE_PEAK.search(tail)
    if not mi:
        return None
    i = _num(mi.group(1))
    if i is not None and i <= SILENCE_LUFS:
        i = None
    return {"i": i, "tp": _num(mp.group(1)) if mp else None, "lra": _num(ml.group(1)) if ml else None}


def playback_gain(i, target=TARGET_LUFS):
    """Linear volume multiplier that brings integrated loudness i (LUFS) to target, as a ceiling:
    clamped to [MIN_GAIN, 1.0] so a quiet work stays at full level and a loud one is turned down.
    Missing/None loudness -> 1.0 (no change). Mirrors normGain() in app.html."""
    if i is None:
        return 1.0
    try:
        g = 10 ** ((target - float(i)) / 20)
    except (TypeError, ValueError, OverflowError):
        return 1.0
    return max(MIN_GAIN, min(1.0, g))


def measure(audio_path, timeout=600):
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-v", "info", "-i", audio_path,
           "-map", "0:a:0", "-af", "ebur128=peak=true:framelog=verbose", "-f", "null", "-"]
    try:
        err = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout).stderr
    except Exception:
        return None
    return parse_ebur128(err.decode("utf-8", "replace") if err else "")


def signature(audio):
    st = os.stat(audio)
    return f"{st.st_size}:{int(st.st_mtime)}"


def needs_build(audio, out_path, force):
    if force or not os.path.exists(out_path):
        return True
    try:
        with open(out_path, encoding="utf-8") as f:
            return json.load(f).get("_sig") != signature(audio)
    except (OSError, ValueError):
        return True


def build_one(audio):
    out_path = paths.art(audio, "loudness.json", make=True)
    res = measure(audio)
    if res is None:
        return False
    res["_sig"] = signature(audio)
    # whole file or nothing: /loudness serves this verbatim for an hour, so a half-written file would
    # break the Normalize toggle for that work until then
    from generated_sync import atomic_json
    atomic_json(out_path, res)
    return True


def all_works():
    works = list(paths.iter_works())
    dla = os.path.join(paths.ROOT, "DLsite")   # iter_works() skips DLsite (see paths.SKIP) -- walk it directly, same as compute_waveform_peaks.py
    if os.path.isdir(dla):
        for dp, _, fs in os.walk(dla):
            for f in fs:
                if os.path.splitext(f)[1].lower() in paths.AUD and ".subbed." not in f:
                    works.append(os.path.join(dp, f))
    return works


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--creator", default="")
    a = ap.parse_args()

    works = all_works()
    if a.creator:
        works = [w for w in works if paths.creator_of(w) == a.creator]
    if a.limit:
        works = works[:a.limit]

    done = skipped = failed = 0
    t0 = time.time()
    for i, audio in enumerate(works, 1):
        out_path = paths.art(audio, "loudness.json")
        if not needs_build(audio, out_path, a.force):
            skipped += 1
            continue
        if build_one(audio):
            done += 1
        else:
            failed += 1
            print(f"FAILED: {audio}", flush=True)
        if i % 25 == 0 or i == len(works):
            el = time.time() - t0
            print(f"[{i}/{len(works)}] done={done} skipped={skipped} failed={failed}  ({el:.0f}s)", flush=True)
    print(f"finished: done={done} skipped={skipped} failed={failed} of {len(works)}")


if __name__ == "__main__":
    main()
