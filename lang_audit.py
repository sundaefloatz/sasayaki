#!/usr/bin/env python3
r"""
lang_audit.py -- flag research notes that drifted out of English. The CN-origin abliterated model
sometimes writes Chinese; this catches it by SCRIPT (Japanese has kana, Chinese is Han-only, English
is ASCII), ignoring the Japanese that legitimately lives in Lines/vocabulary tables. Reports COUNTS
ONLY -- the cloud assistant never reads the note text. Writes _wiki/.lang_audit.json so the wiki /
dashboard can mark + auto-repair drifted notes.

  python lang_audit.py
"""
import os, re, json, glob, time, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths
WIKI = paths.WIKI   # 2026-09-16: was a hardcoded <library>\_wiki, which stopped existing on 2026-08-12 (same pattern as lang_repair.py)
SKIP = {"INDEX.md"}
ALLOW = os.path.join(WIKI, ".lang_allow.json")


def load_allow():
    """Rel-path prefixes that are INTENTIONALLY non-English (e.g. a Chinese-language
    creator the pipeline can't yet transcribe). These are classified but never counted
    as 'drift' -- no repair could ever clear them, so flagging them just lies."""
    try:
        return [p.replace("\\", "/") for p in json.load(open(ALLOW, encoding="utf-8")).get("allow", [])]
    except Exception:
        return []


def is_allowed(rel, allow):
    return any(rel == p or rel.startswith(p) for p in allow)


def classify(md):
    body = re.sub(r'\|.*\|', '', md)        # drop table rows (Lines tables hold legit JA)
    body = re.sub(r'`[^`]*`', '', body)
    ascii_ = len(re.findall(r'[A-Za-z]', body))
    kana = len(re.findall(r'[぀-ゟ゠-ヿ]', body))
    han = len(re.findall(r'[一-鿿]', body))
    total = ascii_ + kana + han
    if total < 25:
        return 'unknown', 0.0
    if ascii_ / total > 0.55:
        return 'en', round(ascii_ / total, 2)
    if kana > han * 0.15:                    # kana present -> Japanese, not Chinese
        return 'ja', round(kana / total, 2)
    if han / total > 0.4:                    # Han-heavy, kana-sparse -> Chinese drift
        return 'zh', round(han / total, 2)
    return 'mixed', 0.0


def main():
    notes = [f for f in glob.glob(os.path.join(WIKI, '**', '*.md'), recursive=True)
             if os.path.basename(f) not in SKIP]
    allow = load_allow()
    out, counts, flagged = {}, {}, []
    for f in notes:
        try:
            md = open(f, encoding='utf-8').read()
        except Exception:
            continue
        lang, score = classify(md)
        rel = os.path.relpath(f, WIKI).replace('\\', '/')
        out[rel] = lang
        if lang == 'zh' and is_allowed(rel, allow):
            counts['zh-allow'] = counts.get('zh-allow', 0) + 1   # intentionally non-English
            continue
        counts[lang] = counts.get(lang, 0) + 1
        if lang == 'zh':
            flagged.append(rel)
    json.dump({"notes": out, "flagged_zh": flagged, "counts": counts, "updated": time.strftime("%Y-%m-%d %H:%M")},
              open(os.path.join(WIKI, '.lang_audit.json'), 'w', encoding='utf-8'), ensure_ascii=False)
    print("note language audit (counts only):", counts)
    print(f"  {len(flagged)} notes look Chinese-drifted (flagged in .lang_audit.json)")
    if counts.get('zh-allow'):
        print(f"  {counts['zh-allow']} note(s) allowlisted as intentionally non-English (not flagged)")


if __name__ == '__main__':
    main()
