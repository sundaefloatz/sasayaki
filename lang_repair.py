#!/usr/bin/env python3
r"""
lang_repair.py -- translate Chinese-drifted research notes back to English IN PLACE, in parallel
(local LLM + optional remote Ollama endpoints for cluster nodes). Reads _wiki/.lang_audit.json's
flagged_zh list, backs up each original under Sasayaki/_lang_backup/ first (reversible), then
overwrites the note with the English translation. 100% local; prints COUNTS only, never note text.

  python lang_repair.py
  python lang_repair.py --endpoints http://localhost:11434/v1,http://192.168.1.10:11434/v1 --workers 3
  python lang_repair.py --deadline 20:30      # stop starting new work after this local time
"""
import os, re, sys, json, argparse, shutil, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from lang_audit import classify       # single source of truth for the language heuristic

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths
ROOT = paths.ROOT
WIKI = paths.WIKI
AUDIT = os.path.join(WIKI, ".lang_audit.json")
BACKUP = os.path.join(SUB, "_lang_backup")
MODEL = os.environ.get("SASAYAKI_TR_MODEL", "huihui_ai/qwen2.5-abliterate:14b")
SYS = ("Translate this markdown research note into natural English. Keep ALL markdown structure (## "
       "headings, tables, bullets, bold). In a Lines/vocabulary table keep the Japanese term column "
       "as-is and translate its reading/meaning. Keep frank adult wording. Output ONLY the translated "
       "markdown.")
# Used on retry when a first pass came back still-Chinese: leave the model no wiggle room.
SYS_STRICT = ("Translate this markdown research note into ENGLISH. Output English ONLY -- translate "
              "EVERY Chinese sentence, heading and bullet; do not leave any Chinese prose in the output. "
              "The ONLY non-English text allowed is Japanese terms inside a Lines/vocabulary table column "
              "(keep those, translate their reading/meaning). Preserve all markdown structure. Keep frank "
              "adult wording. Output ONLY the translated markdown.")


def _base(endpoint):
    return endpoint[:-3] if endpoint.endswith("/v1") else endpoint


def live_endpoints(eps):
    """Keep only endpoints whose ollama responds AND actually has MODEL loaded. A node that
    merely answers on the port (old TCP probe) but lacks the model 500s mid-run -- exactly the
    err:2 we saw. localhost is always retained as a last-resort fallback."""
    live = []
    want = MODEL.split(":")[0]
    for ep in eps:
        if "localhost" in ep or "127.0.0.1" in ep:
            live.append(ep)
            continue
        try:
            tags = json.load(urllib.request.urlopen(_base(ep) + "/api/tags", timeout=5)).get("models", [])
            if any(m.get("name", "") == MODEL or m.get("name", "").startswith(want) for m in tags):
                live.append(ep)
        except Exception:
            pass
    return live or ["http://localhost:11434/v1"]


def chat(endpoint, md, strict=False):
    payload = {"model": MODEL, "temperature": 0.2, "max_tokens": 4000,
               "messages": [{"role": "system", "content": SYS_STRICT if strict else SYS},
                            {"role": "user", "content": md[:14000]}]}
    req = urllib.request.Request(endpoint + "/chat/completions", data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    c = json.load(urllib.request.urlopen(req, timeout=600))["choices"][0]["message"]["content"]
    return re.sub(r"<think>.*?</think>", "", c, flags=re.S).strip()


def repair(rel, eps, max_retries=2):
    """Translate one note, rotating across live endpoints and retrying with a stricter prompt
    if the result is still Chinese. Only writes (and counts 'ok') when the output verifiably
    de-drifts to non-zh; otherwise returns 'still-zh' / 'err' and leaves the original intact."""
    src = os.path.join(WIKI, rel.replace("/", os.sep))
    if not os.path.exists(src):
        return "missing"
    md = open(src, encoding="utf-8").read()
    last = "err"
    for attempt in range(max_retries + 1):
        ep = eps[attempt % len(eps)]            # rotate endpoints -> a dead/slow node can't sink the note
        try:
            en = chat(ep, md, strict=attempt > 0)
        except Exception:
            last = "err"
            continue
        if not en or len(en) < 20:
            last = "empty"
            continue
        if classify(en)[0] == "zh":             # verify: model didn't actually translate it
            last = "still-zh"
            continue
        bak = os.path.join(BACKUP, rel.replace("/", os.sep))
        os.makedirs(os.path.dirname(bak), exist_ok=True)
        if not os.path.exists(bak):
            shutil.copy2(src, bak)              # keep the original (reversible)
        tmp = src + ".tmp"
        open(tmp, "w", encoding="utf-8").write(en)
        os.replace(tmp, src)
        return "ok"
    return last


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--endpoints", default="http://localhost:11434/v1")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--deadline", default="")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--max-retries", type=int, default=2)
    a = ap.parse_args()
    cand = [e.strip() for e in a.endpoints.split(",") if e.strip()] or ["http://localhost:11434/v1"]
    eps = live_endpoints(cand)
    if len(eps) < len(cand):
        print(f"endpoints: {len(eps)}/{len(cand)} live & model-ready (dropped unreachable/model-less)", flush=True)
    try:
        flagged = json.load(open(AUDIT, encoding="utf-8")).get("flagged_zh", [])
    except Exception:
        flagged = []
    if a.limit:
        flagged = flagged[:a.limit]
    if not flagged:
        print("no drifted notes flagged (run lang_audit.py first)")
        return
    dl = None
    if a.deadline:
        try:
            hh, mm = map(int, a.deadline.split(":"))
            dl = datetime.now().replace(hour=hh, minute=mm, second=0, microsecond=0)
        except Exception:
            dl = None
    print(f"repairing {len(flagged)} drifted notes · {len(eps)} endpoint(s) · {a.workers} workers", flush=True)
    res = {}

    def task(i_rel):
        i, rel = i_rel
        if dl and datetime.now() > dl:
            return "skip-deadline"
        rot = eps[i % len(eps):] + eps[:i % len(eps)]   # spread first attempts across live endpoints
        return repair(rel, rot, max_retries=a.max_retries)

    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        for status in ex.map(task, list(enumerate(flagged))):
            res[status] = res.get(status, 0) + 1
    print(f"\nrepair done: {res}", flush=True)


if __name__ == "__main__":
    main()
