#!/usr/bin/env python3
"""
bench_translate.py -- measure JA->EN translation throughput per backend config.

Copies a fixed sample of .ja.srt to a temp dir and times translate_subs under each
config (ONE lane per backend), reporting cues/s. Proves cross-machine GPUs scale
~linearly (one task per GPU) vs same-GPU lane thrash. Warmup loads the model first
so timing measures steady-state, not cold VRAM load.

  python bench_translate.py --sample 4
  python bench_translate.py --sample 4 --cpu "phi4:latest@http://localhost:11435/v1"   # add a 3rd (CPU) worker
"""
import os, sys, glob, time, json, shutil, tempfile, subprocess, argparse

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths

ROOT_DEFAULT = paths.ROOT
WIKI = paths.WIKI
from verify_translations import cues as parse_cues
try:
    from translate_subs import chat
except Exception:
    chat = None


def find_sample(root, n):
    cands = []
    for c in os.listdir(root):
        if not os.path.isdir(os.path.join(root, c)):
            continue
        d = paths.hyp_dir(c, "aw")   # new bench_dir if it exists, else the legacy _aw_benchmark dir
        if not os.path.isdir(d):
            continue
        for ja in glob.glob(os.path.join(d, "*.ja.srt")):
            if ".subbed." in os.path.basename(ja):
                continue
            cands.append((len(parse_cues(ja)), ja))
    cands.sort(key=lambda x: abs(x[0] - 100))          # prefer ~100-cue files for stable timing
    pick = [ja for nc, ja in cands if 50 <= nc <= 160][:n]
    if len(pick) < n:
        pick = [ja for _, ja in cands][:n]
    return pick


def build_benchdir(sample):
    bd = os.path.join(tempfile.gettempdir(), "sasayaki_bench")
    shutil.rmtree(bd, ignore_errors=True)
    os.makedirs(bd)
    for ja in sample:
        shutil.copy2(ja, os.path.join(bd, os.path.basename(ja)))
    return bd


def warmup(backends):
    if not chat:
        return
    for model, url in backends:
        try:
            chat(model, "Reply with OK.", "1\tこんにちは", api=url, max_tokens=16)
        except Exception:
            pass


def run_config(name, backends, bd, chunk):
    jas = sorted(glob.glob(os.path.join(bd, "*.ja.srt")))
    for e in glob.glob(os.path.join(bd, "*.en.srt")) + glob.glob(os.path.join(bd, "*.vtt")):
        try:
            os.remove(e)
        except Exception:
            pass
    warmup(backends)
    buckets = [[] for _ in backends]
    for i, ja in enumerate(jas):
        buckets[i % len(backends)].append(ja)
    procs, t0 = [], time.time()
    for i, (model, url) in enumerate(backends):
        if not buckets[i]:
            continue
        pf = os.path.join(bd, f"bucket{i}.txt")
        with open(pf, "w", encoding="utf-8") as f:
            f.write("\n".join(buckets[i]))
        procs.append(subprocess.Popen(
            [sys.executable, os.path.join(SUB, "translate_subs.py"), "--paths-file", pf,
             "--model", model, "--api", url, "--chunk", str(chunk), "--force"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    for p in procs:
        p.wait()
    wall = time.time() - t0
    cues = sum(len(parse_cues(e)) for e in glob.glob(os.path.join(bd, "*.en.srt")))
    return {"config": name, "backends": len(backends), "files": len(jas), "cues": cues,
            "secs": round(wall, 1), "cuesPerSec": round(cues / wall, 2) if wall > 0 else 0}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=ROOT_DEFAULT)
    ap.add_argument("--sample", type=int, default=4)
    ap.add_argument("--chunk", type=int, default=8)
    ap.add_argument("--local", default="phi4:latest@http://localhost:11434/v1")
    ap.add_argument("--remote", default="phi4:latest@http://192.168.1.10:11434/v1", help="2nd GPU node (node-a)")
    ap.add_argument("--remote2", default="", help="3rd GPU node (node-b): model@url")
    a = ap.parse_args()
    bk = lambda s: tuple(s.split("@", 1))
    L, R = bk(a.local), bk(a.remote)
    R2 = bk(a.remote2) if a.remote2 else None

    sample = find_sample(a.root, a.sample)
    bd = build_benchdir(sample)
    tot = sum(len(parse_cues(j)) for j in sample)
    print(f"benchmark: {len(sample)} files, {tot} cues, chunk={a.chunk}", flush=True)

    configs = [("3090 local", [L]), ("node2 .29", [R])]
    if R2:
        configs.append(("node3 .65", [R2]))
    configs.append(("3090+node2", [L, R]))
    if R2:
        configs.append(("3-WAY all", [L, R, R2]))
    results = []
    for name, backends in configs:
        r = run_config(name, backends, bd, a.chunk)
        results.append(r)
        print(f"  {name:18} {r['cues']:4} cues / {r['secs']:7}s = {r['cuesPerSec']:6} cues/s", flush=True)

    base = next((r["cuesPerSec"] for r in results if r["config"] == "3090 local"), 0) or 1
    print("\nspeedup vs one GPU (3090):", flush=True)
    for r in results:
        print(f"  {r['config']:18} {round(r['cuesPerSec'] / base, 2)}x", flush=True)
    os.makedirs(WIKI, exist_ok=True)
    with open(os.path.join(WIKI, "translate_bench.json"), "w", encoding="utf-8") as f:
        json.dump({"updated": time.strftime("%Y-%m-%d %H:%M:%S"), "sampleCues": tot, "results": results},
                  f, ensure_ascii=False)
    print("\nwrote _wiki/translate_bench.json", flush=True)


if __name__ == "__main__":
    main()
