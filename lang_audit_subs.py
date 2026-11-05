#!/usr/bin/env python3
r"""
lang_audit_subs.py -- flag SUBTITLE .en.srt cues that drifted out of English (Chinese drift / JA echo).

Parallel to lang_audit.py (which audits the research WIKI notes); this audits the translated subtitles.
qwen2.5 (an Alibaba model) sometimes answers in Chinese or echoes the JA source -- a real production bug
(~12% of files in a 120-file sample). Uses the SAME translate_subs._wrong_lang() that now drives the
translator's language guard, so the audit and the fix agree by construction. Counts only -- never prints
cue text to anywhere cloud-visible.

Doubles as the VERIFICATION ORACLE: re-run after the language-guarded re-translation (rseg --translate)
to prove contamination dropped to ~0.

  python lang_audit_subs.py                 # scan whole library -> _data/lang_audit_subs.json
  python lang_audit_subs.py --ext .rseg.en.srt   # audit the resegmented EN instead (post-fix check)
  python lang_audit_subs.py --bucket             # also write the re-translate target list
"""
import os, re, sys, glob, json, argparse

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import translate_subs as ts          # _wrong_lang(), the SAME guard the translator uses
import paths
ROOT = paths.ROOT   # library root via paths.py (app no longer lives inside the library, 2026-09-10)

DATA = paths.DATA
OUT = os.path.join(DATA, "lang_audit_subs.json")
BUCKET = os.path.join(DATA, "lang_contaminated.txt")
SKIP = ("DLsite",)                    # never touch the official gold subs
_TS = re.compile(r"\d\d:\d\d:\d\d[,.]\d\d\d\s*-->")


def cues_text(path):
    out, buf = [], []
    for ln in open(path, encoding="utf-8", errors="ignore"):
        s = ln.strip()
        if not s:
            if buf:
                out.append(" ".join(buf)); buf = []
        elif _TS.search(s) or s.isdigit():
            continue
        else:
            buf.append(s)
    if buf:
        out.append(" ".join(buf))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ext", default=".en.srt", help="which EN subs to audit (.en.srt | .rseg.en.srt)")
    ap.add_argument("--bucket", action="store_true", help="write the .ja.srt re-translate target list")
    a = ap.parse_args()
    kind = a.ext.lstrip(".")            # paths.find_sub() wants the bare kind, e.g. "en.srt"/"rseg.en.srt"

    # SKIP=("DLsite",) above is now redundant with paths.iter_works() (which excludes DLsite by
    # design -- see paths.SKIP) but "never touch the official gold subs" was always the intent, so
    # this naturally preserves it without a DLsite walk.
    contaminated, targets = [], []
    tot_cues = tot_bad = 0
    seen = set()
    for audio in sorted(paths.iter_works(ROOT)):
        f = paths.find_sub(audio, kind)
        if not f or f in seen:
            continue
        # default .en.srt pass must not double-count the rseg tier (that's audited separately via
        # --ext .rseg.en.srt) -- mirrors the old ".rseg." not in basename(f) filter.
        if kind == "en.srt" and os.path.basename(f).lower().startswith("rseg."):
            continue
        seen.add(f)
        cues = cues_text(f)
        if not cues:
            continue
        bad = sum(1 for c in cues if ts._wrong_lang(c))
        tot_cues += len(cues); tot_bad += bad
        if bad:
            rel = os.path.relpath(f, ROOT)
            contaminated.append({"file": rel, "bad": bad, "cues": len(cues),
                                 "pct": round(100 * bad / len(cues), 1)})
            ja = f if kind == "ja.srt" else paths.find_sub(audio, "ja.srt")
            rseg_ja = paths.find_sub(audio, "rseg.ja.srt")
            targets.append(rseg_ja or ja or f)

    contaminated.sort(key=lambda x: -x["bad"])
    rep = {"ext": a.ext, "files_scanned": len(seen), "files_contaminated": len(contaminated),
           "total_cues": tot_cues, "bad_cues": tot_bad,
           "bad_cue_pct": round(100 * tot_bad / max(tot_cues, 1), 2),
           "worst": contaminated[:40]}
    json.dump(rep, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    print(f"=== subtitle language audit ({a.ext}) ===")
    print(f"  files: {len(contaminated)}/{len(seen)} contaminated "
          f"({round(100*len(contaminated)/max(len(seen),1))}%)")
    print(f"  cues:  {tot_bad}/{tot_cues} wrong-language ({rep['bad_cue_pct']}%)")
    print(f"  worst: " + ", ".join(f"{c['bad']}×({c['pct']}%)" for c in contaminated[:5]))
    if a.bucket and targets:
        with open(BUCKET, "w", encoding="utf-8") as f:
            f.write("\n".join(os.path.join(ROOT, t) if not os.path.isabs(t) else t for t in targets))
        print(f"  -> {len(targets)} re-translate targets written to {BUCKET}")
    print(f"  wrote {OUT}")


if __name__ == "__main__":
    main()
