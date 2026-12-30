#!/usr/bin/env python3
"""gallery_build.py -- collect the pictures that came WITH audio works into the app's gallery.

What counts as a picture that came with a work:
  * anything in a sub-folder of a creator's library folder (illustration folders, bonus folders, FANBOX packs, album artwork)
  * anything inside a DLsite product, grouped by product
  * the pictures of downloaded ci-en posts (_cien_staging/**/cien/<creator>/<post>/)
What does not: files loose in a creator's own folder and files named exactly like the track beside them (both are the video
thumbnails a download leaves behind, already used as covers), folders starting with "_" or ".", and tiny icons.

Everything is written under the app's wiki folder; the library itself is only read:
  _wiki/<creator>/_gallery/<id>_t.jpg    small preview (long edge 480 px)
  _wiki/<creator>/_gallery/<id>_v.jpg    web-sized copy (long edge 1600 px) for the viewer
  _wiki/<creator>/_gallery.json          that creator's sets (the wiki page reads it)
  _wiki/_gallery_index.json              every set of every creator (the /gallery page reads it)

Ids are a hash of the library-relative path, so file names stay ASCII. Safe to rerun: unchanged pictures are skipped. The
server starts `--all` in the background when the gallery is opened; one run at a time (a lock in _data/gallery).

usage:   gallery_build.py --all [--force]            gallery_build.py --creator "Example Creator" [--creator ...] [--force]
         gallery_build.py --all --dry-run            only say what it would collect
"""
import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths                      # noqa: E402
from artwork_worker import IMAGES, natural_key, worker_lock   # noqa: E402

THUMB, VIEW, TINY = 480, 1600, 200
AUDIO = {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".opus", ".aac", ".wma", ".mp4", ".mkv", ".webm", ".m4v", ".mov", ".avi", ".ts"}
FORMAT_DIRS = {"mp3", "wav", "flac", "m4a", "aac", "ogg", "opus"}      # "<work>/mp3" is a format of the work, not a work
STAGING, APP_DIRS = "_cien_staging", {"sasayaki"}
INDEX = "_gallery_index.json"


def picture_id(relative):
    return hashlib.sha1(relative.replace("\\", "/").encode("utf-8")).hexdigest()[:12]


def _rel(path):
    return os.path.relpath(path, paths.ROOT).replace("\\", "/")


def _ext(name):
    return os.path.splitext(name)[1].lower()


# ---------------------------------------------------------------- what to collect
def _pictures(directory, files):
    """The pictures of one folder, without the ones named like a track beside them."""
    tracks = {os.path.splitext(n)[0] for n in files if _ext(n) in AUDIO}
    out = []
    for n in files:
        p = os.path.join(directory, n)
        if _ext(n) in IMAGES and not n.startswith(".") and os.path.splitext(n)[0] not in tracks and not os.path.islink(p):
            try:
                if os.path.getsize(p) > 0:
                    out.append(p)
            except OSError:
                pass                                     # vanished between the listing and now
    return out


def _walk(top):
    """[(folder, pictures, has a track)] below top, skipping "_" and "." folders."""
    for directory, subdirs, files in os.walk(top):
        subdirs[:] = sorted((d for d in subdirs if not d.startswith((".", "_"))), key=natural_key)
        yield directory, _pictures(directory, sorted(files, key=natural_key)), any(_ext(n) in AUDIO for n in files)


def _new_set(folder, kind, title=None, date=None):
    return {"folder": folder, "title": title or os.path.basename(folder), "prefix": _rel(folder), "kind": kind, "date": date, "pics": []}


def creator_sets(creator_dir):
    """The picture sets of one creator folder, each tied to the folder of the work it came with."""
    creator_dir = os.path.abspath(creator_dir)
    dlsite = os.path.basename(creator_dir).lower() == "dlsite"
    found = list(_walk(creator_dir))
    with_tracks = set()                                  # folders that hold a track somewhere below them
    for directory, _pics, tracks in found:
        while tracks and directory not in with_tracks and len(directory) >= len(creator_dir):
            with_tracks.add(directory)
            directory = os.path.dirname(directory)
    sets = {}
    for directory, pics, _tracks in found:
        if not pics or directory == creator_dir:         # loose in the creator folder = leftover video thumbnails
            continue
        parts = os.path.relpath(directory, creator_dir).split(os.sep)
        if dlsite:                                       # DLsite/Audio/<circle>/<product>/...
            folder = os.path.join(creator_dir, *parts[:3])
        else:
            folder = directory
            while folder != creator_dir and (folder not in with_tracks or os.path.basename(folder).lower() in FORMAT_DIRS):
                folder = os.path.dirname(folder)
            if folder == creator_dir:                    # an illustration folder of the creator, not of one work
                folder = os.path.join(creator_dir, parts[0])
        kind = "dlsite" if dlsite else "work" if folder in with_tracks else "art"
        sets.setdefault(folder, _new_set(folder, kind))["pics"] += pics
    return [s for s in sets.values() if s["pics"]]


def match_creator(name, creators):
    """The library folder a ci-en creator name belongs to ("音声あお♡めいど" -> "Example A - 音声あお"), or the name itself when
    none or several fit. By name only: the ids in creators.json are known to be shared by two creators."""
    fold = lambda s: unicodedata.normalize("NFKC", s).casefold()
    if name in creators:
        return name
    for part in re.split(r"[\s♡♥★☆@,./|・、。]+", unicodedata.normalize("NFKC", name)):
        if len(part) >= 3 and part.casefold() != "asmr":
            hits = [c for c in creators if fold(part) in fold(c)]
            if len(hits) == 1:
                return hits[0]
    return name


def _post_date(folder):
    for n in sorted(os.listdir(folder)):
        if n.lower().endswith(".json"):
            try:
                with open(os.path.join(folder, n), encoding="utf-8") as fh:
                    d = json.load(fh)
                m = re.match(r"\d{4}-\d{2}-\d{2}", str(d.get("datePublished") or d.get("date") or ""))
                if m:
                    return m.group(0)
            except (OSError, ValueError, AttributeError):
                pass
    return None


def post_title(folder_name):
    """'1001306 【サンプル有】title〖ヴィヤンド♡プラン以上〗' -> 'title': without the post number and the plan and sample tags."""
    t = re.sub(r"^\d+\s+", "", folder_name)
    t = re.sub(r"[〖【\[][^〗】\]]*(?:プラン|サンプル)[^〗】\]]*[〗】\]]", "", t).strip()
    return t or folder_name


def cien_sets(creators):
    """{creator: sets} for the downloaded ci-en posts."""
    out, base = {}, os.path.join(paths.ROOT, STAGING)
    for top in (os.path.join(base, "cien"), os.path.join(base, "bulk", "cien")):
        for who in sorted(os.listdir(top)) if os.path.isdir(top) else []:
            if not os.path.isdir(os.path.join(top, who)):
                continue
            for post in sorted(os.listdir(os.path.join(top, who))):
                folder = os.path.join(top, who, post)
                if os.path.isdir(folder):
                    pics = [p for _d, found, _t in _walk(folder) for p in found]
                    if pics:
                        s = _new_set(folder, "cien", post_title(post), _post_date(folder)); s["pics"] = pics
                        out.setdefault(match_creator(who, creators), []).append(s)
    return out


def library_creators():
    return sorted(d for d in os.listdir(paths.ROOT) if not d.startswith((".", "_")) and d.lower() not in APP_DIRS
                  and os.path.isdir(os.path.join(paths.ROOT, d)))


def drop_repeats(pics):
    """One copy of each picture: packs repeat the same file beside every audio format."""
    by_size, out = {}, []
    for p in pics:
        same = by_size.setdefault(os.path.getsize(p), [])
        if same:
            digest = _digest(p)
            if any(_digest(q) == digest for q in same):
                continue
        same.append(p); out.append(p)
    return out


def _digest(path):
    with open(path, "rb") as fh:
        return hashlib.sha1(fh.read()).digest()


# ---------------------------------------------------------------- making the copies
def _probe(path):
    run = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height,pix_fmt", "-of", "json", path],
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, stdin=subprocess.DEVNULL)
    try:
        s = json.loads(run.stdout)["streams"][0]
        return int(s["width"]), int(s["height"]), str(s.get("pix_fmt") or "")
    except (ValueError, KeyError, IndexError):
        return 0, 0, ""


def _scale(edge):
    return f"scale='if(gt(iw,ih),min({edge},iw),-2)':'if(gt(iw,ih),-2,min({edge},ih))':flags=lanczos,format=yuvj420p"


def convert(source, thumb, view, see_through=False):
    """Both JPEG copies in one decode, long edges capped, never enlarged. Each appears whole or not at all."""
    where = os.path.dirname(view)
    tmp = []
    try:
        for _ in range(2):
            fd, name = tempfile.mkstemp(suffix=".jpg", dir=where)
            os.close(fd); tmp.append(name)
        # a cut-out character has no background: put a light one behind it, or JPEG turns it black
        base = ("[0:v]format=rgba,split[a][b];[a]drawbox=c=0xF1ECEE@1:t=fill:replace=1[p];[p][b]overlay=format=auto,"
                if see_through else "[0:v]") + "split[x][y];"
        run = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", source, "-an", "-filter_complex",
                              f"{base}[x]{_scale(THUMB)}[t];[y]{_scale(VIEW)}[v]",
                              "-map", "[t]", "-frames:v", "1", "-q:v", "4", tmp[0], "-map", "[v]", "-frames:v", "1", "-q:v", "3", tmp[1]],
                             capture_output=True, timeout=180, stdin=subprocess.DEVNULL)
        if run.returncode or min(os.path.getsize(t) for t in tmp) < 200:
            raise RuntimeError("ffmpeg could not convert it: " + run.stderr.decode("utf-8", "replace")[-120:].strip())
        for name, final in zip(tmp, (thumb, view)):
            os.chmod(name, 0o644)                        # mkstemp makes it private; the server may run as another user
            os.replace(name, final)
    finally:
        for name in tmp:
            if os.path.exists(name):
                os.remove(name)


def build_picture(source, out_dir, pid, known=None, force=False):
    """The manifest entry of one picture. `known` = its entry from the last run, reused while the file is unchanged."""
    t, v = os.path.join(out_dir, pid + "_t.jpg"), os.path.join(out_dir, pid + "_v.jpg")
    st = os.stat(source)
    entry = {"name": os.path.basename(source), "id": pid, "bytes": st.st_size, "mtime": int(st.st_mtime)}
    same = known and known.get("bytes") == st.st_size and known.get("mtime", entry["mtime"]) == entry["mtime"]
    if same and not force:
        if known.get("skip"):
            return dict(entry, skip=known["skip"])
        if known.get("w") and os.path.exists(t) and os.path.exists(v):
            return dict(entry, w=known["w"], h=known["h"])
    w, h, pix = _probe(source)
    if not w:
        return dict(entry, skip="unreadable")
    if max(w, h) < TINY:
        return dict(entry, skip="tiny")
    try:
        convert(source, t, v, see_through=bool(re.search(r"rgba|bgra|argb|abgr|ya8|ya16|yuva|gbrap|pal8", pix)))
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        return dict(entry, skip="failed", why=str(exc)[-160:])
    w, h, _pix = _probe(v)
    return dict(entry, w=w, h=h)


# ---------------------------------------------------------------- manifests
def _read(path):
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path, data):
    fd, tmp = tempfile.mkstemp(suffix=".json", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _day(stamp):
    return time.strftime("%Y-%m-%d", time.localtime(stamp))


def build_sets(creator, sets, force=False, workers=4, first=False):
    """Make the copies for one creator's sets and write that creator's manifest. Returns (pictures, failures)."""
    home = os.path.join(paths.WIKI, creator)
    out_dir, manifest = os.path.join(home, "_gallery"), os.path.join(home, "_gallery.json")
    old = _read(manifest)
    old_sets = {a.get("prefix"): a for a in old.get("albums", [])}
    known = {i["id"]: i for a in old.get("albums", []) for i in a.get("images", []) + a.get("skipped", [])}
    if sets:
        os.makedirs(out_dir, exist_ok=True)
    albums, today = [], time.strftime("%Y-%m-%d")
    with cf.ThreadPoolExecutor(workers) as pool:
        for s in sets:
            jobs = []
            for p in drop_repeats(s["pics"]):
                pid = picture_id(_rel(p))
                jobs.append(pool.submit(build_picture, p, out_dir, pid, known.get(pid), force))
            s["jobs"] = jobs
        for s in sets:
            done = [j.result() for j in s.pop("jobs")]
            was = old_sets.get(s["prefix"], {})
            date = s["date"] or _day(max((d["mtime"] for d in done), default=0))
            # what arrived after the gallery first existed is listed by the day it arrived, older things by their own date
            album = {"title": s["title"], "prefix": s["prefix"], "id": picture_id(s["prefix"]), "kind": s["kind"], "date": date,
                     "added": was.get("added") or (date if first or was else today), "images": [d for d in done if "skip" not in d]}
            skipped = [d for d in done if "skip" in d]
            if skipped:
                album["skipped"] = skipped
            albums.append(album)
    # ci-en downloads are a waiting room that gets emptied: keep what was already collected from it
    here = {a["prefix"] for a in albums}
    albums += [a for a in old.get("albums", []) if a.get("kind") == "cien" and a.get("prefix") not in here
               and a.get("images") and all(os.path.exists(os.path.join(out_dir, i["id"] + "_v.jpg")) for i in a["images"])]
    count = sum(len(a["images"]) for a in albums)
    if not albums:
        if os.path.exists(manifest):
            os.remove(manifest)
    elif albums != old.get("albums"):
        _write(manifest, {"creator": creator, "built": time.strftime("%Y-%m-%d %H:%M:%S"), "count": count, "albums": albums})
    keep = {i["id"] for a in albums for i in a["images"]}
    for n in os.listdir(out_dir) if os.path.isdir(out_dir) else []:
        m = re.fullmatch(r"([0-9a-f]{12})_[tv]\.jpg", n)
        if m and m.group(1) not in keep:
            os.remove(os.path.join(out_dir, n))
    return count, [i for a in albums for i in a.get("skipped", []) if i["skip"] != "tiny"]


def write_index(complete=True):
    """One small file for the /gallery page, from the manifests on disk. Not `complete` until the first full run has ended."""
    sets = []
    for creator in sorted(os.listdir(paths.WIKI)):
        for a in _read(os.path.join(paths.WIKI, creator, "_gallery.json")).get("albums", []):
            if a.get("images"):
                sets.append({"id": a.get("id") or picture_id(a["prefix"]), "creator": creator, "title": a["title"], "prefix": a["prefix"],
                             "kind": a.get("kind", "work"), "date": a.get("date", ""), "added": a.get("added", a.get("date", "")),
                             "images": [[i["id"], i["w"], i["h"]] for i in a["images"]]})
    sets.sort(key=lambda s: (s["added"], s["date"], s["prefix"]), reverse=True)
    path = os.path.join(paths.WIKI, INDEX)
    count = sum(len(s["images"]) for s in sets)
    was = _read(path)
    if was.get("sets") != sets or was.get("complete") != complete:
        _write(path, {"built": time.strftime("%Y-%m-%d %H:%M:%S"), "complete": complete, "count": count, "sets": sets})
    return len(sets), count


def is_first_run():
    """True until one full run has finished: until then everything counts as old stock, not as a new arrival."""
    return not _read(os.path.join(paths.WIKI, INDEX)).get("complete")


def build_creator(creator, force=False, workers=4):
    folder = os.path.join(paths.ROOT, creator)
    if not os.path.isdir(folder):
        raise SystemExit(f"no such creator folder: {folder}")
    first = is_first_run()
    count, failed = build_sets(creator, creator_sets(folder) + cien_sets(library_creators()).get(creator, []), force, workers, first)
    write_index(not first)
    print(f"{creator}: {count} picture(s)" + (f", {len(failed)} could not be read" if failed else ""))
    return 1 if failed else 0


def collect():
    names = library_creators()
    found = {c: creator_sets(os.path.join(paths.ROOT, c)) for c in names}
    for c, sets in cien_sets(names).items():
        found[c] = found.get(c, []) + sets
    return {c: s for c, s in found.items() if s}


def build_all(force=False, workers=4):
    if not os.path.isdir(paths.ROOT):
        print("library folder is not available; nothing changed"); return 1
    os.makedirs(paths.WIKI, exist_ok=True)
    found = collect()
    first = is_first_run()
    had = {c for c in os.listdir(paths.WIKI) if os.path.isfile(os.path.join(paths.WIKI, c, "_gallery.json"))}
    if not found and had:                                # an unplugged drive or a lost mount looks like an empty library
        print("no pictures found although the gallery has some; nothing changed"); return 1
    bad = 0
    for c in sorted(set(found) | had):
        count, failed = build_sets(c, found.get(c, []), force, workers, first)
        bad += len(failed)
        if first and count:
            write_index(False)                           # the page fills up while the first run works
    n, count = write_index()
    print(f"{count} picture(s) in {n} set(s), {len(found)} creator(s)" + (f", {bad} could not be read" if bad else ""))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--creator", action="append", default=[])
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()
    if not a.all and not a.creator:
        ap.error("--all or --creator is needed")
    if a.dry_run:
        for c, sets in collect().items():
            print(f"{sum(len(s['pics']) for s in sets):5} pictures {len(sets):4} sets  {c}")
        return 0
    lock = Path(paths.DATA) / "gallery"
    lock.mkdir(parents=True, exist_ok=True)
    with worker_lock(lock) as mine:
        if not mine:
            print("another gallery run is working"); return 0
        return build_all(a.force, a.workers) if a.all else max(build_creator(c, a.force, a.workers) for c in a.creator)


if __name__ == "__main__":
    sys.exit(main())
