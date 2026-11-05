#!/usr/bin/env python3
"""
split_cues.py -- split long ~30s "paragraph" cues into shorter sentence-level cues
with PROPORTIONAL timing (deterministic; no word-timestamps needed, which the distil
anime-whisper model mis-supports). Used to tune subtitle granularity.

Each source cue [start,end] is broken at sentence enders (。！？!?) -- and long
sentences further split at 、…，-- then the [start,end] span is distributed across
the pieces by character count. Approximate within a window, but far more readable
than a 30s wall of text.

  python split_cues.py "in.ja.srt" -o "out.split.srt" --maxchars 18
"""
import sys, re, os, argparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from paths import sidecar_art as _sidecar_art

MIN_CUE_SEC = 0.8    # hard minimum cue duration (s). Raised from 0.4: a 0.4s floor forces ~30-40 CPS
                     # on English text. cps_guard.py enforces the CPS ceiling on final EN cues.


def parse_srt(p):
    raw = open(p, encoding="utf-8", errors="ignore").read().strip()
    cues = []
    for b in re.split(r"\n\s*\n", raw):
        lines = b.strip().split("\n")
        ti = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if ti is None:
            continue
        m = re.search(r"(\d\d):(\d\d):(\d\d)[,.](\d\d\d)\s*-->\s*(\d\d):(\d\d):(\d\d)[,.](\d\d\d)", lines[ti])
        if not m:
            continue
        g = list(map(int, m.groups()))
        start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
        end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
        text = "".join(l.strip() for l in lines[ti + 1:])
        if text:
            cues.append([start, end, text])
    return cues


def split_text(t, maxchars):
    parts = [p for p in re.split(r"(?<=[。！？!?])", t) if p.strip()]
    out = []
    for p in parts:
        p = p.strip()
        while len(p) > maxchars * 1.8:
            cut = None
            for d in ("、", "…", "，", " ", "・"):
                idx = p.rfind(d, int(maxchars * 0.6), int(maxchars * 1.7))
                if idx > 0:
                    cut = idx + len(d)
                    break
            if not cut:
                cut = int(maxchars * 1.4)
            out.append(p[:cut].strip())
            p = p[cut:].strip()
        if p:
            out.append(p)
    return out or [t]


def fmt(t):
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def split_cues(cues, maxchars):
    out = []
    for start, end, text in cues:
        pieces = split_text(text, maxchars)
        total = sum(len(p) for p in pieces) or 1
        cur, span = start, max(0.0, end - start)
        for j, p in enumerate(pieces):
            if j == len(pieces) - 1:
                pend = end
            else:
                pend = min(end, cur + span * len(p) / total)
                pend = min(end, max(pend, cur + MIN_CUE_SEC))   # enforce floor, capped at parent end
            out.append([cur, max(pend, cur), p])
            cur = pend                                          # advance to this cue's end -> no overlap
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("-o", "--out", default="")
    ap.add_argument("--maxchars", type=int, default=18)
    a = ap.parse_args()
    cues = parse_srt(a.src)
    out = split_cues(cues, a.maxchars)
    dst = a.out or _sidecar_art(a.src, "split.srt", make=True)
    with open(dst, "w", encoding="utf-8") as f:
        for i, (s, e, t) in enumerate(out, 1):
            f.write(f"{i}\n{fmt(s)} --> {fmt(e)}\n{t}\n\n")
    print(f"{len(cues)} cues -> {len(out)} cues  ({dst})")


if __name__ == "__main__":
    main()
