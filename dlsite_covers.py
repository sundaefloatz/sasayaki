#!/usr/bin/env python3
r"""
dlsite_covers.py -- make DLsite works show cover art in the library grid (they already stream +
subtitle via /audio + /subs; only the cover was missing). DLsite product art lives at the PRODUCT
level (an イラスト/*.jpg illustration, or the _products.json 'jacket'), several folders above the
deeply-nested track file, so Get-WorkThumb (which checks the audio's dir + its parent) never finds
it. This drops a validated `cover.jpg` at each track's parent-of-dir -- exactly where Get-WorkThumb's
parent check looks -- so every track resolves its product cover with NO server change.

Idempotent (skips a target that already has cover.jpg). Validates images by magic bytes + min size so
the known broken 8658-byte HTML-error "covers" in the DLsite tree are never used.

  python dlsite_covers.py --root "D:\Resources\Media\Music\Asmr"
  python dlsite_covers.py --root "..." --dry-run
"""
import os, sys, json, shutil, argparse, subprocess

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

IMG = (".jpg", ".jpeg", ".png", ".webp")
MAGIC = {".jpg": (b"\xff\xd8\xff",), ".jpeg": (b"\xff\xd8\xff",),
         ".png": (b"\x89PNG\r\n\x1a\n",), ".webp": (b"RIFF",)}


def valid_image(p, min_bytes=2048):
    try:
        if os.path.getsize(p) < min_bytes:
            return False
        head = open(p, "rb").read(16)
    except Exception:
        return False
    ext = os.path.splitext(p)[1].lower()
    m = MAGIC.get(ext, ())
    return not m or any(head.startswith(x) for x in m)


def best_image(tree):
    """Best cover source under a product tree: prefer high-res illustration, largest valid image."""
    cands = []
    for dp, _dn, fns in os.walk(tree):
        for f in fns:
            if f.lower().endswith(IMG):
                p = os.path.join(dp, f)
                if valid_image(p):
                    # rank: prefer 高画質/high-res + illustration, then by size
                    score = os.path.getsize(p)
                    low = f.lower()
                    if "高画質" in f or "high" in low:
                        score += 10_000_000
                    if "イラスト" in dp or "illust" in dp.lower():
                        score += 5_000_000
                    cands.append((score, p))
    if not cands:
        return None
    return max(cands)[1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=paths.ROOT)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    aidx = os.path.join(paths.WIKI, "audio_index.json")
    idx = json.load(open(aidx, encoding="utf-8"))

    # cover target for each DLsite track = parent-of-its-dir (what Get-WorkThumb's parent check reads)
    targets = {}                                   # target_dir -> a track path under it (for embedded fallback)
    for key, v in idx.items():
        if v.get("creator") != "DLsite":
            continue
        audio = os.path.join(a.root, key.replace("/", os.sep).replace("\\", os.sep))
        target = os.path.dirname(os.path.dirname(audio))
        targets.setdefault(target, audio)

    made = skipped = embedded = failed = 0
    for target, sample_track in sorted(targets.items()):
        dest = os.path.join(target, "cover.jpg")
        # skip only if a lean thumbnail cover already exists (<800KB); regenerate oversized ones
        if os.path.exists(dest) and valid_image(dest) and os.path.getsize(dest) < 800_000:
            skipped += 1
            continue
        # product root: walk up from target to the DLsite/Audio/<circle>/<product> level for art
        src = best_image(target)
        if not src:
            # try one level up (some products nest the audio one deeper than the art)
            src = best_image(os.path.dirname(target))
        if src:
            if a.dry_run:
                print(f"  would place {os.path.basename(src)} -> {os.path.relpath(dest, a.root)}")
            else:
                # downscale to a ~600px thumbnail (product art is 1920px+, 5-9MB — far too heavy
                # for a grid card); matches community covers' ~200KB. ffmpeg keeps aspect ratio.
                rc = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src, "-vf", "scale=600:-1",
                                     "-q:v", "3", "--", dest], check=False, capture_output=True).returncode
                if rc != 0 or not valid_image(dest):     # scale failed (odd format) -> raw copy fallback
                    shutil.copy2(src, dest)
            made += 1
            continue
        # no illustration anywhere: extract the embedded cover from a track
        if a.dry_run:
            print(f"  would try embedded-extract for {os.path.relpath(target, a.root)}")
            embedded += 1
            continue
        try:
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", sample_track, "-an",
                            "-frames:v", "1", "-vf", "scale=500:-1", "--", dest],
                           check=False, capture_output=True)
            if valid_image(dest):
                embedded += 1
            else:
                if os.path.exists(dest):
                    os.remove(dest)
                failed += 1
        except Exception:
            failed += 1

    print(f"\nDLsite covers: {made} placed from illustrations, {embedded} from embedded art, "
          f"{skipped} already had one, {failed} had no usable art "
          f"({len(targets)} product/variant dirs total)")


if __name__ == "__main__":
    main()
