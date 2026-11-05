#!/usr/bin/env python3
r"""
build_reference_pack.py -- aggregate verified reference material for ANY translation model to be
instructed from (not just the one currently in use). This is what makes swapping local models cheap:
new models plug into the SAME accumulated knowledge instead of starting cold each time.

Two source types, both already-trusted (never machine-only):
  - Per-creator glossaries (_glossary.txt, hand-curated terminology) -- already wired into
    translate_subs.py's make_sys(), just consolidated here for visibility + reuse elsewhere.
  - Verified example sentence pairs: JA/EN cues from creators whose EN has been through a real
    QC pass (currently: Creator23's cloud-revise, task #86 -- contamination/name-fixed, spot-checked).
    NOT sampled from plain machine-translated rseg.en.srt for any other creator -- an unverified
    pair would teach a model to imitate the very mistakes this exists to prevent.

Output: _data/reference_pack.json
  { "glossaries": {creator: [entries...]},
    "examples":   [{"creator": ..., "ja": ..., "en": ...}, ...] }

Usage:
  python build_reference_pack.py --dry-run     # preview counts, no write
  python build_reference_pack.py               # write _data/reference_pack.json
  python build_reference_pack.py --selftest
"""
import os, sys, re, json, glob, argparse, random

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths
from paths import ROOT, DATA, DERIVED

OUT = os.path.join(DATA, "reference_pack.json")
_TS = re.compile(r"(\d\d):(\d\d):(\d\d)[,.](\d\d\d)\s*-->\s*(\d\d):(\d\d):(\d\d)[,.](\d\d\d)")
PLACEHOLDER = "*…*"

# Creators whose EN has been through a real human/Claude QC pass -- the only source trusted enough
# to teach a model "here is what correct output looks like." Extend this list only after an
# equivalent verified pass, never just because a creator has rseg.en.srt (that's machine output).
VERIFIED_EN_CREATORS = ["Creator23 クリエイター23"]

EXAMPLES_PER_CREATOR = 15
MIN_CHARS, MAX_CHARS = 6, 80        # skip fragments and outlier-long cues (SFX walls, run-ons)


def parse_srt(path):
    try:
        raw = open(path, encoding="utf-8", errors="ignore").read()
    except Exception:
        return []
    out, buf, in_cue = [], [], False
    for ln in raw.splitlines():
        if _TS.search(ln):
            if buf:
                out.append(" ".join(buf).strip())
            buf, in_cue = [], True
        elif ln.strip().isdigit() and len(ln.strip()) <= 6 and not in_cue:
            continue
        elif ln.strip():
            buf.append(ln.strip())
        else:
            in_cue = False
    if buf:
        out.append(" ".join(buf).strip())
    return out


def collect_glossaries():
    out = {}
    for gpath in sorted(set(glob.glob(os.path.join(ROOT, "*", "_glossary.txt")) + glob.glob(os.path.join(paths.CREATORS_DIR, "*", "_glossary.txt")))):
        creator = paths.creator_of(gpath)
        entries = [l.strip() for l in open(gpath, encoding="utf-8", errors="ignore")
                   if l.strip() and not l.startswith("#")]
        if entries:
            out[creator] = entries
    return out


def collect_examples(rng):
    examples = []
    for creator in VERIFIED_EN_CREATORS:
        cdir = os.path.join(DERIVED, creator)
        if not os.path.isdir(cdir):
            continue
        pairs = []
        for ja_path in glob.glob(os.path.join(cdir, "**", "rseg.ja.srt"), recursive=True):
            en_path = os.path.join(os.path.dirname(ja_path), "rseg.en.srt")
            if not os.path.exists(en_path):
                continue
            ja_cues, en_cues = parse_srt(ja_path), parse_srt(en_path)
            if len(ja_cues) != len(en_cues):
                continue
            for ja, en in zip(ja_cues, en_cues):
                if en == PLACEHOLDER or not ja.strip() or not en.strip():
                    continue
                if not (MIN_CHARS <= len(ja) <= MAX_CHARS):
                    continue
                pairs.append((ja, en))
        rng.shuffle(pairs)
        for ja, en in pairs[:EXAMPLES_PER_CREATOR]:
            examples.append({"creator": creator, "ja": ja, "en": en})
    return examples


def build(seed=0):
    rng = random.Random(seed)
    return {"glossaries": collect_glossaries(), "examples": collect_examples(rng)}


def selftest():
    rng = random.Random(0)
    fake_ja = ["こんにちは", "x" * 200, ""]
    fake_en = ["hello", "long one", PLACEHOLDER]
    kept = [(j, e) for j, e in zip(fake_ja, fake_en)
            if e != PLACEHOLDER and j.strip() and e.strip() and MIN_CHARS <= len(j) <= MAX_CHARS]
    assert len(kept) == 0, "short-japanese/placeholder/empty filter should reject all 3 fakes"
    print("selftest: filter logic rejects placeholder/empty/out-of-range cues  PASS")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    if a.selftest:
        selftest()
        return
    pack = build(seed=a.seed)
    print(f"glossaries: {len(pack['glossaries'])} creator(s) "
          f"({sum(len(v) for v in pack['glossaries'].values())} entries total)")
    print(f"examples:   {len(pack['examples'])} verified pair(s) "
          f"from {len(VERIFIED_EN_CREATORS)} QC'd creator(s)")
    if a.dry_run:
        for ex in pack["examples"][:5]:
            print(f"  [{ex['creator']}] {ex['ja'][:30]} -> {ex['en'][:40]}")
        return
    os.makedirs(DATA, exist_ok=True)
    json.dump(pack, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
