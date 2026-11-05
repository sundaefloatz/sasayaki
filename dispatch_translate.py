#!/usr/bin/env python3
"""
dispatch_translate.py -- parallel/distributed JA->EN subtitle translation.

The translation analogue of dispatch_transcribe.py. Audits each creator with
verify_translations, takes the files that FAIL coverage (or --all), splits them
round-robin across N lanes, and runs translate_subs.py --stream in each lane so the
dashboard's live stream fills with English. Lanes can target different LLM backends
(--backends "model@url,model@url") so the local box and the 4070 translate together.

  python dispatch_translate.py --creators "Creator23 クリエイター23" --lanes 2 \
         --backends "phi4@http://192.168.1.10:11434/v1"
  python dispatch_translate.py --creators "Creator23 クリエイター23" --dry      # show plan only
"""
import os, sys, json, argparse, subprocess, tempfile, time, urllib.request, urllib.parse, socket
from verify_translations import audit_dir

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths
from worker_policy import worker_allows, read_roster
LOG = os.path.join(SUB, "translate_run.log")
ROOT_DEFAULT = paths.ROOT
API_DEFAULT = os.environ.get("SASAYAKI_LLM", "http://192.168.1.10:11434/v1")


def parse_backends(s):
    out = []
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        m, u = part.split("@", 1) if "@" in part else (part, API_DEFAULT)
        out.append((m.strip(), u.strip()))
    return out or [("phi4", API_DEFAULT)]


def backend_ok(url):
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/models", timeout=5) as r:
            return r.status == 200
    except Exception:
        return False


def ollama_models(base):
    # base like http://host:11434  (no /v1) -> list of model tags it has
    try:
        with urllib.request.urlopen(base.rstrip("/") + "/api/tags", timeout=5) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
        return [m.get("name") for m in d.get("models", []) if m.get("name")]
    except Exception:
        return []


# translation model preference: the bake-off winner first, then sensible fallbacks
_PREF = ["shisa-v2", "hunyuan-mt", "swallow", "phi4", "qwen2.5", "qwen3"]


def pick_model(models):
    norm = lambda s: (s or "").replace("-", "").replace("_", "").lower()
    for p in _PREF:
        for m in models:
            if norm(p) in norm(m):
                return m
    return models[0] if models else "phi4"


def nas_guard(host):
    # protect a memory-starved node (the NAS): returns (set of its IPs, safe-to-load bool)
    try:
        with urllib.request.urlopen(host.rstrip("/") + "/nas.json", timeout=4) as r:
            n = json.loads(r.read().decode("utf-8", "ignore"))
        return set(n.get("ips") or []), bool(n.get("safeToUse"))
    except Exception:
        return set(), True


def auto_backends(host="http://localhost:8787"):
    # DHCP-proof: localhost (the 3090) + every LIVE worker on the dashboard roster, one lane each,
    # each running the best translation model that node actually has. A memory-starved node (the NAS)
    # is SKIPPED when its health watchdog says it isn't safe to load — never OOM a box running services.
    backends = []
    try:
        workers = read_roster(host)
    except Exception as e:
        print(f"  [auto] could not read worker policy from {host}; discovery stopped: {e}")
        return []
    local_name = socket.gethostname().casefold()
    def local_worker(w):
        if not isinstance(w, dict): return False
        if str(w.get("host", "")).casefold() == local_name: return True
        try:
            url = urllib.parse.urlsplit(w.get("ollama") or "")
            return url.hostname in ("localhost", "127.0.0.1", "::1") and url.port in (None, 11434)
        except ValueError: return False
    local_rows = [w for w in workers if local_worker(w)]
    # Keep the legacy local lane only when no registered local node exists, or all matching
    # identities permit translation. A disabled/ASR-only local node must not be bypassed.
    if not local_rows or all(worker_allows(w, "translate") for w in local_rows):
        lm = ollama_models("http://localhost:11434")
        backends.append((pick_model(lm), "http://localhost:11434/v1"))
    nas_ips, nas_safe = nas_guard(host)
    try:
        for w in workers:
            if local_worker(w):
                continue
            if not worker_allows(w, "translate"):
                continue
            url = w.get("ollama")
            if not url:
                continue
            if w.get("ip") in nas_ips and not nas_safe:
                print(f"  [auto] skipping NAS {w.get('ip')} — health says not safe to load (protecting it)")
                continue
            if not w.get("safeToLoad", True):
                print(f"  [auto] skipping {w.get('ip')} — node reports low memory (safeToLoad=false)")
                continue
            models = w.get("models") or ollama_models(url.replace("/v1", ""))
            backends.append((pick_model(models), url))
    except Exception as e:
        print(f"  [auto] could not read worker roster from {host}: {e}")
    seen, out = set(), []
    for m, u in backends:                            # dedup by url (a node shows once)
        if u in seen:
            continue
        seen.add(u); out.append((m, u))
    return out


def pending(root, creators, hyp, redo_all):
    items = []
    for c in creators:
        if hyp == "auto":
            hdir = paths.hyp_dir(c, "aw")   # _data\bench\<c>\aw, falling back to legacy _aw_benchmark
        else:
            hdir = os.path.join(root, c, hyp) if hyp else os.path.join(root, c)
        if not os.path.isdir(hdir):
            continue
        for r in audit_dir(hdir):
            if redo_all or r["status"] != "PASS":
                ja = os.path.join(hdir, r["name"] + ".ja.srt")
                if os.path.exists(ja):
                    items.append((ja, r["status"]))
    return items


def launch_lane(lane, paths, model, api, chunk):
    bucket = os.path.join(tempfile.gettempdir(), f"tlane{lane}.txt")
    with open(bucket, "w", encoding="utf-8") as f:
        f.write("\n".join(paths))
    logf = open(LOG, "a", encoding="utf-8")
    logf.write(f"\n=== TLANE {lane} ({model} @ {api}) — {len(paths)} files ===\n")
    logf.flush()
    flags = 0x00000008 if os.name == "nt" else 0
    p = subprocess.Popen([sys.executable, os.path.join(SUB, "translate_subs.py"),
                          "--paths-file", bucket, "--model", model, "--api", api,
                          "--chunk", str(chunk), "--force", "--stream"],
                         stdout=logf, stderr=subprocess.STDOUT, creationflags=flags, close_fds=True)
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=ROOT_DEFAULT)
    ap.add_argument("--creators", default="", help="comma-separated; empty = all creators in --root")
    ap.add_argument("--hyp-subdir", default="auto", help="'auto' resolves via paths.hyp_dir "
                     "(_data\\bench\\<creator>\\aw, falling back to the legacy _aw_benchmark dir "
                     "inside the creator folder); pass an explicit subdir name to override")
    ap.add_argument("--lanes", type=int, default=0, help="parallel lanes; default = one per backend (one task per GPU)")
    ap.add_argument("--backends", default=f"phi4@{API_DEFAULT}", help='"model@url,model@url"')
    ap.add_argument("--auto", action="store_true", help="auto-build backends from the live worker roster (localhost + every jacked-in node)")
    ap.add_argument("--worker-host", default="http://localhost:8787", help="dashboard base URL for --auto worker policy discovery")
    ap.add_argument("--chunk", type=int, default=8)
    ap.add_argument("--all", action="store_true", help="re-translate every file, not just failing ones")
    ap.add_argument("--dry", action="store_true", help="print the plan, launch nothing")
    ap.add_argument("--ja-only", action="store_true", help="restrict to the known Japanese creators (skip EN/ZH)")
    a = ap.parse_args()

    creators = [c.strip() for c in a.creators.split(",") if c.strip()]
    if a.ja_only:
        from dispatch_transcribe import JA_CREATORS
        creators = JA_CREATORS
    elif not creators:                              # empty = all creators in --root
        creators = [d for d in os.listdir(a.root)
                    if os.path.isdir(os.path.join(a.root, d)) and not d.startswith(("_", "."))]
    items = pending(a.root, creators, a.hyp_subdir, a.all)
    if not items:
        print("nothing to translate — all files pass coverage.")
        return
    backends = auto_backends(a.worker_host) if a.auto else parse_backends(a.backends)
    if not backends:
        ap.error("No eligible backends. Check worker policy and endpoint availability, or choose explicit --backends.")
    if a.auto:
        print(f"[auto] {len(backends)} lane(s) from live roster: " + ", ".join(f"{m.split('/')[-1]}@{u}" for m, u in backends))
    lanes = a.lanes or len(backends)            # default: one task per GPU
    print(f"{len(items)} file(s) need translation ({'all' if a.all else 'failing only'}):")
    for ja, st in items:
        print(f"  [{st:9}] {os.path.basename(ja)[:60]}")
    print(f"backends: " + ", ".join(f"{m}@{u}" for m, u in backends) + f"   lanes={lanes}")
    if lanes > len(backends):
        print(f"  ! {lanes} lanes on {len(backends)} backend(s) — extra lanes CONTEND on the same GPU "
              f"(KV-cache thrash, ~halves throughput). one task per GPU is fastest.")
    for m, u in backends:
        print(f"  {u}  ->  {'reachable' if backend_ok(u) else 'UNREACHABLE'}")

    total = min(lanes, len(items))
    buckets = [[] for _ in range(total)]
    for i, (ja, _) in enumerate(items):
        buckets[i % total].append(ja)

    if a.dry:
        print(f"\n[dry] would launch {total} lane(s):")
        for i, b in enumerate(buckets):
            m, u = backends[i % len(backends)]
            print(f"  lane {i+1}: {len(b)} files via {m}@{u}")
        return

    open(LOG, "w", encoding="utf-8").write(
        f"=== PARALLEL TRANSLATE {time.strftime('%H:%M:%S')} — {len(items)} files, {total} lanes ===\n")
    procs = []
    for i, b in enumerate(buckets):
        if not b:
            continue
        m, u = backends[i % len(backends)]
        procs.append(launch_lane(i + 1, b, m, u, a.chunk))
    print(f"\nlaunched {len(procs)} translate lane(s) → streaming into {LOG}")
    print("re-run `python verify_translations.py --creators \"...\"` to check coverage when done.")


if __name__ == "__main__":
    main()
