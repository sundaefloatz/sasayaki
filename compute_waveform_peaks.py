#!/usr/bin/env python3
r"""
compute_waveform_peaks.py -- per-work waveform peaks for the seek-bar canvas: a compact
peaks.json (~1-2KB regardless of duration) of N_BUCKETS min/max sample pairs, decoded via a
low-rate mono ffmpeg pass and bucketed with numpy. Written to the derived mirror (paths.art),
never beside the media. Idempotent -- skips a work whose peaks.json is already newer than its
audio file, so a killed/resumed run just picks up where it left off.

  python compute_waveform_peaks.py                      # all works, resumable
  python compute_waveform_peaks.py --limit 20            # smoke-test a handful
  python compute_waveform_peaks.py --creator "Creator23 クリエイター23"
  python compute_waveform_peaks.py --force                # recompute everything
"""
import os, sys, json, subprocess, argparse, time

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths
import numpy as np

N_BUCKETS = 400
DECODE_RATE = 4000   # Hz, mono -- plenty of resolution for a shape-only waveform, not playback


def decode_pcm(audio_path):
    cmd = ["ffmpeg", "-v", "quiet", "-i", audio_path, "-ac", "1", "-ar", str(DECODE_RATE), "-f", "s16le", "-"]
    try:
        out = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=180).stdout
    except Exception:
        return None
    if not out:
        return None
    return np.frombuffer(out, dtype="<i2")


def bucket_peaks(samples, n=N_BUCKETS):
    """Flat [minAmp0,maxAmp0,minAmp1,maxAmp1,...] of 0-100 integers (magnitude only -- min is always
    the negative-side peak, max the positive-side, sign is implicit from position) instead of nested
    float pairs: cuts a ~12KB/work JSON down to ~1-2KB, which is the entire point of PRE-computing
    this instead of just decoding full-resolution audio client-side."""
    if samples is None or len(samples) == 0:
        return []
    total = len(samples)
    n = min(n, max(1, total))
    edges = np.linspace(0, total, n + 1, dtype=np.int64)
    peak_abs = max(1, int(np.abs(samples).max()))
    flat = []
    for i in range(n):
        seg = samples[edges[i]:edges[i + 1]]
        if not len(seg):
            flat.append(0); flat.append(0)
            continue
        flat.append(round(-float(seg.min()) / peak_abs * 100))
        flat.append(round(float(seg.max()) / peak_abs * 100))
    return flat


def needs_build(audio, out_path, force):
    if force or not os.path.exists(out_path):
        return True
    try:
        return os.path.getmtime(audio) > os.path.getmtime(out_path)
    except OSError:
        return True


def build_one(audio):
    out_path = paths.art(audio, "peaks.json", make=True)
    flat = bucket_peaks(decode_pcm(audio))
    if not flat:
        return False
    # n = bucket count (flat has 2*n entries, min+max interleaved); client reconstructs pairs.
    json.dump({"n": len(flat) // 2, "p": flat}, open(out_path, "w", encoding="utf-8"), separators=(",", ":"))
    return True


def all_works():
    works = list(paths.iter_works())
    dla = os.path.join(paths.ROOT, "DLsite")   # iter_works() skips DLsite (see paths.SKIP) -- walk it directly, same pattern as paths._rollup()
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
        out_path = paths.art(audio, "peaks.json")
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
