#!/usr/bin/env python3
r"""
dlsite_grab.py -- use the owner's OWN logged-in DLsite cookies to pull their authoritative PURCHASE
list (every RJ code they bought). That maps the local DLsite folders to real DLsite works far more
completely than keyword search, and fills missing RJ codes in _products.json so dlsite_research.py
can then enrich every owned work with full circle / voice-actor / genre data for the wiki.

Owner's own account, local only, gentle (rate-limited). Cookie VALUES are never printed.

  python dlsite_grab.py --cookies "C:\Users\owner\Downloads\www.dlsite.com_cookies.txt"
  python dlsite_grab.py --cookies <file> --max-pages 2     # quick auth test
"""
import os, re, sys, json, time, argparse, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cookie_liveness
import paths

ROOT = paths.ROOT
DLDIR = os.path.join(paths.WIKI, "DLsite")
PROD = os.path.join(DLDIR, "_products.json")
PUR = os.path.join(DLDIR, "_purchases.json")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
_DEFAULT_COOKIES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_secrets", "dlsite_cookies.txt")


def load_cookies(path):
    jar = {}
    for ln in open(path, encoding="utf-8", errors="ignore"):
        ln = ln.rstrip("\n")
        if ln.startswith("#HttpOnly_"):
            ln = ln[len("#HttpOnly_"):]
        elif not ln or ln.startswith("#"):
            continue
        f = ln.split("\t")
        if len(f) >= 7 and "dlsite.com" in f[0]:
            jar[f[5]] = f[6]
    return "; ".join(f"{k}={v}" for k, v in jar.items()), jar


def get(url, cookie):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Cookie": cookie, "Accept-Language": "ja,en"})
    return urllib.request.urlopen(req, timeout=25).read().decode("utf-8", "ignore")


def clean_kw(title):
    t = re.sub(r'【[^】]*】|\[[^\]]*\]|（[^）]*）|\([^)]*\)|~[^~]*~', ' ', title or '')
    t = re.sub(r'[♡♥💘🍬🍨_/／\\]+', ' ', t)
    return re.sub(r'\s+', ' ', t).strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cookies", default=_DEFAULT_COOKIES,
                    help="Netscape cookies.txt from dlsite.com (default: _secrets/dlsite_cookies.txt)")
    ap.add_argument("--max-pages", type=int, default=40)
    ap.add_argument("--sleep", type=float, default=1.5)
    a = ap.parse_args()
    # liveness pre-flight: a dead login cookie should fail here in 0s, not mid-crawl.
    # The response-HTML login check below stays as the runtime backstop.
    login = [c for c in cookie_liveness.parse_netscape(a.cookies)
             if c["name"] in ("dlloginjp", "loginchecked") and c["expires"] > 0]
    if login and max(c["expires"] for c in login) <= time.time():
        print("cookies EXPIRED (dlloginjp/loginchecked past expiry) — re-export www.dlsite.com "
              "cookies from the browser before crawling", flush=True)
        return
    cookie, jar = load_cookies(a.cookies)
    logged_in = any(k in jar for k in ("dlloginjp", "loginchecked"))
    print(f"cookies: {len(jar)} for dlsite.com · logged-in markers: {logged_in}", flush=True)

    buys = {}   # rj -> title
    crawl_failed = False  # auth/network failure ≠ "owner owns nothing" — never write an empty list over real data
    for page in range(1, a.max_pages + 1):
        url = f"https://www.dlsite.com/maniax/mypage/userbuy/=/sort/1/order/1/page/{page}"
        try:
            html = get(url, cookie)
        except Exception as e:
            print(f"  page {page}: {e!r}", flush=True)
            crawl_failed = True
            break
        rjs = re.findall(r'/product_id/(RJ\d{6,})\.html', html)
        if not rjs:
            if page == 1 and ('loginForm' in html or 'mypage/login' in html or 'ログイン' in html):
                print("  NOT logged in — the cookies look expired; re-export www.dlsite.com cookies", flush=True)
                crawl_failed = True
            else:
                print(f"  page {page}: no works (end of list)", flush=True)
            break
        for rj, t in re.findall(r'/product_id/(RJ\d{6,})\.html"[^>]*>\s*([^<]{2,160})</a>', html):
            buys.setdefault(rj, t.strip())
        for rj in rjs:
            buys.setdefault(rj, "")
        print(f"  page {page}: +{len(set(rjs))} works (total {len(buys)})", flush=True)
        time.sleep(a.sleep)

    if crawl_failed and not buys:
        print("\ncrawl failed with nothing collected — leaving the existing "
              f"{os.path.basename(PUR)} untouched", flush=True)
        return
    os.makedirs(DLDIR, exist_ok=True)
    json.dump({"purchases": [{"rj": k, "title": v} for k, v in buys.items()],
               "count": len(buys), "updated": time.strftime("%Y-%m-%d %H:%M")},
              open(PUR, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\nowner owns {len(buys)} DLsite works -> {PUR}", flush=True)

    # backfill missing RJ codes in the local product list by fuzzy title match
    if os.path.exists(PROD) and buys:
        data = json.load(open(PROD, encoding="utf-8"))
        prods = data.get("products", [])
        bykw = [(rj, clean_kw(t)) for rj, t in buys.items() if t]
        filled = 0
        for p in prods:
            if p.get("rj"):
                continue
            kw = clean_kw(p.get("title", ""))
            if len(kw) < 4:
                continue
            for rj, bkw in bykw:
                if bkw and (kw in bkw or bkw in kw):
                    p["rj"] = rj
                    p["url"] = f"https://www.dlsite.com/maniax/work/=/product_id/{rj}.html"
                    filled += 1
                    break
        if filled:
            json.dump(data, open(PROD, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"backfilled {filled} previously-unresolved RJ codes in _products.json", flush=True)


if __name__ == "__main__":
    main()
