#!/usr/bin/env python3
"""
fix_mojibake.py -- rename Shift-JIS filenames that arrived CP437-garbled back to real Japanese,
ON DISK (audio, subtitles, readmes, wiki notes, folders). Recovery is cp437 -> cp932 and is only
applied to a name that (a) has NO real CJK already, (b) is fully CP437-encodable, and (c) decodes
to valid kana/kanji — so normal titles (emoji/♡, real Japanese) are never touched.

Renames deepest paths first so folder renames don't invalidate child paths. Skips when the target
already exists. Dry-run by default.

  python fix_mojibake.py                 # preview
  python fix_mojibake.py --apply         # actually rename
  python fix_mojibake.py --root "D:\\..." --apply
"""
import os, sys, argparse
import paths

ROOT_DEFAULT = paths.ROOT


def has_cjk(s):
    return any('぀' <= c <= 'ヿ' or '一' <= c <= '鿿' or '、' <= c <= '〿' for c in s)


def recover(name):
    if has_cjk(name) or all(ord(c) < 128 for c in name):
        return None                                  # already fine, or plain ASCII -> nothing to do
    try:
        rec = name.encode('cp437').decode('cp932')   # the exact garble path; fails if not CP437-encodable
    except Exception:
        return None
    if rec != name and has_cjk(rec):                 # only accept if we got real Japanese back
        return rec
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--root', default=ROOT_DEFAULT)
    ap.add_argument('--apply', action='store_true')
    a = ap.parse_args()

    paths = []
    for dp, dirs, files in os.walk(a.root):
        for f in files:
            paths.append((os.path.join(dp, f), False))
        for d in dirs:
            paths.append((os.path.join(dp, d), True))
    paths.sort(key=lambda x: x[0].count(os.sep), reverse=True)   # deepest first

    planned, done, fail, skip = [], 0, 0, 0
    for path, isdir in paths:
        rec = recover(os.path.basename(path))
        if not rec:
            continue
        planned.append((path, os.path.join(os.path.dirname(path), rec), isdir))

    print(f"{len(planned)} mojibake names found under {a.root}\n")
    for old, new, isdir in planned:
        tag = 'DIR ' if isdir else 'file'
        print(f"  [{tag}] {os.path.basename(old)}")
        print(f"         -> {os.path.basename(new)}")
        if a.apply:
            try:
                if os.path.exists(new):
                    print("         ! target exists — skipped"); skip += 1; continue
                os.rename(old, new); done += 1
            except Exception as e:
                print(f"         ! FAILED: {e!r}"); fail += 1

    if a.apply:
        print(f"\nrenamed {done}, skipped {skip}, failed {fail}")
    else:
        print(f"\nDRY RUN — {len(planned)} would be renamed. Re-run with --apply to do it.")


if __name__ == "__main__":
    main()
