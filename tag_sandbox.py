#!/usr/bin/env python3
"""
tag_sandbox.py -- tag the SANDBOX library (yt_ingest audition works) from their TITLES using the
existing trilingual tag vocabulary. Community/YouTube works carry no DLsite genres and no AI note
tags, but their titles are dense with trigger/genre keywords in EN + JA + ZH (ear cleaning / 耳かき /
囁き / タッピング / KU100 / massage / whisper ...). This matches those surface forms against
tags_i18n.json's canonical map and writes _data/sandbox_tags.json { id: [canonical tags] }, which
Get-SandboxLibrary reads to populate each row's `tags`.

No new taxonomy: every emitted tag is an existing canonical tag, so it shares the library's tag bar,
translations (txTag) and two-tier styling. Designed to also consume DESCRIPTIONS when the ci-en /
fanbox / twitcasting sources land in the sandbox (pass their text via the sidecar loader below).

  python tag_sandbox.py            # scan yt_ingest, write _data/sandbox_tags.json
  python tag_sandbox.py --dry      # print a sample, write nothing
"""
import os, re, json, sys, argparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

ROOT = paths.ROOT
WIKI = paths.WIKI
DATA = paths.DATA
# every _data/<site>_ingest staging dir (matches Get-SandboxLibrary's multi-site scan), so ci-en /
# twitcasting / openrec / fanbox audition works get title-tagged too, not just YouTube.
INGEST_LEAVES = ("yt_ingest", "cien_ingest", "twitcasting_ingest", "openrec_ingest",
                 "fanbox_ingest", "mellowfan_ingest")
OUT = os.path.join(DATA, "sandbox_tags.json")
AUDIO = (".m4a", ".mp3", ".wav", ".flac", ".opus", ".ogg", ".aac", ".mp4", ".mkv", ".webm")

# ultra-generic surface forms that appear in almost every title -- matched but never emitted (they
# don't discriminate). VTuber/binaural DO discriminate, so they stay.
STOP_CANON = {"asmr"}
# short latin surface forms too ambiguous to substring-match safely (would hit inside other words)
MIN_LATIN = 3


def norm(s):
    return re.sub(r"\s+", " ", (s or "").lower()).strip()


def is_cjk(s):
    return any("぀" <= c <= "ヿ" or "一" <= c <= "鿿" for c in s)


def build_matchers():
    """canonical tag -> list of (surface_form, is_cjk) to look for in a title. Surface forms = the
    canonical slug, its EN/JA/ZH labels, and every raw key that maps to it (tags_i18n.json.map)."""
    d = json.load(open(os.path.join(WIKI, "tags_i18n.json"), encoding="utf-8"))
    canon, cmap = d.get("canonical", {}), d.get("map", {})
    forms = {}   # canonical -> set of surface strings

    def add(canonical, surface):
        s = norm(surface)
        if not s:
            return
        if not is_cjk(s) and len(s) < MIN_LATIN:
            return
        forms.setdefault(canonical, set()).add(s)

    for slug, tr in canon.items():
        if slug in STOP_CANON:
            continue
        add(slug, slug)
        for k in ("en", "ja", "zh"):
            add(slug, tr.get(k, ""))
    for raw, slug in cmap.items():
        if slug in STOP_CANON or slug not in canon:
            continue
        add(slug, raw)

    # compile: CJK forms -> plain substring; latin forms -> word-boundary regex (avoid 'ear' in 'hearing')
    matchers = {}
    for canonical, surfaces in forms.items():
        cjk = [s for s in surfaces if is_cjk(s)]
        lat = sorted({s for s in surfaces if not is_cjk(s)}, key=len, reverse=True)
        rx = re.compile(r"(?<![a-z])(?:" + "|".join(re.escape(s) for s in lat) + r")(?![a-z])") if lat else None
        matchers[canonical] = (cjk, rx)
    return matchers


def tags_for(text, matchers):
    t = norm(text)
    hits = []
    for canonical, (cjk, rx) in matchers.items():
        if any(s in t for s in cjk) or (rx and rx.search(t)):
            hits.append(canonical)
    return hits


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()
    matchers = build_matchers()
    out = {}
    n_ch = n_work = n_tagged = 0
    for leaf in INGEST_LEAVES:
        ing = os.path.join(DATA, leaf)
        if not os.path.isdir(ing):
            continue
        for ch in sorted(os.listdir(ing)):
            cd = os.path.join(ing, ch)
            if not os.path.isdir(cd):
                continue
            n_ch += 1
            seen = set()
            for f in sorted(os.listdir(cd)):
                stem, ext = os.path.splitext(f)
                if ext.lower() not in AUDIO or stem in seen:
                    continue
                seen.add(stem)
                n_work += 1
                rel = "_data/" + leaf + "/" + ch + "/" + f
                tg = tags_for(stem, matchers)          # title == filename stem for the ingest work
                if tg:
                    out[rel] = tg
                    n_tagged += 1
    total_tags = sum(len(v) for v in out.values())
    print(f"{n_ch} channels · {n_work} works · {n_tagged} tagged "
          f"({total_tags} tag-assignments, {total_tags/max(n_tagged,1):.1f} avg)")
    if a.dry:
        for rel, tg in list(out.items())[:12]:
            print(f"  {os.path.basename(rel)[:60]:60} -> {tg}")
        return
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False)
    print("wrote", OUT)


if __name__ == "__main__":
    main()
