#!/usr/bin/env python3
"""
RETIRED 2026-07-03 (derived-layer / preservation principle): Sasayaki PRESERVES libraries as
their owners laid them out -- it never re-folders, un-folders, or moves originals. Generated
artifacts live in the derived mirror (_data/derived/, see migrate_subs_to_mirror.py), so layout
consistency in the source tree no longer matters to the pipeline. This script's June 2026 pass
is also why several creators are half-foldered today. Kept for history; DO NOT RUN.

reorganize_works.py -- give the VTuber creator folders the same per-work layout DLsite already has:
each work gets its own subfolder named after the work, holding all its files (audio + .ja.srt/.en.srt/
.vtt + any per-work image). Creator-level files (_sources.txt, covers/, _aw_benchmark/, _ab_*, etc.) stay
at the creator root. DLsite/ and _-prefixed folders are left untouched.

  python reorganize_works.py                 # DRY RUN — show the plan
  python reorganize_works.py --apply         # actually move files
  python reorganize_works.py --creators "Creator23 クリエイター23" --apply

AFTER applying you must rebuild the index:  python analyze_audio.py   (it now recurses)
"""
import os, re, sys, shutil, argparse
from collections import defaultdict

ROOT = r"D:\Resources\Media\Music\Asmr"
MEDIA = (".mp3", ".m4a", ".wav", ".flac", ".opus", ".ogg", ".aac", ".mp4", ".mkv", ".webm", ".m4v")
SIDE = (".srt", ".vtt", ".txt", ".lrc", ".png", ".jpg", ".jpeg", ".webp")
SKIP_DIRS = ("dlsite",)   # plus anything starting with _ or .


def work_base(name):
    n = name
    n = re.sub(r'\.(ja|en|learn|split)\.(srt|vtt)$', '', n, flags=re.I)
    n = re.sub(r'\.(srt|vtt|lrc)$', '', n, flags=re.I)
    n = re.sub(r'\.subbed$', '', n, flags=re.I)
    n = re.sub(r'\.(mp3|m4a|wav|flac|opus|ogg|aac|mp4|mkv|webm|m4v)$', '', n, flags=re.I)
    n = re.sub(r'\.subbed$', '', n, flags=re.I)
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--root', default=ROOT)
    ap.add_argument('--creators', default='')
    ap.add_argument('--apply', action='store_true')
    a = ap.parse_args()
    only = [c.strip() for c in a.creators.split(',') if c.strip()]

    creators = [d for d in sorted(os.listdir(a.root))
                if os.path.isdir(os.path.join(a.root, d))
                and not d.startswith(('_', '.')) and d.lower() not in SKIP_DIRS]
    total_moves, total_works = 0, 0
    for c in creators:
        if only and c not in only:
            continue
        cdir = os.path.join(a.root, c)
        # group ONLY top-level files (already-nested works are skipped) by work base
        groups = defaultdict(list)
        for f in os.listdir(cdir):
            p = os.path.join(cdir, f)
            if os.path.isdir(p) or f.startswith('_') or f.startswith('.'):
                continue
            ext = os.path.splitext(f)[1].lower()
            if ext not in MEDIA + SIDE:
                continue
            groups[work_base(f)].append(f)
        # only move groups that actually contain a media file (a real work)
        works = {b: fs for b, fs in groups.items() if any(os.path.splitext(x)[1].lower() in MEDIA for x in fs)}
        if not works:
            continue
        print(f"\n{c}  —  {len(works)} works, {sum(len(v) for v in works.values())} files")
        for b, fs in list(works.items())[:3]:
            print(f"   {b[:50]}/   <- {len(fs)} files ({', '.join(sorted(os.path.splitext(x)[1] for x in fs))[:60]})")
        if len(works) > 3:
            print(f"   … +{len(works)-3} more works")
        total_works += len(works)
        total_moves += sum(len(v) for v in works.values())
        if a.apply:
            for b, fs in works.items():
                wdir = os.path.join(cdir, b)
                os.makedirs(wdir, exist_ok=True)
                for f in fs:
                    src, dst = os.path.join(cdir, f), os.path.join(wdir, f)
                    if os.path.abspath(src) == os.path.abspath(dst) or os.path.exists(dst):
                        continue
                    try:
                        shutil.move(src, dst)
                    except Exception as e:
                        print(f"   ! move failed {f}: {e!r}")

    print(f"\n{'APPLIED' if a.apply else 'DRY RUN'} — {total_works} works / {total_moves} files across {len(creators)} creators.")
    if a.apply:
        print("next: python analyze_audio.py   (rebuild the library index with the new nested paths)")


if __name__ == "__main__":
    main()
