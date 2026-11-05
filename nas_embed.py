#!/usr/bin/env python3
r"""
nas_embed.py -- Sasayaki's embeddings provider, served by the Zettlab NAS's bge-m3 (the "efficient
tier": light, the NAS's ideal job). The NAS Ollama is bound to 127.0.0.1 (its LAN :11434 is a
read-only proxy that 403s POST), so we embed OVER SSH: pipe the texts to a tiny remote Python that
calls localhost:11434/api/embed and streams back one JSON vector per line. Batch-friendly (one SSH
round-trip for the whole list). Falls back to a local Ollama bge-m3 if the NAS is unreachable.

  python nas_embed.py "耳舐め ASMR 囁き" "binaural whisper"     # demo: print vector dims
  from nas_embed import embed; vecs = embed(list_of_texts)
"""
import sys, json, base64, subprocess, urllib.request

NAS = "zettlab"
REMOTE = r'''
import sys, json, urllib.request
for line in sys.stdin:
    s = line.strip()
    if not s:
        continue
    body = json.dumps({"model": "bge-m3", "input": s}).encode()
    try:
        r = urllib.request.urlopen(urllib.request.Request("http://localhost:11434/api/embed", body, {"Content-Type": "application/json"}), timeout=40)
        print(json.dumps(json.loads(r.read().decode())["embeddings"][0]))
    except Exception:
        print("null")
'''
# preferred: the OpenVINO bge-m3 embedding service on the NAS's Arc iGPU (:8011, ~10x faster than
# its CPU ollama, and frees the CPU). Same SSH-tunnel trick, but BATCHED in one HTTP call. Emits one
# line per input line ("null" for blanks) so order is preserved.
REMOTE_SVC = r'''
import sys, json, urllib.request
lines = [l.rstrip("\r\n") for l in sys.stdin]
idx = [i for i, l in enumerate(lines) if l.strip()]
texts = [lines[i] for i in idx]
out = ["null"] * len(lines)
if texts:
    try:
        r = urllib.request.urlopen(urllib.request.Request("http://localhost:8011/embed",
            json.dumps({"input": texts}).encode(), {"Content-Type": "application/json"}), timeout=300)
        for i, v in zip(idx, json.loads(r.read().decode())["embeddings"]):
            out[i] = json.dumps(v)
    except Exception as e:
        sys.stderr.write(repr(e))
for line in out:
    print(line)
'''
# bootstrap: ssh mangles a multi-line `python3 -c <script>`, so base64 the script and decode it
# remotely. BOOT is single-quoted on the remote shell (it contains no quotes); the b64 blob is a
# bare [A-Za-z0-9+/=] token (all shell-safe), passed as argv[1].
BOOT = "import base64,sys;exec(base64.b64decode(sys.argv[1]).decode())"


def _local(texts):
    out = []
    for t in texts:
        try:
            body = json.dumps({"model": "bge-m3", "input": t}).encode()
            r = urllib.request.urlopen(urllib.request.Request("http://localhost:11434/api/embed", body, {"Content-Type": "application/json"}), timeout=40)
            out.append(json.loads(r.read().decode())["embeddings"][0])
        except Exception:
            out.append(None)
    return out


def _ssh_embed(payload, node, script):
    """Run an embedding script on the NAS over SSH; return (vecs, stderr)."""
    b64 = base64.b64encode(script.encode()).decode()
    remote = f"python3 -c '{BOOT}' {b64}"
    p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", node, remote],
                       input=payload, capture_output=True, text=True, encoding="utf-8", timeout=600)
    out = [l for l in p.stdout.splitlines() if l.strip()]
    return [(json.loads(l) if l.strip().startswith("[") else None) for l in out], (p.stderr or "")


def embed(texts, node=NAS):
    """List of embedding vectors (or None per failed text). Tiered: NAS Arc-iGPU bge-m3 service
    (:8011) -> NAS Ollama bge-m3 over SSH -> local Ollama."""
    payload = "\n".join((t or "").replace("\n", " ").replace("\r", " ").strip() for t in texts)
    for script, label in ((REMOTE_SVC, "iGPU embed-svc :8011"), (REMOTE, "NAS ollama bge-m3")):
        try:
            vecs, err = _ssh_embed(payload, node, script)
            if vecs and any(v for v in vecs):
                return vecs
            print(f"[nas_embed] {label}: no vectors ({err.strip()[:100]}); next tier", file=sys.stderr)
        except Exception as e:
            print(f"[nas_embed] {label} failed ({e}); next tier", file=sys.stderr)
    return _local(texts)


if __name__ == "__main__":
    texts = sys.argv[1:] or ["耳舐め ASMR 囁き", "binaural whisper massage"]
    vecs = embed(texts)
    for t, v in zip(texts, vecs):
        print(f"  {'OK' if v else 'FAIL'}  {len(v) if v else 0}-dim  ::  {t[:40]}")
