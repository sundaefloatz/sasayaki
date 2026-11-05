#!/usr/bin/env python3
r"""
crunch_loop.py -- autonomous engine-feeder for a long cluster crunch. Every few minutes it checks
the JA backlog and (re)launches the transcribe + translate dispatchers whenever they're idle and
there's work left, so the whole house stays saturated for hours with no babysitting. Reachability-
aware: only points translate at nodes that answer. Detached launches survive this loop's exit.

  python crunch_loop.py            # default: feed for 6h, check every 5 min
  python crunch_loop.py --hours 6 --interval 300
"""
import os, sys, glob, time, json, argparse, subprocess, urllib.request

SUB = os.path.dirname(os.path.abspath(__file__))
JOBS = os.path.join(SUB, "_jobs")
sys.path.insert(0, SUB)
import paths
ROOT = paths.ROOT
AUD = (".m4a", ".mp3", ".wav", ".flac", ".opus", ".ogg")
VID = (".mp4", ".mkv", ".webm")
JA = ["Creator29 クリエイター29", "Creator23 クリエイター23", "Creator31 クリエイター31", "Creator07 クリエイター07",
      "Creator24 クリエイター24", "Creator15 クリエイター15", "Creator11 クリエイター11",
      "Creator13 クリエイター13", "Creator10 クリエイター10"]
TRANSLATE_NODES = [("qwen2.5:14b", "127.0.0.1")]           # 3090 lane. 14b (~9GB) FITS beside the ~8GB the
#   desktop apps hold; qwen2.5:32b (~19GB) no longer fits (19+8 > 24) -> CPU-offload -> wedge/timeout. Switched
#   2026-06-26. node-b (phi4) stays out: remote split-lane hangs on 10060 timeouts + caused a 70-worker pileup.
DLSITE_ROOT = os.path.join(paths.ROOT, 'DLsite', 'Audio')
DETACHED = 0x00000008  # DETACHED_PROCESS


def dlsite_pending():
    try:
        import transcribe_dir
        return len(transcribe_dir.pending(DLSITE_ROOT))   # official-subbed folders auto-protected
    except Exception:
        return 0


def running(pat):
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              f"@(Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
                              f"? {{ $_.CommandLine -match '{pat}' }}).Count"],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        return int(out or 0) > 0
    except Exception:
        return False


def pending_tx():
    """Audio in the JA creator list with no ja.srt anywhere -- mirror, legacy sibling, or the
    _aw_benchmark/bench-mirror hypothesis dir. paths.iter_works() already excludes
    _aw_benchmark from its walk (same as the old `if "_aw_benchmark" in dp: continue`), and
    paths.AUD is the exact union of this file's AUD+VID extension sets."""
    n = 0
    for d in JA:
        cd = os.path.join(ROOT, d)
        if not os.path.isdir(cd):
            continue
        hdir = paths.hyp_dir(d, "aw")
        for audio in paths.iter_works(cd):
            if paths.find_sub(audio, "ja.srt"):
                continue
            b = paths.stem_of(audio)
            if os.path.exists(os.path.join(hdir, b + ".ja.srt")):
                continue
            n += 1
    return n


def translate_backlog():
    """JA subs sitting in the benchmark hypothesis dir with no matching EN yet -- paths.hyp_dir()
    resolves to the new _data/bench mirror if Phase-4 has moved it, else the legacy in-library
    _aw_benchmark dir (same fallback bench_translate.py/bench_heretic.py use)."""
    aw = en = 0
    for d in JA:
        awd = paths.hyp_dir(d, "aw")
        if os.path.isdir(awd):
            aw += len(glob.glob(os.path.join(awd, "*.ja.srt")))
            en += len(glob.glob(os.path.join(awd, "*.en.srt")))
    return aw - en


def reachable(ip):
    try:
        urllib.request.urlopen(f"http://{ip}:11434/api/tags", timeout=4)
        return True
    except Exception:
        return False


def launch(args, log):
    f = open(log, "w", encoding="utf-8")
    subprocess.Popen([sys.executable] + args, cwd=SUB, stdout=f, stderr=subprocess.STDOUT,
                     creationflags=DETACHED, close_fds=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=6)
    ap.add_argument("--interval", type=int, default=300)
    a = ap.parse_args()
    os.makedirs(JOBS, exist_ok=True)
    end = time.time() + a.hours * 3600
    print(f"[crunch_loop] feeding for {a.hours}h, every {a.interval}s", flush=True)
    while time.time() < end:
        try:
            # Host 3090 shares VRAM with ~8GB of desktop apps -> run ONE heavy GPU job at a time, translate
            # first. Only transcribe the JA creators once the translate backlog is drained (else they thrash).
            if not running("dispatch_transcribe|fw_transcribe") and translate_backlog() == 0:   # fw_transcribe = real worker
                p = pending_tx()
                if p > 0:
                    print(f"[crunch_loop] {time.strftime('%H:%M')} transcribe idle, {p} pending -> launch", flush=True)
                    launch(["dispatch_transcribe.py", "--root", ROOT, "--lanes", "3", "--creators", "|".join(JA)],
                           os.path.join(JOBS, "crunch_tx.log"))
            if not running("transcribe_dir"):
                dp = dlsite_pending()
                if dp > 0:
                    print(f"[crunch_loop] {time.strftime('%H:%M')} DLsite idle, {dp} pending -> launch", flush=True)
                    launch(["transcribe_dir.py", "--root", DLSITE_ROOT, "--lanes", "3"],
                           os.path.join(JOBS, "crunch_dlsite.log"))
            if not running("dispatch_translate|translate_subs"):   # translate_subs = the actual lane worker (dispatch exits)
                b = translate_backlog()
                if b > 0:
                    backends = [f"{m}@http://{ip}:11434/v1" for m, ip in TRANSLATE_NODES if reachable(ip)]
                    if backends:
                        print(f"[crunch_loop] {time.strftime('%H:%M')} translate idle, {b} backlog -> "
                              f"{len(backends)} lane(s)", flush=True)
                        launch(["dispatch_translate.py", "--root", ROOT, "--lanes", str(len(backends)),
                                "--backends", ",".join(backends)],
                               os.path.join(JOBS, "crunch_tr.log"))   # 1 lane per backend = no thrash on one ollama
        except Exception as e:
            print(f"[crunch_loop] tick error: {e!r}", flush=True)
        time.sleep(a.interval)
    print("[crunch_loop] window elapsed; stopping (running dispatchers keep going).", flush=True)


if __name__ == "__main__":
    main()
