#!/usr/bin/env python3
r"""
transcribe_dir.py -- transcribe every un-subbed audio/video under a directory TREE (recursive),
in parallel lanes on the local GPU, writing a sibling .ja.srt next to each file. Resumable (skips
anything that already has a .ja.srt). General-purpose: point it at DLsite\Audio, a creator folder,
anything. Reuses fw_transcribe.py (the proven anime-whisper transcriber).

  python transcribe_dir.py --root "D:\...\Asmr\DLsite\Audio" --lanes 3
  python transcribe_dir.py --root "..." --lanes 2 --limit 20
"""
import os, sys, json, argparse, tempfile, subprocess

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths
try:
    import context_pack as _ctx      # researcher's brief -> hotwords (optional)
except Exception:                    # noqa: BLE001
    _ctx = None
MODEL = os.path.join(SUB, "models", "anime-whisper-ct2")
AUD = (".m4a", ".mp3", ".wav", ".flac", ".opus", ".ogg")
VID = (".mp4", ".mkv", ".webm")
DETACHED = 0


def folder_has_official(fs):
    # official / bundled subs are sacred (esp. DLsite): never add machine subs inside such a folder.
    # signals: an English sub (machine transcribe-only never writes .en.srt) or a .ass/.ssa file.
    return any(f.lower().endswith(".en.srt") for f in fs) or any(
        os.path.splitext(f)[1].lower() in (".ass", ".ssa") for f in fs)


def pending(root, protect_official=True, exclude_names=None):
    # exclude_names: basenames (exact match) to skip regardless of pending status -- for
    # queue-audit exclusions (sound-effect clips, confirmed duplicates) that shouldn't burn
    # GPU time, without touching the actual library files on disk.
    exclude_names = exclude_names or set()
    out = []
    for dp, dns, fs in os.walk(root):
        # Prune _-prefixed/dot dirs (app data, staging, venvs, caches) in place so os.walk never
        # descends into them -- mirrors paths.py's SKIP/_is_skip_root_dir convention, which this
        # walk bypassed entirely until a whole-root run swept up a venv's bundled scipy test-fixture
        # WAVs (deliberately malformed edge-case files) and burned hours of GPU transcribing them,
        # crashing on one with an exotic bit depth. Root-level only (mirrors SKIP's own scope note);
        # a later os.walk with root=<creator dir> is unaffected since these never appear mid-tree.
        dns[:] = [d for d in dns if not d.startswith((".", "_"))]
        if protect_official and folder_has_official(fs):
            continue   # 24k-gold rule: leave official-subbed works entirely alone
        for f in sorted(fs):
            if f in exclude_names:
                continue
            ext = os.path.splitext(f)[1].lower()
            if ext in AUD + VID and ".subbed." not in f:
                full = os.path.join(dp, f)
                if not paths.find_sub(full, "ja.srt"):   # mirror-first, legacy-sibling fallback
                    out.append(full)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--lanes", type=int, default=3)
    ap.add_argument("--lang", default="ja")
    ap.add_argument("--compute", default="int8_float16")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--allow-official", action="store_true", help="(unsafe) also transcribe inside official-subbed folders")
    ap.add_argument("--exclude-file", default="", help="text file of basenames (one per line) to skip regardless of pending status (queue-audit exclusions)")
    a = ap.parse_args()

    exclude_names = set()
    if a.exclude_file:
        with open(a.exclude_file, encoding="utf-8") as ef:
            exclude_names = {l.strip() for l in ef if l.strip()}
        print(f"excluding {len(exclude_names)} name(s) from {a.exclude_file}", flush=True)

    files = pending(a.root, protect_official=not a.allow_official, exclude_names=exclude_names)
    if a.limit:
        files = files[:a.limit]
    if not files:
        print("nothing pending under", a.root); return
    print(f"{len(files)} pending under {a.root} -> {a.lanes} lane(s)", flush=True)

    lanes = [[] for _ in range(a.lanes)]
    for i, f in enumerate(files):
        lanes[i % a.lanes].append(f)

    os.makedirs(os.path.join(SUB, "_jobs"), exist_ok=True)
    procs = []
    for li, lf in enumerate(lanes):
        if not lf:
            continue
        items = []
        for f in lf:
            it = {"input": f, "srt_transcribe": paths.art(f, "ja.srt", make=True)}
            if _ctx is not None:
                try:
                    it["hotwords"] = _ctx.hotwords_for(f)   # title + creator + brief keywords
                except Exception:    # noqa: BLE001
                    pass
            items.append(it)
        hinted = sum(1 for it in items if it.get("hotwords"))
        print(f"  lane {li}: {hinted}/{len(items)} items carry a title/brief hint", flush=True)
        cfg = {"model": MODEL, "device": "cuda", "compute_type": a.compute, "language": a.lang,
               "tasks": ["transcribe"], "vad": False, "word_timestamps": False, "items": items}
        cfgp = os.path.join(tempfile.gettempdir(), f"transcribe_dir_lane{li}.json")
        json.dump(cfg, open(cfgp, "w", encoding="utf-8"))
        log = os.path.join(SUB, "_jobs", f"transcribe_dir_lane{li}.log")
        procs.append(subprocess.Popen([sys.executable, os.path.join(SUB, "fw_transcribe.py"), cfgp],
                                      stdout=open(log, "w", encoding="utf-8"), stderr=subprocess.STDOUT))
        print(f"  lane {li}: {len(lf)} files -> {log}", flush=True)
    for p in procs:
        p.wait()
    print("all lanes done.", flush=True)


if __name__ == "__main__":
    main()
