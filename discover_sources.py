#!/usr/bin/env python3
"""
discover_sources.py -- roster source researcher. For each creator, web-searches for
their associated accounts (X/Twitter, Niconico, YouTube, Fanbox, Ci-en, Fantia,
Twitcasting, DLsite) and collects clean profile links. Offloads manual link-hunting.

High-confidence matches (handle / subdomain / title contains a name token) are MERGED
into <creator>/_sources.txt; every candidate (with the query + title that surfaced it)
is written to <creator>/_links_found.json for review. Uses the keyless DuckDuckGo
search in wiki_refs -- no LLM needed, so it's fast and runs even while the GPU is busy.

  python discover_sources.py --root "D:\\...\\Asmr" [--creators "A|B"] [--per-query 6]
"""
import os, sys, re, json, glob, argparse, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths
from search_service import web_search
try:
    sys.path.insert(0, paths.require_wiki_skill("wiki_refs.py"))
    import wiki_refs
except (FileNotFoundError, ImportError):
    wiki_refs = None

DECORATION = re.compile(r"[⚜💎♡☆★🐾🎃🍬🍨🍦🎀✨💕🌙☀-➿\U0001f000-\U0001faff]")
# True if wiki_refs loaded X cookies (controls whether X profile expansion runs)
_X_COOKIE_LOADED = bool(getattr(wiki_refs, '_X_COOKIE_HDR', ''))

# ---------------------------------------------------------------------------
# Batch URL cache -- a large playlist ingest can queue 30-50+ new creators in one
# sandbox_research.py --research run. Shared aggregator/hub pages (an agency lit.link,
# a group Discord/X) get discovered independently per creator and would otherwise be
# fetched once per creator that references them. Cache by URL (not by creator), on
# disk so a second big ingest days later still benefits. TTL so stale hub content
# doesn't get reused forever; a creator's own PRIMARY pages are never routed through
# this cache -- only the aggregator/x-profile EXPANSION fetches below are.
# ---------------------------------------------------------------------------
_URL_CACHE_TTL_SEC = 30 * 86400   # 30 days


def _url_cache_path(root):
    return os.path.join(paths.DATA, "sandbox", "url_cache.json")


def _load_url_cache(root):
    p = _url_cache_path(root)
    try:
        return json.load(open(p, encoding="utf-8"))
    except Exception:
        return {}


def _save_url_cache(root, cache):
    p = _url_cache_path(root)
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        json.dump(cache, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    except Exception:
        pass


def _cache_get(cache, key):
    entry = cache.get(key)
    if not entry:
        return None
    if time.time() - entry.get("ts", 0) > _URL_CACHE_TTL_SEC:
        return None
    return entry.get("value")


def _cache_put(cache, key, value):
    cache[key] = {"ts": time.time(), "value": value}

# ---------------------------------------------------------------------------
# Aggregator pattern registry — loaded from _data/aggregator_patterns.json.
# The local AI can append new entries to that file to teach the pipeline about
# new link-hub sites (fanme, lit.link, carrd, linktree, etc.) without touching
# this script.  fetch_links=true means raw-HTML link extraction is attempted;
# false means the URL is captured as a root source only (e.g. login-gated).
# ---------------------------------------------------------------------------
_AGG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_data", "aggregator_patterns.json")
_AGG_PATTERNS: list = []

def _load_agg_patterns():
    global _AGG_PATTERNS
    try:
        _AGG_PATTERNS = json.load(open(_AGG_FILE, encoding="utf-8"))
    except Exception as e:
        print(f"[aggregator_patterns] could not load {_AGG_FILE}: {e}", file=sys.stderr)

_load_agg_patterns()


def _match_aggregator(url):
    """Return (norm_url, fetch_links) if url matches a known aggregator pattern, else (None, False)."""
    u = url.split("?")[0].rstrip("/")
    for p in _AGG_PATTERNS:
        m = re.match(p["regex"], u, re.I)
        if not m:
            continue
        handle = m.group(1)
        # carrd subdomain blocklist
        if p.get("subdomain_as_handle") and handle in p.get("subdomain_blocklist", []):
            continue
        norm = p["norm"].replace("{0}", handle)
        return norm, bool(p.get("fetch_links", False))
    return None, False
CJK = r"぀-ヿ㐀-鿿ｦ-ﾝ々ー"


def names(folder):
    base = DECORATION.sub("", os.path.basename(folder)).strip()
    jp_runs = re.findall(r"[" + CJK + r"]+", base)
    jp = max(jp_runs, key=len) if jp_runs else ""
    mlat = re.match(r"^[A-Za-z][A-Za-z\s'.]+", base)
    latin = re.sub(r"\s*-\s*$", "", mlat.group(0).strip()) if mlat else ""
    return jp, latin


def clean_profile(url):
    u = url.split("?")[0].rstrip("/")
    m = re.match(r"https?://(?:www\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{2,20})$", u)
    if m and m.group(1).lower() not in ("i", "home", "search", "intent", "hashtag", "explore", "share", "compose"):
        return ("x", "https://x.com/" + m.group(1))
    m = re.match(r"https?://([a-z0-9][a-z0-9-]+)\.fanbox\.cc", u)
    if m:
        return ("fanbox", "https://%s.fanbox.cc/" % m.group(1))
    m = re.match(r"https?://(?:www\.)?youtube\.com/(@[A-Za-z0-9_.\-]+)", u)
    if m:
        return ("youtube", "https://www.youtube.com/" + m.group(1))
    m = re.match(r"https?://nicochannel\.jp/([A-Za-z0-9_-]+)", u)
    if m:
        return ("niconico", "https://nicochannel.jp/" + m.group(1))
    m = re.search(r"(?:sp\.)?ch\.nicovideo\.jp/([A-Za-z0-9_-]+)", u)
    if m:
        return ("niconico", "https://ch.nicovideo.jp/" + m.group(1))
    m = re.match(r"https?://ci-en\.(?:net|dlsite\.com)/creator/(\d+)", u)
    if m:
        return ("cien", "https://ci-en.net/creator/" + m.group(1))
    m = re.match(r"https?://fantia\.jp/(?:fanclubs/)?(\d+)", u)
    if m:
        return ("fantia", "https://fantia.jp/fanclubs/" + m.group(1))
    m = re.match(r"https?://(?:[a-z]+\.)?twitcasting\.tv/([A-Za-z0-9_]+)$", u)
    if m:
        return ("twitcasting", "https://twitcasting.tv/" + m.group(1))
    m = re.match(r"https?://(?:www\.)?dlsite\.com/.+?/(maker|circle)/=/maker_id/(RG\d+)", u)
    if m:
        return ("dlsite", u)
    # link aggregators — pattern list is data-driven (_data/aggregator_patterns.json)
    norm, _ = _match_aggregator(u)
    if norm:
        return ("aggregator", norm)
    return (None, None)


def confident(plat, prof, jp, latin, title):
    toks = [t.lower() for t in re.split(r"[\s_]+", latin) if len(t) > 2]
    hay = (prof + " " + (title or "")).lower()
    if jp and jp in (title or ""):
        return True
    return any(t in hay for t in toks) if toks else False


def discover(cdir, per_query, root=None, url_cache=None):
    root = root or os.path.dirname(os.path.abspath(cdir))
    url_cache = url_cache if url_cache is not None else _load_url_cache(root)
    jp, latin = names(cdir)
    qbase = jp or latin
    if not qbase:
        return jp, latin, {}
    queries = [f"{qbase} ASMR", f"{qbase} twitter X", f"{qbase} fanbox ci-en fantia",
               f"{qbase} niconico youtube", f"{qbase} lit.link linktree carrd"]
    if latin and latin != qbase:
        queries.append(f"{latin} ASMR vtuber")
    cand = {}  # profile -> dict(platform, via, title, confident)
    for qy in queries:
        try:
            for r in web_search(qy, n=per_query):
                plat, prof = clean_profile(r.get("url", ""))
                if not prof or prof in cand:
                    continue
                cand[prof] = dict(platform=plat, via=qy, title=(r.get("title", "") or "")[:90],
                                  confident=confident(plat, prof, jp, latin, r.get("title", "")))
        except Exception as e:
            print(f"    ! search '{qy}': {e!r}")
        time.sleep(1.0)

    # expand aggregator pages: fetch each one that allows link extraction and harvest
    # all platform links from the HTML in one shot — treated as confident because
    # they come directly from the creator's own hub page.
    # fetch_links=false entries (e.g. login-gated fanme) are still kept in cand as
    # root sources but are not expanded.
    for agg_url, agg_d in [(p, d) for p, d in list(cand.items()) if d["platform"] == "aggregator"]:
        if not agg_d["confident"]:
            continue
        _, do_fetch = _match_aggregator(agg_url)
        if not do_fetch:
            continue
        cache_key = f"agg:{agg_url}"
        links = _cache_get(url_cache, cache_key)
        if links is None:
            try:
                links = wiki_refs.fetch_aggregator_links(agg_url) if wiki_refs else []
                _cache_put(url_cache, cache_key, links)
                time.sleep(0.5)
            except Exception as e:
                print(f"    ! aggregator expand '{agg_url}': {e!r}")
                links = []
        for link in links:
            plat2, prof2 = clean_profile(link)
            if prof2 and prof2 not in cand:
                cand[prof2] = dict(platform=plat2, via=f"aggregator:{agg_url}",
                                   title="", confident=True)

    # expand X profile pages via authenticated API: the bio website + bio links often
    # point to lit.link/fanme/ci-en and act as a secondary aggregator, and recent tweets
    # surface work announcement URLs (DLsite, Booth, ci-en, stream links).
    if _X_COOKIE_LOADED:
        for x_url in [p for p, d in list(cand.items())
                      if d["platform"] == "x" and d["confident"]]:
            xm = re.match(r'https?://(?:www\.)?x\.com/([A-Za-z0-9_]+)', x_url)
            if not xm:
                continue
            handle = xm.group(1)
            try:
                prof_key, tweets_key = f"xprof:{handle}", f"xtweets:{handle}"
                prof = _cache_get(url_cache, prof_key)
                if prof is None:
                    prof = wiki_refs.x_profile(handle) or {}
                    _cache_put(url_cache, prof_key, prof)
                    time.sleep(0.4)
                if prof:
                    for bio_url in filter(None, [prof.get("website")] + prof.get("bio_urls", [])):
                        plat2, prof2 = clean_profile(bio_url)
                        if prof2 and prof2 not in cand:
                            cand[prof2] = dict(platform=plat2, via=f"x_profile:{x_url}",
                                               title="", confident=True)
                # also harvest URLs from recent tweets (work announcement URLs; same handle
                # queried twice in one batch -- e.g. a triage variant -- reuses the cached list)
                tweets = _cache_get(url_cache, tweets_key)
                if tweets is None:
                    tweets = wiki_refs.x_tweets(handle, max_tweets=30)
                    _cache_put(url_cache, tweets_key, tweets)
                    time.sleep(0.4)
                for tw in tweets:
                    for tw_url in tw.get("urls", []):
                        plat2, prof2 = clean_profile(tw_url)
                        if prof2 and prof2 not in cand:
                            cand[prof2] = dict(platform=plat2, via=f"x_tweet:{x_url}",
                                               title="", confident=True)
            except Exception as e:
                print(f"    ! x_profile expand '{x_url}': {e!r}")

    _save_url_cache(root, url_cache)
    return jp, latin, cand


def merge_sources(cdir, jp, latin, cand):
    sp = paths.creator_file(cdir, "_sources.txt", make=True)
    existing = []
    if os.path.exists(sp):
        existing = [l.rstrip("\n") for l in open(sp, encoding="utf-8", errors="ignore")]
    have = set(l.strip().rstrip("/") for l in existing if l.strip() and not l.startswith("#"))
    # aggregators first (as root/index comment), then platform links
    add = [p for p, d in sorted(cand.items(), key=lambda x: (x[1]["platform"] != "aggregator", x[0]))
           if d["confident"] and p.rstrip("/") not in have]
    if not existing:
        existing = [f"# Reference sources for {os.path.basename(cdir)} (ASMR).",
                    "# Auto-discovered by discover_sources.py + curated."]
    if add:
        existing += sorted(add)
        with open(sp, "w", encoding="utf-8") as f:
            f.write("\n".join(existing) + "\n")
    json.dump({"names": [jp, latin], "candidates": cand}, open(paths.creator_file(cdir, "_links_found.json", make=True), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    return add


def _selftest():
    """Offline test of the url_cache primitives only (load/save/get/put/TTL) -- no network,
    no real creator data. discover()'s web_search/fetch_aggregator_links/x_profile calls hit
    live external APIs and aren't exercised here."""
    import tempfile, shutil
    d = tempfile.mkdtemp(prefix="discover_cache_")
    try:
        cache = _load_url_cache(d)          # no file yet -> empty
        ok = cache == {}
        _cache_put(cache, "agg:https://example.com/hub", ["https://x.com/a", "https://x.com/b"])
        ok &= _cache_get(cache, "agg:https://example.com/hub") == ["https://x.com/a", "https://x.com/b"]
        ok &= _cache_get(cache, "agg:missing") is None
        _save_url_cache(d, cache)
        reloaded = _load_url_cache(d)        # simulates the next creator's subprocess picking it up
        ok &= _cache_get(reloaded, "agg:https://example.com/hub") == ["https://x.com/a", "https://x.com/b"]
        # TTL: an entry older than the window is treated as a miss
        reloaded["agg:stale"] = {"ts": time.time() - _URL_CACHE_TTL_SEC - 10, "value": ["old"]}
        ok &= _cache_get(reloaded, "agg:stale") is None
        print(f"selftest: {'PASS' if ok else 'FAIL'}")
        return 0 if ok else 1
    finally:
        shutil.rmtree(d, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="")
    ap.add_argument("--creators", default="", help="'|'-separated; default = all")
    ap.add_argument("--per-query", type=int, default=6)
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        raise SystemExit(_selftest())
    if not a.root:
        ap.error("the following arguments are required: --root")
    want = [c.strip() for c in a.creators.split("|") if c.strip()]
    creators = want or [d for d in os.listdir(a.root)
                        if os.path.isdir(os.path.join(a.root, d)) and not d.startswith(("_", ".")) and d != "DLsite"]
    print(f"=== discovering sources for {len(creators)} creators ===")
    url_cache = _load_url_cache(a.root)   # loaded once, reused + persisted across this whole batch
    for c in creators:
        cdir = os.path.join(a.root, c)
        if not os.path.isdir(cdir):
            continue
        jp, latin, cand = discover(cdir, a.per_query, root=a.root, url_cache=url_cache)
        added = merge_sources(cdir, jp, latin, cand)
        conf = [p for p, d in cand.items() if d["confident"]]
        print(f"  {c[:30]:30} found {len(cand):2} ({len(conf)} confident) -> +{len(added)} to _sources.txt")
        for p in sorted(conf):
            print(f"        {cand[p]['platform']:11} {p}")
    print("done")


if __name__ == "__main__":
    main()
