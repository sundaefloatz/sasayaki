#!/usr/bin/env python3
r"""
compute_similar_works.py -- per-WORK nearest-neighbour table for "vibe radio", built by cosine
similarity over the 6-axis vector asmr_radar.py already scores every transcribed work on
(dialogue/triggers/binaural/intimacy/whisper/sleep). No new embedding model, no new analysis pass --
just distance over data that already exists in _data/radar.json.

  python compute_similar_works.py            # build _data/similar_works.json
  python compute_similar_works.py --like "<creator>/<base>" -k 10
"""
import os, sys, json, math, argparse, time

SUB = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("SASAYAKI_ROOT", "/media")
DATA = os.path.join(ROOT, "_data")
RADAR = os.path.join(DATA, "radar.json")
OUT = os.path.join(DATA, "similar_works.json")
AXES = ["dialogue", "triggers", "binaural", "intimacy", "whisper", "sleep"]
K = 15


def cos(a, b):
    d = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)); nb = math.sqrt(sum(y * y for y in b))
    return d / (na * nb) if na and nb else 0.0


def load_vectors():
    works = json.load(open(RADAR, encoding="utf-8")).get("works", {})
    return {k: [v["axes"].get(ax, 0) for ax in AXES] for k, v in works.items() if v.get("axes")}


def build(k=K):
    vecs = load_vectors()
    keys = list(vecs)
    out = {}
    for i, ka in enumerate(keys):
        va = vecs[ka]
        scored = []
        for kb in keys:
            if kb == ka:
                continue
            scored.append((cos(va, vecs[kb]), kb))
        scored.sort(key=lambda t: -t[0])
        out[ka] = [{"k": kb, "sim": round(s, 4)} for s, kb in scored[:k] if s > 0]
    payload = {"built": time.strftime("%Y-%m-%d %H:%M"), "axes": AXES, "k": k,
               "count": len(out), "works": out}
    json.dump(payload, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"similar_works -> {OUT}  ({len(out)} works, k={k})")
    return payload


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--like", default="", help="a radar key (creator/base) -> nearest others")
    ap.add_argument("-k", type=int, default=K)
    a = ap.parse_args()

    if a.like:
        vecs = load_vectors()
        match = next((k for k in vecs if a.like.lower() in k.lower()), None)
        if not match:
            print(f"no radar-scored work matching '{a.like}'"); return
        scored = sorted(((cos(vecs[match], vecs[kb]), kb) for kb in vecs if kb != match), key=lambda t: -t[0])
        print(f"nearest to {match}:")
        for s, kb in scored[:a.k]:
            print(f"  {s:.3f}  {kb}")
        return

    build(a.k)


if __name__ == "__main__":
    main()
