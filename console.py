#!/usr/bin/env python3
r"""
console.py -- H3.6 operator console, pulled forward. A local web GUI so the owner can launch GPU
work himself (whole library / one creator / one work, filtered by transcription/translation
score) without a Claude session running.

Deliberately standalone (Python stdlib http.server, zero new deps, port 8788) rather than more
routes bolted onto Show-SubtitlerLog.ps1 (that file is the held dashboard redesign). This is the
first strangler slice of the eventual sasayaki-server FastAPI port (H3.4).

Reads existing data only for the table (language_audit.json, quality.json, redo_done.json /
quarantine.redo.srt markers) -- nothing is recomputed. Launches are a FIXED, safe command
palette that only ever calls the already-gated scripts (redo_language.py, redo_translate_stage.py,
lang_audit_audio.py, overnight_pipeline.ps1) as subprocesses -- never arbitrary shell. Every
launch checks GPU-busy first (refuses to stack jobs on a running arc) and is tracked in a job
registry JSON with a live log tail served back to the page.

  python console.py                 # serve on http://localhost:8788
  python console.py --port 8080     # different port
"""
import os, sys, json, time, shutil, argparse, subprocess, threading, uuid
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths
import cookie_liveness

SUB = os.path.dirname(os.path.abspath(__file__))
JOBS_DIR = os.path.join(SUB, "_jobs")
REGISTRY = os.path.join(JOBS_DIR, "console_jobs.json")
LANG_AUDIT = os.path.join(paths.DATA, "language_audit.json")
QUALITY = os.path.join(paths.DATA, "quality.json")
GPU_BUSY_MIB = 6000  # same threshold as overnight_pipeline.ps1's Wait-GpuFree
# Prefer the `python` on PATH (matches overnight_pipeline.ps1's `Get-Command python` and every other
# script's convention -- that's the interpreter with the project's ASR/ML deps installed). Falls back
# to whatever's running console.py itself if PATH has no `python` (e.g. only `python3`).
PY = shutil.which("python") or sys.executable
PWSH = "pwsh"

os.makedirs(JOBS_DIR, exist_ok=True)
_registry_lock = threading.Lock()


def _read_json(p, default=None):
    try:
        return json.load(open(p, encoding="utf-8"))
    except Exception:
        return default


# ── job registry (launched processes, tracked for the live status/log-tail UI) ─────────────────
def _load_registry():
    return _read_json(REGISTRY, [])


def _save_registry(jobs):
    with _registry_lock:
        json.dump(jobs, open(REGISTRY, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def _job_log_path(job_id):
    return os.path.join(JOBS_DIR, f"console_job_{job_id}.log")


def _running_job(jobs):
    """The currently-running console-launched job, if its process is still alive."""
    for j in jobs:
        if j.get("status") == "running":
            if _pid_alive(j.get("pid")):
                return j
            j["status"] = "done"  # process vanished without us noticing; reconcile
    return None


def _pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False
    except AttributeError:
        # Windows: os.kill(pid, 0) works since Python 3.x via OpenProcess; fall back to tasklist
        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True)
        return str(pid) in r.stdout


def _gpu_busy():
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                            capture_output=True, text=True, timeout=10)
        used = int(r.stdout.strip().splitlines()[0])
        return used > GPU_BUSY_MIB, used
    except Exception:
        return False, None  # no GPU visible / nvidia-smi missing -> don't block on an unknown


def _watch_job(job_id, proc, log_f):
    proc.wait()
    log_f.close()
    jobs = _load_registry()
    for j in jobs:
        if j["id"] == job_id:
            j["status"] = "done" if proc.returncode == 0 else "failed"
            j["returncode"] = proc.returncode
            j["ended"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _save_registry(jobs)


# ── fixed, safe command palette -- never arbitrary shell ────────────────────────────────────────
def _build_cmd(action, p):
    creator, work, language = p.get("creator", ""), p.get("work", ""), p.get("language", "en")
    if action == "run-unattended":
        return [PWSH, "-File", os.path.join(SUB, "overnight_pipeline.ps1")]
    if action in ("redo-creator", "redo-work", "transcribe-missing"):
        if not creator:
            raise ValueError("creator required")
        cmd = [PY, os.path.join(SUB, "redo_language.py"), "--creator", creator, "--language", language]
        if action == "transcribe-missing":
            cmd.append("--gaps-only")
        elif p.get("gaps_only"):
            cmd.append("--gaps-only")
        if action == "redo-work":
            if not work:
                raise ValueError("work required")
            cmd += ["--work", work]
        if p.get("limit"):
            cmd += ["--limit", str(int(p["limit"]))]
        return cmd
    if action in ("translate-creator", "translate-work"):
        if not creator:
            raise ValueError("creator required")
        cmd = [PY, os.path.join(SUB, "redo_translate_stage.py"), "--creator", creator, "--run"]
        if action == "translate-work":
            if not work:
                raise ValueError("work required")
            cmd += ["--work", work]
        return cmd
    if action == "refresh-audit":
        return [PY, os.path.join(SUB, "lang_audit_audio.py")]
    raise ValueError(f"unknown action: {action}")


ACTIONS = {"run-unattended", "redo-creator", "redo-work", "transcribe-missing",
           "translate-creator", "translate-work", "refresh-audit"}
# refresh-audit is cheap/CPU-only re-classification of stored detections -- fine to run alongside a GPU job
_GPU_ACTIONS = ACTIONS - {"refresh-audit"}


def launch(action, params):
    if action not in ACTIONS:
        return {"error": f"unknown action: {action}"}
    try:
        cmd = _build_cmd(action, params)      # validate input FIRST -- bad input should error
    except ValueError as e:                    # immediately, not after waiting on a GPU check
        return {"error": str(e)}
    jobs = _load_registry()
    running = _running_job(jobs)
    if running and action in _GPU_ACTIONS:
        return {"error": f"a job is already running ({running['action']}, id={running['id']}); refusing to stack GPU work"}
    busy, used = _gpu_busy()
    if busy and action in _GPU_ACTIONS:
        return {"error": f"GPU busy ({used} MiB used > {GPU_BUSY_MIB} threshold); wait for it to free"}
    job_id = uuid.uuid4().hex[:8]
    log_path = _job_log_path(job_id)
    log_f = open(log_path, "w", encoding="utf-8")
    log_f.write(f"$ {' '.join(cmd)}\n\n")
    log_f.flush()
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}  # live log tail needs unbuffered stdout, not just-at-exit
    proc = subprocess.Popen(cmd, stdout=log_f, stderr=subprocess.STDOUT, cwd=SUB, env=env)
    job = {"id": job_id, "action": action, "params": params, "cmd": cmd, "pid": proc.pid,
           "status": "running", "started": time.strftime("%Y-%m-%d %H:%M:%S"), "ended": None,
           "returncode": None, "log": os.path.basename(log_path)}
    jobs.append(job)
    _save_registry(jobs)
    threading.Thread(target=_watch_job, args=(job_id, proc, log_f), daemon=True).start()
    return {"job": job}


# ── read-only table (existing data only, nothing recomputed) ────────────────────────────────────
def build_table():
    lang = _read_json(LANG_AUDIT, {})
    qual = _read_json(QUALITY, {})
    qworks = qual.get("works", {})
    rows = []
    for w in lang.get("works", []):
        key = w.get("work", "")
        creator, _, stem = key.partition("/")
        q = qworks.get(key, {})
        derived_dir = os.path.join(paths.DERIVED, creator, stem)
        redo_marker = os.path.join(derived_dir, "redo_done.json")
        redo_done = os.path.exists(redo_marker)
        redo_lang = None
        if redo_done:
            m = _read_json(redo_marker, {})
            redo_lang = m.get("language")
        quarantined = os.path.exists(os.path.join(derived_dir, "quarantine.redo.srt"))
        rows.append({
            "work": key, "creator": creator, "title": stem,
            "audio_lang": w.get("audio_lang"), "sub_lang": w.get("sub_lang"),
            "status": w.get("status"), "audited": w.get("audited"),
            "transcribed": bool(w.get("sub_lang")),
            "translated": bool(q.get("en_cov")) or os.path.exists(os.path.join(derived_dir, "en.srt")),
            "tier": q.get("tier", "ungraded"), "ja_cov": q.get("ja_cov"), "en_cov": q.get("en_cov"),
            "clean": q.get("clean"), "dur_min": q.get("dur_min"),
            "redo_done": redo_done, "redo_language": redo_lang, "quarantined": quarantined,
        })
    rows.sort(key=lambda r: (r["creator"], r["title"]))
    return {"updated": lang.get("updated"), "count": len(rows), "rows": rows}


# ── HTTP ──────────────────────────────────────────────────────────────────────────────────────
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # quiet; the terminal running console.py stays readable

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path, ctype):
        try:
            body = open(path, "rb").read()
        except FileNotFoundError:
            self.send_response(404); self.end_headers(); return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/", "/console.html"):
            self._file(os.path.join(SUB, "console.html"), "text/html; charset=utf-8")
        elif u.path == "/api/works":
            self._json(build_table())
        elif u.path == "/api/jobs":
            self._json({"jobs": list(reversed(_load_registry()))[:50]})
        elif u.path == "/api/gpu":
            busy, used = _gpu_busy()
            self._json({"busy": busy, "used_mib": used, "threshold_mib": GPU_BUSY_MIB})
        elif u.path == "/api/cookies":
            # names/status/dates only -- cookie VALUES are never read, paths never leave _secrets
            try:
                reg = json.load(open(cookie_liveness.REG, encoding="utf-8"))
                rows = [{"name": r["source"], "runner": reg["sources"][r["source"]].get("runner", "?"),
                         "status": r["status"], "file_age_days": r["file_age_days"],
                         "min_expiry": r["min_expiry"], "warn": r["warn"],
                         "unlocks": reg["sources"][r["source"]].get("unlocks", "")}
                        for r in cookie_liveness.check_all(reg)]
                self._json({"sources": rows})
            except FileNotFoundError:
                self._json({"sources": [], "error": "no cookie_registry.json"})
        elif u.path == "/api/job_log":
            jid = (q.get("id") or [""])[0]
            p = _job_log_path(jid)
            try:
                text = open(p, encoding="utf-8", errors="replace").read()[-8000:]
            except FileNotFoundError:
                text = ""
            self._json({"id": jid, "log": text})
        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/api/launch":
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                body = {}
            action = body.get("action", "")
            result = launch(action, body)
            self._json(result, 400 if "error" in result else 200)
        else:
            self.send_response(404); self.end_headers()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8788)
    a = ap.parse_args()
    srv = ThreadingHTTPServer(("0.0.0.0", a.port), Handler)
    print(f"Console: http://localhost:{a.port}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
