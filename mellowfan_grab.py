#!/usr/bin/env python3
"""
mellowfan_grab.py -- download OpenRec-mirror member streams from mellow-fan.com.

mellow-fan (メローファン) is OpenRec's sibling fan-platform: same video IDs, same
catalog API shape, same CDN (media03.openrec.tv). Authenticated access rides
CUSTOM HEADERS on the apiv5 host, not just cookies: `access-token` + `uuid`, whose
values are pulled from the cookie file. The public catalog host needs cookies only.

Recipe :
  1. enumerate:  public.mellow-fan.com/external/api/v5/search-movies?channel_ids=<ch>
  2. streaming:  apiv5.mellow-fan.com/api/v5/movies/<id>/detail  -> items[0].media.url
  3. download:    yt-dlp the signed m3u8 with cookies + Referer/Origin headers

Tier gate (CRITICAL): media.url is null for videos your subscription tier doesn't
cover OR whose archive window has lapsed (a paid tier: live streams
only, archive viewing expires at end of each video's publish month). The script
reports tier-gated nulls as GATED instead of erroring — see --report-gated.

Output naming: YYYY-MM-DD_Title_id.ext  (Sasayaki convention; same as openrec_grab)

Usage:
  python mellowfan_grab.py creator-handle
  python mellowfan_grab.py creator-handle --output "D:\\ASMR\\Creator30 クリエイター30"
  python mellowfan_grab.py creator-handle --dry-run            # list only, no download
  python mellowfan_grab.py creator-handle --new                # only videos newer than last run
  python mellowfan_grab.py creator-handle --since 2026-07-01   # only videos on/after a date
  python mellowfan_grab.py creator-handle --ids 12rodnn1lzn,em8xv115kr2   # specific IDs only
  python mellowfan_grab.py creator-handle --limit 5 --sleep 3
  python mellowfan_grab.py creator-handle --report-gated      # also list tier-gated (media=null) videos
"""
import os, sys, re, json, time, argparse, subprocess, urllib.request, urllib.error
import paths
from pathlib import Path

SASAYAKI = Path(__file__).parent
DEFAULT_COOKIES = SASAYAKI / "_secrets" / "cookies" / "www.mellow-fan.com_cookies.txt"
# legacy fallback: the owner sometimes drops the cookie at top-level _secrets/
DEFAULT_COOKIES_FALLBACK = SASAYAKI / "_secrets" / "www.mellow-fan.com_cookies.txt"
DEFAULT_OUTPUT_ROOT = Path(paths.ROOT)

PUBLIC_API = (
    "https://public.mellow-fan.com/external/api/v5/search-movies"
    "?channel_ids={channel}&include_live=true&include_upload=true"
    "&onair_status=2&include_deleted=false&sort=published_at&page={page}"
)
DETAIL_API = "https://apiv5.mellow-fan.com/api/v5/movies/{mid}/detail"
_REFERER = "https://www.mellow-fan.com/"
_ORIGIN = "https://www.mellow-fan.com"
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
# last-run watermark: per-channel file in output dir, holds newest published_at seen
WATERMARK_NAME = "_mellowfan_last_run.json"


def _resolve_cookies(path):
    p = Path(path)
    if p.exists():
        return p
    if path == DEFAULT_COOKIES and DEFAULT_COOKIES_FALLBACK.exists():
        return DEFAULT_COOKIES_FALLBACK
    return p  # let the caller's exists() check raise the clear error


def _cookie_values(path, names=("access_token", "uuid")):
    """Pull named cookie VALUES from a Netscape cookies.txt (used as auth headers)."""
    out = {}
    for line in open(path, encoding="utf-8"):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        f = s.split("\t")
        if len(f) < 7:
            continue
        if f[5] in names and f[5] not in out:
            out[f[5]] = f[6]
    return out


def _api_get(url, cookies_path=None, auth_headers=False):
    """GET a mellow-fan API URL. cookies_path -> cookie jar; auth_headers -> add access-token/uuid."""
    headers = {"User-Agent": _UA, "Referer": _REFERER,
                "x-lang": "ja", "content-type": "application/json"}
    if auth_headers and cookies_path:
        cv = _cookie_values(cookies_path)
        if "access_token" in cv:
            headers["access-token"] = cv["access_token"]
        if "uuid" in cv:
            headers["uuid"] = cv["uuid"]
    req = urllib.request.Request(url, headers=headers)
    # cookie jar
    import http.cookiejar
    cj = http.cookiejar.MozillaCookieJar(str(cookies_path)) if cookies_path else None
    if cj:
        try:
            cj.load(ignore_discard=True, ignore_expires=True)
        except Exception:
            pass
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj)) if cj \
        else urllib.request.build_opener()
    with opener.open(req, timeout=25) as r:
        return json.load(r)


def enumerate_movies(channel, cookies_path):
    """All movies for a channel, newest-first (API order)."""
    movies = []
    for page in range(1, 50):
        url = PUBLIC_API.format(channel=channel, page=page)
        items = _api_get(url, cookies_path=cookies_path)
        # public search-movies returns a bare list (not wrapped in {data,...})
        if isinstance(items, dict) and "data" in items:
            items = items["data"]
        if not items:
            break
        movies.extend(items)
        print(f"  page {page}: {len(items)} items (total {len(movies)})", flush=True)
        if len(items) < 40:
            break
        time.sleep(0.5)
    return movies


def get_media_url(mid, cookies_path):
    """Return the signed playlist m3u8 for a movie, or None if tier-gated/expired.

    detail returns data.items[0].media.url. media=None or media.url=None => gated.
    """
    url = DETAIL_API.format(mid=mid)
    try:
        d = _api_get(url, cookies_path=cookies_path, auth_headers=True)
    except urllib.error.HTTPError as e:
        return {"url": None, "gated": True, "reason": f"HTTP {e.code}"}
    data = d.get("data", d) if isinstance(d, dict) else d
    items = data.get("items") if isinstance(data, dict) else None
    item = (items or [{}])[0]
    media = item.get("media") or {}
    murl = media.get("url")
    # audio-only fallback for tier-limited access (some tiers expose audio but not video)
    aurl = media.get("url_audio")
    return {
        "url": murl,
        "audio_url": aurl,
        "gated": not murl and not aurl,
        "reason": None if (murl or aurl) else "tier-gated or archive-expired (media.url null)",
    }


def already_downloaded(out_dir, movie_id):
    """True if any file in out_dir contains the movie ID."""
    if not out_dir.exists():
        return False
    for f in out_dir.iterdir():
        if movie_id in f.name:
            return True
    return False


def safe_title(title):
    return re.sub(r'[\\/:*?"<>|]', '_', title)


def _watermark_path(out_dir):
    return out_dir / WATERMARK_NAME


def load_watermark(out_dir):
    """Return dict {channel: newest_published_at_iso} from last run, or {}."""
    p = _watermark_path(out_dir)
    if not p.exists():
        return {}
    try:
        return json.load(open(p, encoding="utf-8"))
    except Exception:
        return {}


def save_watermark(out_dir, channel, newest_iso):
    """Record the newest published_at seen this run, so --new next time filters below it."""
    wm = load_watermark(out_dir)
    if newest_iso and (not wm.get(channel) or newest_iso > wm[channel]):
        wm[channel] = newest_iso
    json.dump(wm, open(_watermark_path(out_dir), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)


def _published(movie):
    return (movie.get("published_at") or movie.get("started_at") or "")[:10]


def _published_iso(movie):
    return (movie.get("published_at") or movie.get("started_at") or "")


def download_movie(movie, out_dir, cookies, sleep, dry_run, prefer_audio=False):
    mid = movie["id"]
    title = movie.get("title", mid)
    pub = _published(movie)
    url = f"https://www.mellow-fan.com/movie/{mid}"

    if not dry_run and already_downloaded(out_dir, mid):
        print(f"  SKIP [{mid}] {safe_title(title)[:60]}", flush=True)
        return "skip"

    print(f"  {'DRY ' if dry_run else ''}DL  [{mid}] {pub} {safe_title(title)[:55]}", flush=True)

    info = get_media_url(mid, cookies)
    m3u8 = info["audio_url"] if prefer_audio and info.get("audio_url") else info["url"]
    if not m3u8:
        if info.get("audio_url"):
            m3u8 = info["audio_url"]   # fall back to audio-only if video gated
        else:
            print(f"  GATED [{mid}] {info.get('reason','media null')}", flush=True)
            return "gated"

    if dry_run:
        print(f"        m3u8: {m3u8[:80]}...", flush=True)
        return "dry"

    safe = safe_title(title)
    # pass the real title explicitly so yt-dlp doesn't use the m3u8's internal slug
    out_tmpl = str(out_dir / f"{pub}_{safe}_{mid}.%(ext)s")
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--cookies", str(cookies),
        "--add-header", f"Referer:{_REFERER}",
        "--add-header", f"Origin:{_ORIGIN}",
        "--no-playlist",
        "--merge-output-format", "mp4",
        "--write-info-json",
        "--embed-metadata",
        "--no-progress",
        "-o", out_tmpl,
        m3u8,
    ]
    try:
        result = subprocess.run(cmd, timeout=7200, stderr=subprocess.PIPE, text=True)
        if result.stderr:
            sys.stderr.write(result.stderr)
        if result.returncode == 0:
            time.sleep(sleep)
            return "ok"
        err = (result.stderr or "").lower()
        if any(sig in err for sig in ("403", "401", "forbidden", "unauthorized",
                                      "members only", "cookies are no longer valid")):
            print(f"  WARN yt-dlp AUTH failure for {mid} — re-export mellow-fan cookies "
                  f"or check tier access", flush=True)
        else:
            print(f"  WARN yt-dlp exited {result.returncode} for {mid}", flush=True)
    except subprocess.TimeoutExpired:
        print(f"  WARN timeout for {mid}", flush=True)
        return "error"

    return "error"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("channel", help="mellow-fan/OpenRec channel ID (e.g. creator-handle)")
    ap.add_argument("--output", "-o", default="",
                    help="Output directory (default: auto-detect from Asmr root)")
    ap.add_argument("--cookies", default=str(DEFAULT_COOKIES),
                    help="Netscape cookies.txt for mellow-fan (vault path by default)")
    ap.add_argument("--limit", type=int, default=0, help="Max videos to download (0=all)")
    ap.add_argument("--sleep", type=float, default=3.0, help="Seconds between downloads")
    ap.add_argument("--dry-run", action="store_true", help="List videos + resolve m3u8, no download")
    ap.add_argument("--new", action="store_true",
                    help="Only videos newer than the last run's watermark (per channel)")
    ap.add_argument("--since", default="",
                    help="Only videos on/after this date (YYYY-MM-DD)")
    ap.add_argument("--ids", default="",
                    help="Comma-separated movie IDs to grab ONLY those (skips enumerate filter)")
    ap.add_argument("--newest", type=int, default=0,
                    help="Only grab N most recent videos (0=all, after other filters)")
    ap.add_argument("--report-gated", action="store_true",
                    help="Also list tier-gated (media.url null) videos instead of just skipping")
    ap.add_argument("--audio-only", action="store_true",
                    help="Prefer the audio-only m3u8 (some tiers expose audio but not video)")
    a = ap.parse_args()

    cookies = _resolve_cookies(a.cookies)
    if not cookies.exists():
        print(f"cookies not found: {cookies}", file=sys.stderr)
        sys.exit(1)

    if a.output:
        out_dir = Path(a.output)
    else:
        chl = a.channel.lower()
        cands = [d for d in DEFAULT_OUTPUT_ROOT.iterdir()
                 if d.is_dir() and chl.split("_")[0][:5] in d.name.lower()]
        out_dir = cands[0] if len(cands) == 1 else DEFAULT_OUTPUT_ROOT / a.channel
        print(f"Output dir: {out_dir}", flush=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    # explicit IDs shortcut the enumeration
    if a.ids:
        ids = [x.strip() for x in a.ids.split(",") if x.strip()]
        movies = [{"id": i, "title": i, "published_at": ""} for i in ids]
        print(f"Grabbing {len(movies)} explicit IDs (titles resolved from detail API)", flush=True)
    else:
        print(f"Enumerating {a.channel} movies...", flush=True)
        movies = enumerate_movies(a.channel, cookies)
        print(f"Found {len(movies)} total videos", flush=True)

    # --- filters (apply in order) ---
    if a.new:
        wm = load_watermark(out_dir)
        cutoff = wm.get(a.channel)
        if cutoff:
            before = len(movies)
            movies = [m for m in movies if _published_iso(m) > cutoff]
            print(f"--new: watermark {cutoff} -> filtered {before - len(movies)} already-seen, "
                  f"{len(movies)} newer", flush=True)
        else:
            print(f"--new: no watermark yet for {a.channel} (grabbing all, will set one)", flush=True)

    if a.since:
        movies = [m for m in movies if _published(m) >= a.since]
        print(f"--since {a.since}: {len(movies)} remain", flush=True)

    if a.newest:
        movies = movies[:a.newest]
        print(f"Limiting to newest {len(movies)}", flush=True)

    # manifest of the *current candidate set* (useful for audit regardless of grab)
    manifest_path = out_dir / "_mellowfan_manifest.json"
    json.dump(
        [{"id": m["id"], "title": m.get("title", ""), "published_at": m.get("published_at", ""),
          "play_time": m.get("play_time", 0),
          "url": f"https://www.mellow-fan.com/movie/{m['id']}"}
         for m in movies],
        open(manifest_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"Manifest saved: {manifest_path}", flush=True)

    stats = {"ok": 0, "skip": 0, "gated": 0, "error": 0, "dry": 0}
    newest_seen = ""

    for i, movie in enumerate(movies):
        if a.limit and stats["ok"] >= a.limit:
            print(f"Reached --limit {a.limit}, stopping", flush=True)
            break
        res = download_movie(movie, out_dir, cookies, a.sleep, a.dry_run,
                             prefer_audio=a.audio_only)
        if res not in stats:
            res = "error"
        stats[res] += 1
        if res == "gated" and a.report_gated:
            print(f"    GATED detail: {movie.get('title','')[:60]} "
                  f"({movie.get('published_at','')[:10]})", flush=True)
        iso = _published_iso(movie)
        if iso and iso > newest_seen:
            newest_seen = iso

    # record the watermark for --new next time (only when we actually grabbed, not dry-run)
    if not a.dry_run and newest_seen:
        save_watermark(out_dir, a.channel, newest_seen)

    print(f"Done: {stats}", flush=True)
    if stats.get("gated") and not a.report_gated:
        print(f"  ({stats['gated']} video(s) were tier-gated/archive-expired -> re-run with "
              f"--report-gated to see them; upgrade tier or grab within publish month)", flush=True)


if __name__ == "__main__":
    main()
