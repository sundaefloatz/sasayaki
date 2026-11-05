#!/usr/bin/env python3
"""Preserve YouTube metadata without media downloads or analysis jobs.

CLI defaults to wiki for compatibility. Import explicitly requests Sandbox.
"""
import argparse
import glob
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import paths
from remote_catalog import atomic_json, catalog_lock, merge_capture, youtube_source

SEED = Path(paths.DATA) / "wiki_seed"


class ImportFailure(Exception):
    """Deliberately safe message that may be shown to the browser."""


def cookie(app=None):
    """Resolve the existing vault registry; never expose cookie contents or paths."""
    app = Path(app or paths.APP).resolve()
    secrets = app / "_secrets"
    reg = secrets / "cookie_registry.json"
    if not reg.exists():
        return ""
    try:
        config = json.loads(reg.read_text(encoding="utf-8"))
        for key, source in config.get("sources", {}).items():
            if key not in ("youtube", "yt") and source.get("domain") not in ("youtube.com", "www.youtube.com"):
                continue
            if source.get("runner") != "local":
                return ""
            vault = (app / str(config.get("vault", "_secrets/cookies")).replace("\\", "/")).resolve()
            candidate = (vault / str(source.get("cookie", "")).replace("\\", "/")).resolve()
            if not vault.is_relative_to(secrets.resolve()) or not candidate.is_relative_to(vault):
                raise ImportFailure("YouTube cookie configuration has an invalid path.")
            return str(candidate) if candidate.is_file() else ""
    except ImportFailure:
        raise
    except (OSError, ValueError, TypeError):
        raise ImportFailure("YouTube cookie configuration could not be read.") from None
    return ""


def _runtime(full=False):
    if importlib.util.find_spec("yt_dlp") is None:
        raise ImportFailure("yt-dlp is missing from the app runtime. Rebuild the app image.")
    if full and (not shutil.which("ffmpeg") or not shutil.which("ffprobe")):
        raise ImportFailure("FFmpeg/FFprobe are required for thumbnail and caption conversion.")


def _run(args, timeout=600):
    try:
        return subprocess.run([sys.executable, "-m", "yt_dlp", "--ignore-config", *args],
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise ImportFailure("YouTube did not finish within the import time limit; existing records were kept.") from None
    except OSError:
        raise ImportFailure("The metadata worker could not start.") from None


def _source_failure(stderr):
    text = stderr.lower()
    if "sign in" in text or "cookies" in text or "private" in text:
        return "YouTube requires access to this source. Check the locally configured YouTube cookies."
    if "429" in text or "too many requests" in text:
        return "YouTube temporarily limited requests. Try again later."
    if "not available" in text or "unavailable" in text or "not exist" in text:
        return "The requested source is unavailable. Existing records were kept."
    return "YouTube metadata retrieval failed. Existing records were kept."


def capture_sandbox(source):
    _runtime()
    args = ["--skip-download", "--flat-playlist", "--dump-single-json", "--ignore-errors",
            "--no-warnings", "--socket-timeout", "20", "--retries", "2", "--extractor-retries", "2"]
    ck = cookie()
    if ck:
        args += ["--cookies", ck]
    result = _run(args + ["--", source["url"]])
    try:
        metadata = json.loads(result.stdout)
        if not isinstance(metadata, dict):
            raise ValueError()
    except (ValueError, TypeError):
        raise ImportFailure(_source_failure(result.stderr)) from None
    try:
        summary = merge_capture(Path(paths.DATA) / "sandbox_remote" / "catalog.json", source,
                                metadata, complete=result.returncode == 0)
        if result.returncode:
            summary["error"] = _source_failure(result.stderr)
        return summary
    except (ValueError, TimeoutError) as exc:
        raise ImportFailure(str(exc)) from None


def reindex():
    target = SEED / "seeds.json"
    with catalog_lock(target):
        rows = {}
        if target.exists():
            try:
                rows = {r["id"]: r for r in json.loads(target.read_text(encoding="utf-8")).get("seeds", [])}
            except (ValueError, KeyError):
                raise ImportFailure("The existing wiki seed index needs repair; it was not overwritten.") from None
        # Legacy title-based paths and stable-ID paths can coexist. Latest metadata wins,
        # while light/partial captures never remove previously preserved enrichment.
        for ij in sorted(SEED.glob("**/*.info.json"), key=lambda p: p.stat().st_mtime):
            try:
                d = json.loads(ij.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            vid = d.get("id")
            if not vid or d.get("_type") == "playlist":
                continue
            base = str(ij)[:-len(".info.json")]
            thumb = base + ".jpg"
            prior = rows.get(vid, {})
            row = {"id": vid, "title": d.get("title"),
                "channel": d.get("channel") or d.get("uploader") or "",
                "date": d.get("upload_date") or "", "dur": d.get("duration") or 0,
                "url": d.get("webpage_url") or "https://youtu.be/" + vid,
                "thumb": os.path.relpath(thumb, paths.DATA) if os.path.isfile(thumb) else "",
                "captions": [os.path.basename(p) for p in glob.glob(glob.escape(base) + "*.srt")],
                "desc_len": len(d.get("description") or ""), "captured": time.strftime("%Y-%m-%d %H:%M")}
            for field in ("title", "channel", "date", "dur", "thumb", "captions", "desc_len"):
                if not row[field] and prior.get(field):
                    row[field] = prior[field]
            rows[vid] = {**prior, **row}
        atomic_json(target, {"updated": time.strftime("%Y-%m-%d %H:%M"), "count": len(rows),
                           "seeds": sorted(rows.values(), key=lambda r: (r["channel"], r["date"]), reverse=True)})
    return len(rows)


def capture_wiki(source, light=False):
    _runtime(full=not light)
    SEED.mkdir(parents=True, exist_ok=True)
    out = str(SEED / "%(channel_id,channel)s" / "%(id)s.%(ext)s")
    args = ["--skip-download", "--write-info-json", "--dump-json", "--no-simulate", "--ignore-errors", "--no-warnings",
            "--socket-timeout", "20", "--retries", "2", "-o", out]
    ck = cookie()
    if ck:
        args += ["--cookies", ck]
    if not light:
        args += ["--write-thumbnail", "--convert-thumbnails", "jpg", "--write-description",
                 "--write-auto-subs", "--write-subs", "--sub-langs", "ja,en,en-orig,zh-Hans", "--convert-subs", "srt"]
    # The lock deliberately serialises yt-dlp writes into the shared seed tree. A second import
    # waits for a running capture (bounded by _run's own 600 s limit) instead of failing after the
    # default 30 s with "Catalog is busy".
    with catalog_lock(SEED / "capture", timeout=900):
        result = _run(args + ["--", source["url"]])
        count = reindex()
    captured = []
    for line in result.stdout.splitlines():
        try:
            item = json.loads(line)
            if isinstance(item, dict) and item.get("id") and item.get("_type") != "playlist":
                captured.append(item["id"])
        except ValueError:
            continue
    if not captured:
        raise ImportFailure(_source_failure(result.stderr))
    return {"status": "completed" if result.returncode == 0 else "partial",
            "imported": len(set(captured)), "totalSeeds": count, "destination": "wiki",
            "error": _source_failure(result.stderr) if result.returncode else None}


def perform_import(url, destination="wiki", light=False):
    try:
        source = youtube_source(url)
    except ValueError as exc:
        raise ImportFailure(str(exc)) from None
    if destination == "sandbox":
        return capture_sandbox(source)
    if destination == "wiki":
        return capture_wiki(source, light)
    raise ImportFailure("Unknown import destination.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--light", action="store_true")
    parser.add_argument("--destination", choices=("wiki", "sandbox"), default="wiki")
    a = parser.parse_args()
    try:
        result = perform_import(a.url, a.destination, a.light)
        print(json.dumps(result))
        return 0 if result["status"] == "completed" else 2
    except ImportFailure as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
