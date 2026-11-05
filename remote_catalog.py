"""Metadata-only Sandbox catalog. JSON readers; serialized atomic merge writers."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import parse_qs, urlparse
import paths


def youtube_source(url):
    """Accept only video/playlist URLs; discard tracking and unrelated parameters."""
    p = urlparse(str(url).strip())
    if p.scheme not in ("http", "https") or p.username or p.password or p.port:
        raise ValueError("Paste a YouTube video or playlist URL.")
    host = (p.hostname or "").lower()
    q = parse_qs(p.query)
    if host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"):
        playlist = q.get("list", [""])[0]
        if playlist and p.path in ("/playlist", "/watch"):
            if not re.fullmatch(r"[A-Za-z0-9_-]{10,150}", playlist):
                raise ValueError("Invalid YouTube playlist ID.")
            return {"kind": "playlist", "id": playlist, "url": "https://www.youtube.com/playlist?list=" + playlist}
        video = q.get("v", [""])[0] if p.path == "/watch" else ""
        if p.path.startswith(("/shorts/", "/live/")):
            video = p.path.strip("/").split("/")[-1]
    elif host == "youtu.be":
        video = p.path.strip("/")
    else:
        raise ValueError("Only YouTube video and playlist URLs are supported.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
        raise ValueError("Invalid YouTube video ID.")
    return {"kind": "video", "id": video, "url": "https://www.youtube.com/watch?v=" + video}


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(20):
            try:
                os.replace(tmp, path)
                paths.make_host_writable(str(path))
                break
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(.05)  # a Windows status reader can briefly hold the old file
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


@contextmanager
def catalog_lock(path, timeout=30):
    """OS locks release on crashes; no stale lock-file deletion or shared temp names."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    lock_path = str(path) + ".lock"
    f = open(lock_path, "a+b")
    paths.make_host_writable(lock_path)
    if f.tell() == 0:
        f.write(b"0")
        f.flush()
    deadline = time.monotonic() + timeout
    locked = False
    try:
        while not locked:
            try:
                f.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Catalog is busy; retry the import.")
                time.sleep(.05)
        yield
    finally:
        if locked:
            f.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_UN)
        f.close()


def _work(entry):
    vid = str(entry.get("id") or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
        return None
    title = entry.get("title") or "Unavailable video"
    availability = entry.get("availability") or "unknown"
    if title.lower() in ("[private video]", "private video"):
        availability = "private"
    elif title.lower() in ("[deleted video]", "deleted video"):
        availability = "deleted"
    thumb = entry.get("thumbnail") or next((t.get("url") for t in reversed(entry.get("thumbnails") or []) if t.get("url")), "")
    if thumb and urlparse(thumb).scheme != "https":
        thumb = ""
    if not thumb and availability not in ("private", "deleted"):
        thumb = "https://i.ytimg.com/vi/" + vid + "/hqdefault.jpg"
    date = entry.get("upload_date") or ""
    if re.fullmatch(r"\d{8}", date):
        date = date[:4] + "-" + date[4:6] + "-" + date[6:]
    return {"id": "remote:youtube:" + vid, "videoId": vid, "platform": "youtube",
            "title": title, "base": title, "ja": title,
            "creator": entry.get("channel") or entry.get("uploader") or "Unknown creator",
            "channelId": entry.get("channel_id") or "", "date": date,
            "dur": entry.get("duration") or 0, "thumb": thumb,
            "sourceUrl": "https://www.youtube.com/watch?v=" + vid,
            "availability": availability, "artworkStatus": "source" if thumb else "unavailable",
            "sandbox": True, "remoteOnly": True, "canPlay": False, "canDownload": False,
            "kind": "remote", "tags": [], "hasJa": False, "hasEn": False}


def merge_capture(path, source, metadata, complete=True):
    """Preserve annotations and missing/private records; merge membership idempotently."""
    entries = metadata.get("entries") if source["kind"] == "playlist" else [metadata]
    if not isinstance(entries, list):
        raise ValueError("Source returned no playlist entries.")
    rows = [_work(e) for e in entries if isinstance(e, dict)]
    rows = [r for r in rows if r]
    expected = metadata.get("playlist_count") or metadata.get("n_entries") or len(entries)
    complete = complete and len(rows) == len(entries) and len(entries) >= int(expected)
    if not rows:
        raise ValueError("No identifiable videos were returned; existing Sandbox records were kept.")
    now = time.time()
    with catalog_lock(path):
        try:
            with open(path, encoding="utf-8") as f:
                catalog = json.load(f)
        except FileNotFoundError:
            catalog = {"schema": 1, "works": {}, "playlists": {}}
        works = catalog["works"]
        added = 0
        order = []
        for row in rows:
            wid = row["id"]
            order.append(wid)  # repeated videos are valid playlist occurrences; works stay unique
            prior = works.get(wid, {})
            added += not bool(prior)
            # Failed/private refreshes must not erase known title, art, creator or date.
            for field in ("title", "base", "ja", "creator", "channelId", "date", "dur", "thumb"):
                unavailable_title = field in ("title", "base", "ja") and row["availability"] in ("private", "deleted")
                if prior.get(field) and (unavailable_title or not row.get(field) or row.get(field) in ("Unknown creator", "Unavailable video")):
                    row[field] = prior[field]
            merged = {**prior, **row, "updatedAt": now, "playlistIds": list(prior.get("playlistIds", [])),
                      "localAsset": prior.get("localAsset")}
            merged["tags"] = prior.get("tags", [])
            if source["kind"] == "playlist" and source["id"] not in merged["playlistIds"]:
                merged["playlistIds"].append(source["id"])
            works[wid] = merged
        retained = []
        if source["kind"] == "playlist":
            prior = catalog["playlists"].get(source["id"], {})
            retained = [wid for wid in prior.get("workIds", []) if wid not in order]
            # A successful source exit is not proof of a full snapshot if known items vanished.
            complete = complete and not retained
            catalog["playlists"][source["id"]] = {**prior, "id": source["id"],
                "title": metadata.get("title") or prior.get("title") or source["id"],
                "sourceUrl": source["url"], "workIds": order + retained,
                "missingFromLastSync": retained, "fetchedAt": now,
                "lastSuccessfulSync": now if complete else prior.get("lastSuccessfulSync"),
                "status": "completed" if complete else "partial", "retrieved": len(order)}
        catalog["updatedAt"] = now
        atomic_json(path, catalog)
    return {"status": "completed" if complete else "partial", "imported": len(order),
            "added": added, "unavailable": sum(r["availability"] in ("private", "deleted", "unavailable") for r in rows),
            "retained": len(retained), "failed": max(0, int(expected) - len(rows)),
            "error": None if complete else ("Some previously saved entries were not returned; they were retained." if retained else "Some source metadata could not be retrieved; saved entries were retained."),
            "playlistId": source["id"] if source["kind"] == "playlist" else None}
