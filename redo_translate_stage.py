#!/usr/bin/env python3
r"""
redo_translate_stage.py -- orchestrator glue for the translate-creator stage (and the Console's
translate buttons).

translate_subs.py's default creator mode globs `<root>/<creator>/*.ja.srt` NON-recursively,
so it never sees per-work subfolder targets (every real work lives at
`<creator>/<work>/<stem>.ja.srt` or in the derived mirror). This collects the actual .ja.srt
paths via paths.find_sub -- the same mirror-first resolution redo_language.py uses -- and
drives translate_subs.py with --paths-file instead, so it actually reaches the redone works.

  python redo_translate_stage.py --creator "Creator11 クリエイター11" --run
  python redo_translate_stage.py --creator "Creator11 クリエイター11" --verify-only
  python redo_translate_stage.py --creator "..." --work "Creator/stem" --run   # single work
"""
import os, sys, argparse, subprocess, tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

MODEL = "qwen2.5:32b"
API = "http://localhost:11434/v1"


def targets(creator, work=None):
    """[(audio, ja_srt_path)] for every work of `creator` that currently has a ja.srt.
    `work`, if given, is a single paths.work_key() -- narrows to exactly that one work."""
    out = []
    for audio in paths.iter_works():
        if paths.creator_of(audio) != creator:
            continue
        if work and paths.work_key(audio) != work:
            continue
        ja = paths.find_sub(audio, "ja.srt")
        if ja:
            out.append((audio, ja))
    return out


def run(creator, log=print, work=None):
    items = targets(creator, work=work)
    if not items:
        log(f"nothing to translate for {creator}")
        return True
    pf = os.path.join(tempfile.gettempdir(), f"translate_{os.getpid()}.txt")
    with open(pf, "w", encoding="utf-8") as f:
        f.write("\n".join(ja for _, ja in items))
    log(f"=== translate {creator}: {len(items)} ja.srt file(s) ===")
    r = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "translate_subs.py"),
                        "--paths-file", pf, "--model", MODEL, "--api", API])
    return r.returncode == 0


def verify(creator, log=print, work=None):
    items = targets(creator, work=work)
    bad = 0
    for audio, ja in items:
        en = paths.find_sub(audio, "en.srt")
        if not en or os.path.getsize(en) <= 200:
            bad += 1
            log(f"  verify FAIL (missing/short en.srt)  {os.path.basename(audio)[:50]}")
    log(f"verify: {len(items) - bad}/{len(items)} in-scope works pass")
    return bad == 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--creator", required=True)
    ap.add_argument("--work", default="", help="paths.work_key() of a single work (Console)")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--verify-only", action="store_true")
    a = ap.parse_args()
    if a.verify_only:
        raise SystemExit(0 if verify(a.creator, work=a.work or None) else 1)
    raise SystemExit(0 if run(a.creator, work=a.work or None) else 1)


if __name__ == "__main__":
    main()
