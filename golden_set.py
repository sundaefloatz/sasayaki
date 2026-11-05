#!/usr/bin/env python3
r"""
golden_set.py -- resolve ground-truth scripts (台本) and build the calibration golden set.

grade_transcripts.py originally demanded a same-name .txt sibling next to the audio, which a
library walk finds for only ~7 works -- so CER-vs-ground-truth (the anchor the whole measure->
tune->re-measure loop needs) barely exists. But dozens of DLsite works ship their 台本 / read-me /
テキスト under subfolders (omake/, おまけ/, 02.台本/, 台本/, Read me/, 購入者特典/, ...) with different
filenames. This module:

  resolve_script(audio) -> (path, how) | (None, None)
        find the best ground-truth text for one work: same-name sibling first, then a script-y
        .txt in the work dir, then the known script subfolders.
  build_golden(root)    -> write a CANDIDATE _data/golden.json (curated=false) for human review:
        every resolvable work, classified by acoustic class, spanning the failure modes that drive
        different ASR errors (breathy-whisper, quiet, normal, loud, wide-binaural, chinese-va).

Nothing here needs a GPU or network. The written golden.json is a proposal to prune, not a final set.

  python golden_set.py --root "D:\Resources\Media\Music\Asmr"     # build candidate golden.json
  python golden_set.py --resolve "<audio file>"                   # test resolution on one work
  python golden_set.py --selftest
"""
import os, re, json, argparse

import sys as _sys
_sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from paths import ROOT, DATA, iter_works, creator_of, stem_of, find_sub

# folder names (case-insensitive substring) that hold bundled scripts / readmes
SCRIPT_DIR_HINTS = ("台本", "script", "テキスト", "text", "read me", "readme",
                    "おまけ", "omake", "購入者特典", "特典", "manuscript")
# filename hints for a script .txt sitting loose in the work dir
SCRIPT_NAME_HINTS = ("台本", "script", "テキスト", "text", "readme", "read me", "manuscript")


def _txts_in(d):
    try:
        return [os.path.join(d, f) for f in os.listdir(d) if f.lower().endswith(".txt")]
    except Exception:
        return []


def _ref_len(p):
    """whitespace-stripped char length of a script file."""
    try:
        return len("".join(open(p, encoding="utf-8", errors="ignore").read().split()))
    except Exception:
        return 0


def _srt_body_len(p):
    """char length of subtitle text lines (skip indices + timecodes)."""
    n = 0
    try:
        for ln in open(p, encoding="utf-8", errors="ignore"):
            s = ln.strip()
            if s and "-->" not in s and not s.isdigit():
                n += len(s)
    except Exception:
        pass
    return n


def resolve_script(audio):
    """Return (script_path, how) or (None, None). `how` in {sibling, name-match, script-dir, largest}."""
    ad = os.path.dirname(audio)
    base = stem_of(audio)

    # 1. same-name sibling (the original, strictest signal)
    sib = os.path.join(ad, base + ".txt")
    if os.path.exists(sib):
        return sib, "sibling"

    cand = []
    # 2. a script-y .txt loose in the work dir
    for f in _txts_in(ad):
        if any(h in os.path.basename(f).lower() for h in SCRIPT_NAME_HINTS):
            cand.append((f, "name-match"))
    # 3. .txt inside a known script subfolder (one level down)
    try:
        for name in sorted(os.listdir(ad)):
            sub = os.path.join(ad, name)
            if os.path.isdir(sub) and any(h in name.lower() for h in SCRIPT_DIR_HINTS):
                for f in _txts_in(sub):
                    cand.append((f, "script-dir"))
    except Exception:
        pass

    if not cand:
        return None, None
    # exactly one candidate script -> confident
    if len(cand) == 1:
        return cand[0][0], cand[0][1]
    # prefer a candidate whose filename shares a prefix with the work stem -> confident
    key = base[:8]
    if key:
        for f, how in cand:
            if key in os.path.basename(f):
                return f, "name-match"
    # ambiguous (several scripts, none name-matches): largest is a GUESS -> low confidence
    cand.sort(key=lambda fh: os.path.getsize(fh[0]) if os.path.exists(fh[0]) else 0, reverse=True)
    return cand[0][0], "largest"


# --- acoustic classification (drives failure-mode coverage in the golden set) ---

def _load_acoustic_sig():
    """{creator: acoustic_sig} from creator_index.json, if present."""
    p = os.path.join(DATA, "creator_index.json")
    sig = {}
    try:
        d = json.load(open(p, encoding="utf-8"))
        for c in d.get("creators", []):
            if c.get("acoustic_sig"):
                sig[c.get("id") or c.get("creator")] = c["acoustic_sig"]
    except Exception:
        pass
    return sig


_ZH_HINT = re.compile(r"[一-鿿]")


def acoustic_class(creator, sig):
    """Coarse class from the creator's acoustic signature; classes chosen to span ASR failure modes."""
    ac = sig.get(creator) or {}
    rms = ac.get("rmsDb")
    bw = ac.get("binauralWidth")
    if bw is not None and bw > 0.6:
        base = "wide-binaural"
    elif rms is None:
        base = "unknown"
    elif rms < -30:
        base = "breathy-whisper"
    elif rms < -26:
        base = "quiet"
    elif rms > -18:
        base = "loud"
    else:
        base = "normal"
    return base


def build_golden(root=None, out_path=None, log=print):
    """Resolve scripts across the library and write a candidate golden.json for curation."""
    root = root or ROOT
    sig = _load_acoustic_sig()
    works = []
    by_class = {}
    for audio in iter_works(root):
        sp, how = resolve_script(audio)
        if not sp:
            continue
        creator = creator_of(audio)
        cls = acoustic_class(creator, sig)
        hyp_p = find_sub(audio, "ja.srt")
        # length sanity: a real 台本 is comparable in length to the transcript. A tiny .txt next to
        # a 30-min transcript is a readme/description, not the script -> untrustworthy CER anchor.
        ratio = None
        if hyp_p:
            hyp_len = _srt_body_len(hyp_p)
            if hyp_len:
                ratio = round(_ref_len(sp) / hyp_len, 2)
        low = (how == "largest") or (ratio is not None and (ratio < 0.3 or ratio > 3.0))
        entry = {
            "work": f"{creator}/{stem_of(audio)}",
            "creator": creator,
            "audio": os.path.relpath(audio, root),
            "resolved_script_path": os.path.relpath(sp, root),
            "resolved_how": how,
            "ref_hyp_len_ratio": ratio,
            "low_confidence": low,   # ambiguous guess or length-mismatched -> verify before trusting
            "acoustic_class": cls,
            "has_ja_sub": bool(hyp_p),
            "has_en_sub": bool(find_sub(audio, "en.srt")),
        }
        works.append(entry)
        by_class[cls] = by_class.get(cls, 0) + 1

    n_low = sum(1 for w in works if w["low_confidence"])

    out = {
        "note": "CANDIDATE calibration golden set -- resolved automatically, PRUNE to ~30-50 works "
                "spanning the classes below. low_confidence=true means the 台本 was an ambiguous "
                "'largest .txt' guess -- VERIFY those before trusting. has_ja/en_sub are existence "
                "checks, not official-provenance.",
        "curated": False,
        "root": root,
        "by_class": dict(sorted(by_class.items(), key=lambda kv: -kv[1])),
        "count": len(works),
        "confident": len(works) - n_low,
        "low_confidence": n_low,
        "works": sorted(works, key=lambda w: (w["low_confidence"], w["acoustic_class"], w["work"])),
    }
    out_path = out_path or os.path.join(DATA, "golden.json")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    json.dump(out, open(out_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    log(f"golden set: {len(works)} resolvable works ({len(works)-n_low} confident, {n_low} low-confidence)  "
        f"by class {out['by_class']}")
    log(f"  wrote {out_path}  (curated=false -- review + prune)")
    return out


def selftest():
    import tempfile, shutil
    d = tempfile.mkdtemp(prefix="golden_")
    try:
        work = os.path.join(d, "CreatorX", "Work One")
        os.makedirs(os.path.join(work, "02.台本"))
        os.makedirs(os.path.join(work, "omake"))
        audio = os.path.join(work, "track01.mp3")
        open(audio, "w").close()
        # a 台本 in the script subfolder, plus a tiny readme in omake (should prefer the larger 台本)
        open(os.path.join(work, "02.台本", "daihon.txt"), "w", encoding="utf-8").write("本文" * 200)
        open(os.path.join(work, "omake", "readme.txt"), "w", encoding="utf-8").write("thanks")
        sp, how = resolve_script(audio)
        ok = sp is not None and "台本" in sp and how in ("script-dir", "largest", "name-match")
        # sibling wins when present
        open(os.path.join(work, "track01.txt"), "w", encoding="utf-8").write("sibling")
        sp2, how2 = resolve_script(audio)
        ok &= how2 == "sibling"
        # no script at all -> None
        alone = os.path.join(d, "CreatorY", "Bare")
        os.makedirs(alone)
        a2 = os.path.join(alone, "x.mp3"); open(a2, "w").close()
        sp3, _ = resolve_script(a2)
        ok &= sp3 is None
        print(f"selftest: subfolder={os.path.basename(sp) if sp else None} sibling_wins={how2=='sibling'} "
              f"bare_none={sp3 is None}  {'PASS' if ok else 'FAIL'}")
        return 0 if ok else 1
    finally:
        shutil.rmtree(d, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=ROOT)
    ap.add_argument("--resolve", default="", help="print the resolved script for one audio file")
    ap.add_argument("--out", default="", help="output path (default _data/golden.json)")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        raise SystemExit(selftest())
    if a.resolve:
        sp, how = resolve_script(a.resolve)
        print(f"{how or 'none'}: {sp}")
        return
    build_golden(a.root, a.out or None)


if __name__ == "__main__":
    main()
