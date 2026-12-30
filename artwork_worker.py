#!/usr/bin/env python3
"""Bounded, single-worker artwork queue. Derived files only; never modifies source media.

The HTTP server queues an opaque work ID and immediately serves cached art/fallback.
This worker resolves local art/video and a known YouTube ID from acquisition metadata.
It performs no web search, creator scrape, cookie access, or media download.
"""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import paths

MEDIA = {".mp3", ".m4a", ".wav", ".flac", ".opus", ".ogg", ".mp4", ".mkv", ".webm", ".m4v", ".mov", ".aac", ".wma", ".avi", ".ts"}
IMAGES = (".webp", ".jpg", ".jpeg", ".png")
VIDEOS = {".mp4", ".mkv", ".mov", ".m4v", ".webm"}
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MISSING_TTL = 6 * 3600
FAILURE_TTL = 5 * 60


def normalize_id(value):
    value = str(value).replace("\\", "/")
    if not value or value.startswith("/") or ":" in value:
        raise ValueError("Invalid work ID")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("Invalid work ID")
    return "/".join(parts)


def cache_key(work_id):
    return hashlib.sha1(normalize_id(work_id).encode("utf-8")).hexdigest()[:16].upper()


def resolve_audio(work_id, root=None, data=None):
    work_id = normalize_id(work_id)
    base = Path(data or paths.DATA) if work_id.startswith("_data/") else Path(root or paths.ROOT)
    rel = work_id.removeprefix("_data/") if work_id.startswith("_data/") else work_id
    base = base.resolve()
    audio = (base / rel).resolve()
    if not audio.is_relative_to(base) or not audio.is_file() or audio.suffix.lower() not in MEDIA:
        raise ValueError("Media source is unavailable")
    return audio


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(value, output, ensure_ascii=False)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def search_dirs(audio, work_id, root=None, data=None):
    """Stop at the creator/product boundary; never borrow another product's cover."""
    audio = Path(audio).resolve()
    parts = normalize_id(work_id).split("/")
    if parts[0] == "_data":
        base = Path(data or paths.DATA).resolve()
        boundary = base.joinpath(*parts[1:3])  # ingest root / creator
    elif parts[:2] == ["DLsite", "Audio"] and len(parts) >= 5:
        boundary = Path(root or paths.ROOT).resolve().joinpath(*parts[:4])  # product
    else:
        boundary = Path(root or paths.ROOT).resolve() / parts[0]
    result, current = [], audio.parent
    while current.is_relative_to(boundary) and len(result) < 10:
        result.append(current)
        if current == boundary:
            break
        current = current.parent
    return result or [audio.parent]


ALBUM_ART_DIRS = ("artworks", "artwork", "illustrations")   # a pack's own picture folder, beside its tracks


def natural_key(name):
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", name)]


def album_images(directory):
    """Pictures in the album's artwork folder (<pack>/artworks/1.png ...), in natural name order."""
    try:
        subs = [p for p in Path(directory).iterdir() if p.is_dir() and p.name.lower() in ALBUM_ART_DIRS]
    except OSError:
        return []
    found = []
    for sub in sorted(subs, key=lambda p: natural_key(p.name)):
        try:
            found += sorted((p for p in sub.iterdir() if p.is_file() and p.suffix.lower() in IMAGES and p.stat().st_size),
                            key=lambda p: natural_key(p.name))
        except OSError:
            continue
    return found


def local_image(audio, dirs):
    for directory in dirs:
        for name in (audio.stem, audio.stem + "_cover", "cover", "folder"):   # "<work>_cover.jpg": FANBOX-style packs
            for ext in IMAGES:
                candidate = directory / (name + ext)
                if candidate.is_file() and candidate.stat().st_size:
                    return candidate
        art = album_images(directory)
        if art:
            return art[0]          # the album's first picture; the full-size file is only ever read by ffmpeg, never served
    match = re.match(r"\d{4}-\d{2}-\d{2}", audio.stem)
    if match:
        covers = dirs[-1] / "_covers"
        if covers.is_dir():
            for candidate in sorted(covers.iterdir()):
                if candidate.name.startswith(match[0]) and candidate.suffix.lower() in IMAGES and candidate.is_file():
                    return candidate
    return None


def youtube_id(audio, work_id, data=None):
    # Only acquisition metadata and unambiguous filename IDs; no transcript/wiki content.
    candidates = [audio.with_suffix(".info.json"), audio.with_suffix(".source.json")]
    if not work_id.startswith("_data/"):
        data_root = Path(data or paths.DATA)
        parts = normalize_id(work_id).split("/")
        relative = Path(work_id).with_suffix("") if parts[:2] == ["DLsite", "Audio"] else Path(parts[0]) / audio.stem
        candidates.extend([data_root / "derived" / relative / "source.json",
                           data_root / "ytmeta" / Path(work_id).with_suffix(".info.json")])
    for file in candidates:
        try:
            if file.stat().st_size > 8 * 1024 * 1024:
                continue
        except OSError:
            continue
        meta = read_json(file, {})
        if not isinstance(meta, dict):
            continue
        for field in ("webpage_url", "original_url", "url", "sourceUrl"):
            url = urllib.parse.urlparse(str(meta.get(field, "")))
            host = (url.hostname or "").lower()
            video = ""
            if host in ("youtube.com", "www.youtube.com", "m.youtube.com"):
                video = urllib.parse.parse_qs(url.query).get("v", [""])[0]
                if not video and url.path.startswith(("/shorts/", "/live/")):
                    video = url.path.split("/")[2]
            elif host == "youtu.be":
                video = url.path.strip("/").split("/")[0]
            if re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
                return video
        if "youtube" in str(meta.get("extractor", meta.get("platform", ""))).lower():
            video = str(meta.get("id", meta.get("video_id", "")))
            if re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
                return video
    match = re.search(r"\[([A-Za-z0-9_-]{11})\]$", audio.stem)
    return match[1] if match else None


def probe_video(audio):
    result = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v",
                             "-show_entries", "stream_disposition=attached_pic", "-of", "json", str(audio)],
                            capture_output=True, timeout=12, check=False)
    if result.returncode:
        raise RuntimeError("Media probe failed")
    try:
        streams = json.loads(result.stdout).get("streams", [])
    except (ValueError, AttributeError):
        raise RuntimeError("Media probe returned invalid data") from None
    return bool(streams), any(not stream.get("disposition", {}).get("attached_pic", 0) for stream in streams)


def encode_frame(source, destination, seek=False):
    command = ["ffmpeg", "-v", "error", "-y"]
    if seek:
        command += ["-ss", "30"]
    command += ["-i", str(source), "-an", "-frames:v", "1", "-vf", "scale=420:-1,format=yuvj420p", str(destination)]
    result = subprocess.run(command, capture_output=True, timeout=30, check=False)
    return result.returncode == 0 and valid_jpeg(destination)


def valid_jpeg(path):
    try:
        path = Path(path)
        if not 4 < path.stat().st_size <= MAX_IMAGE_BYTES:
            return False
        with path.open("rb") as file:
            return file.read(2) == b"\xff\xd8"
    except OSError:
        return False


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError("Thumbnail redirect refused")


def fetch_youtube_image(video_id, destination):
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ValueError("Invalid video ID")
    request = urllib.request.Request("https://i.ytimg.com/vi/" + video_id + "/hqdefault.jpg",
                                     headers={"User-Agent": "Sasayaki-artwork/1.0"})
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=12) as response:
            if response.headers.get_content_type() != "image/jpeg":
                raise RuntimeError("Thumbnail response was not an image")
            blob = response.read(MAX_IMAGE_BYTES + 1)
    except urllib.error.HTTPError as error:
        if error.code in (404, 410):
            return False
        raise
    if len(blob) > MAX_IMAGE_BYTES or not blob.startswith(b"\xff\xd8"):
        raise RuntimeError("Thumbnail response was invalid")
    Path(destination).write_bytes(blob)
    return True


def generate(audio, work_id, destination, root=None, data=None):
    dirs = search_dirs(audio, work_id, root, data)
    picture = local_image(audio, dirs)
    if picture:
        if not encode_frame(picture, destination):
            raise RuntimeError("Image conversion failed")
        return True
    present, seek = probe_video(audio)
    source = audio
    if not present:
        match = re.match(r"\d{4}-\d{2}-\d{2}", audio.stem)
        if match:
            for directory in dirs:
                source = next((p for p in sorted(directory.iterdir()) if p.is_file()
                               and p.suffix.lower() in VIDEOS and p.stem.startswith(match[0])), None)
                if source:
                    present, seek = True, True
                    break
    if present:
        if (seek and encode_frame(source, destination, seek=True)) or encode_frame(source, destination):
            return True
        raise RuntimeError("Frame extraction failed")
    video_id = youtube_id(audio, work_id, data)
    if video_id:
        return fetch_youtube_image(video_id, destination)
    return False  # ffprobe succeeded, no picture/video, and no known acquisition thumbnail


def process_request(request_file, root=None, data=None, wiki=None):
    data, wiki = Path(data or paths.DATA), Path(wiki or paths.WIKI)
    request_file = Path(request_file)
    request = read_json(request_file, {})
    key = request_file.stem
    status_file = data / "artwork" / "status" / (key + ".json")
    state = {"status": "working", "signature": request.get("signature"), "updatedAt": time.time()}
    tmp = None
    try:
        work_id = normalize_id(request.get("id", ""))
        if key != cache_key(work_id):
            raise ValueError("Invalid queue entry")
        audio = resolve_audio(work_id, root, data)
        atomic_json(status_file, state)
        destination = wiki / "thumbs" / (key + ".jpg")
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=key + ".", suffix=".tmp.jpg", dir=destination.parent)
        os.close(fd)
        if generate(audio, work_id, tmp, root, data):
            if not valid_jpeg(tmp):
                raise RuntimeError("Generated artwork was invalid")
            os.replace(tmp, destination)
            state.update(status="ready", retryAt=time.time() + 86400)
        else:
            state.update(status="missing", retryAt=time.time() + MISSING_TTL)
    except Exception as error:
        # Never log media names, private metadata, URLs, or raw subprocess output.
        state.update(status="failed", retryAt=time.time() + FAILURE_TTL, error=type(error).__name__)
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
        state["updatedAt"] = time.time()
        atomic_json(status_file, state)
        # Preserve a newer request queued while this one was running.
        if read_json(request_file, {}) == request:
            request_file.unlink(missing_ok=True)
    return state


@contextmanager
def worker_lock(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    file = (directory / "worker.lock").open("a+b")
    locked = False
    try:
        if os.name == "nt":
            import msvcrt
            if file.seek(0, 2) == 0:
                file.write(b"0")
                file.flush()
            file.seek(0)
            try:
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError:
                pass
        else:
            import fcntl
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError:
                pass
        yield locked
    finally:
        file.close()  # OS releases the lock after success, crash, or interruption


def drain(data=None, wiki=None, root=None):
    directory = Path(data or paths.DATA) / "artwork"
    with worker_lock(directory) as acquired:
        if not acquired:
            return 0
        queue = directory / "queue"
        queue.mkdir(parents=True, exist_ok=True)
        completed, idle_since = 0, None
        while True:
            jobs = sorted(queue.glob("*.json"), key=lambda file: file.stat().st_mtime)[:256]
            if not jobs:
                idle_since = idle_since or time.monotonic()
                if time.monotonic() - idle_since > 3:
                    return completed
                time.sleep(0.25)
                continue
            idle_since = None
            for job in jobs:
                process_request(job, root, data, wiki)
                completed += 1


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    drain()
