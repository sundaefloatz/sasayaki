#!/usr/bin/env python3
"""
title_audit.py -- report-only audit of EN work titles across the library.

Two passes:
  1. Deterministic (free, whole library): missing-en, en-equals-ja, jp-chars-in-en (ratio),
     truncated (EN much shorter than JA), romaji-stub (no JA source to translate from).
  2. LLM judge (sampled from flagged rows only): ONE pinned judge, qwen2.5:32b @ temp 0.0 --
     same judge/temperature as grade_translations.py; do not re-litigate that choice (see its
     own comment for why: 3+ judges at temps 0-0.1 produced tiering artifacts).

Writes _data/title_audit.json (machine-readable, same shape family as _wiki/translation_audit.json)
and _data/TITLE-AUDIT-REPORT.md (human-readable, worst-first). NOTHING is written to
title_translations.json by this script -- report only. DLsite rows are tallied but not
judge-sampled (787 missing EN by design; see translate_titles.py's DLsite skip).

  python title_audit.py --root "D:\\...\\Asmr"
  python title_audit.py --root "D:\\...\\Asmr" --judge-limit 150
"""
import os, sys, re, json, argparse, time, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

API = os.environ.get("SASAYAKI_LLM", "http://localhost:11434/v1")
JUDGE_MODEL = os.environ.get("SASAYAKI_JUDGE_MODEL", "qwen2.5:32b")
JUDGE_TEMP = 0.0

JUDGE_SYS = (
    "You are a strict bilingual (Japanese->English) TITLE QA grader for an ASMR audio library. "
    "You are given a Japanese work title and its English translation. Judge ONLY the translation "
    "quality of the title. Score three axes 1-10 (10=excellent): faithfulness (meaning preserved), "
    "naturalness (reads like a real English title, not a literal gloss), completeness (nothing "
    "dropped). Bracketed tags like [ASMR], [KU100], emoji, and heart symbols are fine to keep. "
    'Reply with ONE compact JSON object only: {"faithfulness":N,"naturalness":N,"completeness":N,"note":"<=12 words"}'
)

JP_CHAR = re.compile(r'[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff66-\uff9f]')


def jp_ratio(s):
    if not s:
        return 0.0
    n = sum(1 for c in s if JP_CHAR.match(c))
    return n / max(1, len(s))


def chat(model, system, user, temperature=JUDGE_TEMP, max_tokens=400):
    payload = {"model": model, "temperature": temperature, "max_tokens": max_tokens,
               "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    req = urllib.request.Request(API + "/chat/completions",
                                  data=json.dumps(payload).encode("utf-8"),
                                  headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        c = json.load(r)["choices"][0]["message"]["content"]
    return re.sub(r"<think>.*?</think>", "", c, flags=re.S).strip()


def parse_scores(txt):
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except Exception:
        return None
    out = {k: float(v) for k, v in d.items() if isinstance(v, (int, float))}
    if isinstance(d.get("note"), str):
        out["note"] = d["note"]
    return out


def judge_title(ja, en):
    user = f'JA: "{ja}"\nEN: "{en}"'
    try:
        txt = chat(JUDGE_MODEL, JUDGE_SYS, user)
    except Exception as e:
        return None, f"[judge error: {e}]"
    return parse_scores(txt), None


DATE_PREFIX = re.compile(r'^\d{4}-\d{2}-\d{2}\s+')


def flag_row(base, ja, en, has_en):
    """Deterministic flags for one (base, ja_title, en_title) row. Returns list of flag strings."""
    flags = []
    ja_clean = DATE_PREFIX.sub('', ja or '').strip()
    en_clean = DATE_PREFIX.sub('', en or '').strip()
    if not has_en:
        # no romaji/latin JA source at all -> nothing to translate from (rare: a creator's romaji stems)
        if jp_ratio(ja_clean) < 0.05 and ja_clean:
            flags.append('romaji-stub')
        else:
            flags.append('missing-en')
        return flags
    if en_clean == ja_clean:
        flags.append('en-equals-ja')
        return flags
    ratio = jp_ratio(en_clean)
    if ratio > 0.30:
        flags.append(f'jp-chars-in-en:{ratio:.2f}')
    if ja_clean and len(en_clean) < len(ja_clean) * 0.35:
        flags.append('truncated')
    return flags


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, help="Asmr root (parent of _wiki, _data)")
    ap.add_argument("--judge-limit", type=int, default=200, help="max flagged rows to send to the judge (skips DLsite)")
    ap.add_argument("--no-judge", action="store_true", help="deterministic pass only, skip LLM")
    a = ap.parse_args()

    # was: os.path.join(a.root, "_wiki") / os.path.join(a.root, "Sasayaki", "_data") -- an
    # inconsistent half-migrated pair (wiki=root, data=Sasayaki-local) that predates and caused
    # the stray Sasayaki\_data\ content found during the 2026-08-12 app-folder consolidation.
    wiki = paths.WIKI
    data = paths.DATA
    os.makedirs(data, exist_ok=True)

    audio_index = json.load(open(os.path.join(wiki, "audio_index.json"), encoding="utf-8"))
    tt = json.load(open(os.path.join(wiki, "title_translations.json"), encoding="utf-8"))

    # one row per (creator, base) -- audio_index keys are full ids "creator\base\file.ext"
    seen = set()
    rows = []  # (creator, base, is_dlsite)
    for wid, meta in audio_index.items():
        parts = re.split(r'[\\/]+', wid)
        if len(parts) < 2:
            continue
        creator = meta.get('creator') or parts[0]
        base = os.path.splitext(parts[-1])[0]
        # DLsite ids: creator == 'DLsite' with deeper path; base is a per-track stem (Track01 etc)
        # dedupe within a (creator,base) pair since mp3/wav variants share the same title row
        key = (creator, base)
        if key in seen:
            continue
        seen.add(key)
        is_dlsite = (parts[0] == 'DLsite')
        rows.append((creator, base, is_dlsite))

    print(f"Rows to audit: {len(rows)} (of {len(audio_index)} raw ids, dedup'd by creator+base)")

    tally = {'total': len(rows), 'ok': 0, 'flagged': 0, 'dlsite_missing': 0, 'by_flag': {}}
    creators = {}
    flagged_non_dlsite = []

    for creator, base, is_dlsite in rows:
        en = tt.get(base)
        flags = flag_row(base, base, en, en is not None)
        if is_dlsite and (not en):
            tally['dlsite_missing'] += 1
            continue  # report-only tally for DLsite, no per-row detail (787 rows, low value -- see plan)
        if not flags:
            tally['ok'] += 1
            continue
        tally['flagged'] += 1
        for f in flags:
            fk = f.split(':')[0]
            tally['by_flag'][fk] = tally['by_flag'].get(fk, 0) + 1
        row = {'base': base, 'ja': base, 'en': en, 'flags': flags}
        creators.setdefault(creator, []).append(row)
        if not is_dlsite:
            flagged_non_dlsite.append((creator, row))

    print(f"Deterministic pass: {tally['ok']} ok, {tally['flagged']} flagged (non-DLsite), "
          f"{tally['dlsite_missing']} DLsite missing-en (report-only)")
    for fk, n in sorted(tally['by_flag'].items(), key=lambda x: -x[1]):
        print(f"  {fk}: {n}")

    # --- LLM judge pass: flagged non-DLsite rows that HAVE an EN title worth scoring
    # (missing-en / romaji-stub rows have nothing to judge -- they need translation, not grading)
    judge_candidates = [(c, r) for c, r in flagged_non_dlsite if r.get('en')]
    if not a.no_judge and judge_candidates:
        sample = judge_candidates[:a.judge_limit]
        print(f"\nJudge pass: {len(sample)} of {len(judge_candidates)} candidates "
              f"(model={JUDGE_MODEL} temp={JUDGE_TEMP})")
        for i, (creator, row) in enumerate(sample):
            scores, err = judge_title(row['ja'], row['en'])
            if scores:
                row['scores'] = scores
            elif err:
                row['judge_error'] = err
            if (i + 1) % 20 == 0:
                print(f"  {i+1}/{len(sample)}")
            time.sleep(0.1)
    elif a.no_judge:
        print("\n--no-judge: skipping LLM pass")

    out = {'updated': int(time.time()), 'tally': tally, 'creators': creators}
    audit_path = os.path.join(data, 'title_audit.json')
    json.dump(out, open(audit_path, 'w', encoding='utf-8'), ensure_ascii=False, indent=2)
    print(f"\nSaved -> {audit_path}")

    # --- human-readable report, worst-first (lowest avg judge score, else flag count) ---
    def rank_key(row):
        s = row.get('scores')
        if s:
            avg = (s.get('faithfulness', 5) + s.get('naturalness', 5) + s.get('completeness', 5)) / 3
            return (0, avg)
        return (1, -len(row['flags']))

    lines = [f"# Title Audit Report\n", f"Generated: {time.strftime('%Y-%m-%d %H:%M', time.localtime(out['updated']))}\n"]
    lines.append(f"**Totals:** {tally['total']} rows audited · {tally['ok']} ok · "
                  f"{tally['flagged']} flagged (non-DLsite) · {tally['dlsite_missing']} DLsite missing "
                  f"EN title (report-only, by design -- see translate_titles.py's DLsite skip)\n")
    lines.append("**Flag counts:**\n")
    for fk, n in sorted(tally['by_flag'].items(), key=lambda x: -x[1]):
        lines.append(f"- `{fk}`: {n}")
    lines.append("")

    for creator in sorted(creators.keys(), key=lambda c: -len(creators[c])):
        rs = sorted(creators[creator], key=rank_key)
        lines.append(f"\n## {creator} ({len(rs)} flagged)\n")
        for row in rs:
            flagstr = ', '.join(row['flags'])
            lines.append(f"- **{row['base']}**")
            lines.append(f"  - flags: {flagstr}")
            if row.get('en'):
                lines.append(f"  - EN: {row['en']}")
            if row.get('scores'):
                s = row['scores']
                lines.append(f"  - judge: faithfulness={s.get('faithfulness')} "
                              f"naturalness={s.get('naturalness')} completeness={s.get('completeness')} "
                              f"-- {s.get('note', '')}")
            if row.get('judge_error'):
                lines.append(f"  - {row['judge_error']}")

    report_path = os.path.join(data, 'TITLE-AUDIT-REPORT.md')
    open(report_path, 'w', encoding='utf-8').write('\n'.join(lines))
    print(f"Saved -> {report_path}")


if __name__ == "__main__":
    main()
