#!/usr/bin/env python3
r"""
make_playlist.py -- generate a curated .m3u from the live library, scored by mood. Pulls
/library.json off the dashboard (acoustic stats + tags) and ranks works for a target mood, then
writes an .m3u of dashboard stream URLs (playable in VLC / any player, on any device).

  python make_playlist.py                       # default: a "sleep" nap playlist, 14 tracks
  python make_playlist.py --mood sleep --n 14 --out "D:\...\_data\nap.m3u"
"""
import json, re, sys, os, argparse, urllib.parse, urllib.request
import paths

BASE = "http://localhost:8787"
MOODS = {
    "sleep": dict(tagrx=r"寝かしつけ|添い寝|睡眠|安眠|快眠|耳かき|耳掃除|ear\s?clean|whisper|囁|ささやき|sleep|睡眠導入|寝落ち",
                  want_quiet=True, want_long=True),
    "focus": dict(tagrx=r"環境音|asmr|集中|rain|雨|noise|ambient|tapping|タッピング", want_quiet=True, want_long=True),
    "tingle": dict(tagrx=r"耳舐め|ear\s?lick|kiss|キス|ブラシ|brush|massage|マッサージ|オイル|oil", want_quiet=False, want_long=False),
}


def get(path):
    return json.loads(urllib.request.urlopen(BASE + path, timeout=20).read().decode("utf-8"))


def score(w, m):
    s = 0.0
    tags = " ".join(w.get("tags") or [])
    title = (w.get("title") or "") + " " + (w.get("ja") or "")
    if re.search(m["tagrx"], tags + " " + title, re.I):
        s += 5
    sil = w.get("silence")
    if sil is not None:
        s += (sil * 3) if m["want_quiet"] else (1 - sil) * 1.5
    rms = w.get("rms")
    if rms is not None and m["want_quiet"]:
        s += max(0.0, (-rms - 18) / 22)          # softer (more negative dB) = calmer
    dur = w.get("dur") or 0
    if m["want_long"]:
        s += 1.5 if 1200 <= dur <= 6000 else (0.4 if dur > 600 else -0.5)   # 20-100 min ideal for a nap
    return s


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mood", default="sleep", choices=list(MOODS))
    ap.add_argument("--n", type=int, default=14)
    ap.add_argument("--per-creator", type=int, default=3)
    ap.add_argument("--out", default=os.path.join(paths.DATA, "nap.m3u"))
    a = ap.parse_args()

    lib = get("/library.json")
    m = MOODS[a.mood]
    ranked = sorted(lib, key=lambda w: score(w, m), reverse=True)
    picks, per = [], {}
    for w in ranked:
        if score(w, m) <= 0:
            break
        c = w.get("creator", "?")
        if per.get(c, 0) >= a.per_creator:
            continue
        per[c] = per.get(c, 0) + 1
        picks.append(w)
        if len(picks) >= a.n:
            break

    lines = ["#EXTM3U", f"#PLAYLIST:Sasayaki — {a.mood}"]
    for w in picks:
        dur = int(w.get("dur") or 0)
        title = f"{w.get('creator', '?')} — {w.get('title') or w.get('ja') or w.get('base')}"
        url = f"{BASE}/audio?id=" + urllib.parse.quote(w["id"], safe="")
        lines.append(f"#EXTINF:{dur},{title}")
        lines.append(url)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as output:
        output.write("\n".join(lines) + "\n")
    print(f"wrote {len(picks)} tracks -> {a.out}  (mood={a.mood})")
    for w in picks:
        d = int(w.get("dur") or 0)
        print(f"  {d//60:>3}m  {w.get('creator','?')[:18]:18}  {(w.get('title') or w.get('ja') or w.get('base'))[:46]}")


if __name__ == "__main__":
    main()
