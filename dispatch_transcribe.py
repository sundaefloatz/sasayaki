#!/usr/bin/env python3
# -- NVIDIA CUDA DLL bootstrap (Hermes Agent: cublas/cudnn live in venv site-packages) --
import os, sys
_nv_base = os.path.join(os.path.dirname(sys.executable), "..", "Lib", "site-packages", "nvidia")
if not os.path.isdir(_nv_base):
    _nv_base = r"C:\Users\owner\AppData\Local\hermes\hermes-agent\venv\Lib\site-packages\nvidia"
for _sub in ("cublas/bin", "cudnn/bin", "cuda_nvrtc/bin"):
    _p = os.path.join(_nv_base, _sub)
    if os.path.isdir(_p):
        try: os.add_dll_directory(_p)
        except Exception: pass
# -- end bootstrap --

def _nv_path():
    """Return the NVIDIA CUDA DLL directories for child process PATH."""
    return os.pathsep.join(os.path.join(_nv_base, s) for s in ("cublas/bin", "cudnn/bin", "cuda_nvrtc/bin")
                          if os.path.isdir(os.path.join(_nv_base, s)))


"""
dispatch_transcribe.py -- parallel/distributed transcription dispatcher.

Splits the library's pending transcription across N LANES that run at the same time
and all stream their progress into ONE log (so the dashboard's live stream lights up
with several files transcribing at once). Lanes can be:
  - local  : a faster-whisper / anime-whisper process on this GPU
  - remote : an ASR worker on another PC (--remote-asr http://host:8009) [Phase 3]

Mirror-aware (2026-07-03 derived-layer migration): done-check resolves via paths.find_sub
(mirror first, legacy sibling second) and new subs land in _data/derived/ via paths.art --
NEVER in <creator>/_aw_benchmark siblings anymore. Resumable either way.

  python dispatch_transcribe.py --root "D:\\...\\Asmr" --lanes 3
  python dispatch_transcribe.py --root "..." --lanes 2 --remote-asr http://192.168.1.10:8009
"""
import os, re, json, glob, argparse, subprocess, sys, tempfile, time, urllib.request, urllib.parse, hashlib

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths
from worker_policy import asr_endpoints, read_roster

MODEL = os.path.join(SUB, "models", "anime-whisper-ct2")
AUD = (".m4a", ".mp3", ".wav", ".flac", ".opus", ".ogg")
VID = (".mp4", ".mkv", ".webm")
JA_CREATORS = ["Creator07 クリエイター07", "Creator10 クリエイター10", "Creator30 クリエイター30",
               "Creator11 クリエイター11", "Creator19 クリエイター19", "Creator20 クリエイター20",
               "Creator23 クリエイター23", "Creator27 クリエイター27"]
# NOTE: "Creator31 クリエイター31" (= a creator) removed — English-language ASMR, not JA. Needs EN-direct
# transcription, not JA ASR + JA->EN. Creator04 is Chinese (zh). Neither belongs in JA_CREATORS.
LOG = os.path.join(SUB, "parallel_run.log")


def pending(root, creators):
    # 2026-07-04 fix: `for f in (auds or vids)` used to pick audio-vs-video for the WHOLE FOLDER --
    # if a creator had even one .mp3 anywhere, every video-only WORK in that same folder (a different
    # article/track with no separate audio rip, e.g. ci-en video-only posts) was silently never
    # transcribed. Now unions both lists, deduping by basename (same-work format twins prefer the
    # lossless file via paths.prefer_source) so a mixed-format folder loses no distinct work.
    items = []
    for c in creators:
        cdir = os.path.join(root, c)
        if not os.path.isdir(cdir):
            continue
        auds = [f for e in AUD for f in glob.glob(os.path.join(cdir, "*" + e))]
        vids = [f for e in VID for f in glob.glob(os.path.join(cdir, "*" + e)) if ".subbed." not in os.path.basename(f)]
        by_base = {}
        for f in auds + vids:
            b = os.path.splitext(os.path.basename(f))[0]
            by_base.setdefault(b, []).append(f)
        picks = [paths.prefer_source(fs) if len(fs) > 1 else fs[0] for fs in by_base.values()]
        for f in picks:
            if paths.find_sub(f, "ja.srt"):      # mirror-first, legacy-sibling fallback -> resumable
                continue
            # write_srt opens the path directly — make the mirror dir now
            items.append({"input": f, "srt_transcribe": paths.art(f, "ja.srt", make=True)})
    return items


def launch_local_lane(lane, items, compute, *, candidate_outbox=None, catalog_root=None):
    cfg = {"model": MODEL, "device": "cuda", "compute_type": compute, "language": "ja",
           "tasks": ["transcribe"], "vad": False, "word_timestamps": False, "items": items}
    if candidate_outbox:
        cfg.update(candidate_outbox=candidate_outbox, catalog_root=catalog_root)
    cp = os.path.join(tempfile.gettempdir(), f"lane{lane}_cfg.json")
    json.dump(cfg, open(cp, "w", encoding="utf-8"), ensure_ascii=False)
    # all lanes append to the SAME log so the dashboard stream shows them interleaved
    logf = open(LOG, "a", encoding="utf-8")
    logf.write(f"\n=== LANE {lane} (local) — {len(items)} files ===\n"); logf.flush()
    flags = 0x00000008 if os.name == "nt" else 0
    p = subprocess.Popen([sys.executable, os.path.join(SUB, "fw_transcribe.py"), cp],
                        stdout=logf, stderr=subprocess.STDOUT, creationflags=flags, close_fds=True,
                        env={**os.environ, "PATH": _nv_path() + os.pathsep + os.environ.get("PATH", "")})
    return p


def launch_remote_lane(items, url, *, candidate_outbox=None, catalog_root=None):
    """A lane whose work runs on ANOTHER PC's asr_worker. Same log, so the dashboard
    shows local + remote files transcribing together."""
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/health", timeout=4) as r:
            h = json.load(r)
        health = f"ok · {h.get('model','?').split(os.sep)[-1]} on {h.get('device','?')}"
    except Exception as e:
        health = f"UNREACHABLE ({e!r}) — will retry per-file"
    # Every remote lane needs a distinct file; one fixed filename races once discovery adds nodes.
    fd, cp = tempfile.mkstemp(prefix="sasa_lane_remote_", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as config_file:
        json.dump({"url": url, "items": items, "candidate_outbox": candidate_outbox,
                   "catalog_root": catalog_root}, config_file, ensure_ascii=False)
    with open(LOG, "a", encoding="utf-8") as logf:
        logf.write(f"\n=== LANE remote ({url}) — {len(items)} files — {health} ===\n"); logf.flush()
        flags = 0x00000008 if os.name == "nt" else 0
        p = subprocess.Popen([sys.executable, os.path.abspath(__file__), "_remote", cp],
                            stdout=logf, stderr=subprocess.STDOUT, creationflags=flags, close_fds=True,
                            env={**os.environ, "PATH": _nv_path() + os.pathsep + os.environ.get("PATH", "")})
    return p


def _remote_drive(cfg_path):
    """Internal: process a remote lane's items by POSTing each file to an asr_worker,
    writing the returned SRT/VTT locally. Prints progress so it streams to the log."""
    from fw_transcribe import write_srt, write_srt_atomic
    with open(cfg_path, encoding="utf-8") as config_file:
        cfg = json.load(config_file)
    if os.path.basename(cfg_path).startswith("sasa_lane_remote_"):
        try: os.remove(cfg_path)
        except OSError: pass
    url = cfg["url"].rstrip("/") + "/transcribe"
    items = cfg["items"]
    candidate_outbox = cfg.get("candidate_outbox")
    if candidate_outbox and not cfg.get("catalog_root"):
        raise ValueError("Candidate recording requires catalog_root.")
    for n, it in enumerate(items, 1):
        inp, srt = it["input"], it["srt_transcribe"]
        name = os.path.basename(inp)
        print(f"\n[{n}/{len(items)}] {os.path.basename(os.path.dirname(inp))} :: {name}", flush=True)
        if os.path.exists(srt):                      # resumable: a local lane may have beaten us to it
            print("    already done — skip", flush=True); continue
        if not os.path.exists(inp):
            print(f"    MISSING INPUT, skip: {inp}", flush=True); continue
        try:
            if candidate_outbox:
                from ai_candidate_receipts import catalog_work_id, spool_remote_asr_response
                wid = catalog_work_id(inp, cfg["catalog_root"])
            with open(inp, "rb") as audio_file:
                data = audio_file.read()
            headers = {
                "Content-Type": "application/octet-stream", "X-Lang": "ja",
                "X-Task": "transcribe", "X-Name": urllib.parse.quote(name)}
            if candidate_outbox:
                headers["X-Candidate-Receipt"] = "1"
            if candidate_outbox:
                from local_asr_transport import post_transcription
                res = post_transcription(cfg["url"], data=data, headers=headers, timeout=1800)
            else:
                req = urllib.request.Request(url, data=data, method="POST", headers=headers)
                with urllib.request.urlopen(req, timeout=1800) as r:
                    res = json.load(r)
            cues = res.get("cues", [])
            if not cues:
                print(f"    remote returned 0 cues ({res.get('error','')}) — skip", flush=True); continue
            if candidate_outbox:
                # Bind receipt to the exact uploaded bytes and returned cues, not /health.
                # A missing/invalid receipt must fail before the canonical SRT is written.
                spool_remote_asr_response(res, audio_sha256=hashlib.sha256(data).hexdigest(),
                                          work_id=wid, outbox=candidate_outbox)
            os.makedirs(os.path.dirname(srt), exist_ok=True)
            (write_srt_atomic if candidate_outbox else write_srt)(cues, srt)
            print(f"    remote wrote {os.path.basename(srt)} ({res.get('count')} cues, {res.get('secs')}s)", flush=True)
        except Exception as e:
            print(f"    remote ERROR on {name}: {e!r} — skip", flush=True); continue
    print("DONE")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=paths.ROOT)
    ap.add_argument("--lanes", type=int, default=3, help="parallel local transcription lanes")
    ap.add_argument("--compute", default="int8_float16", help="per-lane compute (int8_float16 fits more lanes)")
    ap.add_argument("--remote-asr", default="", help="URL of a remote asr_worker (e.g. http://192.168.1.10:8009)")
    ap.add_argument("--discover-workers", action="store_true", help="opt in to live ASR endpoints whose allowed work is auto or asr")
    ap.add_argument("--worker-host", default="http://localhost:8787", help="dashboard base URL for --discover-workers")
    ap.add_argument("--creators", default="", help="| separated; default = all JA creators")
    ap.add_argument("--candidate-outbox", help="also save immutable ASR review receipts; import them on the NAS")
    a = ap.parse_args()

    if a.lanes < 0:
        ap.error("--lanes cannot be negative; use 0 for remote-only dispatch")
    candidate_options = ({"candidate_outbox": os.path.abspath(a.candidate_outbox),
                          "catalog_root": os.path.abspath(a.root)} if a.candidate_outbox else {})
    remote_urls = [a.remote_asr.rstrip("/")] if a.remote_asr else []
    if a.discover_workers:
        try:
            for endpoint in asr_endpoints(read_roster(a.worker_host)):
                if endpoint not in remote_urls: remote_urls.append(endpoint)
        except Exception as error:
            ap.error("Worker discovery failed: " + str(error))
    if a.lanes + len(remote_urls) == 0:
        ap.error("No lanes: choose local lanes, --remote-asr, or an eligible discovered ASR worker")

    creators = [c.strip() for c in a.creators.split("|") if c.strip()] or JA_CREATORS
    items = pending(a.root, creators)
    if not items:
        print("nothing pending — all transcribed."); return

    n_remote = len(remote_urls)
    total = a.lanes + n_remote
    with open(LOG, "w", encoding="utf-8") as log_file:
        log_file.write(f"=== PARALLEL TRANSCRIBE {time.strftime('%H:%M:%S')} — {len(items)} files, "
                       f"{a.lanes} local + {n_remote} remote lanes ===\n")
    print(f"{len(items)} files pending → {a.lanes} local lanes + {n_remote} remote lanes")

    # round-robin split so every lane (local + remote) gets a fair mix
    buckets = [[] for _ in range(total)]
    for i, it in enumerate(items):
        buckets[i % total].append(it)

    procs = [launch_local_lane(i + 1, grp, a.compute, **candidate_options)
             for i, grp in enumerate(buckets[:a.lanes]) if grp]
    for endpoint, group in zip(remote_urls, buckets[a.lanes:]):
        if group: procs.append(launch_remote_lane(group, endpoint, **candidate_options))
    print(f"launched {len(procs)} lanes ({a.lanes} local"
          + (f" + {n_remote} remote" if n_remote else "") + f") → all streaming into {LOG}")
    # don't wait — lanes run detached; the dashboard shows the crazy stream.


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "_remote":
        _remote_drive(sys.argv[2])
    else:
        main()
