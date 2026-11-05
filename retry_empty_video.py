#!/usr/bin/env python3
r"""
retry_empty_video.py — delete nearly-empty VIDEO subtitle tracks so they get
re-transcribed (the audio relink only covers audio works). Deletes the plain
ja.srt/en.srt (mirror or legacy sibling) for video-backed works whose ja.srt
has <= --maxcues cues. Caller then re-runs New-SubtitledVideo -SubsOnly -NoVad
to redo them (SubsOnly avoids hard-burning the 800 MB videos).

Only the PLAIN ASR-output tier is ever touched -- official.*/claude.*/rseg.*
subs (ground truth, LLM-refined, or resegmented) are never deleted, even if
their cue count happens to look low: find_sub() resolves the bare 'ja.srt'/
'en.srt' kind specifically, not the full official>claude>rseg>plain serving
stack, so a work whose only sub is e.g. official.ja.srt is correctly treated
as having no plain-tier sub to judge or delete.

Defaults to --dry-run (prints what WOULD be deleted, touches nothing);
pass --apply to actually delete.

Usage:
  python retry_empty_video.py --root "D:\...\Asmr"           # dry run
  python retry_empty_video.py --root "D:\...\Asmr" --apply   # actually delete
"""
import os, sys, argparse

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths

VID = {'.mp4', '.mkv', '.webm', '.mov', '.avi', '.m4v', '.ts'}
DELETABLE = ('ja.srt', 'en.srt', 'ja.vtt', 'en.vtt')   # never anything else -- see module docstring


def cues(p):
    try:
        return open(p, encoding='utf-8-sig').read().count('-->')
    except Exception:
        return -1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--root', required=True)
    ap.add_argument('--creators', default='')
    ap.add_argument('--maxcues', type=int, default=3)
    ap.add_argument('--apply', action='store_true', help='actually delete (default: dry-run, print only)')
    a = ap.parse_args()
    only = [c.strip() for c in a.creators.split(',') if c.strip()]
    found = 0
    for v in paths.iter_works(a.root):
        if os.path.splitext(v)[1].lower() not in VID:
            continue
        creator = paths.creator_of(v)
        if creator.startswith('_') or creator == 'DLsite':
            continue
        if only and creator not in only:
            continue
        ja = paths.find_sub(v, 'ja.srt')      # plain tier ONLY -- see docstring
        if not ja:
            continue
        c = cues(ja)
        if not (0 <= c <= a.maxcues):
            continue
        for kind in DELETABLE:
            f = paths.find_sub(v, kind)
            if not f:
                continue
            found += 1
            print(f"  {'DEL' if a.apply else 'would-del'} {f}  (ja had {c} cues)")
            if a.apply:
                try:
                    os.remove(f)
                except Exception as e:
                    print(f"  FAIL {f}: {e}")
    mode = "deleted" if a.apply else "found -- dry-run, pass --apply to delete"
    print(f"{found} nearly-empty video sub file(s) {mode}")


if __name__ == '__main__':
    main()
