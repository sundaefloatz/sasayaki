#!/usr/bin/env python3
r"""
quality_scan.py -- per-work "how well did the scan go" grade for the whole library.

Four signals (the first three are instant + deterministic, the fourth is a sampled LLM spot-check):
  JA coverage  = last JA caption / true audio length   (did ASR capture the whole thing?)
  clean        = unique-line ratio                      (no hallucination loop?)
  EN coverage  = last EN caption / true audio length    (did the translation reach the end? -- NOT cue-count)
  EN accuracy  = LLM judge on ~6 aligned cue pairs       (is the English actually right?)  [--judge]

-> tiers:  pristine (green) / solid (blue) / review (yellow) / broken (red)   + a "sound-only" tag for
pure-SFX works (heartbeat/licking/water) that are *correctly* sparse and shouldn't be graded on cue count.

Also flags empty-sibling .srt files (0-cue duplicates that skew everything) for cleanup -- never deletes.

  python quality_scan.py                 # deterministic pass over the whole library -> _data/quality.json
  python quality_scan.py --judge         # + LLM accuracy spot-check (resumable; uses SASAYAKI_LLM / phi4)
  python quality_scan.py --summary       # print the tier breakdown from the last run
"""
import os, re, sys, json, glob, argparse, subprocess, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

ROOT = paths.ROOT
DATA = paths.DATA
OUT = os.path.join(DATA, "quality.json")
DURCACHE = os.path.join(DATA, "_durations.json")
RADAR = os.path.join(DATA, "radar.json")
SKIP = {"_data", "_wiki", "Sasayaki", "_secrets", "_remote", "covers", "models", "DLsite", "_font_backup"}
AUD = (".m4a", ".mp3", ".wav", ".flac", ".opus", ".ogg", ".mp4", ".mkv", ".webm")
LLM = os.environ.get("SASAYAKI_LLM", "http://127.0.0.1:11434/v1")
# Standardized on ONE pinned judge (see grade_translations.py): qwen2.5:32b, not phi4:latest, which
# over-flagged 112 well-covered works acc<5 (see _data/TRACK-C-TRIAGE.md). Canonical env is
# SASAYAKI_JUDGE_MODEL; SASAYAKI_JUDGE kept for backward compat.
JUDGE_MODEL = os.environ.get("SASAYAKI_JUDGE_MODEL", os.environ.get("SASAYAKI_JUDGE", "qwen2.5:32b"))
_TS = re.compile(r"(\d\d):(\d\d):(\d\d)[,.](\d\d\d)\s*-->\s*(\d\d):(\d\d):(\d\d)[,.](\d\d\d)")


def secs(h, m, s, ms):
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def parse(path):
    """-> (cues:[(t0,t1,text)], lastEnd)"""
    try:
        raw = open(path, encoding="utf-8", errors="ignore").read()
    except Exception:
        return [], 0.0
    out, t0, t1, buf = [], None, None, []
    for ln in raw.splitlines():
        m = _TS.search(ln)
        if m:
            if t0 is not None and buf:
                out.append((t0, t1, " ".join(buf).strip()))
            g = m.groups()
            t0, t1, buf = secs(*g[:4]), secs(*g[4:]), []
        elif ln.strip().isdigit() and len(ln.strip()) <= 6:
            continue
        elif ln.strip():
            buf.append(ln.strip())
    if t0 is not None and buf:
        out.append((t0, t1, " ".join(buf).strip()))
    last = out[-1][1] if out else 0.0
    return out, last


_DUR = {}


def duration(audio):
    """True audio length via ffprobe, cached (the srt span is NOT the audio length -> would be circular)."""
    if audio in _DUR:
        return _DUR[audio]
    d = 0.0
    try:
        o = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "csv=p=0", audio], capture_output=True, text=True, timeout=30).stdout.strip()
        d = float(o)
    except Exception:
        d = 0.0
    _DUR[audio] = d
    return d


def best_srt(paths):
    """Among same-base .srt files prefer the one with the most cues; return (path, cues, last, empties[])."""
    best = (None, [], 0.0)
    empties = []
    for p in paths:
        cues, last = parse(p)
        if len(cues) > len(best[1]):
            if best[0]:
                empties.append(best[0]) if not best[1] else None
            best = (p, cues, last)
        elif len(cues) == 0:
            empties.append(p)
    return best[0], best[1], best[2], empties


def discover(creator_dir):
    """base -> {audio, ja:[srt..], en:[srt..]} for every audio work under a creator (recursive).
    Audio via paths.iter_works() (mirror-aware root, replaces the old raw os.walk). Sub candidates
    are gathered from BOTH the app-data mirror and the legacy creator-folder sibling so a) works
    already migrated are still discovered (the old glob only ever saw the legacy location and went
    blind once a work's subs moved to the mirror) and b) the empty-duplicate-sibling cleanup flag
    still fires -- now it can also catch a stale/empty legacy leftover sitting next to a good
    mirror copy, which is an even more relevant signal post-migration."""
    works = {}
    for audio in paths.iter_works(creator_dir):
        b = paths.stem_of(audio)
        w = works.setdefault(b, {})
        w["audio"] = audio
        for lang in ("ja", "en"):
            cands = []
            if lang == "en":
                # Tier-aware EN (2026-08-29): the machine pipeline's serving EN is
                # rseg.en.srt since the mirror migration -- most works have no base
                # en.srt, which made every work read as "no EN" -> review. Resolve the
                # served tier (official > claude > rseg > plain) like the player does.
                # JA stays the RAW machine ja.srt: the clean/coverage metrics grade the
                # ASR itself and are calibrated on it (rseg's SFX splitting skews the
                # unique-line ratio).
                tp = paths.resolve_tier(audio, "en")
                if tp:
                    cands.append(tp)
            mp = paths.art(audio, f"{lang}.srt")
            if os.path.exists(mp) and mp not in cands:
                cands.append(mp)
            lp = paths.legacy_sibling(audio, f"{lang}.srt")
            if os.path.exists(lp) and lp not in cands:
                cands.append(lp)
            if cands:
                w[lang] = cands
    return works


def tier(jc, clean, ec, has_en, sound, ja_cues, acc):
    if jc is None or jc < 0.5:
        return "broken"
    if clean is not None and clean < 0.35 and ja_cues >= 8:
        return "broken"
    if not has_en:
        return "review"
    en_target = 0.90 if sound else 0.95           # sound works can taper; still want EN reaching most of it
    pristine = jc >= 0.97 and (clean is None or clean >= 0.90) and ec >= en_target
    # The accuracy judge is ADVISORY, not authoritative. A single weak-judge score (the overnight pass used
    # phi4, which over-flagged 112 well-covered works acc<5 -- see _data/TRACK-C-TRIAGE.md) must never
    # override solid deterministic coverage. Only let a very low acc force review when CORROBORATED by a
    # coverage/clean weakness; otherwise it's judge noise and the deterministic signals stand.
    acc_bad = acc is not None and acc < 4 and (
        (clean is not None and clean < 0.6) or jc < 0.90 or ec < 0.90)
    if acc_bad:
        return "review"
    if pristine:
        return "pristine"
    if jc >= 0.90 and ec >= 0.85:
        return "solid"
    if jc < 0.75 or ec < 0.75:
        return "review"
    return "solid"


def judge(pairs):
    """LLM accuracy 0-10 on aligned JA/EN cue pairs. Returns (score|None)."""
    body = ("Rate the OVERALL accuracy of these Japanese->English ASMR subtitle translations on a 0-10 scale "
            "(10 = faithful & natural, 0 = wrong/garbage). SFX like *soft breath* are fine. "
            "Reply with ONLY the number.\n\n" +
            "\n".join(f"JA: {j}\nEN: {e}\n" for j, e in pairs))
    req = urllib.request.Request(LLM + "/chat/completions",
                                 json.dumps({"model": JUDGE_MODEL, "temperature": 0,
                                             "messages": [{"role": "user", "content": body}]}).encode(),
                                 {"Content-Type": "application/json"})
    try:
        r = json.loads(urllib.request.urlopen(req, timeout=120).read())
        txt = r["choices"][0]["message"]["content"]
        m = re.search(r"\d+(?:\.\d+)?", txt)
        return max(0.0, min(10.0, float(m.group()))) if m else None
    except Exception:
        return None


def load_radar():
    try:
        return json.load(open(RADAR, encoding="utf-8"))["works"]
    except Exception:
        return {}


def build(do_judge=False, limit=0):
    global _DUR
    if os.path.exists(DURCACHE):
        _DUR = json.load(open(DURCACHE, encoding="utf-8"))
    radar = load_radar()
    prev = json.load(open(OUT, encoding="utf-8")) if os.path.exists(OUT) else {"works": {}}
    pworks = prev.get("works", {})
    creators = sorted(d for d in os.listdir(ROOT)
                      if os.path.isdir(os.path.join(ROOT, d)) and d not in SKIP and not d.startswith("."))
    works, empties = {}, []
    n = 0
    for cr in creators:
        for base, w in discover(os.path.join(ROOT, cr)).items():
            if "audio" not in w or "ja" not in w:
                continue
            jp, jcues, jlast, je = best_srt(w["ja"]); empties += je
            ep, ecues, elast, ee = best_srt(w.get("en", [])); empties += ee
            dur = duration(w["audio"]) or jlast
            if dur < 30:
                continue
            jc = round(jlast / dur, 3) if dur else None
            ec = round(elast / dur, 3) if (ep and dur) else None
            clean = round(len(set(c[2] for c in jcues)) / max(len(jcues), 1), 3)
            key = f"{cr}/{base}"
            rd = radar.get(key, {})
            dlg = rd.get("axes", {}).get("dialogue")
            jcpm = len(jcues) / (dur / 60) if dur else 0
            sound = (dlg is not None and dlg < 22) or (dlg is None and jcpm < 1.5)
            acc = pworks.get(key, {}).get("acc")               # resume: keep prior accuracy
            if do_judge and acc is None and ep and jcues and ecues:
                pairs = []
                step = max(1, len(jcues) // 6)
                for i in range(0, len(jcues), step):
                    jt = jcues[i][2]
                    et = min(ecues, key=lambda c: abs(c[0] - jcues[i][0]))[2] if ecues else ""
                    if jt and et:
                        pairs.append((jt[:120], et[:120]))
                    if len(pairs) >= 6:
                        break
                acc = judge(pairs) if pairs else None
            works[key] = {"creator": cr, "base": base, "tier": tier(jc, clean, ec, bool(ep), sound, len(jcues), acc),
                          "ja_cov": jc, "en_cov": ec, "clean": clean, "ja_cues": len(jcues),
                          "en_cues": len(ecues), "sound_only": bool(sound), "acc": acc, "dur_min": round(dur / 60, 1)}
            n += 1
            if n % 25 == 0:
                json.dump(_DUR, open(DURCACHE, "w"))
                if do_judge:                                   # crash-safe incremental write so an interrupted
                    merged = dict(pworks); merged.update(works)  # overnight run keeps every grade so far
                    json.dump({"updated": __import__("time").strftime("%Y-%m-%dT%H:%M:%S"),
                               "n": len(merged), "works": merged}, open(OUT, "w", encoding="utf-8"), ensure_ascii=False)
                    print(f"  judged {n} (acc so far: {sum(1 for w in works.values() if w.get('acc') is not None)})", flush=True)
    json.dump(_DUR, open(DURCACHE, "w"))
    emp = sorted(set(p for p in empties if p and os.path.getsize(p) < 80))
    rep = {"updated": __import__("time").strftime("%Y-%m-%dT%H:%M:%S"), "n": len(works),
           "empty_srt_siblings": emp, "works": works}
    json.dump(rep, open(OUT, "w", encoding="utf-8"), ensure_ascii=False)
    summarize(rep)
    if emp:
        print(f"\n  {len(emp)} empty-sibling .srt flagged for cleanup (not deleted) -> quality.json")


def summarize(rep=None):
    rep = rep or json.load(open(OUT, encoding="utf-8"))
    W = rep["works"]
    from collections import Counter
    t = Counter(w["tier"] for w in W.values())
    snd = sum(1 for w in W.values() if w["sound_only"])
    jud = sum(1 for w in W.values() if w.get("acc") is not None)
    icon = {"pristine": "[green ] pristine", "solid": "[blue  ] solid", "review": "[yellow] review", "broken": "[red   ] broken"}
    print(f"\n=== quality scan: {len(W)} works ({rep.get('updated','')}) ===")
    for k in ("pristine", "solid", "review", "broken"):
        print(f"  {icon[k]:22s} {t.get(k,0):>4}  ({round(100*t.get(k,0)/max(len(W),1))}%)")
    print(f"  sound-only tagged: {snd}   ·   accuracy-judged: {jud}/{len(W)}")
    rev = [f"{w['creator'][:14]}/{w['base'][:34]} (jc{w['ja_cov']} ec{w['en_cov']})"
           for w in W.values() if w["tier"] in ("review", "broken")]
    if rev:
        print("  needs attention:")
        for r in rev[:14]:
            print("   -", r)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--judge", action="store_true")
    ap.add_argument("--summary", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    if a.summary:
        summarize()
    else:
        build(do_judge=a.judge, limit=a.limit)


if __name__ == "__main__":
    main()
