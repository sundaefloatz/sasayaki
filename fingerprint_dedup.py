#!/usr/bin/env python3
r"""
fingerprint_dedup.py -- A4/H1.3: acoustic-fingerprint duplicate detection, FLAG-ONLY (nothing is
ever deleted or moved; output is a report a human clicks through).

Approach (R7, adapted): ffmpeg's built-in chromaprint muxer (no fpcalc/pyacoustid dependency --
verified absent on this box; ffmpeg-only matches analyze_audio.py house style) + numpy offset-scan
compare. The R7 "120s default" gotcha doesn't apply (we control the window with -ss/-t).

Two duplicate shapes, candidates prefiltered by metadata (same creator + duration relationship)
so the expensive decode+scan only runs on plausible pairs:
  TWIN        durations within 3%  -> aligned compare of a mid-file window from each
  CONTAINMENT one much longer      -> a mid-window of the SHORTER scanned across the LONGER
                                       (the known-answer case: Creator07 4h stream vs 70min cut)

Match = bit-error-rate below threshold (identical audio ~0.05-0.15; unrelated ~0.5).
Writes _data/fingerprint_dups.json: {pairs:[{a,b,kind,ber,offset_sec,verdict}], ...}

  python fingerprint_dedup.py               # full candidate scan
  python fingerprint_dedup.py --selftest    # synthetic known-answer test (no library access)
"""
import os, sys, json, time, argparse, subprocess, tempfile
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

OUT = os.path.join(paths.DATA, "fingerprint_dups.json")
BER_MATCH = 0.20          # observed: same recording 0.00-0.13, fair negative 0.31 -> clean margin both ways
WINDOW_S = 120            # probe window seconds
TWIN_TOL = 0.03           # duration ratio tolerance for "twin" candidates
FP_RATE = None            # measured ints/sec, set on first extraction


_FP_CACHE = {}          # (path, ss, t) -> fingerprint; a haystack reused across N needles decodes ONCE


def fingerprint(path, ss=0.0, t=None):
    """Raw chromaprint fingerprint (np.uint32) of [ss, ss+t] of the file, via ffmpeg.
    Memoized on (path, ss, t): the dominant cost on the real library is re-decoding the SAME long
    containment-haystack file once per candidate pair it participates in (a 90-min track that hosts
    50 needles was decoded 50×). With the cache it's decoded once. Bounded: ~1k files, mostly small
    120s windows plus a few hundred long haystacks -> well under 1 GB."""
    key = (path, round(ss, 1), round(t, 1) if t else None)
    hit = _FP_CACHE.get(key)
    if hit is not None:
        return hit
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{ss:.1f}"]
    if t:
        cmd += ["-t", f"{t:.1f}"]
    cmd += ["-i", path, "-map", "0:a:0", "-f", "chromaprint", "-fp_format", "raw", "-"]
    r = subprocess.run(cmd, capture_output=True, timeout=600)
    fp = np.frombuffer(r.stdout, dtype="<u4")
    _FP_CACHE[key] = fp
    return fp


def ber(a, b):
    """Bit-error-rate between two equal-length uint32 fingerprint arrays."""
    if len(a) == 0 or len(b) == 0:
        return 1.0
    n = min(len(a), len(b))
    x = (a[:n] ^ b[:n]).view(np.uint8)
    return float(np.unpackbits(x).sum()) / (n * 32)


def scan(needle, hay, stride=1):
    """Slide `needle` across `hay`; return (best_ber, best_offset_index)."""
    if len(hay) < len(needle) or len(needle) == 0:
        return 1.0, 0
    best, besto = 1.0, 0
    m = len(needle)
    for o in range(0, len(hay) - m + 1, stride):
        e = ber(needle, hay[o:o + m])
        if e < best:
            best, besto = e, o
            if best < 0.08:            # unambiguous hit; stop early
                break
    return best, besto


def _durations():
    """work-file -> durationSec from the audio index (both scopes)."""
    try:
        ai = json.load(open(os.path.join(paths.WIKI, "audio_index.json"), encoding="utf-8"))
    except Exception:
        return {}
    return {k: v.get("durationSec") or 0.0 for k, v in ai.items() if v.get("durationSec")}


def _dedup_bucket(k):
    """Grouping key for candidate pairing. Real creators bucket by top-level folder (== creator).
    DLsite's layout is DLsite/Audio/<circle>/<work>/<track>, so its top-level folder is the single
    literal 'DLsite' -- bucketing on THAT lumped every DLsite track across every circle together and
    generated cross-work 'containment' pairs (78k of 86k on the real library, all nonsense: a track
    from circle A is never acoustically inside a track from circle B). Bucket DLsite by its WORK
    folder instead -- intra-work sibling tracks are the only place a real intra-DLsite dup could live."""
    parts = k.replace("/", os.sep).split(os.sep)
    if parts and parts[0] == "DLsite":
        return os.sep.join(parts[:4])           # DLsite/Audio/<circle>/<work>
    return parts[0]


def candidates(durs):
    """Metadata-prefiltered pairs: same dedup-bucket, twin or containment duration shape."""
    from collections import defaultdict
    by_bucket = defaultdict(list)
    for k, d in durs.items():
        if d and d > 60:
            by_bucket[_dedup_bucket(k)].append((k, d))
    for bucket, items in by_bucket.items():
        items.sort(key=lambda x: x[1])
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                (ka, da), (kb, db) = items[i], items[j]
                ratio = da / db
                if ratio >= 1 - TWIN_TOL:
                    yield ka, kb, "twin"
                elif da >= 600 and db / da >= 1.5:      # meaningful containment shapes only
                    yield ka, kb, "containment"


def compare_pair(pa, pb, kind, da, db):
    """Return (ber, offset_sec) for a candidate pair using windowed fingerprints."""
    global FP_RATE
    if kind == "twin":
        ss = max(0.0, da * 0.4)
        fa = fingerprint(pa, ss, WINDOW_S)
        fb = fingerprint(pb, ss, WINDOW_S)
        return ber(fa, fb), 0.0
    # containment: window from the SHORTER's middle, scanned across the LONGER (capped 2h scan)
    ss = max(0.0, da * 0.5)
    needle = fingerprint(pa, ss, WINDOW_S)
    hay = fingerprint(pb, 0.0, min(db, 7200.0))
    if FP_RATE is None and len(needle):
        FP_RATE = len(needle) / WINDOW_S
    e, o = scan(needle, hay)
    off = (o / FP_RATE) if FP_RATE else 0.0
    return e, round(off - ss, 1)


def build(log=print):
    durs = _durations()
    pairs_out = []
    cands = list(candidates(durs))
    from collections import Counter
    kc = Counter(k for _, _, k in cands)
    t0 = time.time()
    log(f"fingerprint dedup: {len(cands)} candidate pair(s) from {len(durs)} indexed files "
        f"({dict(kc)})")
    for n, (ka, kb, kind) in enumerate(cands, 1):
        pa, pb = os.path.join(paths.ROOT, ka), os.path.join(paths.ROOT, kb)
        if not (os.path.exists(pa) and os.path.exists(pb)):
            continue
        try:
            e, off = compare_pair(pa, pb, kind, durs[ka], durs[kb])
        except Exception as ex:
            log(f"  ! pair failed ({ex!r}): {os.path.basename(ka)[:40]}")
            continue
        verdict = "same-recording" if e < BER_MATCH else "distinct"
        if e < BER_MATCH:
            log(f"  [{n}/{len(cands)}] {kind:11} BER={e:.3f} off={off:+.0f}s  MATCH  "
                f"{os.path.basename(ka)[:36]} <> {os.path.basename(kb)[:36]}")
        pairs_out.append({"a": ka, "b": kb, "kind": kind, "ber": round(e, 3),
                          "offset_sec_approx": off, "verdict": verdict,
                          "dur_a": round(durs[ka], 1), "dur_b": round(durs[kb], 1)})
        if n % 200 == 0:                        # heartbeat: only-on-match printing hid liveness
            el = time.time() - t0
            nm = sum(1 for p in pairs_out if p["verdict"] == "same-recording")
            rate = n / el if el else 0
            eta = (len(cands) - n) / rate if rate else 0
            log(f"  ... {n}/{len(cands)} pairs · {nm} match · {el:.0f}s elapsed · "
                f"{rate:.1f} pair/s · ETA {eta/60:.0f}m · fp-cache {len(_FP_CACHE)}")
    matches = [p for p in pairs_out if p["verdict"] == "same-recording"]
    out = {"updated": time.strftime("%Y-%m-%d %H:%M"), "ber_threshold": BER_MATCH,
           "candidates_compared": len(pairs_out), "matches": len(matches), "pairs": pairs_out}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    log(f"=== {len(matches)} same-recording pair(s) of {len(pairs_out)} compared -> {OUT} ===")
    return out


def selftest():
    """Synthetic known-answer: a noise 'stream', a cut of it (containment), a twin copy, and an
    unrelated noise file. No library access."""
    td = tempfile.mkdtemp(prefix="fpdedup_")
    try:
        long_f = os.path.join(td, "long.wav")
        cut_f = os.path.join(td, "cut.wav")
        twin_f = os.path.join(td, "twin.wav")
        other_f = os.path.join(td, "other.wav")
        # 600s pseudo-random noise "stream" (anoisesrc is deterministic per seed)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
                        "-i", "anoisesrc=d=600:c=pink:r=11025:a=0.5:seed=7", long_f], capture_output=True)
        # a 200s cut starting at 180s -> containment target
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", "180", "-t", "200", "-i", long_f, cut_f],
                       capture_output=True)
        # twin = re-encode of the cut (same recording, different file)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", cut_f, "-ar", "11025", twin_f], capture_output=True)
        # unrelated content: a chirp with different time-varying chroma (noise-vs-noise is a
        # pathological negative -- all noise colors share chroma structure; real recordings don't)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
                        "-i", "aevalsrc=sin(2*PI*(300+20*t)*t):d=200:s=11025", other_f], capture_output=True)

        # twin compare: cut vs twin (same length)
        e_twin, _ = compare_pair(cut_f, twin_f, "twin", 200, 200)
        # containment: cut's middle window scanned across long
        e_cont, off = compare_pair(cut_f, long_f, "containment", 200, 600)
        # negative control: cut vs other
        e_neg, _ = compare_pair(cut_f, other_f, "twin", 200, 200)

        ok = e_twin < BER_MATCH and e_cont < BER_MATCH and e_neg > BER_MATCH
        # containment offset should recover ~+180s (cut starts at 180 in long)
        # offset is an approximate human-facing hint only (chromaprint isn't sub-frame
        # shift-invariant; the argmin is coarse) -- printed, not asserted
        print(f"selftest: twin BER={e_twin:.3f} (<{BER_MATCH}) · containment BER={e_cont:.3f} "
              f"off={off:+.0f}s (expect ~+180) · negative BER={e_neg:.3f} (>{BER_MATCH})  "
              f"{'PASS' if ok else 'FAIL'}")
        return 0 if ok else 1
    finally:
        import shutil
        shutil.rmtree(td, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        raise SystemExit(selftest())
    build()


if __name__ == "__main__":
    main()
