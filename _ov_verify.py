import json, time, urllib.request


def get(u, timeout=5):
    return json.loads(urllib.request.urlopen(u, timeout=timeout).read().decode())


def post(u, b, timeout=120):
    req = urllib.request.Request(u, json.dumps(b).encode(), {"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode())


# wait up to ~120s for the NPU service to finish compiling
ready = False
for _ in range(40):
    try:
        if get("http://localhost:8011/health").get("ok"):
            ready = True
            break
    except Exception:
        pass
    time.sleep(3)
print("health:", get("http://localhost:8011/health") if ready else "NOT READY")

t = "耳舐め ASMR 囁き 添い寝 バイノーラル"
a = post("http://localhost:8011/embed", {"input": t})["embeddings"][0]
b = post("http://localhost:11434/api/embed", {"model": "bge-m3", "input": t})["embeddings"][0]
cos = sum(i * j for i, j in zip(a, b)) / ((sum(i * i for i in a) ** .5) * (sum(i * i for i in b) ** .5))
print(f"NPU dim={len(a)}  ollama dim={len(b)}  cosine(NPU, ollama)={cos:.4f}")
