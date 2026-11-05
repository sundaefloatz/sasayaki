#!/usr/bin/env python3
"""
verify_translations.py -- coverage/sync audit of EN subtitles vs their JA source.
No LLM. The oracle for the translation re-run: classifies every <base>.en.srt against
<base>.ja.srt as PASS / DESYNC / LOSSY / SHORT-END / DEAD / MISSING, prints a table,
and writes <Asmr>\\_wiki\\translation_audit.json (per creator) for the dashboard.

Default source is the LIVE app-data mirror (paths.py's app-data split, 2026-07-03):
one ja.srt/en.srt pair per work under <DATA>\\derived\\<creator>\\<stem>\\ (or the legacy
same-folder sibling for un-migrated works), walked via paths.iter_works(). Pass
--hyp-subdir to instead audit a flat snapshot dir like _aw_benchmark for an ad hoc
engine comparison -- that folder is a frozen legacy benchmark, not the live pipeline
output, so it is opt-in only.

  python verify_translations.py --creators "Creator23 クリエイター23"          # live mirror
  python verify_translations.py --root "D:\\...\\Asmr"                      # all creators, live mirror
  python verify_translations.py --creators "..." --hyp-subdir _aw_benchmark  # frozen snapshot
"""
import os, re, json, glob, argparse, datetime
import paths

ROOT_DEFAULT = paths.ROOT
WIKI = paths.WIKI
TS = re.compile(r"(\d\d):(\d\d):(\d\d)[,.](\d+)\s*-->\s*(\d\d):(\d\d):(\d\d)[,.](\d+)")
PLACEHOLDER = "*…*"

# tolerances (seconds / ratios)
DESYNC_START = 35      # EN first cue may start at most this many s after JA's first
SHORT_END = 90         # EN last cue may end at most this many s before JA's
LOSSY_RATIO = 0.60     # EN cue count must be >= this * JA count
DEAD_RATIO = 0.12
# placeholder-ratio gates: a file can be 1844/1844 cues yet be all "*…*" (untranslated).
# Cue COUNT alone scored those PASS and dispatch_translate.pending() never re-queued them.
PLACEHOLDER_LOSSY = 0.15   # >15% of EN cues are placeholders -> LOSSY (real content hiding in a PASS)
PLACEHOLDER_DEAD = 0.90    # >90% placeholders -> effectively untranslated


def cues(p):
    """[(start_sec, end_sec, text)] for an srt."""
    out = []
    try:
        raw = open(p, encoding="utf-8", errors="ignore").read()
    except Exception:
        return out
    for b in re.split(r"\n\s*\n", raw.strip()):
        m = TS.search(b)
        if not m:
            continue
        g = [int(x) for x in m.groups()]
        s = g[0]*3600 + g[1]*60 + g[2] + g[3]/1000.0
        e = g[4]*3600 + g[5]*60 + g[6] + g[7]/1000.0
        txt = b[m.end():].strip()
        out.append((s, e, txt))
    return out


def hhmm(sec):
    sec = int(sec)
    return f"{sec//3600:02d}:{sec%3600//60:02d}:{sec%60:02d}"


def classify(ja, en):
    if not en:
        return "MISSING", ["no .en.srt"]
    jn, eN = len(ja), len(en)
    # placeholder ratio: "*…*" cues survive the never-drop pass but carry no translation.
    ph = sum(1 for _, _, t in en if t.replace("\n", "").strip() == PLACEHOLDER)
    pr = ph / eN if eN else 0.0
    if eN <= 2 or (jn and eN < DEAD_RATIO * jn) or pr > PLACEHOLDER_DEAD:
        note = f"{eN} EN cues vs {jn} JA"
        if pr > PLACEHOLDER_DEAD:
            note += f", {ph}/{eN} placeholder ({int(100*pr)}%)"
        return "DEAD", [note]
    flags = []
    status = "PASS"
    if en[0][0] - ja[0][0] > DESYNC_START:
        status = "DESYNC"; flags.append(f"EN starts {hhmm(en[0][0])} (JA {hhmm(ja[0][0])})")
    if jn and eN < LOSSY_RATIO * jn:
        if status == "PASS":
            status = "LOSSY"
        flags.append(f"{eN}/{jn} cues ({100*eN//jn}%)")
    if pr > PLACEHOLDER_LOSSY:
        if status == "PASS":
            status = "LOSSY"
        flags.append(f"{ph}/{eN} placeholder ({int(100*pr)}%)")
    if ja[-1][1] - en[-1][1] > SHORT_END:
        if status == "PASS":
            status = "SHORT-END"
        flags.append(f"EN ends {hhmm(en[-1][1])} (JA {hhmm(ja[-1][1])})")
    return status, flags or ["ok"]


def audit_dir(hdir):
    rows = []
    for ja_path in sorted(glob.glob(os.path.join(hdir, "*.ja.srt"))):
        bn = os.path.basename(ja_path)
        if any(tag in bn for tag in (".subbed.", ".rseg.", ".s1.", ".s2.", ".split.")):
            continue
        en_path = ja_path[:-7] + ".en.srt"
        ja = cues(ja_path)
        en = cues(en_path) if os.path.exists(en_path) else []
        if not ja:
            continue
        status, flags = classify(ja, en)
        ph = sum(1 for _, _, t in en if t.replace("\n", "").strip() == PLACEHOLDER)
        rows.append({"name": os.path.basename(ja_path)[:-7], "status": status,
                     "ja": len(ja), "en": len(en), "placeheld": ph, "flags": "; ".join(flags)})
    return rows


def audit_creator_live(creator):
    """Audit one creator against the LIVE app-data mirror: one ja.srt/en.srt pair per
    work subfolder under <DATA>\\derived\\<creator>\\<stem>\\ (paths.py's app-data split,
    2026-07-03), falling back to the legacy same-folder sibling for un-migrated works.
    Replaces the flat _aw_benchmark glob for day-to-day coverage checks -- _aw_benchmark
    is a frozen early anime-whisper benchmark snapshot, disconnected from later
    re-transcribes, so scoring against it silently misreports freshly redone work as DEAD.

    DLsite special-case: paths.iter_works() deliberately SKIPS DLsite (its shipped structure
    needs full-relpath keying, not creator+stem -- see paths.SKIP), so a plain
    `creator_of(audio) == "DLsite"` filter over iter_works() would silently return zero rows
    every time. Walk DLsite directly instead, same pattern as migrate_subs_to_mirror.py's
    _resolvable_counts(), so it isn't dropped from the live-mirror audit."""
    rows = []
    dla = os.path.join(paths.ROOT, "DLsite")
    if creator == "DLsite":
        audios = []
        if os.path.isdir(dla):
            for dp, _, fs in os.walk(dla):
                for f in fs:
                    if os.path.splitext(f)[1].lower() in paths.AUD and ".subbed." not in f:
                        audios.append(os.path.join(dp, f))
    else:
        audios = [a for a in paths.iter_works() if paths.creator_of(a) == creator]
    for audio in audios:
        # Tier-aware pair selection (2026-08-29): since the mirror migration the machine
        # pipeline's serving pair is rseg.ja/rseg.en -- most works have NO base en.srt at
        # all, so auditing <base>.en.srt alone classified the whole library MISSING. Audit
        # the pair that was derived together: the first COMPLETE machine pair wins (rseg,
        # then base); if no pair is complete, keep the best ja tier and report MISSING.
        # official./claude. tiers are creator-authored/hand-reviewed, not re-run material.
        ja_path = en_path = None
        for jk, ek in (("rseg.ja.srt", "rseg.en.srt"), ("ja.srt", "en.srt")):
            jp = paths.find_sub(audio, jk)
            if not jp:
                continue
            ep = paths.find_sub(audio, ek)
            if ja_path is None:
                ja_path, en_path = jp, ep
            if ep:
                ja_path, en_path = jp, ep
                break
        if not ja_path:
            continue
        ja = cues(ja_path)
        if not ja:
            continue
        en = cues(en_path) if en_path else []
        status, flags = classify(ja, en)
        ph = sum(1 for _, _, t in en if t.replace("\n", "").strip() == PLACEHOLDER)
        # DLsite stems repeat across products (e.g. "Track01") -- disambiguate with the relpath.
        name = os.path.relpath(audio, dla) if creator == "DLsite" else paths.stem_of(audio)
        rows.append({"name": name, "status": status,
                     "ja": len(ja), "en": len(en), "placeheld": ph, "flags": "; ".join(flags)})
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=ROOT_DEFAULT)
    ap.add_argument("--creators", default="")
    ap.add_argument("--hyp-subdir", default="",
                     help="audit a flat legacy snapshot dir instead of the live mirror, "
                          "e.g. _aw_benchmark (ad hoc engine comparison only)")
    a = ap.parse_args()
    want = [c.strip() for c in a.creators.split(",") if c.strip()]
    creators = want or [d for d in os.listdir(a.root)
                        if os.path.isdir(os.path.join(a.root, d)) and not d.startswith(("_", "."))]
    audit = {}
    tally = {}
    for c in creators:
        if a.hyp_subdir:
            hdir = os.path.join(a.root, c, a.hyp_subdir)
            if not os.path.isdir(hdir):
                continue
            rows = audit_dir(hdir)
        else:
            rows = audit_creator_live(c)
        if not rows:
            continue
        audit[c] = rows
        print(f"\n=== {c} ===")
        for r in rows:
            mark = "OK " if r["status"] == "PASS" else ">> "
            ph = f"  +{r['placeheld']}ph" if r["placeheld"] else ""
            print(f"  {mark}{r['status']:9} JA {r['ja']:3} EN {r['en']:3}{ph}  {r['name'][:40]:40} {r['flags']}")
            tally[r["status"]] = tally.get(r["status"], 0) + 1
    os.makedirs(WIKI, exist_ok=True)
    out = {"updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "tally": tally, "creators": audit}
    with open(os.path.join(WIKI, "translation_audit.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    total = sum(tally.values())
    bad = total - tally.get("PASS", 0)
    print(f"\nTALLY: {tally}  -> {bad}/{total} need redo")


if __name__ == "__main__":
    main()
