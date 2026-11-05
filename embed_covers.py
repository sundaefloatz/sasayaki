#!/usr/bin/env python3
"""
embed_covers.py -- generate each work's AUDIO-FINGERPRINT cover (PNG) and embed it as
album art in the audio file, so any player (Jellyfin, etc.) shows it. Same generative
look as the /library page: soft blobs seeded by title, shaped by sound (louder=brighter,
more binaural=wider/symmetric, more silence=sparser).

Covers are saved to Sasayaki\\covers\\ (reusable). Embedding is LOSSLESS (ffmpeg -c copy),
writes a temp file then atomically replaces, is resumable (skips files that already have a
cover stream), and only touches mp3 / m4a / mp4 / flac (others are skipped, not corrupted).

  python embed_covers.py                 # generate + embed across the archive
  python embed_covers.py --gen-only      # only write the PNG covers, never touch audio
  python embed_covers.py --limit 3       # validate on a few first
  python embed_covers.py --creators "Creator23 クリエイター23"
"""
import os, re, sys, json, glob, argparse, subprocess, hashlib
import numpy as np
from PIL import Image

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths
ROOT_DEFAULT = paths.ROOT
COVERS = os.path.join(SUB, "covers")
AINDEX = os.path.join(paths.WIKI, "audio_index.json")
AUD = (".m4a", ".mp3", ".wav", ".flac", ".opus", ".ogg", ".aac")
VID = (".mp4", ".mkv", ".webm", ".m4v")
EMBEDDABLE = (".mp3", ".m4a", ".mp4", ".m4v", ".flac")
PALETTE = [(34, 211, 238), (45, 212, 191), (91, 140, 255), (139, 123, 255)]


def load_feats():
    out = {}
    try:
        idx = json.load(open(AINDEX, encoding="utf-8"))
    except Exception:
        return out
    for rel, v in idx.items():
        parts = rel.replace("/", "\\").split("\\")
        if len(parts) >= 2:
            out[(parts[0], os.path.splitext(parts[-1])[0])] = v
    return out


def make_cover(base, f, size=640):
    seed = int(hashlib.md5(base.encode("utf-8")).hexdigest()[:8], 16)
    rng = np.random.RandomState(seed)
    rms = f.get("rmsDb"); rms = -24.0 if (rms is None or rms == float("-inf")) else float(rms)
    width = f.get("stereoWidthDb"); width = -20.0 if width is None else float(width)
    sil = f.get("silenceRatio"); sil = 0.12 if sil is None else float(sil)
    bright = min(1.0, max(.22, (rms + 42) / 30)); spread = min(1.0, max(.12, (width + 30) / 30))
    n = 3 + int((1 - sil) * 4)
    yy, xx = np.mgrid[0:size, 0:size].astype(float)
    img = np.zeros((size, size, 3)); img[:, :, 0] += .038; img[:, :, 1] += .047; img[:, :, 2] += .067
    for _ in range(n):
        col = np.array(PALETTE[rng.randint(len(PALETTE))]) / 255.0
        cx = size * (.5 + (rng.rand() - .5) * spread * 1.5); cy = size * (.18 + rng.rand() * .64)
        r = size * (.16 + rng.rand() * .24); a = (.30 + rng.rand() * .32) * bright
        g = np.exp(-((xx - cx) ** 2 + (yy - cy) ** 2) / (2 * (r * .55) ** 2)) * a
        for k in range(3):
            img[:, :, k] += g * col[k]
        if spread > .5:
            g2 = np.exp(-((xx - (size - cx)) ** 2 + (yy - cy) ** 2) / (2 * (r * .55) ** 2)) * a * .7
            for k in range(3):
                img[:, :, k] += g2 * col[k]
    cd = np.sqrt((xx - size / 2) ** 2 + (yy - size * .42) ** 2) / (size * .78)
    img *= (1 - .5 * np.clip(cd, 0, 1) ** 2)[:, :, None]
    return Image.fromarray(np.clip(img * 255, 0, 255).astype("uint8"), "RGB")


def has_cover(audio):
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v",
                              "-show_entries", "stream=codec_type", "-of", "csv=p=0", audio],
                             capture_output=True, text=True, timeout=25).stdout
        return "video" in out
    except Exception:
        return False


def embed(audio, png):
    ext = os.path.splitext(audio)[1].lower()
    if ext not in EMBEDDABLE:
        return "skip-format"
    tmp = audio + ".cov" + ext
    base = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", audio, "-i", png]
    if ext == ".mp3":
        cmd = base + ["-map", "0:a", "-map", "1:0", "-c", "copy", "-id3v2_version", "3",
                      "-metadata:s:v", "title=cover", "-metadata:s:v", "comment=Cover (front)",
                      "-disposition:v", "attached_pic", tmp]
    elif ext == ".flac":
        cmd = base + ["-map", "0:a", "-map", "1:0", "-c", "copy", "-disposition:v", "attached_pic", tmp]
    else:  # m4a / mp4 / m4v
        cmd = base + ["-map", "0:a", "-map", "1:0", "-c:a", "copy", "-c:v", "mjpeg",
                      "-disposition:v", "attached_pic", "-movflags", "+faststart", tmp]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if r.returncode == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > os.path.getsize(audio) * 0.6:
            os.replace(tmp, audio)
            return "ok"
        if os.path.exists(tmp):
            os.remove(tmp)
        return "fail: " + (r.stderr.strip().splitlines()[-1] if r.stderr.strip() else "?")
    except Exception as e:
        if os.path.exists(tmp):
            try: os.remove(tmp)
            except Exception: pass
        return f"fail: {e!r}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=ROOT_DEFAULT)
    ap.add_argument("--creators", default="")
    ap.add_argument("--gen-only", action="store_true")
    ap.add_argument("--force", action="store_true", help="re-embed even if a cover exists")
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    os.makedirs(COVERS, exist_ok=True)
    feats = load_feats()
    want = [c.strip() for c in a.creators.split("|") if c.strip()]
    creators = want or [d for d in os.listdir(a.root)
                        if os.path.isdir(os.path.join(a.root, d)) and not d.startswith(("_", "."))]
    stats = {}
    done = 0
    for c in creators:
        cdir = os.path.join(a.root, c)
        if not os.path.isdir(cdir):
            continue
        seen = set()
        walk = [(dp, fs) for dp, ds, fs in os.walk(cdir) if not any(p.startswith(("_", ".")) for p in os.path.relpath(dp, cdir).split(os.sep))]
        for dp, files in walk:                                # recurse: works now live in per-work subfolders
          for f in sorted(files):
            ext = os.path.splitext(f)[1].lower()
            if ext not in AUD + VID or ".subbed." in f.lower():
                continue
            base = os.path.splitext(f)[0]
            if base in seen:
                continue
            seen.add(base)
            audio = os.path.join(dp, f)
            png = os.path.join(COVERS, hashlib.md5((c + "/" + base).encode("utf-8")).hexdigest() + ".png")
            if not os.path.exists(png):
                try:
                    make_cover(base, feats.get((c, base), {})).save(png)
                except Exception as e:
                    stats["gen-fail"] = stats.get("gen-fail", 0) + 1
                    continue
            if a.gen_only:
                stats["gen"] = stats.get("gen", 0) + 1
                continue
            if not a.force and has_cover(audio):
                stats["already"] = stats.get("already", 0) + 1
                continue
            res = embed(audio, png)
            key = res.split(":")[0]
            stats[key] = stats.get(key, 0) + 1
            if res.startswith("fail"):
                print(f"  ! {os.path.basename(audio)[:48]:48} {res}", flush=True)
            else:
                print(f"  {key:5} {os.path.basename(audio)[:56]}", flush=True)
            done += 1
            if a.limit and done >= a.limit:
                print(f"\n[limit {a.limit} reached]  stats: {stats}", flush=True)
                return
    print(f"\nstats: {stats}  -> covers in {COVERS}", flush=True)


if __name__ == "__main__":
    main()
