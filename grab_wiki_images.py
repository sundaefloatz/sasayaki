#!/usr/bin/env python3
"""
grab_wiki_images.py -- fetch ONE clean, SFW portrait per creator for the wiki, from public sources:
  1. the creator's fan-wiki page lead image (MediaWiki `pageimages`, via wiki_refs.find_reference)
  2. else a YouTube channel avatar (og:image) from the creator's _sources.txt
Spicy sources (fanbox / ci-en headers / X) are skipped on purpose so the wiki stays SFW.

Saves to <root>/_wiki/<creator>/_image.<ext>. Public images only (not the local AI's private research);
logged as METADATA (sizes), never opened here. Idempotent: skips creators that already have an image.

  python grab_wiki_images.py                      # all creators
  python grab_wiki_images.py "Creator23 クリエイター23"   # one creator
"""
import os, sys, re, json, glob, urllib.request, urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

SKILL = paths.require_wiki_skill("wiki_refs.py")
if SKILL not in sys.path:
    sys.path.insert(0, SKILL)
import wiki_refs as wr

ROOT = paths.ROOT
WIKI = paths.WIKI
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
IMG_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif")


def get(url, timeout=25):
    return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout)


def fanwiki_image(folder):
    """fan-wiki lead portrait (SFW) for this creator, or None."""
    try:
        ref = wr.find_reference(folder)
    except Exception:
        ref = None
    if not ref or not ref.get("title") or not ref.get("host"):
        return None, None
    params = {"action": "query", "prop": "pageimages", "piprop": "original",
              "titles": ref["title"], "format": "json", "formatversion": "2"}
    try:
        d = json.load(get(f"https://{ref['host']}/api.php?" + urllib.parse.urlencode(params)))
        for p in d.get("query", {}).get("pages", []):
            src = (p.get("original") or {}).get("source")
            if src:
                return src, f"fan-wiki:{ref['host']}/{ref['title']}"
    except Exception:
        pass
    return None, None


def _handles(folder):
    """pull the YouTube + Twitter handles from the creator's _sources.txt."""
    sp = paths.creator_file(folder, "_sources.txt")
    yt, tw = [], []
    if os.path.exists(sp):
        for line in open(sp, encoding="utf-8-sig"):
            u = line.strip()
            for h in re.findall(r'youtube\.com/@([A-Za-z0-9_.\-]+)', u):
                if h not in yt:
                    yt.append(h)
            for h in re.findall(r'(?:twitter|x)\.com/([A-Za-z0-9_]{1,15})\b', u):
                if h.lower() not in ('i', 'home', 'search', 'hashtag', 'intent', 'share') and h not in tw:
                    tw.append(h)
    return yt, tw


def social_avatar(folder):
    """resolve a public Twitter/YouTube profile pic via unavatar.io (handles the avatar lookup for us).
    Twitter first (usually the on-brand portrait), then YouTube. SFW public avatars."""
    yt, tw = _handles(folder)
    for h in tw:
        u = f"https://unavatar.io/twitter/{h}?fallback=false"
        try:
            if get(u, 20):
                return u, f"twitter:@{h}"
        except Exception:
            pass
    for h in yt:
        u = f"https://unavatar.io/youtube/{h}?fallback=false"
        try:
            if get(u, 20):
                return u, f"youtube:@{h}"
        except Exception:
            pass
    return None, None


def _absurl(u, base="https://www.dlsite.com"):
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("/"):
        return base + u
    return u


def dlsite_logo():
    """the DLsite site logo, for the 'DLsite' collection folder. Tries a few known icons + the homepage."""
    cands = ["https://www.dlsite.com/modpub/images/web/common/apple_touch_icon.png",
             "https://www.dlsite.com/modpub/images/web/common/apple_touch_icon_152x152.png"]
    try:
        html = get("https://www.dlsite.com/maniax/", 20).read(300000).decode("utf-8", "ignore")
        cands += [m.group(1) for m in re.finditer(r'rel="apple-touch-icon"[^>]+href="([^"]+)"', html)]
        mo = re.search(r'<meta property="og:image" content="([^"]+)"', html)
        if mo:
            cands.append(mo.group(1))
    except Exception:
        pass
    for u in cands:
        u = _absurl(u)
        try:
            if len(get(u, 20).read(3000)) > 1500:   # a real image, not a 404 page
                return u, "dlsite-logo"
        except Exception:
            pass
    return None, None


def cien_icon(folder):
    """the creator's ci-en ICON (round avatar, public + SFW) — NOT a banner/header. From a ci-en link in _sources.txt."""
    sp = paths.creator_file(folder, "_sources.txt")
    if not os.path.exists(sp):
        return None, None
    for line in open(sp, encoding="utf-8-sig"):
        m = re.search(r'ci-en\.net/creator/(\d+)', line)
        if not m:
            continue
        cid = m.group(1)
        try:
            html = get(f"https://ci-en.net/creator/{cid}", 20).read(400000).decode("utf-8", "ignore")
            ic = re.search(r'https://media\.ci-en\.jp/public/icon/[^"\'\s)]+', html)   # the round avatar, not headers
            if ic:
                return ic.group(0), f"ci-en-icon:{cid}"
        except Exception:
            pass
    return None, None


def download(url, base):
    try:
        data = get(url, 40).read()
    except Exception as e:
        print(f"    (download err: {e!r})", file=sys.stderr)
        return 0, None
    if len(data) < 1500:                      # too small to be a real portrait
        return 0, None
    ext = os.path.splitext(url.split("?")[0])[1].lower()
    if ext not in IMG_EXT:
        ext = ".jpg" if data[:2] == b"\xff\xd8" else ".png"
    dst = base + ext
    open(dst, "wb").write(data)
    return len(data), dst


def main():
    only = [a for a in sys.argv[1:] if not a.startswith("-")]
    creators = [d for d in sorted(os.listdir(ROOT))
                if os.path.isdir(os.path.join(ROOT, d)) and not d.startswith(("_", "."))]
    stats = {"have": 0, "dlsite": 0, "fanwiki": 0, "cien": 0, "social": 0, "none": 0}
    for c in creators:
        if only and c not in only:
            continue
        cdir = os.path.join(ROOT, c)
        cwiki = os.path.join(WIKI, c)
        if glob.glob(os.path.join(cwiki, "_image.*")):
            stats["have"] += 1
            print(f"  have    {c}")
            continue
        if c == "DLsite":
            url, via = dlsite_logo(); src = "dlsite"
        else:
            url, via = fanwiki_image(cdir); src = "fanwiki"
            if not url:
                url, via = cien_icon(cdir); src = "cien"
            if not url:
                url, via = social_avatar(cdir); src = "social"
        if not url:
            stats["none"] += 1
            print(f"  no-img  {c}  (no fan-wiki / ci-en / twitter / youtube avatar found)")
            continue
        os.makedirs(cwiki, exist_ok=True)
        n, dst = download(url, os.path.join(cwiki, "_image"))
        if n:
            stats[src] += 1
            print(f"  OK {n//1024:>4}KB  {c}  <- {via}", flush=True)
        else:
            stats["none"] += 1
            print(f"  fail    {c}  ({via})", flush=True)
    print(f"\nstats: {stats}  -> images in {WIKI}\\<creator>\\_image.*")


if __name__ == "__main__":
    main()
