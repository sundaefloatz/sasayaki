#!/usr/bin/env python3
"""
extract_cien_audio.py -- turn the gallery-dl ci-en download (member-exclusive stream
videos) into archive audio files in the creator folder.

Reads each video's gallery-dl `--write-metadata` sidecar (.json) for the article date +
title, and reads the ORIGINAL ci-en filename to tell 本編 (main stream) from アフタートーク
(after-talk) and to skip サンプル (free preview) clips. Extracts audio losslessly
(ffmpeg -vn -c:a copy -> .m4a) named like the rest of the archive:

    <date> <title>.m4a                  (本編 / main stream)
    <date> <title> アフタートーク.m4a      (after-talk)
    <date> <title> (part N).m4a          (only if a stream is split into >1 本編 parts)

Idempotent: skips files that already exist (so it's safe to run mid-download and re-run).
Source videos are left in staging (not deleted) so nothing is lost.

  python extract_cien_audio.py                 # default staging -> a creator folder
  python extract_cien_audio.py --dry-run       # show what it WOULD make
"""
import os, re, json, glob, argparse, subprocess
import paths

import sys as _sys
_sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from source_scan import write_source_sidecar

ROOT = paths.ROOT
STAGE = os.path.join(ROOT, "_cien_staging", "bulk")
VIDS = (".m4v", ".mp4")
MIN_SECONDS = 180          # skip clips shorter than 3 min (free samples / teasers)


def clean_title(name):
    t = re.sub(r'^\s*【[^】]*サンプル[^】]*】', '', name).strip()    # drop a leading 【サンプルあり】 tag
    return re.sub(r'[\\/:*?"<>|]', '_', t).strip()                  # NTFS-safe


def seg_type(fn):
    if 'アフタートーク' in fn or 'アフター' in fn:
        return 'after'
    if 'サンプル' in fn or 'sample' in fn.lower():
        return 'sample'
    return 'main'   # 本編 / unmarked = treat as the main stream


def duration(path):
    try:
        return float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                     "-of", "csv=p=0", path], capture_output=True, text=True).stdout.strip())
    except Exception:
        return 0.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", default=STAGE)
    ap.add_argument("--creator-dir", default=os.path.join(ROOT, "Creator23 クリエイター23"))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    vids = [p for p in glob.glob(os.path.join(a.stage, "**", "*"), recursive=True)
            if os.path.splitext(p)[1].lower() in VIDS]
    # group by article (post_id) so we can number multi-part 本編
    arts = {}
    for v in vids:
        sc = v + ".json"
        if not os.path.exists(sc):
            continue
        try:
            m = json.load(open(sc, encoding="utf-8"))
        except Exception:
            continue
        arts.setdefault(m.get("post_id", "?"), []).append((v, m))

    stats = {"main": 0, "after": 0, "sample-skip": 0, "short-skip": 0, "exists": 0, "fail": 0}
    for pid, items in sorted(arts.items()):
        # every item in this group shares one ci-en article/post -> one URL for the whole group
        article_url = next((m.get("url") or m.get("webpage_url") for _, m in items
                            if m.get("url") or m.get("webpage_url")), None) or (
            f"https://ci-en.net/creator/article/{pid}" if pid != "?" else "")
        mains = []
        for v, m in items:
            fn = m.get("filename", os.path.splitext(os.path.basename(v))[0])
            t = seg_type(fn)
            date = str(m.get("date", ""))[:10]
            title = clean_title(m.get("name", os.path.basename(os.path.dirname(v))))
            if t == 'sample':
                stats["sample-skip"] += 1
                continue
            if duration(v) < MIN_SECONDS:
                stats["short-skip"] += 1
                continue
            if t == 'after':
                dst = f"{date} {title} アフタートーク.m4a"
            else:
                mains.append((v, date, title))
                continue
            _emit(v, dst, a.creator_dir, a.dry_run, stats, "after", article_url)
        # name 本編: single part -> plain; multiple -> (part N) in file order
        mains.sort(key=lambda x: x[0])
        for i, (v, date, title) in enumerate(mains, 1):
            dst = f"{date} {title}.m4a" if len(mains) == 1 else f"{date} {title} (part {i}).m4a"
            _emit(v, dst, a.creator_dir, a.dry_run, stats, "main", article_url)

    print("\nstats:", stats)
    print("source videos kept in staging:", a.stage)


def _emit(src, dst_name, cdir, dry, stats, kind, article_url=""):
    dst = os.path.join(cdir, dst_name)
    if os.path.exists(dst):
        stats["exists"] += 1
        return
    if dry:
        print(f"  [{kind}] -> {dst_name}")
        stats[kind] += 1
        return
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src, "-vn", "-c:a", "copy", dst],
                       capture_output=True, text=True)
    if r.returncode == 0 and os.path.exists(dst):
        write_source_sidecar(dst, "ci-en", article_url)
        print(f"  [{kind}] {os.path.getsize(dst)/1e6:5.1f}MB  {dst_name[:60]}", flush=True)
        stats[kind] += 1
    else:
        # aac-in-mp4 copies cleanly; if a stream is odd, fall back to re-encode
        r2 = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src, "-vn", "-c:a", "aac", "-b:a", "192k", dst],
                           capture_output=True, text=True)
        if r2.returncode == 0 and os.path.exists(dst):
            write_source_sidecar(dst, "ci-en", article_url)
            print(f"  [{kind}*] {os.path.getsize(dst)/1e6:5.1f}MB  {dst_name[:60]}  (re-encoded)", flush=True)
            stats[kind] += 1
        else:
            stats["fail"] += 1
            print(f"  FAIL {dst_name[:60]}: {(r.stderr or r2.stderr).strip()[:80]}", flush=True)


if __name__ == "__main__":
    main()
