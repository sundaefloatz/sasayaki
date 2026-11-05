#!/usr/bin/env python3
r"""
playlist_relay.py -- narrow relay for ONE owner-curated UNLISTED YouTube playlist: notices new
additions and auto-pulls them into the app's SANDBOX realm (an audition tier, separate from the
curated core library). The owner still does the curating (adding videos to the playlist); this
just fetches what's already chosen. NOT a general download-everything tool.

Two-step, cheap-first design:
  1. CHEAP DIFF: `yt-dlp --flat-playlist --dump-single-json <url>` -- metadata only, no download
     (mirrors survey_playlists.py). Diffed against a dedicated archive (_data/yt_ingest/.relay_archive.txt,
     NOT shared with any other tool) to find genuinely new video ids.
  2. DOWNLOAD: only genuinely-new videos get pulled, into _data/yt_ingest/<channel>/ -- the exact
     landing zone Get-SandboxLibrary already scans flat every request (30s cache), so a dropped
     <base>.m4a (+ .jpg thumbnail + .ja.srt/.en.srt siblings) becomes a browsable sandbox card with
     zero extra registration. Download flags mirror yt_grab.py exactly (bestaudio m4a, thumbnail,
     real-subs-only ja/en/ko, per-folder --download-archive, --print-to-file -> write_source_sidecar).

SURPRISE (see verification notes): a flat-playlist entry does NOT reliably carry "channel"/"uploader"
-- on a real playlist tested during development, every entry had those fields empty/"NA", even though
survey_playlists.py optimistically reads them. So each genuinely-new video gets one extra lightweight
`--skip-download --print "%(channel)s"` probe (full, non-flat info for that single video) to resolve
its real channel before the download call -- the flat step stays cheap; only new videos pay the probe.

Playlist URL: --url, or (if omitted) the "watchPlaylistUrl" key in _data/settings.json (read-only --
someone else owns the write-side/UI for that key; this script invents no other settings keys).

Cookies: the playlist is UNLISTED, so it needs an authenticated session. Same fallback chain as
archive_meta.py -- Downloads\cookies.txt first, else Sasayaki\_secrets\cookies\cookies.txt, else
proceed without cookies (degraded mode: unlisted videos may simply fail to enumerate/download; that's
a warning, not a crash).

Meant to run FREQUENTLY via a scheduler (cron / Task Scheduler) -- an unbounded backlog on the very
first run is expected and fine; --limit caps how many NEW videos a single run pulls.

  python playlist_relay.py                          # url from settings.json, no cap
  python playlist_relay.py --url "https://www.youtube.com/playlist?list=PL..."
  python playlist_relay.py --dry-run                 # diff only, print what WOULD be pulled
  python playlist_relay.py --limit 5                 # pull at most 5 new videos this run
"""
import os, re, sys, json, subprocess, argparse, tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from source_scan import write_source_sidecar
import paths

ROOT = paths.ROOT
DATA = paths.DATA
SETTINGS = os.path.join(DATA, "settings.json")
INGEST_ROOT = os.path.join(DATA, "yt_ingest")
RELAY_ARCHIVE = os.path.join(INGEST_ROOT, ".relay_archive.txt")
COOKIE_CANDIDATES = [
    r"C:\Users\owner\Downloads\cookies.txt",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "_secrets", "cookies", "cookies.txt"),
]
SUB_LANGS = "ja,en,ko"
AUD_EXT = (".m4a", ".mp3", ".webm", ".mp4", ".mkv")

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}


def cookie():
    """Same fallback chain as archive_meta.py: Downloads\\cookies.txt first, else the repo's own
    _secrets\\cookies\\cookies.txt, else "" (degraded mode -- caller warns, never crashes)."""
    for c in COOKIE_CANDIDATES:
        if os.path.exists(c):
            return c
    return ""


def _win_safe(name):
    """Sanitize a single path component for Windows. Channel names come from raw YouTube metadata
    (not a yt-dlp -o template field, which yt-dlp would sanitize itself), so unlike paths.py's
    _win_safe (which only strips trailing dot/space, because its inputs are already-safe derived
    artifact names) this one also has to strip characters NTFS rejects outright, plus dodge the
    handful of reserved DOS device names (a channel literally named "CON" would otherwise make
    os.makedirs() silently target a device instead of a folder)."""
    name = _ILLEGAL.sub("_", name or "").strip()
    name = name.rstrip(" .")   # Windows silently drops a trailing dot/space from a path component
    if not name:
        name = "_unknown"
    if name.upper() in _RESERVED:
        name += "_"
    return name


def playlist_url_from_settings():
    if not os.path.exists(SETTINGS):
        return None
    try:
        cfg = json.load(open(SETTINGS, encoding="utf-8"))
    except Exception:
        return None
    url = (cfg.get("watchPlaylistUrl") or "").strip()
    return url or None


def load_archive():
    if not os.path.exists(RELAY_ARCHIVE):
        return set()
    with open(RELAY_ARCHIVE, encoding="utf-8", errors="ignore") as f:
        return {l.strip() for l in f if l.strip()}


def append_archive(vid):
    os.makedirs(os.path.dirname(RELAY_ARCHIVE), exist_ok=True)
    with open(RELAY_ARCHIVE, "a", encoding="utf-8") as f:
        f.write(vid + "\n")


def enumerate_playlist(url, cookie_path):
    """Cheap flat-playlist diff: metadata only, no download. Returns (entries, error).

    Deliberately does NOT pass --ignore-errors here (unlike every other yt-dlp call in this file,
    and unlike survey_playlists.py): tested against a deliberately-bad playlist id, --ignore-errors
    made yt-dlp print the ERROR to stderr but still exit 0 with literal `null` on stdout -- an
    easy way to silently treat a hard enumeration failure as "0 videos". Without it, the same
    failure exits 1, which main() below wants as its authoritative hard-failure signal. The
    isinstance() check is a second backstop for any other shape of "exited 0, unusable JSON"."""
    cmd = [sys.executable, "-m", "yt_dlp", "--flat-playlist", "--dump-single-json",
           "--no-warnings", "--no-check-certificate"]
    if cookie_path:
        cmd += ["--cookies", cookie_path]
    cmd += [url]
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
    d = None
    if p.returncode == 0:
        try:
            d = json.loads(p.stdout)
        except Exception:
            d = None
    if not isinstance(d, dict):
        lines = (p.stderr or "").strip().splitlines()
        msg = lines[-1] if lines else f"yt-dlp exited {p.returncode} with no usable playlist JSON"
        return None, msg[:400]
    entries = [e for e in (d.get("entries") or []) if e]
    return entries, None


def probe_channel(video_id, cookie_path):
    """One lightweight non-flat, skip-download lookup for a single new video's real channel name
    (see module docstring SURPRISE note -- the flat-playlist entry usually doesn't have one).
    Returns None on any failure; caller falls back to whatever the flat entry offered."""
    cmd = [sys.executable, "-m", "yt_dlp", "--skip-download", "--no-warnings",
           "--no-check-certificate", "--ignore-errors", "--print", "%(channel)s"]
    if cookie_path:
        cmd += ["--cookies", cookie_path]
    cmd += [f"https://www.youtube.com/watch?v={video_id}"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=60)
    except Exception:
        return None
    out = (p.stdout or "").strip().splitlines()
    ch = out[0].strip() if out else ""
    return ch if ch and ch not in ("NA", "None") else None


def download_new_video(entry, cookie_path):
    """Download one already-known-new video's audio+thumbnail+subs into its channel folder --
    same flags/print-to-file/sidecar pattern as yt_grab.py, scoped to a single video url instead
    of a whole --spec target. Returns (status, channel) where status is one of
    'downloaded' (a new file landed) / 'skipped' (yt-dlp's own per-folder archive already had it,
    nothing new written) / 'failed'."""
    vid = entry.get("id")
    video_url = entry.get("url") or f"https://www.youtube.com/watch?v={vid}"
    channel = probe_channel(vid, cookie_path) or entry.get("channel") or entry.get("uploader") or "Unknown Channel"
    channel = _win_safe(channel)
    dest = os.path.join(INGEST_ROOT, channel)
    os.makedirs(dest, exist_ok=True)

    paths_fd, paths_file = tempfile.mkstemp(suffix=".txt", prefix="relay_paths_")
    os.close(paths_fd)
    FIELDS = ("filepath", "webpage_url", "view_count", "like_count", "upload_date", "channel", "duration")
    print_tmpl = "after_move:" + "\t".join(f"%({f})s" for f in FIELDS)
    cmd = [sys.executable, "-m", "yt_dlp", "--no-check-certificate", "--no-mtime", "--ignore-errors",
           "-f", "bestaudio[ext=m4a]/bestaudio/best", "--write-thumbnail",
           "--write-subs", "--no-write-auto-subs", "--sub-langs", SUB_LANGS,
           "--sub-format", "srt/best", "--convert-subs", "srt",
           "--download-archive", os.path.join(dest, ".archive.txt"),
           "--print-to-file", print_tmpl, paths_file,
           "-o", os.path.join(dest, "%(upload_date>%Y-%m-%d)s %(title)s.%(ext)s")]
    if cookie_path:
        cmd += ["--cookies", cookie_path]
    cmd += [video_url]

    try:
        rc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore").returncode
    except Exception:
        rc = 1

    fp = None
    try:
        for line in open(paths_file, encoding="utf-8", errors="ignore"):
            parts = line.rstrip("\n").split("\t")
            vals = dict(zip(FIELDS, parts))
            cand = vals.get("filepath", "").strip()
            if cand and os.path.splitext(cand)[1].lower() in AUD_EXT:
                extra = {}
                for f in ("view_count", "like_count", "upload_date", "channel", "duration"):
                    v = vals.get(f, "").strip()
                    if v and v not in ("NA", "None"):
                        extra[f] = v
                write_source_sidecar(cand, "youtube", video_url, extra=extra or None)
                fp = cand
    except Exception:
        pass
    finally:
        try:
            os.remove(paths_file)
        except OSError:
            pass

    if fp:
        return "downloaded", channel
    if rc == 0:
        return "skipped", channel
    return "failed", channel


def main():
    ap = argparse.ArgumentParser(
        description="Relay new additions to ONE owner-curated unlisted YouTube playlist into the "
                     "sandbox ingest tree (_data/yt_ingest/<channel>/). Meant to run frequently via "
                     "a scheduler -- an unbounded backlog on the very first run is expected/fine.")
    ap.add_argument("--url", default=None,
                     help="playlist URL; if omitted, reads the 'watchPlaylistUrl' key from _data/settings.json")
    ap.add_argument("--limit", type=int, default=0,
                     help="cap how many NEW videos to pull this run (default: no cap -- fine for a "
                          "frequently-scheduled job; only matters for the first, backlog-clearing run)")
    ap.add_argument("--dry-run", action="store_true",
                     help="run the flat-playlist diff and print what WOULD be downloaded; downloads nothing")
    a = ap.parse_args()

    url = (a.url or "").strip() or playlist_url_from_settings()
    if not url:
        print(f"no playlist URL: pass --url, or add \"watchPlaylistUrl\": \"<url>\" to {SETTINGS}", file=sys.stderr)
        sys.exit(2)

    ck = cookie()
    if not ck:
        print("! no cookies.txt found (checked Downloads\\cookies.txt and _secrets\\cookies\\cookies.txt) "
              "-- proceeding without auth; an UNLISTED playlist may simply fail to enumerate", flush=True)

    os.makedirs(INGEST_ROOT, exist_ok=True)
    entries, err = enumerate_playlist(url, ck)
    if entries is None:
        print(f"! flat-playlist enumeration failed: {err}", file=sys.stderr)
        sys.exit(3)

    archived = load_archive()
    seen_this_run = set()
    new_entries = []
    for e in entries:
        vid = e.get("id")
        if not vid or vid in archived or vid in seen_this_run:
            continue
        seen_this_run.add(vid)
        new_entries.append(e)

    total_new = len(new_entries)
    to_process = new_entries[: a.limit] if a.limit else new_entries

    downloaded = failed = 0
    for e in to_process:
        vid = e.get("id") or "?"
        title = (e.get("title") or "").strip()
        if a.dry_run:
            channel = e.get("channel") or e.get("uploader") or "(resolved at download time)"
            print(f"{vid}  {channel[:30]:30}  {title[:60]:60}  would-download", flush=True)
            continue
        status, channel = download_new_video(e, ck)
        print(f"{vid}  {(channel or '?')[:30]:30}  {title[:60]:60}  {status}", flush=True)
        if status in ("downloaded", "skipped"):
            append_archive(vid)
        if status == "downloaded":
            downloaded += 1
        elif status == "failed":
            failed += 1

    print(f"\nrelay: {total_new} new, {downloaded} downloaded, {failed} failed, {len(entries)} total in playlist",
          flush=True)
    sys.exit(0)


if __name__ == "__main__":
    main()
