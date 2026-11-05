#!/usr/bin/env python3
"""
openrec_grab.py -- download OpenRec archive for a channel.

Uses the public search-movies API to enumerate all VODs, then yt-dlp with
the owner's OpenRec cookies to download each one.  Skips already-downloaded
videos by checking for existing files with the same ID in the output folder.

For member-tier videos where yt-dlp can't extract media URLs (API returns null),
--playwright opens a real Chromium session that intercepts the signed HLS URL
directly from the video player.

Output naming: YYYY-MM-DD_Title_id.ext  (matches Sasayaki project convention)

  python openrec_grab.py creator-handle
  python openrec_grab.py creator-handle --playwright          # member-tier fallback
  python openrec_grab.py creator-handle --output "D:\\ASMR\\Creator30 クリエイター30"
  python openrec_grab.py creator-handle --dry-run             # list only, no download
  python openrec_grab.py creator-handle --limit 5 --sleep 3
  python openrec_grab.py creator-handle --newest 10 --playwright
"""
import os, sys, re, json, time, argparse, subprocess, urllib.request
import paths
from pathlib import Path

SASAYAKI = Path(__file__).parent
DEFAULT_COOKIES = SASAYAKI / "_secrets" / "openrec_cookies.txt"
DEFAULT_OUTPUT_ROOT = Path(paths.ROOT)
SEARCH_API = (
    "https://public.openrec.tv/external/api/v5/search-movies"
    "?channel_ids={channel}&include_live=true&include_upload=true"
    "&onair_status=2&include_deleted=false&sort=published_at&page={page}"
)
_REFERER = "https://www.openrec.tv/"
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def api_fetch(channel, page):
    url = SEARCH_API.format(channel=channel, page=page)
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Referer": _REFERER})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def enumerate_movies(channel):
    """Return all movies for a channel, newest-first (API order)."""
    movies = []
    for page in range(1, 50):
        items = api_fetch(channel, page)
        if not items:
            break
        movies.extend(items)
        print(f"  page {page}: {len(items)} items (total {len(movies)})", flush=True)
        if len(items) < 40:
            break
        time.sleep(0.5)
    return movies


def already_downloaded(out_dir, movie_id):
    """True if any file in out_dir contains the OpenRec movie ID."""
    for f in out_dir.iterdir():
        if movie_id in f.name:
            return True
    return False


def safe_title(title):
    """Strip Windows-illegal characters from title for display/logging."""
    return re.sub(r'[\\/:*?"<>|]', '_', title)


def load_cookies(path):
    """Netscape cookies.txt -> list of Playwright cookie dicts."""
    cookies = []
    for line in open(path, encoding="utf-8"):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        f = s.split("\t")
        if len(f) < 7:
            continue
        domain, _flag, path_, secure, expires, name, value = f[:7]
        c = {"domain": domain, "path": path_, "name": name, "value": value,
             "secure": secure.upper() == "TRUE", "httpOnly": False, "sameSite": "None"}
        if expires.isdigit() and int(expires) > 0:
            c["expires"] = int(expires)
        cookies.append(c)
    return cookies


def intercept_hls(page, mid):
    """Navigate to OpenRec movie page and intercept the signed HLS master playlist URL."""
    captured = []

    def on_request(req):
        url = req.url
        # OpenRec player requests the master playlist first: contains .m3u8 + CloudFront sig
        if not captured and ".m3u8" in url and ("cloudfront.net" in url or "openrec" in url):
            captured.append(url)

    page.on("request", on_request)
    try:
        page.goto(f"https://www.openrec.tv/movie/{mid}",
                  wait_until="domcontentloaded", timeout=30000)
        deadline = time.time() + 25
        while time.time() < deadline:
            if captured:
                break
            page.wait_for_timeout(500)
    except Exception as e:
        print(f"  WARN Playwright nav {mid}: {e!r}", flush=True)
    finally:
        page.remove_listener("request", on_request)

    return captured[0] if captured else None


def download_movie(movie, out_dir, cookies, sleep, dry_run, pw_page=None):
    mid = movie["id"]
    title = movie.get("title", mid)
    published = (movie.get("published_at") or movie.get("started_at") or "")[:10]
    url = f"https://www.openrec.tv/movie/{mid}"

    if not dry_run and already_downloaded(out_dir, mid):
        print(f"  SKIP [{mid}] {safe_title(title)[:60]}", flush=True)
        return "skip"

    print(f"  {'DRY ' if dry_run else ''}DL  [{mid}] {published} {safe_title(title)[:55]}", flush=True)

    if dry_run:
        return "dry"

    out_tmpl = str(out_dir / f"{published}_%(title)s_{mid}.%(ext)s")
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--cookies", str(cookies),
        "--add-header", f"Referer:{_REFERER}",
        "--no-playlist",
        "--merge-output-format", "mp4",
        "--write-info-json",
        "--embed-metadata",
        "--embed-thumbnail",
        "-o", out_tmpl,
        "--no-progress",
        url,
    ]
    try:
        result = subprocess.run(cmd, timeout=3600, stderr=subprocess.PIPE, text=True)
        if result.stderr:
            sys.stderr.write(result.stderr)
        if result.returncode == 0:
            time.sleep(sleep)
            return "ok"
        err = (result.stderr or "").lower()
        if any(sig in err for sig in ("403", "members only", "membership", "login required",
                                      "sign in", "cookies are no longer valid", "unauthorized")):
            print(f"  WARN yt-dlp AUTH failure for {mid} — cookies dead or member-only; "
                  f"re-export openrec cookies or retry with --playwright", flush=True)
        else:
            print(f"  WARN yt-dlp exited {result.returncode} for {mid}", flush=True)
    except subprocess.TimeoutExpired:
        print(f"  WARN timeout for {mid}", flush=True)
        return "error"

    # Playwright fallback: load page in authenticated browser, intercept signed HLS URL
    if pw_page is not None:
        print(f"  PLAYWRIGHT [{mid}] intercepting HLS...", flush=True)
        hls = intercept_hls(pw_page, mid)
        if hls:
            print(f"  PLAYWRIGHT [{mid}] got HLS, downloading...", flush=True)
            # Use API title for output filename (yt-dlp won't know title from bare m3u8)
            safe = re.sub(r'[\\/:*?"<>|]', '_', title)
            fixed_out = str(out_dir / f"{published}_{safe}_{mid}.%(ext)s")
            cmd2 = [
                sys.executable, "-m", "yt_dlp",
                "--add-header", f"Referer:{_REFERER}",
                "--add-header", f"Origin:https://www.openrec.tv",
                "--no-playlist",
                "--merge-output-format", "mp4",
                "--write-info-json",
                "--embed-metadata",
                "--embed-thumbnail",
                "--no-progress",
                "-o", fixed_out,
                hls,
            ]
            try:
                r2 = subprocess.run(cmd2, timeout=3600)
                if r2.returncode == 0:
                    time.sleep(sleep)
                    return "ok"
                print(f"  WARN Playwright yt-dlp exited {r2.returncode} for {mid}", flush=True)
            except subprocess.TimeoutExpired:
                print(f"  WARN Playwright timeout {mid}", flush=True)
        else:
            print(f"  WARN Playwright could not intercept HLS for {mid}", flush=True)

    return "error"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("channel", help="OpenRec channel ID (e.g. creator-handle)")
    ap.add_argument("--output", "-o", default="",
                    help="Output directory (default: auto-detect from Asmr root)")
    ap.add_argument("--cookies", default=str(DEFAULT_COOKIES),
                    help="Netscape cookies.txt for openrec.tv")
    ap.add_argument("--limit", type=int, default=0, help="Max videos to download (0=all)")
    ap.add_argument("--sleep", type=float, default=2.0, help="Seconds between downloads")
    ap.add_argument("--dry-run", action="store_true", help="List videos without downloading")
    ap.add_argument("--newest", type=int, default=0,
                    help="Only grab N most recent videos (0=all)")
    ap.add_argument("--playwright", action="store_true",
                    help="Enable Playwright fallback for member-tier videos")
    a = ap.parse_args()

    cookies = Path(a.cookies)
    if not cookies.exists():
        print(f"cookies not found: {cookies}", file=sys.stderr)
        sys.exit(1)

    if a.output:
        out_dir = Path(a.output)
    else:
        channel_lower = a.channel.lower()
        candidates = [d for d in DEFAULT_OUTPUT_ROOT.iterdir()
                      if d.is_dir() and channel_lower.split("_")[0][:5] in d.name.lower()]
        if len(candidates) == 1:
            out_dir = candidates[0]
        else:
            out_dir = DEFAULT_OUTPUT_ROOT / a.channel
        print(f"Output dir: {out_dir}", flush=True)

    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"Enumerating {a.channel} movies...", flush=True)
    movies = enumerate_movies(a.channel)
    print(f"Found {len(movies)} total videos", flush=True)

    if a.newest:
        movies = movies[:a.newest]
        print(f"Limiting to newest {a.newest}", flush=True)

    manifest_path = out_dir / "_openrec_manifest.json"
    json.dump(
        [{"id": m["id"], "title": m.get("title", ""), "published_at": m.get("published_at", ""),
          "started_at": m.get("started_at", ""), "ended_at": m.get("ended_at", ""),
          "play_time": m.get("play_time", 0), "url": f"https://www.openrec.tv/movie/{m['id']}"}
         for m in movies],
        open(manifest_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"Manifest saved: {manifest_path}", flush=True)

    stats = {"ok": 0, "skip": 0, "error": 0, "dry": 0}

    def _run(pw_page=None):
        for i, movie in enumerate(movies):
            if a.limit and stats["ok"] >= a.limit:
                print(f"Reached --limit {a.limit}, stopping", flush=True)
                break
            status = download_movie(movie, out_dir, cookies, a.sleep, a.dry_run, pw_page)
            stats[status] = stats.get(status, 0) + 1

    if a.playwright and not a.dry_run:
        print("Starting Playwright browser for member-tier fallback...", flush=True)
        from playwright.sync_api import sync_playwright
        pw_cookies = load_cookies(str(cookies))
        print(f"  loaded {len(pw_cookies)} cookies", flush=True)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            ctx = browser.new_context(
                user_agent=_UA,
                viewport={"width": 1280, "height": 900},
                locale="ja-JP",
                extra_http_headers={"Accept-Language": "ja,en;q=0.9"},
            )
            ctx.add_cookies(pw_cookies)
            pw_page = ctx.new_page()
            _run(pw_page)
            browser.close()
    else:
        _run()

    print(f"\nDone: {stats}", flush=True)


if __name__ == "__main__":
    main()
