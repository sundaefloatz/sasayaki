#!/usr/bin/env python3
r"""
build_creator_index.py -- Layer 1 of the Sasayaki package: the CREATOR / VTUBER INDEX. Aggregates
the Layer-0 corpus (build_dataset.py) into one profile per creator -- aliases, theme tags, acoustic
signature, sample titles -- embeds each profile with bge-m3 (NAS over SSH, local fallback), and
stores the vectors. That turns "who is this creator?" / "who sounds like X?" into a nearest-neighbour
lookup: names collide across the ASMR world, embeddings don't.

Multimodal-ready: each creator can hold several vectors (text now; voice-fingerprint / cover-art
later) -- the schema keeps `vectors{}` keyed by modality.

  python build_creator_index.py                       # build _data/creator_index.json
  python build_creator_index.py --like "Creator23"   # nearest creators to one we know
  python build_creator_index.py --whois "breathy ear-licking whisper, wet sounds, KU100"
"""
import os, re, sys, json, math, argparse
from collections import Counter
from nas_embed import embed
from remote_catalog import atomic_json

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

CORPUS = os.path.join(paths.DATA, "corpus", "corpus.jsonl")
INDEX = os.path.join(paths.DATA, "creator_index.json")
EMOJI = re.compile(r"[\U0001F000-\U0001FAFF☀-➿←-⇿⌀-⏿️⚜💎]")


def aliases(folder):
    """Pull latin + CJK display names out of a creator folder name like 'Creator23 クリエイター23'."""
    s = EMOJI.sub("", folder).strip()
    s = re.sub(r"\s*-\s*", " ", s)
    cjk = "".join(re.findall(r"[々぀-ヿ㐀-鿿＀-￯]+", s))
    latin = re.sub(r"[々぀-ヿ㐀-鿿＀-￯]+", " ", s)
    out = []
    for a in (latin, cjk):
        a = re.sub(r"\s+", " ", a).strip()
        if a and a not in out:
            out.append(a)
    return out or [folder]


def rows():
    with open(CORPUS, encoding="utf-8") as source:
        for number, ln in enumerate(source, 1):
            if not ln.strip():
                continue
            try:
                row = json.loads(ln)
                if not isinstance(row, dict) or not valid_creator_id(row.get("creator")):
                    raise ValueError("invalid creator record")
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid corpus record at line {number}; existing index preserved.") from exc
            yield row


def valid_creator_id(value):
    return (isinstance(value, str) and bool(value.strip()) and value not in (".", "..")
            and not any(char in value for char in ("/", "\\", "\0", ":")))


def valid_vector(value):
    return (isinstance(value, list) and bool(value)
            and all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
                    for x in value) and any(value))


def _binaural_width(ac):
    """Normalized 0..1 stereo/binaural width. analyze_audio emits stereoWidthDb (dB: ~-20 mono ..
    ~0+ very wide); map it into the 0..1 range the index + thresholds expect. Prefer an explicit
    0..1 binauralWidth/stereoWidth if a record already has one. Returns None if no width signal."""
    bw = ac.get("binauralWidth")
    if bw is None:
        bw = ac.get("stereoWidth")
    if bw is not None:
        return bw
    db = ac.get("stereoWidthDb")
    if db is None:
        return None
    return round(max(0.0, min(1.0, (db + 20.0) / 20.0)), 3)


def acoustic_words(a):
    w = []
    rms = a.get("rmsDb")
    if rms is not None:
        w.append("loud" if rms > -18 else "quiet" if rms < -28 else "moderate-volume")
    bw = _binaural_width(a)
    if bw is not None:
        w.append("wide-binaural" if bw > 0.6 else "narrow-stereo" if bw < 0.3 else "stereo")
    ch = a.get("channels")
    if ch == 2:
        w.append("binaural/stereo")
    return w


_WIKI = paths.WIKI


def _research_snippet(creator_id):
    """Pull a compact excerpt from the local AI's _profile.md for richer embeddings.
    Returns at most 500 chars from the Profile + Persona sections; empty string if absent."""
    if not valid_creator_id(creator_id):
        return ""
    root = os.path.realpath(_WIKI)
    p = os.path.realpath(os.path.join(root, creator_id, "_profile.md"))
    if os.path.commonpath((root, p)) != root:
        return ""
    if not os.path.exists(p):
        return ""
    try:
        with open(p, encoding="utf-8") as source:
            txt = source.read()
    except Exception:
        return ""
    # extract ## Profile and ## Persona sections only (skip infobox table noise)
    m = re.search(r"##\s*(?:Profile|Persona[^#\n]*)\s*\n+([\s\S]{50,600}?)(?=\n##|\Z)", txt, re.I)
    if m:
        return re.sub(r"\s+", " ", m.group(1)).strip()[:500]
    # fallback: first 400 non-table, non-header chars
    body = re.sub(r"^\s*[|#].*$", "", txt, flags=re.M)
    body = re.sub(r"\s+", " ", body).strip()
    return body[:400]


def profile_text(p):
    tags = ", ".join(t for t, _ in p["top_tags"][:12])
    snd = ", ".join(p["sound"]) or "—"
    titles = " / ".join(p["sample_titles"][:5])
    years = f"{p['years'][0]}–{p['years'][-1]}" if len(p.get("years", [])) > 1 else (p.get("years") or ["?"])[0]
    dl = f" DLsite official works: {p['official_works']}." if p.get("official_works") else ""
    base = (f"{' / '.join(p['aliases'])}. Japanese-style ASMR creator, {p['works']} works, "
            f"{p['hours']}h, active {years}.{dl} Themes: {tags}. Sound profile: {snd}. "
            f"Sample titles: {titles}.")
    snippet = _research_snippet(p["id"])
    return (base + " " + snippet).strip() if snippet else base


def build():
    agg = {}
    for r in rows():
        c = r["creator"]
        a = agg.setdefault(c, {"creator": c, "aliases": aliases(c), "works": 0, "sec": 0.0,
                               "tags": Counter(), "rms": [], "bw": [], "ch": Counter(),
                               "years": Counter(), "official": 0, "titles": []})
        a["works"] += 1
        a["sec"] += r.get("dur_sec") or 0
        a["tags"].update(r.get("tags") or [])
        ac = r.get("acoustic") or {}
        if ac.get("rmsDb") is not None: a["rms"].append(ac["rmsDb"])
        bw = _binaural_width(ac)
        if bw is not None: a["bw"].append(bw)
        if ac.get("channels"): a["ch"][ac["channels"]] += 1
        if r.get("year"): a["years"][r["year"]] += 1
        a["official"] += int(bool(r.get("official")))
        if r.get("title"): a["titles"].append(r["title"])

    profiles = []
    for c, a in agg.items():
        mean = lambda xs: round(sum(xs) / len(xs), 3) if xs else None
        sig = {"rmsDb": mean(a["rms"]), "binauralWidth": mean(a["bw"]),
               "channels": (a["ch"].most_common(1)[0][0] if a["ch"] else None)}
        p = {"id": c, "creator": c, "aliases": a["aliases"], "works": a["works"],
             "hours": round(a["sec"] / 3600, 1), "top_tags": a["tags"].most_common(15),
             "sound": acoustic_words(sig), "acoustic_sig": sig,
             "years": sorted(a["years"]), "official_works": a["official"],
             "sample_titles": a["titles"][:8]}
        p["profile"] = profile_text(p)
        profiles.append(p)

    # dedup: merge profiles whose folder name maps to the same canonical identity
    _DEDUP_MAP = {"Creator01": "Creator01 クリエイター01"}  # alt-folder -> canonical
    merged_ids = set()
    for alt, canon in _DEDUP_MAP.items():
        alt_p = next((p for p in profiles if p["id"] == alt), None)
        can_p = next((p for p in profiles if p["id"] == canon), None)
        if alt_p and can_p:
            can_p["works"] += alt_p["works"]
            can_p["hours"] = round(can_p["hours"] + alt_p["hours"], 1)
            for t, c in alt_p["top_tags"]:
                found = next((i for i, (tt, _) in enumerate(can_p["top_tags"]) if tt == t), None)
                if found is not None:
                    can_p["top_tags"][found] = (t, can_p["top_tags"][found][1] + c)
                else:
                    can_p["top_tags"].append((t, c))
            can_p["top_tags"].sort(key=lambda x: -x[1])
            can_p["sample_titles"] = (can_p["sample_titles"] + alt_p["sample_titles"])[:8]
            can_p["aliases"] = list(dict.fromkeys(can_p["aliases"] + [alt]))
            can_p["profile"] = profile_text(can_p)
            merged_ids.add(alt)
    profiles = [p for p in profiles if p["id"] not in merged_ids]

    texts = [p["profile"] for p in profiles]
    if not texts:
        raise ValueError("The corpus has no creators; existing index preserved.")
    print(f"embedding {len(texts)} creator profiles via bge-m3 ...")
    vecs = embed(texts)
    if (not isinstance(vecs, list) or len(vecs) != len(profiles)
            or not all(valid_vector(v) for v in vecs)
            or len({len(v) for v in vecs}) != 1):
        raise RuntimeError("Embedding results are missing or invalid; existing index preserved.")
    dim, n_emb = 0, 0
    for p, v in zip(profiles, vecs):
        if v:
            p["vectors"] = {"text": v}; dim = len(v); n_emb += 1
        else:
            p["vectors"] = {}
    out = {"built": __import__("time").strftime("%Y-%m-%d %H:%M"), "model": "bge-m3",
           "dim": dim, "embedded": n_emb, "creators": profiles}
    atomic_json(INDEX, out)
    print(f"creator index -> {INDEX}  ({len(profiles)} creators, {n_emb} embedded @ {dim}-dim)")
    return out


def cos(a, b):
    if not valid_vector(a) or not valid_vector(b) or len(a) != len(b):
        return 0.0
    d = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)); nb = math.sqrt(sum(y * y for y in b))
    return d / (na * nb) if na and nb else 0.0


def load_index():
    return json.load(open(INDEX, encoding="utf-8"))


def nearest(qvec, idx, skip=None, k=8):
    out = []
    for p in idx["creators"]:
        v = (p.get("vectors") or {}).get("text")
        if not v or p["id"] == skip:
            continue
        out.append((cos(qvec, v), p))
    out.sort(key=lambda t: -t[0])
    return out[:k]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--like", default="", help="name/alias of a known creator -> most similar others")
    ap.add_argument("--whois", default="", help="free text / mystery transcript -> nearest creators")
    a = ap.parse_args()

    if a.like or a.whois:
        idx = load_index()
        if a.whois:
            qv = embed([a.whois])[0]
            if not qv: print("could not embed the query (no embedding backend)"); return
            skip, label = None, f'"{a.whois[:50]}"'
        else:
            match = next((p for p in idx["creators"]
                          if a.like.lower() in (p["id"] + " " + " ".join(p["aliases"])).lower()), None)
            if not match: print(f"no creator matching '{a.like}'"); return
            qv = (match.get("vectors") or {}).get("text")
            if not qv: print(f"'{match['id']}' has no vector — rebuild the index"); return
            skip, label = match["id"], match["id"]
        print(f"nearest creators to {label}:")
        for score, p in nearest(qv, idx, skip=skip):
            print(f"  {score:.3f}  {p['id']:34} [{', '.join(t for t,_ in p['top_tags'][:5])}]")
        return

    build()


if __name__ == "__main__":
    main()
