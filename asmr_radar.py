#!/usr/bin/env python3
r"""
asmr_radar.py -- an SDVX-style hexagon RADAR for every ASMR work. Six axes scored 0-100 from what the
pipeline already understood about the stream: its transcript, its onomatopoeia (sounds), and its
dialogue. A pure sleep-trigger stream, a chatty roleplay, and an intense intimate session each draw a
different shape -- a glanceable fingerprint of the work's character.

Axes (ASMR analogues of SDVX NOTES/PEAK/TSUMAMI/TRICKY/HAND-TRIP/ONE-HAND):
  dialogue  会話   how much talking/roleplay vs pure sound      (content-type, words/min, cue density)
  triggers  トリガー density of tingle sounds                    (trigger SFX phonemes / min)
  binaural  没入   spatial ear-to-ear immersion                 (3Dio/KU100/ear-proximity cues)
  intimacy  甘え   closeness, affection, personal attention     (affection vocab + R18 warmth)
  whisper   ささやき breathy soft delivery                        (breath SFX density + slow soft cues)
  sleep     安眠   sleep-induction / relaxation                 (slow pace + sleep cues - triggers)

Usage:
  python asmr_radar.py                       # score all transcribed works -> _data/radar.json
  python asmr_radar.py --limit 30
  python asmr_radar.py --svg "Creator23" -o card.svg    # render one work's hexagon to an SVG
  python asmr_radar.py --top whisper -k 12               # leaderboard by an axis
"""
import os, re, sys, json, glob, math, argparse

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths
ROOT = paths.ROOT
DATA = paths.DATA
OUT = os.path.join(DATA, "radar.json")
SFX = os.path.join(SUB, "_data", "sfx_map.json")
CT = os.path.join(DATA, "content_type.json")

CREATOR_OUT = os.path.join(DATA, "creator_radar.json")

# R18 opt-in registry (2026-08-12): the "r18" rating label used to be pure keyword-density scoring
# with zero creator awareness, which is what mislabeled Creator23 (R15 content) as 93.8% R18 --
# the reason the R18 badge/filter were manually hidden from library.html back in 2026-07. `score()`
# now requires BOTH a high density score AND registry membership before it can emit "r18"; a
# non-flagged creator can never receive that label regardless of transcript content. r15/all stay
# purely content-graded for everyone (R15 doesn't need gating, per the owner).
_R18_CREATORS = None


def _load_r18_creators():
    global _R18_CREATORS
    if _R18_CREATORS is None:
        try:
            d = json.load(open(os.path.join(DATA, "r18_creators.json"), encoding="utf-8"))
            _R18_CREATORS = {str(c).strip().lower() for c in d.get("r18_creators", [])}
        except Exception:
            _R18_CREATORS = set()
    return _R18_CREATORS
AXES = ["dialogue", "triggers", "binaural", "intimacy", "whisper", "sleep"]
LABEL = {"dialogue": "会話 DIALOGUE", "triggers": "トリガー TRIGGERS", "binaural": "没入 BINAURAL",
         "intimacy": "甘え INTIMACY", "whisper": "ささやき WHISPER", "sleep": "安眠 SLEEP"}

BINAURAL_KW = ["3dio", "ku100", "ku-100", "binaural", "両耳", "立体音響", "ダミーヘッド", "ear to ear",
               "左右", "耳かき", "耳掃除", "ear clean", "ear pick", "膝枕", "ぐりぐり"]
SLEEP_KW = ["睡眠", "寝かしつけ", "おやすみ", "安眠", "寝れる", "熟睡", "睡眠導入", "寝落ち", "sleep",
            "good night", "lullaby", "添い寝", "ぐっすり"]
INTIMACY_KW = ["大好き", "耳元", "ぎゅ", "密着", "甘やかし", "よしよし", "撫で", "なで", "恋人", "彼女",
               "お姉ちゃん", "おにいちゃん", "君のため", "あなたのため", "love you", "i love", "honey",
               "sweetie", "darling", "膝枕", "頭なで"]
_TS = re.compile(r"(\d\d):(\d\d):(\d\d)[,.]\d\d\d\s*-->\s*(\d\d):(\d\d):(\d\d)")


def _load(p, d=None):
    try:
        return json.load(open(p, encoding="utf-8"))
    except Exception:
        return d


def sfx_vocab():
    m = _load(SFX, {}) or {}
    breath = set()
    trig = set()
    for k in (m.get("neutral") or {}):
        (breath if k in ("はぁ", "すぅ", "ふぅ", "んー", "ふー", "すー") else trig).add(k)
    for k in (m.get("r18_sfx") or {}):
        trig.add(k)
    # a few common trigger onomatopoeia the map may not list yet
    trig |= {"コツコツ", "とんとん", "ぽんぽん", "サクサク", "さくさく", "シャカシャカ", "カリカリ",
             "ぺろ", "ちゅ", "もぐもぐ", "はむ", "ふぅー"}
    breath |= {"息", "吐息", "ため息"}
    return breath, trig


def r18_lex():
    """UNAMBIGUOUS adult lexicon only -- the explicit spoken vocab, the wet/oral SFX, climax words, and
    DLsite adult genres. Deliberately excludes はぁ/んっ/気持ちいい etc. which fire in plain breathy ASMR."""
    m = _load(SFX, {}) or {}
    lex = set()
    for k in (m.get("r18_vocab") or {}):                      # explicit spoken phrases
        lex.add(re.sub(r"\s*[（(].*?[)）]", "", k).strip())
    lex |= {"ちゅぱちゅぱ", "ぴちゃぴちゃ", "くちゅくちゅ", "あぁあぁ", "ドスケベ", "ちゅぱ"}  # wet/oral SFX
    lex |= {"いっちゃう", "イっちゃ", "イく", "達する", "中に出", "オナニー", "おちんちん"}      # climax/acts
    sig = _load(os.path.join(DATA, "r18_signals.json"), {}) or {}
    for t in (sig.get("dlsite_genres") or []):
        lex.add(t)
    return {k for k in lex if k and len(k) >= 2}


def secs(h, m, s):
    return int(h) * 3600 + int(m) * 60 + int(s)


def parse(path):
    """-> (cues:[(t0,t1,text)], dur_seconds)"""
    try:
        raw = open(path, encoding="utf-8", errors="ignore").read()
    except Exception:
        return [], 0
    out, t0, t1, buf = [], None, None, []
    for ln in raw.splitlines():
        m = _TS.search(ln)
        if m:
            if t0 is not None and buf:
                out.append((t0, t1, " ".join(buf)))
            g = m.groups()
            t0, t1, buf = secs(*g[:3]), secs(*g[3:]), []
        elif ln.strip().isdigit() and len(ln.strip()) <= 6:
            continue
        elif ln.strip():
            buf.append(ln.strip())
    if t0 is not None and buf:
        out.append((t0, t1, " ".join(buf)))
    dur = out[-1][1] if out else 0
    return out, dur


def clamp(x):
    return max(0, min(100, int(round(x))))


def score(sub_path, lang, title, ctype, audio=None, creator=None):
    breath_v, trig_v = VOCAB
    cues, dur = parse(sub_path)
    if not cues or dur < 30:
        return None
    dmin = dur / 60.0
    text = " ".join(c[2] for c in cues)
    low = (text + " " + title).lower()
    ncue = len(cues)
    # breath/trigger onomatopoeia live in the JA track -> pull the sibling JA sub for the sound axes
    ja_text = text if lang == "ja" else ""
    if lang == "en" and audio is not None:
        jp = paths.resolve_tier(audio, "ja")
        if jp:
            ja_text = " ".join(c[2] for c in parse(jp)[0])
    sfx_src = text + " " + ja_text
    trig_hits = sum(sfx_src.count(p) for p in trig_v)
    breath_hits = sum(sfx_src.count(p) for p in breath_v)
    trig_hits += len(re.findall(r"\*(?:lick|kiss|tap|brush|suck|wet|nibble)[^*]*\*", low))  # EN-rendered SFX
    breath_hits += len(re.findall(r"\*(?:breath|exhale|inhale|sigh|pant)[^*]*\*", low))
    words = len(re.findall(r"[A-Za-z']+", text)) if lang == "en" else int(len(text) / 2.0)
    # densities (per minute), pacing
    trig_pm = trig_hits / dmin
    breath_pm = breath_hits / dmin
    cue_pm = ncue / dmin
    wpm = words / dmin
    avg_cue = dur / max(ncue, 1)                        # seconds per cue: long = slow/sparse
    bin_kw = sum(1 for k in BINAURAL_KW if k in low)
    sleep_kw = sum(1 for k in SLEEP_KW if k in low)
    int_kw = sum(low.count(k) for k in INTIMACY_KW)
    talk = {"talking": 1.0, "mixed": 0.55, "no-talking": 0.12}.get(ctype, None)

    a = {}
    # 会話 dialogue: content-type primary, backed by word & cue density
    base = (talk * 100) if talk is not None else min(100, wpm * 1.4)
    a["dialogue"] = clamp(0.6 * base + 0.25 * min(100, wpm * 1.6) + 0.15 * min(100, cue_pm * 9))
    # トリガー triggers: trigger-SFX per minute (≈6/min saturates)
    a["triggers"] = clamp(min(100, trig_pm * 16) * 0.85 + min(100, (trig_hits / max(ncue, 1)) * 260) * 0.15)
    # 没入 binaural: title/content ear-proximity & spatial cues
    a["binaural"] = clamp(min(100, bin_kw * 34) * 0.8 + (18 if "耳" in text or "ear" in low else 0))
    # 甘え intimacy: affection vocabulary frequency (per 10 cues) + mild SFX warmth
    a["intimacy"] = clamp(min(100, (int_kw / max(ncue, 1)) * 900) * 0.8 + min(20, breath_pm * 4))
    # ささやき whisper: breath density + soft slow delivery (few words per cue)
    soft = max(0, 100 - wpm * 1.1)
    a["whisper"] = clamp(min(100, breath_pm * 22) * 0.55 + soft * 0.45)
    # 安眠 sleep: slow pace + sleep cues, penalised by busy triggers
    pace = min(100, avg_cue * 14)                       # long cues -> calmer
    a["sleep"] = clamp((pace * 0.45 + min(100, sleep_kw * 30) * 0.45 + soft * 0.10) - trig_pm * 3)
    # rating: how much explicit-adult vocabulary the dialogue carries (per cue), all-ages / R15 / R18
    en_r18 = len(re.findall(r"\b(moan|aroused|climax|cum|orgasm|nipple|lewd)\w*", low))
    r18_hits = sum(sfx_src.count(p) for p in R18LEX) + en_r18
    r18 = clamp(min(100, (r18_hits / max(ncue, 1)) * 320))
    creator_r18 = bool(creator) and creator.strip().lower() in _load_r18_creators()
    rating = "r18" if (creator_r18 and r18 >= 22) else ("r15" if (r18 >= 6 or a["intimacy"] >= 72) else "all")
    meta = {"lang": lang, "dur_min": round(dmin, 1), "cues": ncue, "ctype": ctype,
            "trig_pm": round(trig_pm, 1), "breath_pm": round(breath_pm, 1), "wpm": round(wpm), "r18": r18}
    return a, meta, rating


def discover():
    """Yields (sub_path, lang, creator, stem, audio) for every work with a resolvable EN-or-JA
    sub (EN preferred, matching the old best_sub() precedence). Community works come from
    paths.iter_works() (mirror-first via resolve_tier); DLsite is walked directly since
    iter_works() skips it (paths.SKIP) -- same pattern as migrate_subs_to_mirror.py's
    _resolvable_counts()."""
    audios = list(paths.iter_works(ROOT))
    dla = os.path.join(ROOT, "DLsite")
    if os.path.isdir(dla):
        for dp, _, fs in os.walk(dla):
            for f in fs:
                if os.path.splitext(f)[1].lower() in paths.AUD and ".subbed." not in f:
                    audios.append(os.path.join(dp, f))
    seen = set()
    for audio in audios:
        creator = paths.creator_of(audio)
        base = paths.stem_of(audio)
        key = f"{creator}/{base}"
        if key in seen:
            continue
        sub = lg = None
        for cand_lg in ("en", "ja"):
            p = paths.resolve_tier(audio, cand_lg)
            if p:
                sub, lg = p, cand_lg
                break
        if not sub:
            continue
        seen.add(key)
        yield sub, lg, creator, base, audio


def ctype_lookup():
    ct = _load(CT, {}) or {}
    works = ct.get("works", {})
    # works may map base/key -> type; build a base-name index
    idx = {}
    for k, v in (works.items() if isinstance(works, dict) else []):
        t = v.get("type") if isinstance(v, dict) else v
        idx[os.path.basename(str(k))] = t
    return idx


def build(limit=None):
    ci = ctype_lookup()
    rows = {}
    works = list(discover())
    if limit:
        works = works[:limit]
    n = 0
    for sub, lg, creator, base, audio in works:
        r = score(sub, lg, base, ci.get(base), audio, creator=creator)
        if not r:
            continue
        a, meta, rating = r
        rows[f"{creator}/{base}"] = {"creator": creator, "base": base, "rating": rating, "axes": a, "meta": meta}
        n += 1
        if n % 100 == 0:
            print(f"  scored {n} ...", flush=True)
    os.makedirs(DATA, exist_ok=True)
    json.dump({"axes": AXES, "label": LABEL, "works": rows}, open(OUT, "w", encoding="utf-8"),
              ensure_ascii=False)
    print(f"[asmr_radar] scored {len(rows)} works -> {OUT}")
    # axis-mean sanity
    if rows:
        for ax in AXES:
            vals = [w["axes"][ax] for w in rows.values()]
            print(f"   {ax:9s} mean {sum(vals)//len(vals):3d}  max {max(vals)}")


def svg_radar(axes, title="", sub="", size=300):
    cx = cy = size / 2.0
    R = size * 0.34
    n = len(AXES)
    pal = ["#e4405f", "#ff6b8a", "#46e08a", "#f0c24a", "#7ad7ff", "#b388ff"]
    def pt(i, r):
        ang = -math.pi / 2 + i * 2 * math.pi / n
        return cx + r * math.cos(ang), cy + r * math.sin(ang)
    g = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" font-family="JetBrains Mono,monospace">']
    g.append(f'<rect width="{size}" height="{size}" fill="#0e0e13" rx="14"/>')
    for ring in (0.25, 0.5, 0.75, 1.0):                # grid hexagons
        pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in (pt(i, R * ring) for i in range(n)))
        g.append(f'<polygon points="{pts}" fill="none" stroke="#26262e" stroke-width="1"/>')
    for i in range(n):                                 # spokes
        x, y = pt(i, R)
        g.append(f'<line x1="{cx:.1f}" y1="{cy:.1f}" x2="{x:.1f}" y2="{y:.1f}" stroke="#26262e" stroke-width="1"/>')
    pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in
                   (pt(i, R * axes[AXES[i]] / 100.0) for i in range(n)))           # value polygon
    g.append(f'<polygon points="{pts}" fill="rgba(228,64,95,.22)" stroke="#e4405f" stroke-width="2" stroke-linejoin="round"/>')
    for i in range(n):
        vx, vy = pt(i, R * axes[AXES[i]] / 100.0)
        g.append(f'<circle cx="{vx:.1f}" cy="{vy:.1f}" r="2.6" fill="{pal[i]}"/>')
        lx, ly = pt(i, R + 16)
        anchor = "middle" if abs(lx - cx) < 8 else ("start" if lx > cx else "end")
        en = LABEL[AXES[i]].split(" ")[-1]
        g.append(f'<text x="{lx:.1f}" y="{ly:.1f}" fill="#9aa" font-size="8" text-anchor="{anchor}" '
                 f'dominant-baseline="middle">{en} <tspan fill="{pal[i]}" font-size="9">{axes[AXES[i]]}</tspan></text>')
    if title:
        g.append(f'<text x="{cx:.1f}" y="16" fill="#f0f0f0" font-size="10" text-anchor="middle">{_esc(title[:38])}</text>')
    if sub:
        g.append(f'<text x="{cx:.1f}" y="{size-8:.0f}" fill="#666" font-size="8" text-anchor="middle">{_esc(sub[:46])}</text>')
    g.append("</svg>")
    return "\n".join(g)


def _esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def creators():
    """Aggregate per-work radar into a per-creator SIGNATURE hexagon (mean of each axis) + rating mix."""
    d = _load(OUT)
    if not d:
        print("run build first."); return
    agg = {}
    for w in d["works"].values():
        a = agg.setdefault(w["creator"], {"n": 0, "ax": {x: 0 for x in AXES}, "rat": {}})
        a["n"] += 1
        for x in AXES:
            a["ax"][x] += w["axes"].get(x, 0)
        r = w.get("rating", "all"); a["rat"][r] = a["rat"].get(r, 0) + 1
    out = {}
    for c, a in agg.items():
        if a["n"] < 2:
            continue
        mean = {x: round(a["ax"][x] / a["n"]) for x in AXES}
        out[c] = {"n": a["n"], "axes": mean, "signature": max(mean, key=mean.get),
                  "ratings": a["rat"], "r18_share": round(100 * a["rat"].get("r18", 0) / a["n"])}
    json.dump({"axes": AXES, "label": LABEL, "creators": out}, open(CREATOR_OUT, "w", encoding="utf-8"),
              ensure_ascii=False)
    print(f"[asmr_radar] {len(out)} creator signatures -> {CREATOR_OUT}\n")
    for c, v in sorted(out.items(), key=lambda kv: -kv[1]["n"]):
        bars = " ".join(f"{x[:3]}{v['axes'][x]:>3}" for x in AXES)
        print(f"  {v['n']:3d}w  {v['signature']:8s} r18:{v['r18_share']:3d}%  {c[:24]:24s} {bars}")


def main():
    global VOCAB, R18LEX
    VOCAB = sfx_vocab(); R18LEX = r18_lex()
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--svg", default="", help="render the first work matching this creator/title substring")
    ap.add_argument("-o", default="radar.svg")
    ap.add_argument("--top", default="", help="leaderboard by axis name")
    ap.add_argument("--creators", action="store_true", help="aggregate into per-creator signature hexagons")
    ap.add_argument("-k", type=int, default=12)
    a = ap.parse_args()
    if a.creators:
        creators()
    elif a.svg:
        ci = ctype_lookup()
        for sub, lg, creator, base, audio in discover():
            if a.svg.lower() in (creator + " " + base).lower():
                r = score(sub, lg, base, ci.get(base), audio, creator=creator)
                if not r:
                    continue
                ax, meta, _rt = r
                open(a.o, "w", encoding="utf-8").write(svg_radar(ax, f"{creator}", base))
                print(f"{creator} / {base}\n  {ax}\n  -> {a.o}")
                return
        print("no work matched.")
    elif a.top:
        d = _load(OUT)
        if not d:
            print("run build first."); return
        ws = sorted(d["works"].items(), key=lambda kv: kv[1]["axes"].get(a.top, 0), reverse=True)
        print(f"top {a.k} by {a.top}:")
        for k, w in ws[:a.k]:
            print(f"  {w['axes'][a.top]:3d}  {w['creator'][:16]:16s} {w['base'][:46]}")
    else:
        build(limit=a.limit or None)


if __name__ == "__main__":
    main()
