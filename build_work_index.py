#!/usr/bin/env python3
r"""
build_work_index.py -- embed EVERY work into a semantic vector index (via the zettlab iGPU bge-m3
service) so the whole collection is searchable by meaning, not just keywords. Powers semantic
search (#45) and the recommender (#46). Build once, then query instantly.

  python build_work_index.py                      # build _data/work_index.json (488 works)
  python build_work_index.py --query "sleepy ear cleaning with soft whispers"   # semantic search
  python build_work_index.py --like "Creator23"  # works most similar to a creator's vibe
"""
import json, os, sys, math, argparse

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths
from nas_embed import embed  # noqa: E402

CORPUS = os.path.join(paths.DATA, "corpus", "corpus.jsonl")
OUT = os.path.join(paths.DATA, "work_index.json")


def etext(w):
    p = [str(w.get("creator", "")), str(w.get("title", ""))]
    if w.get("tags"):
        p.append("tags: " + ", ".join(w["tags"]))
    ac = w.get("acoustic") or {}
    mood = []
    if ac.get("silenceRatio", 0) >= 0.5: mood.append("sparse/quiet")
    if (ac.get("stereoWidthDb") or -99) >= -6: mood.append("wide binaural")
    if (ac.get("rmsDb") or 0) <= -30: mood.append("very soft")
    if mood:
        p.append("feel: " + ", ".join(mood))
    p.append(f"{w.get('kind', 'audio')} {w.get('year', '')}")
    return " | ".join(x for x in p if x.strip())


def load_index():
    d = json.load(open(OUT, encoding="utf-8"))
    return d["works"]


def cos(a, b):
    s = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)); nb = math.sqrt(sum(y * y for y in b))
    return s / (na * nb + 1e-9)


def search(qvec, works, k=8):
    scored = sorted(((cos(qvec, w["vec"]), w) for w in works), key=lambda x: -x[0])
    return scored[:k]


def build():
    works = [json.loads(l) for l in open(CORPUS, encoding="utf-8") if l.strip()]
    texts = [etext(w) for w in works]
    print(f"embedding {len(texts)} works via the zettlab iGPU ...", flush=True)
    vecs = []
    B = 64
    for i in range(0, len(texts), B):
        vecs.extend(embed(texts[i:i + B]))
        print(f"  {min(i + B, len(texts))}/{len(texts)}", flush=True)
    out = [{"id": w["id"], "creator": w["creator"], "title": w["title"], "year": w.get("year"),
            "tags": w.get("tags", []), "vec": v} for w, v in zip(works, vecs) if v]
    dim = len(out[0]["vec"]) if out else 0
    json.dump({"dim": dim, "count": len(out), "works": out}, open(OUT, "w", encoding="utf-8"))
    print(f"wrote {len(out)} work vectors ({dim}-dim) -> {OUT}")
    # smoke-test a query
    if out:
        q = embed(["sleepy ear cleaning with soft whispers"])[0]
        print("\nsmoke query 'sleepy ear cleaning with soft whispers':")
        for sc, w in search(q, out, 5):
            print(f"  {sc:.3f}  {w['creator'][:18]:18} {w['title'][:50]}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--query", default="")
    ap.add_argument("--like", default="")
    ap.add_argument("-k", type=int, default=8)
    ap.add_argument("--json", action="store_true", help="emit JSON results (for the dashboard API)")
    a = ap.parse_args()
    if a.query:
        works = load_index()
        qv = embed([a.query])[0]
        hits = search(qv, works, a.k)
        if a.json:
            print(json.dumps([{"id": w["id"], "creator": w["creator"], "title": w["title"],
                               "score": round(sc, 3)} for sc, w in hits], ensure_ascii=False))
        else:
            for sc, w in hits:
                print(f"  {sc:.3f}  {w['creator'][:18]:18} {w['title'][:55]}")
    elif a.like:
        works = load_index()
        seed = [w for w in works if a.like.lower() in w["creator"].lower()]
        if not seed:
            print("no match for", a.like); return
        cen = [sum(c) / len(seed) for c in zip(*[w["vec"] for w in seed])]
        for sc, w in search(cen, works, a.k + len(seed)):
            if a.like.lower() not in w["creator"].lower():
                print(f"  {sc:.3f}  {w['creator'][:18]:18} {w['title'][:55]}")
    else:
        build()


if __name__ == "__main__":
    main()
