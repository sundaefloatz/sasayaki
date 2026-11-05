#!/usr/bin/env python3
r"""
yt_chapters.py -- pull YouTube's native video-chapter list (the timestamp index many ASMR
creators put in their descriptions, e.g. "00:00 Intro / 02:15 Ear Cleaning / 10:30 Brushing")
for already-downloaded YouTube-sourced works, and record it as real, creator-authored "sound
cues". Metadata-only (--skip-download, no re-fetch of audio); reads each work's .source.json
sidecar (written by yt_grab.py) for its source_url, batches all pending URLs through ONE
yt-dlp pass, and writes the chapter list back as a sibling <basename>.cues.json:

  [{"t": 135.0, "title": "Ear Cleaning", "source": "youtube_chapters"}, ...]

**Fallback**: many creators type a timestamp index directly in the description without it
ever registering as a real YouTube Chapters object (wrong formatting, too few entries, etc)
-- confirmed on Creator23's own channel, where `chapters` came back empty but the
description had a full bilingual JA/EN timestamp list. When native chapters are absent,
this parses the description text for `H:MM:SS  title` / `M:SS  title` lines instead (needs
3+ matches to count, to avoid false positives on unrelated timestamp-shaped text), tagged
`"source": "youtube_description"` -- still real/creator-authored, just a different source
field, never confused with `"source": "generated"` (see the chapter-generation prototype).

This is distinct from fingerprint_dedup.py (duplicate detection only, no timecodes) --
these are real per-video cue markers, straight from the source, not inferred.

  python yt_chapters.py --root "D:\...\Asmr" --creators "Creator12 クリエイター12"
  python yt_chapters.py --root "D:\...\Asmr" --creators "Creator12 クリエイター12" --force   # re-fetch all
"""
import os, re, sys, json, argparse, subprocess, tempfile

_DESC_TS = re.compile(
    r"^\s*(?:(\d{1,2}):)?(\d{1,2}):(\d{2})\s+(.+?)\s*$", re.M)


def _parse_description_timestamps(desc):
    """Fallback chapter extraction: a bilingual (or plain) 'H:MM:SS  title' index typed
    directly into the description, never registered as real YouTube chapters."""
    if not desc:
        return []
    hits = []
    for m in _DESC_TS.finditer(desc):
        h, mm, ss, title = m.groups()
        title = title.strip()
        if not title:
            continue
        t = (int(h) * 3600 if h else 0) + int(mm) * 60 + int(ss)
        hits.append((t, title))
    if len(hits) < 3:              # too few to trust -- avoid false positives
        return []
    out = []
    for t, title in hits:
        row = {"t": float(t), "source": "youtube_description"}
        if " / " in title:
            ja, en = title.split(" / ", 1)
            row["title_ja"] = ja.strip()
            row["title_en"] = en.strip()
            row["title"] = en.strip()
        else:
            row["title"] = title
        out.append(row)
    return out


def _sidecar_index(cdir):
    """source_url -> [stem, ...] for every YouTube-sourced work under cdir (may be >1 file
    sharing a URL is not expected in practice, but stems is a list to be safe)."""
    idx = {}
    for dirpath, _dirnames, filenames in os.walk(cdir):
        for fn in filenames:
            if not fn.endswith(".source.json"):
                continue
            try:
                sc = json.load(open(os.path.join(dirpath, fn), encoding="utf-8"))
            except Exception:
                continue
            if sc.get("platform") != "youtube" or not sc.get("source_url"):
                continue
            stem = os.path.join(dirpath, fn[: -len(".source.json")])
            idx.setdefault(sc["source_url"], []).append(stem)
    return idx


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--creators", nargs="+", required=True)
    ap.add_argument("--force", action="store_true", help="re-fetch even if .cues.json already exists")
    a = ap.parse_args()

    for creator in a.creators:
        cdir = os.path.join(a.root, creator)
        if not os.path.isdir(cdir):
            print(f"  {creator}: no such folder, skipping"); continue
        by_url = _sidecar_index(cdir)
        if not by_url:
            print(f"  {creator}: no youtube .source.json sidecars found (ingest not done yet?)"); continue
        todo = {u: stems for u, stems in by_url.items()
                if a.force or not any(os.path.exists(s + ".cues.json") for s in stems)}
        if not todo:
            print(f"  {creator}: nothing to do ({len(by_url)} sources already have cues)"); continue

        urls_fd, urls_file = tempfile.mkstemp(suffix=".txt", prefix="ytchap_urls_")
        with os.fdopen(urls_fd, "w", encoding="utf-8") as f:
            f.write("\n".join(todo.keys()))
        out_fd, out_file = tempfile.mkstemp(suffix=".jsonl", prefix="ytchap_out_")
        os.close(out_fd)
        cmd = [sys.executable, "-m", "yt_dlp", "--skip-download", "--no-check-certificate",
               "--ignore-errors", "--batch-file", urls_file,
               "--print-to-file", "%(webpage_url)s\t%(chapters)j\t%(description)j", out_file]
        print(f"  {creator}: fetching chapters for {len(todo)} videos...")
        subprocess.run(cmd)

        n_native = n_desc = n_none = 0
        try:
            for line in open(out_file, encoding="utf-8", errors="ignore"):
                parts = line.rstrip("\n").split("\t", 2)
                if len(parts) != 3:
                    continue
                url, chj, descj = parts
                stems = todo.get(url.strip())
                if not stems:
                    continue
                try:
                    chapters = json.loads(chj) if chj.strip() not in ("", "NA", "null") else None
                except Exception:
                    chapters = None
                cues = [{"t": round(float(c.get("start_time", 0)), 2),
                         "title": (c.get("title") or "").strip(), "source": "youtube_chapters"}
                        for c in (chapters or []) if (c.get("title") or "").strip()]
                if cues:
                    n_native += 1
                else:
                    try:
                        desc = json.loads(descj) if descj.strip() not in ("", "NA", "null") else ""
                    except Exception:
                        desc = ""
                    cues = _parse_description_timestamps(desc)
                    if cues:
                        n_desc += 1
                    else:
                        n_none += 1
                        continue
                for stem in stems:
                    json.dump(cues, open(stem + ".cues.json", "w", encoding="utf-8"), ensure_ascii=False)
        finally:
            for p in (urls_file, out_file):
                try:
                    os.remove(p)
                except OSError:
                    pass
        print(f"  {creator}: {n_native} with native chapters, {n_desc} from description text, "
              f"{n_none} with neither")


if __name__ == "__main__":
    main()
