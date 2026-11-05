#!/usr/bin/env python3
r"""
cluster_run.py -- one orchestrator, several SELECTABLE cluster modes. The Sasayaki cluster
(local 3090 + any jacked-in nodes: a friend's 3080 Ti, zettlab iGPU, ...) can be pointed at a
job in different shapes depending on what you want:

  --mode intratask   Split ONE file across every ASR GPU and transcribe it together, then merge.
                     Makes a *single* long task ~Nx faster (the "both GPUs on one stream" idea).
                     Chunks are silence-aligned (no words cut) and weighted by node speed.

  --mode roles       Separate-role processing: ASR nodes transcribe while LLM nodes translate,
                     pipelined. The 3090 scans audio; a friend's phi4 translates finished .ja.srt
                     in parallel -> the whole transcribe+translate job per file finishes sooner.

  --mode perfile     Classic per-file parallelism (one file per lane) -> delegates to
                     dispatch_transcribe.py across local lanes + the best remote ASR worker.

  --mode learn       Self-learning flywheel: the cluster grades its own past output, runs a
                     JA-model bake-off, and rebuilds the dataset + creator embedding index so the
                     "Sasayaki brain" grows with the collection. Safe/internal by default
                     (--research also mines new sources; off unless asked).

It always reads the LIVE roster (_jobs/discovered.json, written by discover-workers.ps1) so it
auto-uses whatever nodes are jacked in -- no hardcoded IPs.

  python cluster_run.py --mode intratask --file "D:\...\creator\long stream.m4a"
  python cluster_run.py --mode intratask --auto                 # pick the longest un-subbed file
  python cluster_run.py --mode roles --creators "Creator23 クリエイター23"
  python cluster_run.py --mode perfile --lanes 3
  python cluster_run.py --mode learn
"""
import os, sys, re, json, glob, time, argparse, tempfile, subprocess, threading, urllib.request
from concurrent.futures import ThreadPoolExecutor

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
MODEL = os.path.join(SUB, "models", "anime-whisper-ct2")
ROSTER = os.path.join(SUB, "_jobs", "discovered.json")
AUD = (".m4a", ".mp3", ".wav", ".flac", ".opus", ".ogg")
VID = (".mp4", ".mkv", ".webm")
sys.path.insert(0, SUB)

# node tier -> relative throughput weight (how big a slice of one file it should get)
TIER_WEIGHT = {"gpu-heavy": 3.0, "gpu": 2.5, "gpu-light": 2.0, "cpu": 0.5, "potato": 0.3}


def runtime_paths():
    # Import-only tooling and candidate-only capture must not inspect paths.py's
    # machine defaults or layout marker. Legacy modes resolve paths when invoked.
    import paths
    return paths


def default_root():
    # --root's default is the shared library root, read when a run needs it rather than in a
    # module-level assignment: importing this file, or a capture given an explicit --root, never
    # touches paths.py. (Two tests pulled in opposite directions here until 2026-10-08.)
    return runtime_paths().ROOT


# ----------------------------- roster -----------------------------
def _lan_first(url):
    """rank a URL so we prefer a LAN address (192.168/10/172) over a Tailscale 100.x CGNAT one."""
    return 0 if re.search(r"//(192\.168\.|10\.|172\.(1[6-9]|2\d|3[01])\.)", url or "") else 1


def load_roster():
    """Return (asr_workers, llm_workers), deduped to ONE entry per physical host. Local 3090 is
    always an in-process ASR lane; same box reached via LAN + Tailscale collapses to the LAN URL."""
    asr = [{"name": "local-3090", "kind": "local", "url": None, "weight": 3.0}]
    try:
        data = json.load(open(ROSTER, encoding="utf-8"))
    except Exception:
        data = {}
    by_host = {}                                            # host -> merged candidate (best urls)
    for w in data.values():
        host = w.get("host") or w.get("ip", "")
        h = by_host.setdefault(host, {"host": host, "gpu": w.get("gpu", "?"),
                                       "weight": TIER_WEIGHT.get((w.get("tier") or "").lower(), 1.0),
                                       "models": w.get("models") or [], "asr": [], "ollama": []})
        if w.get("asr"):
            h["asr"].append(w["asr"])
        if w.get("ollama"):
            h["ollama"].append(w["ollama"].rstrip("/"))
    llm = []
    for h in by_host.values():
        au = sorted(set(h["asr"]), key=_lan_first)
        if au and asr_alive(au[0]):
            asr.append({"name": f"{h['host']} [{h['gpu']}]", "kind": "remote",
                        "url": au[0], "weight": h["weight"]})
        ol = sorted(set(h["ollama"]), key=_lan_first)
        if ol:
            llm.append({"name": h["host"], "url": ol[0], "models": h["models"], "weight": h["weight"]})
    return asr, llm


def asr_alive(url):
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/health", timeout=4) as r:
            return json.loads(r.read()).get("ok") is True
    except Exception:
        return False


# ----------------------------- audio helpers -----------------------------
def ffprobe_dur(path):
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                              "-of", "csv=p=0", path], capture_output=True, text=True).stdout.strip()
        return float(out)
    except Exception:
        return 0.0


def snap_to_silence(path, t, window=30.0, noise="-35dB", mind=0.4):
    """Decode only a small window around t and return the silence midpoint nearest t (or t)."""
    a = max(0.0, t - window)
    try:
        p = subprocess.run(["ffmpeg", "-ss", f"{a}", "-t", f"{window * 2}", "-i", path,
                            "-af", f"silencedetect=noise={noise}:d={mind}", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=90)
        starts = [a + float(x) for x in re.findall(r"silence_start:\s*([0-9.]+)", p.stderr)]
        ends = [a + float(x) for x in re.findall(r"silence_end:\s*([0-9.]+)", p.stderr)]
        mids = [(s + e) / 2 for s, e in zip(starts, ends)] + starts + ends
        if mids:
            return min(mids, key=lambda m: abs(m - t))
    except Exception:
        pass
    return t


def plan_chunks(path, dur, lanes):
    """Weighted, silence-aligned cut points -> list of (t0, t1) per lane (fast nodes get more)."""
    if len(lanes) <= 1 or dur <= 0:
        return [(0.0, dur)]
    wsum = sum(l["weight"] for l in lanes)
    cuts, acc = [], 0.0
    for l in lanes[:-1]:
        acc += l["weight"]
        cuts.append(snap_to_silence(path, dur * acc / wsum))
    bounds = [0.0] + sorted(c for c in cuts if 0 < c < dur) + [dur]
    return [(bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1)]


def extract_chunk(path, t0, t1):
    fd, out = tempfile.mkstemp(suffix=".wav", prefix="cluster_")
    os.close(fd)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t0}", "-t", f"{t1 - t0}", "-i", path,
                    "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", out],
                   capture_output=True)
    return out


# ----------------------------- transcribe lanes -----------------------------
_LOCAL = {"model": None}


def transcribe_local(path):
    if _LOCAL["model"] is None:
        from faster_whisper import WhisperModel
        print("  [local] loading anime-whisper on cuda ...", flush=True)
        try:
            _LOCAL["model"] = WhisperModel(MODEL, device="cuda", compute_type="int8_float16")
        except Exception as e:
            print(f"  [local] cuda load failed ({e!r}); cpu/int8", flush=True)
            _LOCAL["model"] = WhisperModel(MODEL, device="cpu", compute_type="int8")
    from fw_transcribe import run_task
    return run_task(_LOCAL["model"], path, "transcribe", "ja", use_vad=False)


def transcribe_remote(url, wav, name, lang="ja"):
    body = open(wav, "rb").read()
    req = urllib.request.Request(url.rstrip("/") + "/transcribe", data=body, method="POST",
                                 headers={"X-Lang": lang, "X-Task": "transcribe", "X-Name": name,
                                          "Content-Type": "application/octet-stream"})
    with urllib.request.urlopen(req, timeout=3600) as r:
        return json.loads(r.read()).get("cues", [])


def srt_of(cues):
    from fw_transcribe import fmt_ts, wrap_text
    out, i = [], 1
    for c in sorted(cues, key=lambda x: x["start"]):
        t = wrap_text((c.get("text") or "").strip())
        if not t:
            continue
        out.append(f"{i}\n{fmt_ts(c['start'])} --> {fmt_ts(c['end'])}\n{t}\n")
        i += 1
    return "\n".join(out)


def merge(parts):
    """parts: list of (offset, cues). Offset each, concat, sort, drop adjacent dup text."""
    allc = []
    for off, cues in parts:
        for c in cues:
            allc.append({"start": c["start"] + off, "end": c["end"] + off, "text": c.get("text", "")})
    allc.sort(key=lambda x: x["start"])
    out = []
    for c in allc:
        if out and c["text"].strip() == out[-1]["text"].strip() and abs(c["start"] - out[-1]["start"]) < 1.2:
            continue                       # boundary duplicate from overlapping silence
        out.append(c)
    return out


# ----------------------------- file selection -----------------------------
def pending_files(root, creators=None):
    paths = runtime_paths()
    out = []
    skip = {"Sasayaki", "_wiki", "_data", "_secrets", "_remote", "covers", "models"}
    dirs = creators or [d for d in os.listdir(root)
                        if os.path.isdir(os.path.join(root, d)) and d not in skip and not d.startswith("_")]
    for c in dirs:
        cdir = os.path.join(root, c)
        if not os.path.isdir(cdir):
            continue
        for f in sorted(glob.glob(os.path.join(cdir, "*"))):
            if os.path.splitext(f)[1].lower() not in AUD + VID or ".subbed." in os.path.basename(f):
                continue
            base = os.path.splitext(f)[0]
            hyp = os.path.join(paths.hyp_dir(c, "aw"), os.path.basename(base) + ".ja.srt")
            done = paths.find_sub(f, "ja.srt") or os.path.exists(hyp)
            if not done:
                out.append(f)
    return out


# ----------------------------- modes -----------------------------
def mode_intratask(a, asr, llm):
    paths = runtime_paths()
    if a.file:
        targets = [a.file]
    else:
        pend = pending_files(a.root, a.creators.split("|") if a.creators else None)
        pend.sort(key=ffprobe_dur, reverse=True)              # longest first = biggest win
        targets = pend[:1] if a.auto else pend[:a.limit or 1]
    if not targets:
        print("no target file (use --file, or --auto on a creator with un-subbed audio)."); return
    lanes = asr if not a.no_local else [w for w in asr if w["kind"] == "remote"]
    # an ASR lane slower than realtime (iGPU/CPU) BOTTLENECKS a split instead of helping it.
    # keep the local GPU + only fast remote GPUs; skip potato tiers unless forced.
    fast = [w for w in lanes if w["kind"] == "local" or w["weight"] >= 1.0 or a.include_slow]
    dropped = [w["name"] for w in lanes if w not in fast]
    if dropped:
        print(f"  (skipping slow ASR lane(s) for the split: {', '.join(dropped)} "
              f"— too slow to help; --include-slow to force)")
    lanes = fast
    if len(lanes) < 2:
        print(f"! only {len(lanes)} fast ASR lane(s) live -> no real split speedup. "
              f"Start asr_worker on another GPU (e.g. a friend's 3080 Ti) and re-run.")
    print(f"intratask: {len(lanes)} ASR lane(s): " + ", ".join(l["name"] for l in lanes))
    for f in targets:
        dur = ffprobe_dur(f)
        chunks = plan_chunks(f, dur, lanes)
        print(f"\n=== {os.path.basename(f)}  ({dur/60:.1f} min -> {len(chunks)} chunk(s)) ===")
        wav = [None] * len(chunks)
        results, t0 = [None] * len(chunks), time.time()

        def work(i):
            lane, (s, e) = lanes[i], chunks[i]
            ts = time.time()
            if lane["kind"] == "local":
                cues = transcribe_local(extract_chunk(f, s, e) if len(chunks) > 1 else f)
            else:
                wav[i] = extract_chunk(f, s, e)
                cues = transcribe_remote(lane["url"], wav[i], os.path.basename(f))
            print(f"  [{lane['name']}] chunk {i} {s/60:.1f}-{e/60:.1f}min -> "
                  f"{len(cues)} cues in {time.time()-ts:.0f}s", flush=True)
            results[i] = (s, cues)

        with ThreadPoolExecutor(max_workers=len(chunks)) as ex:
            list(ex.map(work, range(len(chunks))))
        for w in wav:
            if w and os.path.exists(w):
                try: os.remove(w)
                except OSError: pass
        cues = merge([r for r in results if r])
        out = paths.art(f, "ja.srt", make=True)
        open(out, "w", encoding="utf-8").write(srt_of(cues))
        wall = time.time() - t0
        print(f"  merged {len(cues)} cues -> {out}   wall={wall:.0f}s  "
              f"(~{dur/max(wall,1):.1f}x realtime across the cluster)")


def mode_roles(a, asr, llm):
    """ASR nodes transcribe; LLM nodes translate finished .ja.srt -- run concurrently."""
    if not llm:
        print("no LLM/ollama nodes in the roster -> nothing to run the translate role."); return
    remote_asr = next((w["url"] for w in asr if w["kind"] == "remote"), "")
    print(f"roles: TRANSCRIBE on local 3090" + (f" + {remote_asr}" if remote_asr else "")
          + f"  ||  TRANSLATE on {len(llm)} LLM node(s): " + ", ".join(l['name'] for l in llm))
    tx = ["python", "dispatch_transcribe.py", "--root", a.root, "--lanes", str(a.lanes or 2)]
    if remote_asr:
        tx += ["--remote-asr", remote_asr]
    if a.creators:
        tx += ["--creators", a.creators]
    tr = ["python", "dispatch_translate.py", "--root", a.root, "--auto", "--hyp-subdir", "auto"]
    if a.creators:
        tr += ["--creators", a.creators.replace("|", ",")]
    print("  launching transcribe + translate roles in parallel ...")
    p1 = subprocess.Popen(tx, cwd=SUB)
    time.sleep(8)                                  # let a few .ja.srt appear before translation starts consuming
    p2 = subprocess.Popen(tr, cwd=SUB)
    p1.wait(); p2.wait()
    print("roles run complete.")


def mode_perfile(a, asr, llm):
    remote_asr = next((w["url"] for w in asr if w["kind"] == "remote"), "")
    cmd = ["python", "dispatch_transcribe.py", "--root", a.root, "--lanes", str(a.lanes or 3)]
    if remote_asr:
        cmd += ["--remote-asr", remote_asr]
    if a.creators:
        cmd += ["--creators", a.creators]
    print("perfile -> " + " ".join(cmd))
    subprocess.run(cmd, cwd=SUB)


def mode_learn(a, asr, llm):
    """Self-learning flywheel: grade -> bake-off -> rebuild dataset + creator index."""
    WIKI = runtime_paths().WIKI
    steps = [
        ["python", "grade_transcripts.py", "--root", a.root],
        ["python", "grade_translations.py", "--root", a.root],
        ["python", "model_bakeoff.py"],                                  # GPU-gated; waits if busy
        ["python", "build_dataset.py", "--root", a.root, "--out", WIKI],
        ["python", "build_creator_index.py", "--root", a.root, "--out", WIKI],
    ]
    if a.research:
        steps.append(["python", "discover_sources.py", "--root", a.root])   # opt-in: mines new sources
    print(f"learn: self-improvement flywheel ({len(steps)} steps; the worker grows the Sasayaki brain)")
    for cmd in steps:
        script = os.path.join(SUB, cmd[1])
        if not os.path.exists(script):
            print(f"  - skip (missing): {cmd[1]}"); continue
        print(f"\n  >>> {' '.join(cmd[1:])}")
        try:
            subprocess.run(cmd, cwd=SUB, timeout=a.learn_timeout)
        except subprocess.TimeoutExpired:
            print(f"  (timed out after {a.learn_timeout}s; moving on)")
    print("\nlearn pass complete -> _wiki/grades.json, bakeoff.json, corpus.jsonl, creator_index.json")


def mode_auto(a, asr, llm):
    """Adaptive default: read the live roster and pick the strategy that fits the hardware."""
    fast = [w for w in asr if w["kind"] == "local" or w["weight"] >= 1.0]   # GPUs quick enough for ASR
    print("auto: picking a strategy from the live roster ...")
    if len(fast) >= 2:
        print(f"  -> intratask ({len(fast)} fast ASR GPUs available: split one file across them)")
        if not a.file and not a.auto:
            a.auto = True                                  # default target = the longest un-subbed file
        return mode_intratask(a, asr, llm)
    if llm:
        print(f"  -> roles (1 ASR GPU + {len(llm)} LLM node(s): transcribe ‖ translate in parallel)")
        return mode_roles(a, asr, llm)
    print("  -> perfile (single node: per-file lanes)")
    return mode_perfile(a, asr, llm)


MODES = {"auto": mode_auto, "intratask": mode_intratask, "roles": mode_roles,
         "perfile": mode_perfile, "learn": mode_learn}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", default="auto", choices=list(MODES),
                    help="auto (default) = adaptive: pick the strategy from the live roster")
    ap.add_argument("--root", default=None, help="library root (default: the configured SASAYAKI_ROOT)")
    ap.add_argument("--file", default="", help="intratask: a single file to split across GPUs")
    ap.add_argument("--creators", default="", help="'|'-separated creator folders")
    ap.add_argument("--auto", action="store_true", help="intratask: pick the longest un-subbed file")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--lanes", type=int, default=0)
    ap.add_argument("--no-local", action="store_true", help="intratask: don't use the local GPU (it's busy)")
    ap.add_argument("--include-slow", action="store_true", help="intratask: also use slow (iGPU/CPU) ASR lanes")
    ap.add_argument("--research", action="store_true", help="learn: also mine new sources (opt-in)")
    ap.add_argument("--learn-timeout", type=int, default=3600)
    ap.add_argument("--candidate-outbox", help="intratask only: preserve a complete chunked ASR review candidate")
    ap.add_argument("--candidate-only", action="store_true", help="capture candidates without changing canonical subtitles")
    ap.add_argument("--candidate-job", help="durable candidate job directory; required with --resume")
    ap.add_argument("--candidate-worker", action="append", default=[], help="explicit private numeric ASR worker URL; repeat for more lanes")
    ap.add_argument("--candidate-local-model", help="existing local faster-whisper model directory; resolved before capture")
    ap.add_argument("--chunk-seconds", type=int, default=300, help="candidate chunks, 1-900 seconds; at most 64 chunks")
    ap.add_argument("--resume", action="store_true", help="resume the exact saved candidate job")
    ap.add_argument("--retry-uncertain", action="store_true", help="with --resume, explicitly repeat unconfirmed requests")
    a = ap.parse_args()

    capture_flags = (a.candidate_only or a.candidate_job or a.candidate_worker or a.candidate_local_model
                     or a.resume or a.retry_uncertain or a.chunk_seconds != 300)
    if capture_flags and not a.candidate_outbox:
        ap.error("Candidate controls require --candidate-outbox")
    if a.candidate_outbox:
        if a.mode != "intratask" or not a.file or a.auto or a.creators or a.limit:
            ap.error("Candidate capture requires explicit --mode intratask --file; automatic or other modes are unsupported")
        if a.lanes or a.include_slow or a.research or a.learn_timeout != 3600 or (a.no_local and a.candidate_local_model):
            ap.error("Candidate capture uses explicit worker URLs and an optional local model; legacy scheduling controls do not apply")
        if a.resume and not a.candidate_job:
            ap.error("--resume requires the original --candidate-job directory")
        if a.retry_uncertain and not a.resume:
            ap.error("--retry-uncertain requires --resume")
        if a.root is None:
            a.root = default_root()
        from pathlib import Path
        from uuid import uuid4
        from cluster_candidate_job import remote_lane, run_job
        canonical_paths = None
        if not a.candidate_only:
            from ai_candidate_receipts import checked_path
            canonical_paths = runtime_paths()
            requested_root = checked_path(Path(a.root).absolute())
            configured_root = checked_path(Path(canonical_paths.ROOT).absolute())
            if os.path.normcase(str(requested_root)) != os.path.normcase(str(configured_root)):
                ap.error("Canonical capture requires --root to match the configured SASAYAKI_ROOT; use --candidate-only for another library")
        lanes = []
        if not a.no_local:
            # The project's models/ may be an intentional junction to its heavy-data
            # disk. Resolve this configured model once; the coordinator validates
            # the real target and still refuses private roots/reparse traversal.
            configured_model = Path(a.candidate_local_model or MODEL).absolute()
            if any(part.casefold() in {"owner_private", "family_private", "private_tier"}
                   or part.casefold().endswith("_private") for part in configured_model.parts):
                ap.error("Private model paths are refused")
            local_model = str(configured_model.resolve(strict=True))
            lanes.append({"id": "local", "kind": "local", "url": None, "model_id": local_model})
        lanes.extend(remote_lane(url, i) for i, url in enumerate(a.candidate_worker))
        outbox = Path(a.candidate_outbox).absolute()
        job = Path(a.candidate_job).absolute() if a.candidate_job else outbox / ".cluster-jobs" / uuid4().hex
        # Resolve only the output location; the coordinator creates it after spooling.
        canonical = None if a.candidate_only else canonical_paths.art(a.file, "ja.srt", make=False)
        result = run_job(source=Path(a.file).absolute(), root=Path(a.root).absolute(), outbox=outbox,
                         job_dir=job, lanes=lanes, canonical_path=canonical, candidate_only=a.candidate_only,
                         chunk_seconds=a.chunk_seconds, resume=a.resume, retry_uncertain=a.retry_uncertain)
        print(json.dumps(result, ensure_ascii=False))
        return

    if a.root is None:
        a.root = default_root()
    asr, llm = load_roster()
    print(f"roster: {len(asr)} ASR lane(s), {len(llm)} LLM node(s)  | mode={a.mode}")
    MODES[a.mode](a, asr, llm)


if __name__ == "__main__":
    main()
