#!/usr/bin/env python3
r"""
grade_subs.py -- fast quality sweep over every MACHINE .ja.srt: flag the bad ones for redo without
re-probing audio. Catches the classic failure modes:
  - hallucination loop : many cues but <=2 unique lines (silent source -> "ご視聴ありがとう" x481)
  - near-empty         : <=2 cues (VAD ate it / wrong settings)
  - phrase spam        : one phrase is >70% of all cues
Official subs (protected_folders in provenance.json) are skipped entirely. Read-only; writes
_data/sub_quality.json. Re-run after re-transcribing to confirm fixes.

  python grade_subs.py
"""
import os, sys, re, json, glob

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

ROOT = paths.ROOT
OUT = os.path.join(paths.DATA, "sub_quality.json")
PROV = os.path.join(paths.DATA, "provenance.json")
SKIP = {"Sasayaki", "_wiki", "_data", "_secrets", "_remote", "covers", "models", "_font_backup"}
JUNK = ("ご視聴ありがとうございました", "thank you for watching", "チャンネル登録")


def report(p):
    t = open(p, encoding="utf-8", errors="ignore").read()
    n = t.count("-->")
    lines = [l.strip() for l in t.splitlines() if l.strip() and "-->" not in l and not l.strip().isdigit()]
    if not lines:
        return dict(cues=n, uniq=0, flag="empty")
    uniq = len(set(lines))
    top = max((lines.count(x) for x in set(lines)), default=0)
    if n >= 8 and uniq <= 2:
        return dict(cues=n, uniq=uniq, flag="hallucination-loop")
    if n <= 2:
        # title-call intro tracks and explicit no-talking works legitimately have ~no speech -> not broken
        if re.search(r"タイトルコール|title.?call|no.?talking|ノンバーバル|non.?verbal|ノンノバーバル", os.path.basename(p), re.I):
            return dict(cues=n, uniq=uniq, flag="ok")
        return dict(cues=n, uniq=uniq, flag="near-empty")
    if top / max(len(lines), 1) > 0.7:
        return dict(cues=n, uniq=uniq, flag="phrase-spam")
    if any(j in t for j in JUNK) and uniq <= 4:
        return dict(cues=n, uniq=uniq, flag="junk-phrase")
    return dict(cues=n, uniq=uniq, flag="ok")


def main():
    protected = set()
    try:
        protected = set(json.load(open(PROV, encoding="utf-8"))["protected_folders"])
    except Exception:
        pass
    flagged, ok, total = [], 0, 0
    seen = set()
    audios = list(paths.iter_works(ROOT))
    dla = os.path.join(ROOT, "DLsite")     # iter_works() skips DLsite (see paths.SKIP); walk it directly
    if os.path.isdir(dla):
        for dp, _, fs in os.walk(dla):
            for f in fs:
                if os.path.splitext(f)[1].lower() in paths.AUD and ".subbed." not in f:
                    audios.append(os.path.join(dp, f))
    for audio in audios:
        p = paths.find_sub(audio, "ja.srt")   # the MACHINE .ja.srt only -- not resolve_tier, which
        if not p or p in seen:                # could substitute in an official.ja.srt we must not grade
            continue
        seen.add(p)
        rel_dir = os.path.relpath(os.path.dirname(p), ROOT)
        if rel_dir in protected:
            continue                       # never grade/flag official subs
        total += 1
        r = report(p)
        if r["flag"] == "ok":
            ok += 1
        else:
            flagged.append({"file": os.path.relpath(p, ROOT), **r})
    by_flag = {}
    for f in flagged:
        by_flag[f["flag"]] = by_flag.get(f["flag"], 0) + 1
    json.dump({"total_machine_subs": total, "ok": ok, "flagged": len(flagged),
               "by_flag": by_flag, "items": flagged}, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"=== sub quality ({total} machine .ja.srt) -> {OUT} ===")
    print(f"  ok: {ok}   flagged for redo: {len(flagged)}  {by_flag}")
    for f in flagged[:8]:
        print(f"   [{f['flag']:16}] cues={f['cues']:<4} uniq={f['uniq']:<3} {f['file'][:60]}")


if __name__ == "__main__":
    main()
