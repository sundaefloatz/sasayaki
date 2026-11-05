#!/usr/bin/env python3
"""
eta.py -- live throughput + ETA metric for Sasayaki's parallel transcription.

Writes <Asmr>\\_wiki\\eta.json, which Show-SubtitlerLog.ps1 reads and renders.
No heavy deps: each file's audio length is estimated from its byte size using a
per-codec bytes/second ratio that SELF-CALIBRATES from this run's own completed
.ja.srt files (their last cue time = audio seconds; the source file size = bytes).
So the numbers sharpen as the run progresses.

Reports, for both the CURRENT LOAD (this run's lane buckets) and a FULL LIBRARY
scan of all pending JA files:
  - ETA + projected finish clock
  - throughput as x-realtime (audio-sec processed per wall-sec) and MB/s of media

  python eta.py                # one-shot (the dashboard kicks this itself)
  python eta.py --watch 20     # refresh eta.json every 20s
"""
import os, re, json, time, argparse, glob, tempfile, datetime, subprocess, sys
try:
    import psutil
except Exception:
    psutil = None

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths
ROOT_DEFAULT = paths.ROOT
WIKI = paths.WIKI   # matches dashboard: <Asmr>\_wiki
OUT = os.path.join(WIKI, "eta.json")

AUD = (".m4a", ".mp3", ".wav", ".flac", ".opus", ".ogg", ".aac", ".wma")
VID = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".ts")
try:
    from dispatch_transcribe import JA_CREATORS
except Exception:                                    # standalone fallback (mirrors dispatch_transcribe)
    JA_CREATORS = ["Creator07 クリエイター07", "Creator10 クリエイター10", "Creator30 クリエイター30",
                   "Creator11 クリエイター11", "Creator19 クリエイター19", "Creator20 クリエイター20",
                   "Creator31 クリエイター31", "Creator23 クリエイター23", "Creator27 クリエイター27"]

# rough bytes/sec per codec -- only a COLD-START fallback; replaced by measured ratios
DEFAULT_BPS = {".wav": 176000, ".flac": 70000, ".m4a": 16000, ".mp3": 20000, ".aac": 16000,
               ".opus": 12000, ".ogg": 14000, ".wma": 20000, ".mp4": 24000, ".mkv": 220000,
               ".webm": 45000, ".mov": 200000, ".avi": 200000, ".m4v": 24000, ".ts": 150000}

TS = re.compile(r"(\d\d):(\d\d):(\d\d)[,.](\d+)\s*-->\s*(\d\d):(\d\d):(\d\d)[,.](\d+)")


def fmt_span(sec):
    sec = int(round(sec))
    if sec <= 0:
        return "—"
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def srt_seconds(path):
    """Last cue end-time of an .srt == the audio length it covers."""
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            txt = f.read()
    except Exception:
        return None
    m = list(TS.finditer(txt))
    if not m:
        return None
    g = m[-1].groups()
    return int(g[4]) * 3600 + int(g[5]) * 60 + int(g[6]) + int(g[7]) / 1000.0


def freshest_log():
    logs = glob.glob(os.path.join(SUB, "*_run.log"))
    return max(logs, key=os.path.getmtime) if logs else None


def run_start(logpath):
    """When the current run began -- from the dispatcher's header, else log ctime."""
    now = time.time()
    if logpath and os.path.exists(logpath):
        try:
            with open(logpath, encoding="utf-8", errors="ignore") as f:
                head = f.read(4096)
            m = re.search(r"PARALLEL TRANSCRIBE (\d\d):(\d\d):(\d\d)", head)
            if m:
                t = datetime.datetime.now().replace(hour=int(m.group(1)), minute=int(m.group(2)),
                                                    second=int(m.group(3)), microsecond=0)
                ts = t.timestamp()
                if ts > now + 5:                     # header is "later" than now -> run crossed midnight
                    ts -= 86400
                return ts
        except Exception:
            pass
        try:
            return os.path.getctime(logpath)
        except Exception:
            pass
    return now


def lane_inputs():
    """Input paths assigned to the CURRENT run's lanes (from %TEMP%\\lane*_cfg.json)."""
    paths = set()
    pats = [os.path.join(tempfile.gettempdir(), "lane*_cfg.json")]
    for cfg in (f for p in pats for f in glob.glob(p)):
        try:
            d = json.load(open(cfg, encoding="utf-8"))
            for it in d.get("items", []):
                if it.get("input"):
                    paths.add(os.path.normcase(it["input"]))
        except Exception:
            pass
    return paths


_NET = {}   # persists across --watch iterations in the long-lived watcher process


def net_stats():
    """NIC up/down rate (KB/s) over the interval since the last call + session totals.
    Excludes loopback so localhost dashboard polling doesn't inflate it."""
    if not psutil:
        return None
    try:
        per = psutil.net_io_counters(pernic=True)
    except Exception:
        return None
    s = sum(v.bytes_sent for k, v in per.items() if "loopback" not in k.lower())
    r = sum(v.bytes_recv for k, v in per.items() if "loopback" not in k.lower())
    now = time.time()
    up = dn = 0.0
    if _NET:
        dt = now - _NET["t"]
        if dt > 0.2:
            up = max(0, s - _NET["s"]) / dt
            dn = max(0, r - _NET["r"]) / dt
            _NET["lu"], _NET["ld"] = up, dn
        else:
            up, dn = _NET.get("lu", 0.0), _NET.get("ld", 0.0)
    else:
        _NET["bs"], _NET["br"] = s, r
    _NET.update(t=now, s=s, r=r)
    return {"upKbs": round(up / 1024, 1), "downKbs": round(dn / 1024, 1),
            "upMB": round((s - _NET["bs"]) / 1e6, 1), "downMB": round((r - _NET["br"]) / 1e6, 1)}


def translate_stats():
    """Live throughput of an active parallel translation run (translate_run.log)."""
    log = os.path.join(SUB, "translate_run.log")
    try:
        if not os.path.exists(log) or time.time() - os.path.getmtime(log) > 180:
            return None                      # no recent translate activity
        txt = open(log, encoding="utf-8", errors="ignore").read()
    except Exception:
        return None
    m = re.search(r"PARALLEL TRANSLATE (\d\d):(\d\d):(\d\d)", txt)
    if not m:
        return None
    t = datetime.datetime.now().replace(hour=int(m.group(1)), minute=int(m.group(2)),
                                        second=int(m.group(3)), microsecond=0)
    el = time.time() - t.timestamp()
    if el < 0:
        el += 86400
    cues = len(re.findall(r"\[translate", txt))
    files = len(re.findall(r"-> \d+/\d+ EN", txt))
    hdr = re.search(r"— (\d+) files, (\d+) lanes", txt)   # robust vs interleaved TLANE headers
    return {"lanes": int(hdr.group(2)) if hdr else None,
            "filesDone": files, "filesTotal": int(hdr.group(1)) if hdr else None,
            "cues": cues, "cuesPerSec": round(cues / el, 2) if el > 0 else 0,
            "filesPerMin": round(files / (el / 60), 2) if el > 0 else 0, "elapsedSec": int(el)}


GPU_FP32_TFLOPS = {  # peak single-precision, keyed by nvidia-smi name substring (longest match wins)
    "5090": 104.8, "5080": 56.3, "5070 ti": 44.1, "5070": 30.9,
    "4090": 82.6, "4080 super": 52.2, "4080": 48.7, "4070 ti super": 44.1,
    "4070 ti": 40.1, "4070 super": 35.5, "4070": 29.1, "4060 ti": 22.1, "4060": 15.1,
    "3090 ti": 40.0, "3090": 35.6, "3080 ti": 34.1, "3080": 29.8, "3070 ti": 21.7,
    "3070": 20.3, "3060 ti": 16.2, "3060": 12.7, "2080 ti": 13.4, "2070": 7.5,
}


def _peak_fp32(name):
    n = (name or "").lower()
    for k in sorted(GPU_FP32_TFLOPS, key=len, reverse=True):
        if k in n:
            return GPU_FP32_TFLOPS[k]
    return None


def gpu_stats():
    """Local GPU telemetry + estimated effective TFLOPs (peak FP32 x utilization)."""
    q = "name,utilization.gpu,power.draw,power.limit,temperature.gpu,clocks.sm,memory.used,memory.total"
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=" + q, "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return None
    if not out:
        return None
    p = [x.strip() for x in out.splitlines()[0].split(",")]

    def f(i):
        try:
            return float(p[i])
        except Exception:
            return None

    name = p[0] if p else None
    util, peak = f(1), _peak_fp32(p[0] if p else "")
    pw, pl, tp, ck, mu, mt = f(2), f(3), f(4), f(5), f(6), f(7)
    return {
        "name": name, "util": util, "tflopsPeak": peak,
        "tflopsEff": round(peak * util / 100, 1) if (peak is not None and util is not None) else None,
        "powerW": round(pw) if pw is not None else None,
        "powerLimitW": round(pl) if pl is not None else None,
        "tempC": round(tp) if tp is not None else None,
        "clockMHz": round(ck) if ck is not None else None,
        "vramUsedGB": round(mu / 1024, 1) if mu is not None else None,
        "vramTotalGB": round(mt / 1024, 1) if mt is not None else None,
    }


def compute(root):
    log = freshest_log()
    start = run_start(log)
    now = time.time()
    elapsed = max(0.0, now - start)
    lanes = len(glob.glob(os.path.join(tempfile.gettempdir(), "lane[0-9]*_cfg.json")))
    remote = os.path.exists(os.path.join(tempfile.gettempdir(), "lane_remote_cfg.json"))
    lane_set = lane_inputs()

    done_audio = 0.0
    done_bytes = 0
    nfiles = 0
    bsum, bsec = {}, {}          # bytes & audio-seconds per codec, for self-calibration
    pend = []                    # (size, ext, in_current_run)

    for c in JA_CREATORS:
        cdir = os.path.join(root, c)
        if not os.path.isdir(cdir):
            continue
        auds, vids, allm = {}, {}, {}
        try:
            names = os.listdir(cdir)
        except Exception:
            continue
        for fn in names:
            full = os.path.join(cdir, fn)
            if not os.path.isfile(full):
                continue
            low = fn.lower()
            if ".subbed." in low:
                continue
            ext = os.path.splitext(fn)[1].lower()
            base = os.path.splitext(fn)[0]
            if ext in AUD or ext in VID:
                try:
                    sz = os.path.getsize(full)
                except Exception:
                    sz = 0
                rec = (full, sz, ext)
                if ext in AUD:
                    auds[base] = rec
                    allm[base] = rec
                else:
                    vids[base] = rec
                    allm.setdefault(base, rec)
        queue = auds if auds else vids          # dispatcher prefers audio; video only if no audio
        bench = paths.hyp_dir(c, "aw")          # new _data\bench location, legacy _aw_benchmark fallback

        for base, (full, sz, ext) in queue.items():
            # done via the bench hyp dir (this ETA run's own scratch output) OR the production
            # mirror (dispatch_transcribe.py writes paths.art() now, not the bench dir -- a
            # bench-only check would overstate how much is still pending).
            done = os.path.exists(os.path.join(bench, base + ".ja.srt")) or bool(paths.find_sub(full, "ja.srt"))
            if not done:
                inc = (not lane_set) or (os.path.normcase(full) in lane_set)
                pend.append((sz, ext, inc))

        if os.path.isdir(bench):
            try:
                bnames = os.listdir(bench)
            except Exception:
                bnames = []
            for sf in bnames:
                if not sf.endswith(".ja.srt"):
                    continue
                sp = os.path.join(bench, sf)
                try:
                    if os.path.getmtime(sp) < start - 1:    # only completions from THIS run
                        continue
                except Exception:
                    continue
                sec = srt_seconds(sp)
                if not sec or sec <= 0:
                    continue
                done_audio += sec
                nfiles += 1
                src = allm.get(sf[:-len(".ja.srt")])
                if src and src[1] > 0:
                    e = src[2]
                    done_bytes += src[1]
                    bsum[e] = bsum.get(e, 0) + src[1]
                    bsec[e] = bsec.get(e, 0.0) + sec

    measured = nfiles >= 2 and elapsed > 20
    rtf = (done_audio / elapsed) if elapsed > 0 else 0.0
    mbps = (done_bytes / elapsed / 1e6) if elapsed > 0 else 0.0
    fpm = (nfiles / (elapsed / 60.0)) if elapsed > 0 else 0.0
    ratio = {e: bsum[e] / bsec[e] for e in bsec if bsec[e] > 0}

    def est_sec(sz, ext):
        r = ratio.get(ext) or DEFAULT_BPS.get(ext, 32000)
        return (sz / r) if r > 0 else 0.0

    full_sec = sum(est_sec(sz, ext) for sz, ext, _ in pend)
    cur_sec = sum(est_sec(sz, ext) for sz, ext, inc in pend if inc)
    full_n = len(pend)
    cur_n = sum(1 for _, _, inc in pend if inc)

    rate = rtf if (measured and rtf > 0) else (lanes or 3) * 6.0   # audio-sec/sec; fallback ~6x/lane

    def eta_block(remsec, nf):
        if rate <= 0 or remsec <= 0:
            return {"files": nf, "remainHours": round(remsec / 3600.0, 2),
                    "etaSec": None, "eta": "—", "finish": None}
        es = remsec / rate
        return {"files": nf, "remainHours": round(remsec / 3600.0, 2), "etaSec": int(es),
                "eta": fmt_span(es), "finish": datetime.datetime.fromtimestamp(now + es).strftime("%H:%M")}

    return {
        "updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "runStart": datetime.datetime.fromtimestamp(start).strftime("%H:%M:%S"),
        "elapsedSec": int(elapsed),
        "lanes": lanes, "remote": remote, "measured": measured,
        "rtf": round(rate, 2), "rtfMeasured": round(rtf, 2),
        "mbPerSec": round(mbps, 2), "filesPerMin": round(fpm, 2),
        "doneThisRun": nfiles, "doneAudioHours": round(done_audio / 3600.0, 2),
        "doneBytesMB": round(done_bytes / 1e6, 1),
        "current": eta_block(cur_sec, cur_n),
        "full": eta_block(full_sec, full_n),
        "net": net_stats(),
        "translate": translate_stats(),
        "gpu": gpu_stats(),
    }


def write(obj):
    os.makedirs(WIKI, exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, OUT)                              # atomic -> dashboard never reads a half file


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=ROOT_DEFAULT)
    ap.add_argument("--watch", type=int, default=0, help="seconds between refreshes (0 = one-shot)")
    a = ap.parse_args()
    while True:
        try:
            obj = compute(a.root)
            write(obj)
            c, fu = obj["current"], obj["full"]
            print(f"[{obj['updated']}] {obj['rtf']}x RT  {obj['mbPerSec']}MB/s  "
                  f"done {obj['doneThisRun']}f/{obj['doneAudioHours']}h  "
                  f"load {c['files']}f ETA {c['eta']} ({c['finish']})  "
                  f"all {fu['files']}f ETA {fu['eta']} ({fu['finish']})"
                  + ("" if obj["measured"] else "  [estimating]"), flush=True)
        except Exception as e:
            print(f"eta error: {e!r}", flush=True)
        if a.watch <= 0:
            break
        time.sleep(a.watch)


if __name__ == "__main__":
    main()
