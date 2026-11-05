#!/usr/bin/env python3
r"""
meta_research.py -- the cluster researches ITSELF. Gathers the live cluster manifest + recent
telemetry + current backlog + available tools, fills a meta-research prompt, and runs it on a
cluster reasoning model (default: deepseek-r1:32b on a node) to produce a ranked, grounded list of
the highest-leverage improvements + one experiment to run tonight. Saves _data/meta_research_<ts>.md.

  python meta_research.py                      # run it on the cluster, save the report
  python meta_research.py --prompt-only        # just print the filled prompt (feed to any agent)
  python meta_research.py --backend http://192.168.1.10:11434 --model deepseek-r1:32b
"""
import os, sys, json, time, glob, argparse, urllib.request

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths
ROOT = paths.ROOT

META_PROMPT = """You are a systems researcher optimizing a heterogeneous HOME AI cluster (mixed
NVIDIA + Intel hardware on a LAN, fully local, no cloud). Below is the cluster's LIVE state. Your
job: find the highest-LEVERAGE improvements, ranked. For each, give:
  (a) the bottleneck or insight (cite the actual numbers),
  (b) a concrete, testable change,
  (c) expected gain (rough magnitude),
  (d) how to MEASURE it,
  (e) effort + risk (reversible?).
Be specific to THIS hardware and THESE numbers -- no generic advice. Reason about: matching workload
to silicon, VRAM/model fit (a model that doesn't fit spills to CPU = slow), parallelism choices
(split one job across GPUs vs one-job-per-GPU vs pipeline-by-role), idle capacity, quantization /
speculative decoding, batching, and -- importantly -- WHAT TO LOG NEXT to surface the next bottleneck.
Then end with exactly one section "### Tonight's experiment" naming the single best thing to try now.

=== CLUSTER MANIFEST ===
{manifest}

=== RECENT TELEMETRY (newest last) ===
{telemetry}

=== CURRENT WORKLOAD / BACKLOG ===
{backlog}

=== AVAILABLE MODES & TOOLS ===
{tools}

Give a ranked markdown list (5-8 items), concise but quantitative, then "### Tonight's experiment"."""

TOOLS = """- cluster_run.py modes: intratask (split one file across fast ASR GPUs), roles (ASR ‖ LLM),
  perfile (one file per GPU), auto (pick from roster), learn (grade->bakeoff->rebuild index).
- transcribe_dir.py (recursive ASR, official-sub-protected), dispatch_translate (one task/GPU),
  npu_embed_server (bge-m3 on the Intel iGPU, ~23ms/text), cluster_telemetry.py (this log).
- ASR = anime-whisper (faster-whisper, CUDA-only -> Intel boxes can't help with ASR).
- Known: Intel NPU mis-computes bge-m3 attention (use iGPU); a node "having" a 70B != running it
  (CPU offload); only the host (3090) currently runs an ASR worker."""


def tail(path, n):
    try:
        return [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()][-n:]
    except Exception:
        return []


def backlog():
    JA = ["Creator29 クリエイター29", "Creator23 クリエイター23", "Creator31 クリエイター31", "Creator07 クリエイター07", "Creator24 クリエイター24",
          "Creator15 クリエイター15", "Creator11 クリエイター11", "Creator13 クリエイター13", "Creator10 クリエイター10"]
    ja = en = 0
    for d in JA:
        a = paths.hyp_dir(d, "aw")   # new bench_dir if Phase-4 moved it, else legacy _aw_benchmark
        if os.path.isdir(a):
            ja += len(glob.glob(a + "/*.ja.srt")); en += len(glob.glob(a + "/*.en.srt"))
    try:
        sys.path.insert(0, SUB); import transcribe_dir
        dl = len(transcribe_dir.pending(os.path.join(ROOT, "DLsite", "Audio")))
    except Exception:
        dl = "?"
    return (f"- transcription: JA creators DONE; DLsite still {dl} sub-less files pending (3090).\n"
            f"- translation: {ja-en} of {ja} JA .ja.srt still need .en (running on the desktops).\n"
            f"- embeddings: idle/on-demand on zettlab iGPU.")


def build_prompt():
    manifest = open(os.path.join(paths.DATA, "cluster.json"), encoding="utf-8").read()
    tel = tail(os.path.join(paths.DATA, "telemetry.jsonl"), 6)
    return META_PROMPT.format(manifest=manifest,
                              telemetry=json.dumps(tel, ensure_ascii=False, indent=0),
                              backlog=backlog(), tools=TOOLS)


def run(backend, model, prompt):
    body = json.dumps({"model": model, "prompt": prompt, "stream": False,
                       "options": {"num_ctx": 8192, "temperature": 0.4}}).encode()
    req = urllib.request.Request(backend.rstrip("/") + "/api/generate", body, {"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=900).read())["response"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", default="http://192.168.1.10:11434")
    ap.add_argument("--model", default="deepseek-r1:32b")
    ap.add_argument("--prompt-only", action="store_true")
    a = ap.parse_args()
    p = build_prompt()
    if a.prompt_only:
        print(p); return
    print(f"running meta-research on {a.model} @ {a.backend} (this can take a few min) ...", flush=True)
    t0 = time.time()
    out = run(a.backend, a.model, p)
    dst = os.path.join(paths.DATA, f"meta_research_{time.strftime('%Y%m%d_%H%M')}.md")
    open(dst, "w", encoding="utf-8").write(f"# Cluster self-research ({a.model}, {time.strftime('%Y-%m-%d %H:%M')})\n\n{out}\n")
    print(f"\n{out}\n\n-> saved {dst}  ({time.time()-t0:.0f}s)")


if __name__ == "__main__":
    main()
