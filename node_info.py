#!/usr/bin/env python3
"""
node_info.py -- Sasayaki worker self-description at :8010.

discover-workers.ps1 probes this endpoint when it finds an Ollama node.
Deploy on any worker box (Linux or Windows) alongside asr_worker.py.
The response tells the dispatcher the node's tier, RAM, and whether it's
currently safe to load another model.

  python3 node_info.py                          # defaults: host=Zettlab
  python3 node_info.py --host mybox --ramGB 64 --cores 24 --tier gpu
"""
import json, argparse, socket
from http.server import BaseHTTPRequestHandler, HTTPServer

MEM_SAFE_FLOOR_GB = 6   # need at least this much free RAM before loading an LLM


def mem_available_gb():
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / (1024 * 1024)  # kB -> GB
    except Exception:
        pass
    return None  # Windows or unreadable


def make_handler(info_base):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            info = dict(info_base)
            avail = mem_available_gb()
            if avail is not None:
                info["memAvailableGB"] = round(avail, 1)
                info["safeToLoad"] = avail >= MEM_SAFE_FLOOR_GB
            else:
                info["safeToLoad"] = True   # can't check; assume safe
            body = json.dumps(info, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=socket.gethostname())
    ap.add_argument("--ip",   default="")
    ap.add_argument("--role", default="llm", choices=["llm", "asr", "both"])
    ap.add_argument("--gpu",  default="Arc Xe iGPU (OpenVINO)")
    ap.add_argument("--vramGB", type=float, default=0.0)
    ap.add_argument("--tier", default="potato", choices=["potato", "mid", "gpu", "highend"])
    ap.add_argument("--cores", type=int, default=14)
    ap.add_argument("--ramGB", type=float, default=30.0)
    ap.add_argument("--npu",  action="store_true", default=True)
    ap.add_argument("--port", type=int, default=8010)
    ap.add_argument("--bind", default="0.0.0.0")
    a = ap.parse_args()

    info = {
        "host":    a.host,
        "ip":      a.ip or "",
        "role":    a.role,
        "gpu":     a.gpu,
        "vramGB":  a.vramGB,
        "tier":    a.tier,
        "cores":   a.cores,
        "ramGB":   a.ramGB,
        "npu":     a.npu,
    }

    srv = HTTPServer((a.bind, a.port), make_handler(info))
    print(f"[node_info] http://{a.bind}:{a.port}  host={a.host} tier={a.tier} role={a.role}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[node_info] bye", flush=True)


if __name__ == "__main__":
    main()
