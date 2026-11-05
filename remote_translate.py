#!/usr/bin/env python3
"""
Route all pending translation to a remote Ollama node.
Discovers the best live LLM worker from the roster automatically.
Usage: python remote_translate.py
"""
import sys, os, json, re, subprocess
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from paths import iter_works, find_sub, creator_of, ROOT

SUB    = os.path.dirname(os.path.abspath(__file__))
ROSTER = os.path.join(SUB, "_jobs", "discovered.json")

# --- discover best live LLM worker ---
def best_llm():
    try:
        data = json.load(open(ROSTER, encoding="utf-8"))
    except Exception:
        return None
    urls = sorted(
        [w["ollama"].rstrip("/") for w in data.values() if w.get("ollama")],
        key=lambda u: 0 if re.search(r"192\.168\.|^10\.", u) else 1
    )
    import urllib.request
    for u in urls:
        try:
            with urllib.request.urlopen(u.rstrip("/v1").rstrip("/") + "/api/tags", timeout=3) as r:
                tags = json.loads(r.read())
                models = [m["name"] for m in tags.get("models", [])]
                if models:
                    return u, models
        except Exception:
            pass
    return None, []

result = best_llm()
if not result[0]:
    print("No live LLM workers found in roster."); sys.exit(1)
api_base, models = result
# pick best translation model available
preferred = ["qwen2.5:14b", "phi4:latest", "hermes3:8b", "qwen2.5:7b"]
model = next((m for m in preferred if m in models), models[0])
print(f"LLM worker: {api_base}  model: {model}", flush=True)

# --- find all files needing translation ---
ja_pending, zh_pending = [], []
for audio in iter_works():
    ja = find_sub(audio, "ja.srt")
    en = find_sub(audio, "en.srt")
    if not ja or en:
        continue
    # Detect ZH vs JA by creator dir sample
    cdir = os.path.join(ROOT, creator_of(audio))
    try:
        sample = open(ja, encoding="utf-8", errors="ignore").read(2000)
        is_zh = sum(1 for c in sample if "一" <= c <= "鿿") > 20 and \
                sum(1 for c in sample if "぀" <= c <= "ヿ") < 5
    except Exception:
        is_zh = False
    (zh_pending if is_zh else ja_pending).append(ja)

print(f"Pending: {len(ja_pending)} JA  {len(zh_pending)} ZH", flush=True)

def run_translate(paths, lang, force=False):
    for i, p in enumerate(paths, 1):
        print(f"  [{i}/{len(paths)}] {os.path.basename(p)[:60]}", flush=True)
        args = [sys.executable, os.path.join(SUB, "translate_subs.py"),
                "--path", p, "--api", api_base, "--model", model,
                "--source-lang", lang]
        if force:
            args.append("--force")
        subprocess.run(args, check=False)

# ZH first (Creator04 placeholders), then JA
run_translate(zh_pending, "zh", force=True)
run_translate(ja_pending, "ja")
print("remote_translate done.", flush=True)
