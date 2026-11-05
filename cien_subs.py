#!/usr/bin/env python3
r"""
cien_subs.py -- read the owner's ci-en subscription history via the vaulted cookie and list every
creator he supports: the master "hunt list" for grabbing/preserving back-catalogs. IDs + names only,
saved to _data/cien_subs.json. His own account; gentle (one request per page).
"""
import http.cookiejar, urllib.request, re, os, sys, json

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths
ROOT = paths.ROOT   # library root via paths.py (app no longer lives inside the library, 2026-09-10)
CK = os.path.join(SUB, "_secrets", "cookies", "ci-en.net_cookies.txt")

cj = http.cookiejar.MozillaCookieJar(CK)
cj.load(ignore_discard=True, ignore_expires=True)
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
op.addheaders = [("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")]

PAGES = [
    "https://ci-en.net/mypage/subscription/history",
    "https://ci-en.net/mypage/subscription",
    "https://ci-en.net/mypage/subscription/history?page=2",
]
found = {}
total_html = 0
for url in PAGES:
    try:
        html = op.open(url, timeout=25).read().decode("utf-8", "ignore")
    except Exception as e:
        print(f"[ERR] {url} -> {e}", file=sys.stderr); continue
    total_html += len(html)
    for cid in re.findall(r'/creator/(\d+)', html):
        found.setdefault(cid, None)
    # names: a creator link whose inner text isn't a placeholder
    for cid, name in re.findall(r'/creator/(\d+)[^>]*>\s*([^<\n]{2,50})', html):
        nm = name.strip()
        if nm and not nm.startswith("0000") and "creator" not in nm.lower():
            found[cid] = nm

print(f"fetched {total_html} bytes; subscribed creators: {len(found)}")
for cid, name in sorted(found.items(), key=lambda x: int(x[0])):
    print(f"  {cid:>7}  {name or '(name not in list — fetch /creator/'+cid+')'}")

out = os.path.join(paths.DATA, "cien_subs.json")
json.dump({"creators": found}, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print(f"\n-> {out}")
if not found:
    print("\n(no creators parsed — auth may be ci-en.dlsite.com-only, or the page structure differs.\n"
          " A snippet to diagnose:)", file=sys.stderr)
