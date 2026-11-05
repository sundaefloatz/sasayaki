#!/usr/bin/env python3
"""
yt_grab.py -- download audio (m4a) + thumbnails from a YouTube channel/playlist/video
into a creator folder. Backs the AI-console 'download_youtube' skill.

--spec is 'URL :: folder' (folder is relative to --root); if there's no '::',
the URL goes into a '_youtube_dl' staging folder. Resumable via a per-folder
download archive. Mirrors the Creator04 ingest (audio-only, --no-check-certificate).

--subs en,ja,ko pulls the creator's own REAL subtitle tracks (never auto-generated/
auto-translated) straight from YouTube as <basename>.<lang>.srt sidecars -- for
creators who already ship real multi-language captions, this replaces the whole
Whisper-transcribe + Ollama-translate stage for those languages.

  python yt_grab.py --root "D:\\...\\Asmr" --spec "https://youtube.com/@x :: New Creator"
  python yt_grab.py --root "D:\\...\\Asmr" --spec "https://youtube.com/@x :: New Creator" --subs en,ja,ko
"""
import os, sys, subprocess, argparse, tempfile, hashlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from source_scan import write_source_sidecar
import paths


def _sha1(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _relocate_official_subs(fp, langs):
    """yt-dlp writes real creator subtitle tracks as <media-stem>.<lang>.srt beside the media
    (dest is a creator folder). These are ground-truth captions, not app-generated output, but
    the app-data split still says nothing but media belongs in the creator folder -- so they move
    into the mirror as official.<lang>.srt, the tier subs_for.py serves first. Copy -> verify ->
    delete, mirroring migrate_subs_to_mirror.py's safety pattern."""
    stem = os.path.splitext(fp)[0]
    for lang in langs:
        src = f"{stem}.{lang}.srt"
        if not os.path.isfile(src) or os.path.getsize(src) == 0:
            continue
        dst = paths.official_sub_dest(fp, lang, make=True)
        try:
            if os.path.exists(dst) and _sha1(dst) == _sha1(src):
                os.remove(src)
                continue
            with open(src, "rb") as rf, open(dst, "wb") as wf:
                wf.write(rf.read())
            if _sha1(src) == _sha1(dst):
                os.remove(src)
            else:
                print(f"  ! sha1 mismatch relocating {src} -> {dst}, leaving sibling in place")
        except OSError as e:
            print(f"  ! failed to relocate {src}: {e}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--spec", required=True)
    ap.add_argument("--subs", default="", help="comma-separated real (non-auto) subtitle langs to pull "
                     "as <basename>.<lang>.srt, e.g. en,ja,ko")
    ap.add_argument("--playlist-items", default="", help="yt-dlp playlist item spec, e.g. '1-25' to grab "
                     "only the first 25 of a playlist/channel (audition scope-limit)")
    a = ap.parse_args()

    if "::" in a.spec:
        url, folder = [x.strip() for x in a.spec.split("::", 1)]
    else:
        url, folder = a.spec.strip(), "_youtube_dl"
    if not url:
        print("no URL in --spec"); sys.exit(2)
    dest = os.path.join(a.root, folder)
    os.makedirs(dest, exist_ok=True)

    # If the URL part is actually a path to an existing file, treat it as a yt-dlp batch file
    # (-a FILE) rather than a single URL -- lets --spec carry a curated URL list (e.g. a
    # view-ranked top-N selection) instead of one channel/playlist at a time.
    batch_file = url if (os.path.isfile(url) or (os.path.isabs(url) and os.path.isfile(url))) else None

    # capture the exact final filepath(s) via --print-to-file (a temp file, not stdout) so the
    # live yt-dlp progress display is untouched; used afterward to write .source.json sidecars.
    # Extra fields (view/like counts, upload date, channel) ride along so the sidecar carries a
    # snapshot of "live YouTube data" at acquisition time, not just the bare source URL.
    paths_fd, paths_file = tempfile.mkstemp(suffix=".txt", prefix="ytgrab_paths_")
    os.close(paths_fd)
    FIELDS = ("filepath", "webpage_url", "view_count", "like_count", "upload_date", "channel", "duration")
    print_tmpl = "after_move:" + "\t".join(f"%({f})s" for f in FIELDS)
    cmd = [sys.executable, "-m", "yt_dlp", "--no-check-certificate", "--no-mtime", "--ignore-errors",
           "-f", "bestaudio[ext=m4a]/bestaudio/best", "--write-thumbnail",
           "--download-archive", paths.creator_file(dest, ".archive.txt", make=True),
           *(["--playlist-items", a.playlist_items] if a.playlist_items else ()),
           # one line per finished file: filepath + this item's own URL + snapshot stats -- gives an
           # accurate per-video source_url + metadata even when --spec pointed at a whole channel.
           "--print-to-file", print_tmpl, paths_file,
           "-o", os.path.join(dest, "%(upload_date>%Y-%m-%d)s %(title)s.%(ext)s"),
           *(["-a", batch_file] if batch_file else [url])]
    if a.subs:
        # --no-write-auto-subs is the whole point: only the creator's own real tracks, never
        # YouTube's auto-generated/auto-translated captions (those show up as e.g. "en-ja" pairs,
        # not the bare "en"/"ja"/"ko" this flag asks for).
        cmd[3:3] = ["--write-subs", "--no-write-auto-subs", "--sub-langs", a.subs,
                    "--sub-format", "srt/best", "--convert-subs", "srt"]
    print("$ " + " ".join(cmd) + "\n", flush=True)
    rc = subprocess.run(cmd).returncode
    try:
        for line in open(paths_file, encoding="utf-8", errors="ignore"):
            parts = line.rstrip("\n").split("\t")
            vals = dict(zip(FIELDS, parts))
            fp = vals.get("filepath", "").strip()
            item_url = vals.get("webpage_url", "").strip() or url
            if fp and os.path.splitext(fp)[1].lower() in (".m4a", ".mp3", ".webm", ".mp4", ".mkv"):
                extra = {}
                for f in ("view_count", "like_count", "upload_date", "channel", "duration"):
                    v = vals.get(f, "").strip()
                    if v and v not in ("NA", "None"):
                        extra[f] = v
                write_source_sidecar(fp, "youtube", item_url, extra=extra or None)
                if a.subs:
                    _relocate_official_subs(fp, [l.strip() for l in a.subs.split(",") if l.strip()])
    except Exception:
        pass
    finally:
        try:
            os.remove(paths_file)
        except OSError:
            pass
    sys.exit(rc)


if __name__ == "__main__":
    main()
