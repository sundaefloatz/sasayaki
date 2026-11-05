#!/usr/bin/env python3
r"""
survey_playlists.py -- RESEARCH-ONLY enumeration of *external* ASMR playlists (other people's
curations) we might mine for training data later. Nothing is downloaded: flat-playlist metadata
only (per-video id / title / channel / duration). Writes _data/mining_playlists.json so we can size
the corpus, see which creators recur, and decide what's worth pulling -- BEFORE touching bytes.

  python survey_playlists.py URL [URL ...]
  python survey_playlists.py --file urls.txt
"""
import os, sys, json, subprocess, argparse
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

ROOT = paths.ROOT
OUT = os.path.join(paths.DATA, "mining_playlists.json")
COOKIES = r"C:\Users\owner\Downloads\cookies.txt"


def survey(url):
    cmd = [sys.executable, "-m", "yt_dlp", "--flat-playlist", "--dump-single-json",
           "--no-warnings", "--no-check-certificate", "--ignore-errors"]
    if os.path.exists(COOKIES):
        cmd += ["--cookies", COOKIES]
    cmd += [url]
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
    try:
        d = json.loads(p.stdout)
    except Exception:
        return {"url": url, "error": (p.stderr or "no json").strip()[:200]}
    entries = [e for e in (d.get("entries") or []) if e]
    vids, chans, secs = [], Counter(), 0
    for e in entries:
        dur = e.get("duration") or 0
        secs += dur or 0
        ch = e.get("channel") or e.get("uploader") or ""
        if ch:
            chans[ch] += 1
        vids.append({"id": e.get("id"), "title": e.get("title"),
                     "channel": ch, "dur": int(dur or 0)})
    return {"url": url, "playlist": d.get("title"), "uploader": d.get("uploader") or d.get("channel"),
            "count": len(vids), "hours": round(secs / 3600, 1),
            "top_channels": chans.most_common(12), "videos": vids}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("urls", nargs="*")
    ap.add_argument("--file", default="")
    a = ap.parse_args()
    urls = list(a.urls)
    if a.file:
        urls += [l.strip() for l in open(a.file, encoding="utf-8") if l.strip() and not l.startswith("#")]
    if not urls:
        print("give playlist URLs (or --file urls.txt)"); sys.exit(2)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    book = {}
    if os.path.exists(OUT):
        try: book = json.load(open(OUT, encoding="utf-8"))
        except Exception: pass
    allchan = Counter()
    for u in urls:
        print(f"=== surveying {u} ===", flush=True)
        s = survey(u)
        key = (s.get("url") or u).split("list=")[-1]
        book[key] = s
        json.dump(book, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        if "error" in s:
            print(f"   ERROR: {s['error']}")
        else:
            print(f"   '{s['playlist']}' by {s['uploader']}  ::  {s['count']} videos, ~{s['hours']}h")
            for ch, n in s["top_channels"][:6]:
                print(f"      {n:4}x  {ch}")
            for ch, n in s["top_channels"]:
                allchan[ch] += n
    print(f"\n=== corpus so far: {sum(v.get('count',0) for v in book.values() if 'error' not in v)} videos "
          f"across {len(book)} playlists ===")
    print("most-curated creators across all surveyed playlists:")
    for ch, n in allchan.most_common(20):
        print(f"  {n:4}x  {ch}")
    print(f"\nmanifest -> {OUT}")


if __name__ == "__main__":
    main()
