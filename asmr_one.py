#!/usr/bin/env python3
r"""
asmr_one.py -- enrich the DLsite catalogue from asmr.one's open API (rich community tags, CVs/voice
actors, circle, rating, dl-count, cover art, subtitle flag, release), keyed by RJ code. asmr.one
indexes DLsite ASMR works with a far bigger tag set than DLsite itself -- the single best source for
wiki tags. For products with no RJ yet it also SEARCHES asmr.one to resolve one. Cross-links CVs to
the vtuber roster. Public API (no cookies needed). Gentle (rate-limited).

Reads/writes _wiki/DLsite/_products.json (enriched in place), writes _wiki/DLsite/_asmrone.json.

  python asmr_one.py                 # enrich every product
  python asmr_one.py --limit 5       # validate on a few first
  python asmr_one.py --new-releases  # check known circles for new works not in the catalog
"""
import os, sys, re, json, time, argparse, urllib.request, urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

ROOT = paths.ROOT
DLDIR = os.path.join(paths.WIKI, "DLsite")
PROD = os.path.join(DLDIR, "_products.json")
PUR  = os.path.join(DLDIR, "_purchases.json")   # from dlsite_grab.py
OUT  = os.path.join(DLDIR, "_asmrone.json")
API  = "https://api.asmr-200.com/api"
HDR  = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.asmr.one/"}
CJK  = re.compile(r'[぀-ヿ一-鿿]+')


def get(url):
    return json.loads(urllib.request.urlopen(
        urllib.request.Request(url, headers=HDR), timeout=20).read().decode("utf-8", "ignore"))


def num_id(rj):
    m = re.match(r'RJ0*(\d+)', rj or '')
    return m.group(1) if m else None


def clean_kw(t):
    t = re.sub(r'【[^】]*】|\[[^\]]*\]|（[^）]*）|\([^)]*\)|~[^~]*~', ' ', t or '')
    t = re.sub(r'[♡♥💘🍬🍨_/／\\]+', ' ', t)
    return re.sub(r'\s+', ' ', t).strip()


def search_rj(title):
    kw = clean_kw(title)[:40]
    if not kw:
        return None
    try:
        d = get(f"{API}/search/{urllib.parse.quote(kw)}?order=dl_count&sort=desc&page=1")
        works = (d.get("works") if isinstance(d, dict) else None) or []
        return works[0].get("source_id") if works else None
    except Exception:
        return None


def names(lst):
    return [x.get("name") if isinstance(x, dict) else x for x in (lst or []) if x]


def list_creators(root):
    return [d for d in os.listdir(root)
            if os.path.isdir(os.path.join(root, d)) and not d.startswith(("_", ".")) and d != "DLsite"]


def match_vt(vas, creators):
    hits = []
    for c in creators:
        cj = "".join(CJK.findall(c))
        if len(cj) < 2:
            continue
        for v in vas:
            vj = re.sub(r'\s+', '', v or '')
            if cj in vj or vj in cj:
                hits.append(c)
                break
    return hits


def known_rj_set():
    """All RJ codes already in the local catalog (products + purchase list)."""
    rjs = set()
    if os.path.exists(PROD):
        for p in json.load(open(PROD, encoding="utf-8")).get("products", []):
            if p.get("rj"):
                rjs.add(p["rj"])
    if os.path.exists(PUR):
        for p in json.load(open(PUR, encoding="utf-8")).get("purchases", []):
            if p.get("rj"):
                rjs.add(p["rj"])
    return rjs


def circle_new_works(circle_id, known_rjs, sleep=0.8, pages=3):
    """Query asmr.one for a circle's recent works; return those not in known_rjs."""
    new = []
    for pg in range(1, pages + 1):
        try:
            d = get(f"{API}/works?circleId={circle_id}&order=create_date&sort=desc&page={pg}&per_page=50")
            works = d.get("works", []) if isinstance(d, dict) else (d if isinstance(d, list) else [])
        except Exception:
            break
        if not works:
            break
        for w in works:
            rj = w.get("source_id")
            if rj and rj not in known_rjs:
                new.append({"rj": rj, "title": w.get("title", ""), "release": w.get("release", ""),
                            "nsfw": w.get("nsfw", False), "circle_id": circle_id,
                            "asmr_url": f"https://www.asmr.one/work/{rj}"})
        time.sleep(sleep)
    return new


def cmd_new_releases(sleep):
    """Check all known circles for unreleased/uncatalogued works. SCOUT acquisition list."""
    if not os.path.exists(OUT):
        print("run asmr_one.py (enrich) first to build _asmrone.json with circle IDs")
        return
    ao = json.load(open(OUT, encoding="utf-8"))
    # collect unique circle IDs from enriched works
    circles = {}
    for rj, info in ao.get("works", {}).items():
        cid = info.get("circle_id")
        cname = info.get("circle_name", "")
        if cid:
            circles.setdefault(cid, {"name": cname, "rjs": []})
            circles[cid]["rjs"].append(rj)

    known = known_rj_set()
    all_new = []
    print(f"checking {len(circles)} known circles for new releases ...", flush=True)
    for cid, ci in sorted(circles.items()):
        new = circle_new_works(cid, known, sleep)
        if new:
            print(f"  circle {ci['name'] or cid}: {len(new)} NEW", flush=True)
            for w in new:
                print(f"    {w['rj']}  [{w['release']}]  {'[R18]' if w['nsfw'] else ''}  {w['title'][:60]}", flush=True)
            all_new.extend(new)
        else:
            print(f"  circle {ci['name'] or cid}: up to date", flush=True)
        time.sleep(sleep)

    if all_new:
        npath = os.path.join(DLDIR, "_new_releases.json")
        json.dump({"checked": time.strftime("%Y-%m-%d %H:%M"), "new": all_new},
                  open(npath, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"\n{len(all_new)} new works -> {npath}  (SCOUT acquisition targets)", flush=True)
    else:
        print("\nall circles up to date — no new releases found", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--sleep", type=float, default=1.0)
    ap.add_argument("--new-releases", action="store_true",
                    help="check known circles for new works not in the catalog")
    a = ap.parse_args()

    if a.new_releases:
        cmd_new_releases(a.sleep)
        return

    data = json.load(open(PROD, encoding="utf-8"))
    prods = data.get("products", [])
    creators = list_creators(ROOT)
    ao, done, resolved, taghits = {}, 0, 0, 0
    for p in prods:
        rj = p.get("rj")
        if not rj:
            rj = search_rj(p.get("title"))
            if rj:
                p["rj"] = rj
                p["url"] = f"https://www.dlsite.com/maniax/work/=/product_id/{rj}.html"
                resolved += 1
                time.sleep(a.sleep)
        nid = num_id(rj)
        if not nid:
            continue
        try:
            d = get(f"{API}/workInfo/{nid}")
        except Exception as e:
            print(f"  {rj}: {e!r}", flush=True)
            continue
        tags = names(d.get("tags"))
        vas = names(d.get("vas"))
        taghits += len(tags)
        p["asmrTags"] = tags
        p["genres"] = sorted(set((p.get("genres") or []) + tags))
        if vas and not p.get("voiceActors"):
            p["voiceActors"] = vas
        p["rating"] = d.get("rate_average_2dp")
        p["dlCount"] = d.get("dl_count")
        p["coverUrl"] = d.get("mainCoverUrl")
        p["hasSubtitle"] = d.get("has_subtitle")
        p["nsfw"] = d.get("nsfw", False)
        p["release"] = d.get("release") or p.get("date")
        p["asmrUrl"] = d.get("source_url")
        # store circle info for the new-releases monitor
        circle = d.get("circle") or {}
        if not p.get("maker") and circle.get("name"):
            p["maker"] = circle["name"]
        vt = match_vt(vas or p.get("voiceActors") or [], creators)
        if vt:
            p["vtubers"] = sorted(set((p.get("vtubers") or []) + vt))
        p["isVtuber"] = bool(p.get("isVtuber")) or any(
            str(t).lower() in ("vtuber", "バーチャルyoutuber") for t in tags)
        ao[rj] = {"tags": tags, "vas": vas, "rating": p["rating"], "dl": p["dlCount"],
                  "nsfw": p["nsfw"],
                  "circle_id": circle.get("id"), "circle_name": circle.get("name", "")}
        print(f"  {rj}  tags={len(tags)} vas={len(vas)} rating={p['rating']} dl={p['dlCount']}"
              f" {'[R18]' if p['nsfw'] else ''} {'[VT]' if p['isVtuber'] else ''}", flush=True)
        done += 1
        if a.limit and done >= a.limit:
            break
        time.sleep(a.sleep)

    data["updated"] = time.strftime("%Y-%m-%d %H:%M")
    json.dump(data, open(PROD, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    json.dump({"works": ao, "updated": data["updated"]},
              open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\nasmr.one: enriched {done} works · resolved {resolved} new RJ via search"
          f" · {taghits} tag hits -> {OUT}", flush=True)


if __name__ == "__main__":
    main()
