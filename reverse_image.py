#!/usr/bin/env python3
r"""
reverse_image.py -- identify a VTuber / ASMR creator from their ART (cover, thumbnail, fanart) by
reverse image search. Handles/names are often ambiguous across creators; the artwork is not. The
local AI calls this when a name isn't distinctive enough, to pin down exactly who a creator is and
find their real socials. Returns candidate source URLs + character/artist names + similarity. Feeds
the research + the curated gallery (#24).

Engines: SauceNAO (best; set SAUCENAO_API_KEY, free tier = 100/day) with a keyless ascii2d fallback
(strong on pixiv/twitter Japanese art). Gentle: one request per call.

  python reverse_image.py "path\to\cover.jpg"
  python reverse_image.py "cover.jpg" --json
"""
import os, sys, re, json, argparse


def saucenao(path, key):
    import requests
    with open(path, "rb") as f:
        r = requests.post("https://saucenao.com/search.php",
                          params={"api_key": key, "output_type": 2, "numres": 6, "db": 999},
                          files={"file": f}, timeout=30)
    d = r.json()
    out = []
    for res in d.get("results", []):
        h = res.get("header", {}); dat = res.get("data", {})
        out.append({"similarity": float(h.get("similarity", 0) or 0),
                    "source": (dat.get("ext_urls") or [""])[0],
                    "title": dat.get("title") or dat.get("source") or "",
                    "author": dat.get("member_name") or dat.get("author_name") or dat.get("creator") or "",
                    "engine": "saucenao"})
    return out


def ascii2d(path):
    import requests
    s = requests.Session(); s.headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
    home = s.get("https://ascii2d.net/", timeout=20).text
    m = re.search(r'name="authenticity_token"\s+value="([^"]+)"', home)
    tok = m.group(1) if m else ""
    with open(path, "rb") as f:
        r = s.post("https://ascii2d.net/search/file", data={"authenticity_token": tok},
                   files={"file": f}, timeout=30, allow_redirects=True)
    out = []
    for box in re.findall(r'<div class="detail-box[^"]*">(.*?)</div>\s*</div>', r.text, re.S):
        link = re.search(r'href="(https?://(?:www\.)?(?:pixiv|twitter|x|fanbox|booth|danbooru)[^"]+)"', box)
        name = re.search(r'>([^<>]{2,60})</a>', box)
        if link:
            out.append({"similarity": 0, "source": link.group(1), "title": (name.group(1).strip() if name else ""), "author": "", "engine": "ascii2d"})
        if len(out) >= 6:
            break
    return out


def vault_key(name):
    # read an API key from the secrets vault (_secrets/api_keys.json) or the environment
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_secrets", "api_keys.json")
    if os.path.exists(p):
        try:
            return (json.load(open(p, encoding="utf-8")).get(name) or "").strip()
        except Exception:
            pass
    return os.environ.get(name.upper(), "")


def identify(path):
    key = vault_key("saucenao") or os.environ.get("SAUCENAO_API_KEY", "")
    res = []
    if key:
        try: res = saucenao(path, key)
        except Exception as e: print(f"[saucenao] {e}", file=sys.stderr)
    if not res:
        try: res = ascii2d(path)   # often 403s (anti-bot) — see --detour for the browser route
        except Exception as e: print(f"[ascii2d] {e}", file=sys.stderr)
    return sorted(res, key=lambda x: -x.get("similarity", 0))


def detour_urls(img):
    # The DETOUR SHEET: browser reverse-search routes for when scripted engines are blocked (ascii2d
    # 403s, Google/Yandex anti-bot). If `img` is a PUBLIC http(s) URL (e.g. a booth.pximg cover, a
    # pixiv/X post) these are one-click; for a local file, open the site and drop the image in. The
    # Claude browser extension can run these in a real browser and feed the answer back (the Kemono trick).
    from urllib.parse import quote
    pub = img if img.startswith("http") else None
    u = (lambda tmpl: tmpl.format(quote(pub, safe="")) if pub else None)
    return {
        "SauceNAO":    u("https://saucenao.com/search.php?url={}")              or "https://saucenao.com  (upload the file)",
        "Google Lens": u("https://lens.google.com/uploadbyurl?url={}")          or "https://lens.google.com  (upload the file)",
        "Yandex":      u("https://yandex.com/images/search?rpt=imageview&url={}") or "https://yandex.com/images  (upload the file)",
        "ascii2d":     u("https://ascii2d.net/search/url/{}")                   or "https://ascii2d.net  (upload the file)",
        "TinEye":      u("https://tineye.com/search?url={}")                    or "https://tineye.com  (upload the file)",
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("image", help="local file path, or a public http(s) image URL")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--detour", action="store_true",
                    help="skip the scripted engines and just print the browser DETOUR SHEET")
    a = ap.parse_args()
    is_url = a.image.startswith("http")
    if not is_url and not os.path.exists(a.image):
        print(f"no such image: {a.image}"); sys.exit(2)

    if a.detour:
        d = detour_urls(a.image)
        if a.json:
            print(json.dumps(d, ensure_ascii=False, indent=1)); return
        print(f"detour sheet for {os.path.basename(a.image) if not is_url else a.image}:")
        for name, url in d.items():
            print(f"  {name:12} {url}")
        return

    res = identify(a.image)
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1)); return
    if not res:
        print("no matches — try the browser detour sheet:  python reverse_image.py <img> --detour")
        print("(a SauceNAO key in _secrets/api_keys.json gives far better hits)")
        for name, url in detour_urls(a.image).items():
            print(f"  {name:12} {url}")
        return
    print(f"candidates for {os.path.basename(a.image)}:")
    for r in res:
        sim = f"{r['similarity']:.0f}%" if r['similarity'] else "  - "
        print(f"  [{sim:>4}] {(r['author'] or r['title'] or '?')[:32]:32} {r['source']}")


if __name__ == "__main__":
    main()
