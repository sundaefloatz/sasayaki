#!/usr/bin/env python3
r"""
embed_meta.py -- embed stream provenance into audio/video file tags so any player
(Jellyfin, foobar2000, VLC, Subsonic) can show when and where a stream originated.

Sources (in priority order per file):
  1. <stem>.info.json  -- yt-dlp sidecar: exact datetime, source URL, channel, platform
  2. Filename prefix   -- YYYY-MM-DD date when no info.json is present
  3. <stem>.description -- scanned for a platform URL as last-resort source link

Tags written (lossless -c copy, atomic replace):
  date       -- ISO 8601 datetime (YYYY-MM-DDThh:mm:ssZ when Unix ts available,
                 else YYYY-MM-DD from filename)
  comment    -- source URL  (webpage_url or best available)
  purl       -- iTunes podcast URL field (carries URL in MP4 atom trees)
  encoded_by -- "Sasayaki / <extractor>" to mark provenance pipeline

  python embed_meta.py                               # all creators, all files
  python embed_meta.py --creators "Creator29 クリエイター29"     # one creator
  python embed_meta.py --dry-run                     # show what would change, don't write
  python embed_meta.py --force                       # re-embed even if tags already set
  python embed_meta.py --limit 5                     # validate on a small sample first
"""
import os, re, json, glob, argparse, subprocess, datetime, sys
import paths

SUB       = os.path.dirname(os.path.abspath(__file__))
ROOT      = paths.ROOT
AUD       = (".m4a", ".mp3", ".flac", ".aac", ".opus", ".ogg", ".wav")
VID       = (".mp4", ".mkv", ".webm", ".m4v")
TAGGABLE  = (".m4a", ".mp3", ".mp4", ".m4v", ".flac")
DATE_RE   = re.compile(r"^(\d{4}-\d{2}-\d{2})")
URL_RE    = re.compile(r"https?://(?:www\.)?(?:youtube\.com/watch\?v=[\w-]+|youtu\.be/[\w-]+|"
                       r"openrec\.tv/\S+|twitcasting\.tv/\S+|nicovideo\.jp/watch/\S+|"
                       r"bilibili\.com/video/\S+|piapro\.jp/\S+|fanbox\.cc/\S+|"
                       r"dlsite\.com/\S+|ci-en\.dlsite\.com/\S+)")
EXTRACTOR_DOMAIN = {
    "youtube": "youtube.com", "openrec:movie": "openrec.tv",
    "twitcasting": "twitcasting.tv", "niconico": "nicovideo.jp",
    "bilibili": "bilibili.com",
}


# ── metadata extraction ──────────────────────────────────────────────────────

def load_info_json(stem):
    """Return parsed info.json dict if a sidecar exists for this audio stem."""
    path = stem + ".info.json"
    if os.path.exists(path):
        try:
            return json.load(open(path, encoding="utf-8"))
        except Exception:
            return None
    return None


def url_from_description(stem):
    """Scan the .description sidecar for a recognisable stream URL."""
    path = stem + ".description"
    if not os.path.exists(path):
        return None
    try:
        text = open(path, encoding="utf-8", errors="ignore").read()
        m = URL_RE.search(text)
        return m.group(0) if m else None
    except Exception:
        return None


def ts_to_iso(ts):
    """Unix timestamp → ISO 8601 UTC string."""
    try:
        return datetime.datetime.utcfromtimestamp(int(ts)).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return None


def date_from_filename(filename):
    """Parse YYYY-MM-DD from the start of a filename."""
    m = DATE_RE.match(os.path.basename(filename))
    return m.group(1) if m else None


def gather_meta(audio_path):
    """
    Return dict with keys: date, url, platform, channel — any may be None.
    Tries info.json → filename date + description URL.
    """
    stem = os.path.splitext(audio_path)[0]
    info = load_info_json(stem)

    if info:
        ts   = info.get("timestamp") or info.get("release_timestamp")
        date = ts_to_iso(ts) if ts else (info.get("upload_date") or "")
        # normalise upload_date YYYYMMDD → YYYY-MM-DD
        if date and re.fullmatch(r"\d{8}", date):
            date = f"{date[:4]}-{date[4:6]}-{date[6:]}"
        url      = info.get("webpage_url") or info.get("original_url") or ""
        channel  = info.get("channel") or info.get("uploader") or ""
        extractor = info.get("extractor") or info.get("ie_key") or ""
        platform = EXTRACTOR_DOMAIN.get(extractor.lower(), extractor.split(":")[0])
        return {"date": date or None, "url": url or None,
                "platform": platform or None, "channel": channel or None}

    # fallback: filename date + description scan
    date = date_from_filename(audio_path)
    url  = url_from_description(stem)
    return {"date": date, "url": url, "platform": None, "channel": None}


# ── tag read/write ────────────────────────────────────────────────────────────

def read_tags(audio):
    """Return existing tag dict via ffprobe (empty dict on failure)."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_entries", "format_tags", audio],
            capture_output=True, text=True, timeout=20)
        d = json.loads(r.stdout)
        return {k.lower(): v for k, v in (d.get("format", {}).get("tags") or {}).items()}
    except Exception:
        return {}


def embed_tags(audio, tags, dry_run=False):
    """
    Write metadata tags losslessly via ffmpeg -c copy.
    tags: dict of ffmpeg metadata key → value strings.
    Returns: "ok" | "skip-format" | "dry-run" | "fail: ..."
    """
    ext = os.path.splitext(audio)[1].lower()
    if ext not in TAGGABLE:
        return "skip-format"
    if dry_run:
        return "dry-run"

    tmp = audio + ".meta" + ext
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", audio]
    # carry all existing streams unchanged
    cmd += ["-map", "0", "-c", "copy"]
    for k, v in tags.items():
        cmd += ["-metadata", f"{k}={v}"]
    # preserve cover art disposition for mp4/m4a
    if ext in (".m4a", ".mp4", ".m4v"):
        cmd += ["-movflags", "+faststart"]
    cmd.append(tmp)

    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if r.returncode == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 0:
            os.replace(tmp, audio)
            return "ok"
        if os.path.exists(tmp):
            os.remove(tmp)
        last = (r.stderr.strip().splitlines() or ["?"])[-1]
        return f"fail: {last}"
    except Exception as e:
        if os.path.exists(tmp):
            try: os.remove(tmp)
            except Exception: pass
        return f"fail: {e!r}"


# ── main ──────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root",     default=ROOT)
    ap.add_argument("--creators", default="", help="| separated creator folder names")
    ap.add_argument("--dry-run",  action="store_true", help="print plan, write nothing")
    ap.add_argument("--force",    action="store_true", help="re-embed even if tags exist")
    ap.add_argument("--limit",    type=int, default=0, help="stop after N files (for testing)")
    a = ap.parse_args()

    want = [c.strip() for c in a.creators.split("|") if c.strip()]
    creators = want or sorted(
        d for d in os.listdir(a.root)
        if os.path.isdir(os.path.join(a.root, d)) and not d.startswith(("_", "."))
    )

    stats = {}
    done  = 0
    for creator in creators:
        cdir = os.path.join(a.root, creator)
        if not os.path.isdir(cdir):
            continue
        for dp, _, files in os.walk(cdir):
            if any(p.startswith(("_", ".")) for p in os.path.relpath(dp, cdir).split(os.sep)):
                continue
            for fname in sorted(files):
                ext = os.path.splitext(fname)[1].lower()
                if ext not in AUD + VID or ".subbed." in fname.lower():
                    continue

                audio = os.path.join(dp, fname)
                meta  = gather_meta(audio)

                # nothing at all to embed — skip
                if not meta["date"] and not meta["url"]:
                    stats["no-meta"] = stats.get("no-meta", 0) + 1
                    continue

                # check existing tags unless --force — skip only if every tag we'd write is already there
                if not a.force:
                    existing = read_tags(audio)
                    has_date = bool(existing.get("date") or existing.get("tdrc") or existing.get("year"))
                    has_url  = bool(existing.get("comment") or existing.get("purl"))
                    want_date = bool(meta["date"])
                    want_url  = bool(meta["url"])
                    if (not want_date or has_date) and (not want_url or has_url):
                        stats["already"] = stats.get("already", 0) + 1
                        continue

                # build tag dict
                tags = {}
                if meta["date"]:
                    tags["date"] = meta["date"]
                if meta["url"]:
                    tags["comment"] = meta["url"]
                    tags["purl"]    = meta["url"]   # iTunes podcast URL atom
                if meta["platform"] or meta["channel"]:
                    parts = [p for p in [meta["platform"], meta["channel"]] if p]
                    tags["encoded_by"] = "Sasayaki / " + " · ".join(parts)

                # report
                label  = f"{creator[:28]:28}  {fname[:50]:50}"
                detail = f"  date={meta['date'] or '—':<26} url={meta['url'] or '—'}"

                result = embed_tags(audio, tags, dry_run=a.dry_run)
                key    = result.split(":")[0]
                stats[key] = stats.get(key, 0) + 1

                if result.startswith("fail"):
                    print(f"  FAIL  {label}\n        {result}", flush=True)
                elif result in ("ok", "dry-run"):
                    print(f"  {key:7} {label}", flush=True)
                    if a.dry_run:
                        print(f"         {detail}", flush=True)

                done += 1
                if a.limit and done >= a.limit:
                    print(f"\n[limit {a.limit}]", flush=True)
                    break
            if a.limit and done >= a.limit:
                break
        if a.limit and done >= a.limit:
            break

    pct_ok = round(stats.get("ok", stats.get("dry-run", 0)) / max(done, 1) * 100)
    print(f"\n{'DRY RUN — ' if a.dry_run else ''}stats: {stats} ({pct_ok}% tagged of {done} processed)",
          flush=True)


if __name__ == "__main__":
    main()
