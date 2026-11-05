#!/usr/bin/env python3
r"""
official_pairs.py -- A3/H1.4: resolve OFFICIAL ground-truth scripts (台本) across the WHOLE archive,
including the root DLsite tree the canonical walker skips, and report whether enough scripted audio
exists to justify the ASR-alignment arc.

Two scopes, merged:
  1. Creator folders (paths.iter_works scope) -- reuses golden_set.resolve_script per audio file.
  2. DLsite/Audio/<circle>/<work>/ -- WORK-root-aware: scripts live at the work level (omake/,
     02.台本/, 購入者特典/...) while audio sits in variant subfolders (SEありmp3/ ...), so per-audio
     sibling resolution can't see them. A work's script can be a SET of txts (per-track 台本).

Outputs _data/official_pairs.json:
  pairs[]        {work, scope, audio_files, hours, scripts[], script_chars, confidence, resolved_how,
                  acoustic_class}
  quarantined[]  {work, reason, ...}  -- rejected/suspect resolutions, ON DISK for the curation session
  pool_report    raw scripted hours (confident only), class spread, works count,
                  escalation flag if < 25h (rescope the ASR-LoRA arc per the roadmap)

Read-only except the one JSON. No GPU.

  python official_pairs.py            # full run
  python official_pairs.py --selftest
"""
import os, sys, re, json, glob, time, argparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths
from golden_set import resolve_script, _ref_len, acoustic_class, _load_acoustic_sig

OUT = os.path.join(paths.DATA, "official_pairs.json")
DLSITE_AUDIO = os.path.join(paths.ROOT, "DLsite", "Audio")
AUD = paths.AUD
ESCALATE_HOURS = 25.0

# name hints: real scripts vs readme/credits (readmes are usage notes, NOT ground truth -> low conf)
SCRIPT_HINTS = ("台本", "シナリオ", "script", "テキスト", "text")
README_HINTS = ("readme", "read me", "はじめに", "最初にお読み", "注意")


def _classify_txt(name):
    low = name.lower()
    if any(h in low for h in README_HINTS):
        return "readme"
    if any(h in name or h in low for h in SCRIPT_HINTS):
        return "script"
    return "other"


def _audio_index():
    """durationSec + rmsDb + stereoWidthDb per relpath key, from the (now-repaired) audio index."""
    try:
        return json.load(open(os.path.join(paths.WIKI, "audio_index.json"), encoding="utf-8"))
    except Exception:
        return {}


def _work_acoustic(ai, audio_files, root):
    """Mean rmsDb / max width over a work's files that appear in the audio index; class from that."""
    rms, wid, dur = [], [], 0.0
    for f in audio_files:
        key = os.path.relpath(f, root)
        v = ai.get(key) or ai.get(key.replace("/", os.sep)) or {}
        if v.get("rmsDb") is not None:
            rms.append(v["rmsDb"])
        if v.get("stereoWidthDb") is not None:
            wid.append(v["stereoWidthDb"])
        dur += v.get("durationSec") or 0.0
    sig = {}
    if rms:
        sig["rmsDb"] = sum(rms) / len(rms)
    if wid:
        w = max(wid)
        sig["binauralWidth"] = max(0.0, min(1.0, (w + 20.0) / 20.0))
    cls = acoustic_class("_", {"_": sig}) if sig else "unknown"
    return cls, dur / 3600.0


def dlsite_works():
    """Yield (work_dir, [audio_files]) for every DLsite/Audio/<circle>/<work> holding audio."""
    if not os.path.isdir(DLSITE_AUDIO):
        return
    for circle in sorted(os.listdir(DLSITE_AUDIO)):
        cdir = os.path.join(DLSITE_AUDIO, circle)
        if not os.path.isdir(cdir):
            continue
        for work in sorted(os.listdir(cdir)):
            wdir = os.path.join(cdir, work)
            if not os.path.isdir(wdir):
                continue
            auds = [f for f in glob.glob(os.path.join(wdir, "**", "*"), recursive=True)
                    if os.path.splitext(f)[1].lower() in AUD]
            if auds:
                yield wdir, auds


def resolve_work_scripts(wdir):
    """All script-candidate txts under a WORK dir (recursive), split script/readme/other."""
    txts = [f for f in glob.glob(os.path.join(wdir, "**", "*.txt"), recursive=True)]
    scripts = [f for f in txts if _classify_txt(os.path.basename(f)) == "script"
               or _classify_txt(os.path.basename(os.path.dirname(f))) == "script"]
    readmes = [f for f in txts if f not in scripts and _classify_txt(os.path.basename(f)) == "readme"]
    return scripts, readmes


def build(log=print, root=None):
    root = root or paths.ROOT
    ai = _audio_index()
    sig = _load_acoustic_sig()
    pairs, quarantined = [], []

    # -- scope 1: DLsite tree (work-root-aware) --
    n_dl = 0
    for wdir, auds in dlsite_works():
        n_dl += 1
        rel = os.path.relpath(wdir, root)
        scripts, readmes = resolve_work_scripts(wdir)
        cls, hours = _work_acoustic(ai, auds, root)
        if scripts:
            chars = sum(_ref_len(s) for s in scripts)
            # sanity: a real 台本 for hours of audio can't be tiny. JA speech ≈ 4-9 chars/sec.
            cps = chars / max(1.0, hours * 3600.0)
            if chars < 300 or cps < 0.3:
                quarantined.append({"work": rel, "scope": "dlsite", "reason":
                                    f"script too small for audio ({chars} chars over {hours:.1f}h, "
                                    f"{cps:.2f} chars/sec) -- likely credits/partial, not the 台本",
                                    "scripts": [os.path.relpath(s, root) for s in scripts]})
                continue
            pairs.append({"work": rel, "scope": "dlsite",
                          "audio_files": len(auds), "hours": round(hours, 2),
                          "scripts": [os.path.relpath(s, root) for s in scripts],
                          "script_chars": chars,
                          "confidence": "high", "resolved_how": "work-root script set",
                          "acoustic_class": cls})
        elif readmes:
            quarantined.append({"work": rel, "scope": "dlsite", "reason":
                                "only readme-type txt found (credits/usage, not a script)",
                                "scripts": [os.path.relpath(r, root) for r in readmes]})

    # -- scope 2: creator folders (per-audio, reuse golden resolver) --
    n_cr = 0
    seen_creator_pairs = set()
    for audio in paths.iter_works():
        sp, how = resolve_script(audio)
        if not sp:
            continue
        n_cr += 1
        creator = paths.creator_of(audio)
        keypair = (creator, sp)
        if keypair in seen_creator_pairs:            # multi-track works share one script
            continue
        seen_creator_pairs.add(keypair)
        key = os.path.relpath(audio, root)
        v = ai.get(key) or ai.get(key.replace("/", os.sep)) or {}
        hours = (v.get("durationSec") or 0.0) / 3600.0
        chars = _ref_len(sp)
        cls = acoustic_class(creator, sig)
        low = how == "largest"
        cps = chars / max(1.0, hours * 3600.0) if hours else None
        if low or (cps is not None and (chars < 300 or cps < 0.3)):
            quarantined.append({"work": paths.work_key(audio), "scope": "creator",
                                "reason": ("ambiguous largest-txt guess" if low else
                                           f"script too small for audio ({chars} chars, {cps:.2f} c/s)"),
                                "scripts": [os.path.relpath(sp, root)]})
            continue
        pairs.append({"work": paths.work_key(audio), "scope": "creator",
                      "audio_files": 1, "hours": round(hours, 2),
                      "scripts": [os.path.relpath(sp, root)], "script_chars": chars,
                      "confidence": "high" if how in ("sibling", "name-match") else "medium",
                      "resolved_how": how, "acoustic_class": cls})

    # -- pool report --
    from collections import Counter
    hours_total = sum(p["hours"] for p in pairs)
    by_class = Counter()
    for p in pairs:
        by_class[p["acoustic_class"]] += p["hours"]
    report = {"works_with_scripts": len(pairs), "quarantined": len(quarantined),
              "raw_scripted_hours": round(hours_total, 1),
              "hours_by_class": {k: round(v, 1) for k, v in by_class.most_common()},
              "dlsite_works_scanned": n_dl,
              "escalation": hours_total < ESCALATE_HOURS,
              "escalation_note": (f"< {ESCALATE_HOURS}h raw scripted audio -> rescope the ASR-LoRA "
                                  f"arc before the production alignment pass (roadmap H1.4)"
                                  if hours_total < ESCALATE_HOURS else "pool sufficient to proceed")}

    out = {"updated": time.strftime("%Y-%m-%d %H:%M"), "pool_report": report,
           "pairs": sorted(pairs, key=lambda p: -p["hours"]),
           "quarantined": quarantined}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    log(f"=== official pairs: {len(pairs)} scripted works ({hours_total:.1f}h), "
        f"{len(quarantined)} quarantined -> {OUT} ===")
    log(f"  by class: {report['hours_by_class']}")
    log(f"  {'!! ESCALATION: ' + report['escalation_note'] if report['escalation'] else report['escalation_note']}")
    return out


def selftest():
    import tempfile, shutil
    d = tempfile.mkdtemp(prefix="offpairs_")
    try:
        # fake a DLsite work: scripts at work level, audio in a variant subfolder
        w = os.path.join(d, "DLsite", "Audio", "CircleX", "WorkOne")
        os.makedirs(os.path.join(w, "02.台本"))
        os.makedirs(os.path.join(w, "SEありmp3"))
        open(os.path.join(w, "02.台本", "1.txt"), "w", encoding="utf-8").write("本文" * 400)
        open(os.path.join(w, "02.台本", "2.txt"), "w", encoding="utf-8").write("続き" * 400)
        open(os.path.join(w, "SEありmp3", "track1.mp3"), "w").close()
        # a readme-only work -> quarantined
        w2 = os.path.join(d, "DLsite", "Audio", "CircleX", "WorkTwo")
        os.makedirs(w2)
        open(os.path.join(w2, "readme.txt"), "w", encoding="utf-8").write("thanks for buying")
        open(os.path.join(w2, "a.mp3"), "w").close()
        # a tiny-script work -> quarantined (too small)
        w3 = os.path.join(d, "DLsite", "Audio", "CircleY", "WorkThree")
        os.makedirs(os.path.join(w3, "omake"))
        open(os.path.join(w3, "omake", "テキスト.txt"), "w", encoding="utf-8").write("短い")
        open(os.path.join(w3, "b.mp3"), "w").close()

        g = globals()
        old_dl, old_out = g["DLSITE_AUDIO"], g["OUT"]
        g["DLSITE_AUDIO"] = os.path.join(d, "DLsite", "Audio")
        g["OUT"] = os.path.join(d, "official_pairs.json")
        old_iter = paths.iter_works
        paths.iter_works = lambda root=None: iter(())          # isolate: no creator scope in test
        try:
            out = build(log=lambda *_: None, root=d)
        finally:
            g["DLSITE_AUDIO"], g["OUT"] = old_dl, old_out
            paths.iter_works = old_iter

        ok = len(out["pairs"]) == 1
        ok &= out["pairs"][0]["scripts"] and len(out["pairs"][0]["scripts"]) == 2   # the 台本 SET
        ok &= out["pairs"][0]["resolved_how"] == "work-root script set"
        reasons = " | ".join(q["reason"] for q in out["quarantined"])
        ok &= len(out["quarantined"]) == 2 and "readme" in reasons and "too small" in reasons
        ok &= out["pool_report"]["escalation"] is True          # tiny fake pool -> escalates
        print(f"selftest: pairs={len(out['pairs'])} (script set of "
              f"{len(out['pairs'][0]['scripts']) if out['pairs'] else 0}), "
              f"quarantined={len(out['quarantined'])}, escalation={out['pool_report']['escalation']}  "
              f"{'PASS' if ok else 'FAIL'}")
        return 0 if ok else 1
    finally:
        shutil.rmtree(d, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        raise SystemExit(selftest())
    build()


if __name__ == "__main__":
    main()
