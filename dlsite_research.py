#!/usr/bin/env python3
"""
dlsite_research.py -- enrich the DLsite catalogue with real DLsite metadata via the product API
(maker / circle, voice actor, illustrator, scenario, genres, release date, VTuber flag) and
CROSS-LINK each work to the vtuber creator(s) who voice it -- matching DLsite voice-actor names to
the library's creator folders. This ties the doujin/DLsite collection to the vtuber roster and gives
the wiki's DLsite page real circle + cast info, and gives the local-AI researcher grounded facts.

Reads  _wiki/DLsite/_products.json   (RJ codes resolved by dlsite_products.py)
Writes _wiki/DLsite/_products.json   (enriched in place -- keeps existing fields)
       _wiki/DLsite/_circles.json    (circle -> its products + voice actors -- "search circles")
       _wiki/DLsite/_links.json      (vtuber creator -> the DLsite works they voice)

  python dlsite_research.py --limit 3   # validate on a few first (gentle)
  python dlsite_research.py             # enrich every product with an RJ
"""
import os, sys, re, json, time, argparse, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

ROOT = paths.ROOT
DLDIR = os.path.join(paths.WIKI, "DLsite")
PROD = os.path.join(DLDIR, "_products.json")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
API = "https://www.dlsite.com/maniax/api/=/product.json?workno="
CJK = re.compile(r'[぀-ヿ一-鿿]+')          # hiragana + katakana + kanji runs


def fetch(rj):
    try:
        raw = urllib.request.urlopen(urllib.request.Request(API + rj, headers=UA), timeout=25).read().decode("utf-8", "ignore")
        d = json.loads(raw)
        return d[0] if isinstance(d, list) and d else (d if isinstance(d, dict) else None)
    except Exception as e:
        print(f"    ! {rj} fetch: {e!r}", flush=True)
        return None


def names(creaters, key):
    out = []
    for x in (creaters or {}).get(key) or []:
        n = x.get("name") if isinstance(x, dict) else str(x)
        if n:
            out.append(n)
    return out


def list_creators(root):
    return [d for d in os.listdir(root)
            if os.path.isdir(os.path.join(root, d)) and not d.startswith(("_", ".")) and d != "DLsite"]


def cjk(s):
    return "".join(CJK.findall(s or ""))


def match_vtubers(voice, creators):
    """creator folders whose CJK name run matches a DLsite voice actor (either contains the other)."""
    hits = []
    for c in creators:
        cj = cjk(c)
        if len(cj) < 2:
            continue
        for va in voice:
            vj = re.sub(r'\s+', '', va)
            if cj in vj or vj in cj:
                hits.append(c)
                break
    return hits


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--sleep", type=float, default=1.2, help="seconds between DLsite calls (be gentle)")
    a = ap.parse_args()
    if not os.path.exists(PROD):
        print(f"no {PROD} -- run dlsite_products.py first"); return
    data = json.load(open(PROD, encoding="utf-8"))
    prods = data.get("products", [])
    creators = list_creators(ROOT)
    print(f"{len(prods)} products · {len(creators)} roster creators to match against\n", flush=True)

    circles, links, done = {}, {}, 0
    for p in prods:
        rj = p.get("rj")
        if not rj:
            continue
        o = fetch(rj)
        if not o:
            continue
        cr = o.get("creaters") or {}
        voice = names(cr, "voice_by")
        genres = [g.get("name") if isinstance(g, dict) else g for g in (o.get("genres") or [])]
        maker = o.get("maker_name") or p.get("circle") or "?"
        p["maker"] = maker
        p["makerId"] = o.get("maker_id") or o.get("circle_id")
        p["voiceActors"] = voice
        p["illustrators"] = names(cr, "illust_by")
        p["scenario"] = names(cr, "scenario_by") + names(cr, "created_by")
        p["genres"] = genres
        p["date"] = (o.get("regist_date") or "")[:10]
        p["isVtuber"] = any(g in ("VTuber", "Vtuber", "バーチャルYouTuber") for g in genres)
        vt = match_vtubers(voice, creators)
        p["vtubers"] = vt

        c = circles.setdefault(maker, {"id": p["makerId"], "products": [], "voiceActors": [], "isVtuber": False})
        c["products"].append({"rj": rj, "title": p.get("title"), "voice": voice})
        c["isVtuber"] = c["isVtuber"] or p["isVtuber"]
        for v in voice:
            if v not in c["voiceActors"]:
                c["voiceActors"].append(v)
        for cr_name in vt:
            links.setdefault(cr_name, []).append({"rj": rj, "title": p.get("title"), "maker": maker})

        print(f"  {rj}  {maker[:20]:20} voice={(','.join(voice))[:26]:26} "
              f"{'[VT]' if p['isVtuber'] else '    '} link={','.join(vt) or '-'}", flush=True)
        done += 1
        if a.limit and done >= a.limit:
            break
        time.sleep(a.sleep)

    stamp = time.strftime("%Y-%m-%d %H:%M")
    data["updated"] = stamp
    json.dump(data, open(PROD, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    json.dump({"circles": circles, "updated": stamp},
              open(os.path.join(DLDIR, "_circles.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    json.dump({"links": links, "updated": stamp},
              open(os.path.join(DLDIR, "_links.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    nvt = sum(1 for p in prods if p.get("vtubers"))
    nflag = sum(1 for p in prods if p.get("isVtuber"))
    print(f"\nenriched {done} products · {len(circles)} circles · {len(links)} roster vtubers linked "
          f"· {nvt} works tied to a roster creator · {nflag} VTuber-genre works")


if __name__ == "__main__":
    main()
