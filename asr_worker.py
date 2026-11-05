#!/usr/bin/env python3
# -- NVIDIA CUDA DLL bootstrap (Hermes Agent: cublas/cudnn live in venv site-packages) --
import os, sys
_nv_base = os.path.join(os.path.dirname(sys.executable), "..", "Lib", "site-packages", "nvidia")
if not os.path.isdir(_nv_base):
    _nv_base = r"C:\Users\owner\AppData\Local\hermes\hermes-agent\venv\Lib\site-packages\nvidia"
for _sub in ("cublas/bin", "cudnn/bin", "cuda_nvrtc/bin"):
    _p = os.path.join(_nv_base, _sub)
    if os.path.isdir(_p):
        try: os.add_dll_directory(_p)
        except Exception: pass
# -- end bootstrap --

"""
asr_worker.py -- a tiny HTTP ASR service so ANOTHER PC can transcribe in parallel.

Ollama (the remote LLM worker) can't do ASR, so this wraps faster-whisper /
anime-whisper in a stdlib http.server (no FastAPI dependency -> runs anywhere
faster_whisper installs). The dispatcher's remote lane
(`dispatch_transcribe.py --remote-asr http://HOST:8009`) POSTs audio here and
the worker returns the cues + SRT. The model loads ONCE and stays resident, so
the GPU stays hot across requests.

Deploy on the worker box (e.g. the 4070):
    # copy this file + models\anime-whisper-ct2 over (or mount the share)
    python asr_worker.py --model "...\\anime-whisper-ct2" --host 0.0.0.0 --port 8009 --compute int8_float16

Endpoints:
    GET  /health                  -> {ok, model, device, compute, busy, served}
    POST /transcribe              -> {cues:[{start,end,text}], srt:"...", count:N, secs:F}
         body: raw audio bytes (any container ffmpeg reads); the worker writes it
               to a temp file and transcribes. Optional headers:
                 X-Lang: ja          (source language; "" = auto)
                 X-Task: transcribe  (or translate)
                 X-Name: <basename>  (for nicer logging only)
                 X-Candidate-Receipt: 1  (opt in to a bounded provenance receipt;
                     caller must durably spool/import it, this worker has no database)
                 X-Candidate-Empty: 1  (with receipt opt-in, permit verified empty
                     chunk receipts; never a completed whole-work transcription)
         OR a small JSON body {"input": "<path valid ON THE WORKER>"} when the
            worker mounts the same library share (no bytes over the wire).
"""
import sys, os, io, json, time, argparse, tempfile, threading, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# reuse the exact cue logic the local pipeline uses -- no second implementation to drift.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fw_transcribe import run_task, fmt_ts, wrap_text, resolved_execution   # noqa: E402

STATE = {"model": None, "name": "", "device": "", "compute": "", "served": 0}
LOCK = threading.Lock()          # one GPU -> serialize decode; /health stays responsive


def load_model(model_name, device, compute):
    from faster_whisper import WhisperModel
    try:
        m = WhisperModel(model_name, device=device, compute_type=compute)
    except Exception as e:
        if device == "cuda":
            print(f"CUDA load failed ({e!r}); falling back to CPU/int8.", flush=True)
            m, device, compute = WhisperModel(model_name, device="cpu", compute_type="int8"), "cpu", "int8"
        else:
            raise
    STATE.update(model=m, name=model_name, device=device, compute=compute)
    print(f"[asr_worker] ready: {model_name} on {device} ({compute})", flush=True)


def cues_to_srt(cues):
    out, i = [], 1
    for c in cues:
        text = wrap_text(c["text"])
        if not text:
            continue
        out.append(f"{i}\n{fmt_ts(c['start'])} --> {fmt_ts(c['end'])}\n{text}\n")
        i += 1
    return "\n".join(out)


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass  # we print our own concise lines

    def do_GET(self):
        if self.path.startswith("/health"):
            self._send(200, {"ok": STATE["model"] is not None, "model": STATE["name"],
                             "device": STATE["device"], "compute": STATE["compute"],
                             "busy": LOCK.locked(), "served": STATE["served"]})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self.path.startswith("/transcribe"):
            self._send(404, {"error": "not found"}); return
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n) if n else b""
        lang = self.headers.get("X-Lang", "ja")
        task = self.headers.get("X-Task", "transcribe")
        name = urllib.parse.unquote(self.headers.get("X-Name", "audio"))
        candidate_requested = self.headers.get("X-Candidate-Receipt", "") == "1"
        candidate_empty_requested = candidate_requested and self.headers.get("X-Candidate-Empty", "") == "1"

        tmp = None
        try:
            # JSON {"input": path-on-worker} when the worker shares the library mount;
            # otherwise the body is the raw audio bytes.
            if raw[:1] in (b"{", b" ") and b'"input"' in raw[:200]:
                src = json.loads(raw.decode("utf-8"))["input"]
                if not os.path.exists(src):
                    self._send(404, {"error": f"input not on worker: {src}"}); return
            else:
                fd, tmp = tempfile.mkstemp(suffix=os.path.splitext(name)[1] or ".bin")
                with os.fdopen(fd, "wb") as f:
                    f.write(raw)
                src = tmp

            candidate_api = None
            candidate_error = None
            signature = None
            if candidate_requested and task == "transcribe":
                try:
                    import ai_candidate_receipts as candidate_api
                    signature = candidate_api.file_signature(src)
                except Exception:
                    candidate_error = "RECEIPT_PREPARATION_FAILED"
            details = {} if candidate_requested and task == "transcribe" else None
            t0 = time.time()
            with LOCK:                       # serialize: one GPU, one decode at a time
                cues = run_task(STATE["model"], src, task, (lang or None), use_vad=False,
                                details=details)
            STATE["served"] += 1
            secs = round(time.time() - t0, 1)
            print(f"[asr_worker] {name}: {len(cues)} cues in {secs}s", flush=True)
            response = {"cues": cues, "srt": cues_to_srt(cues), "count": len(cues), "secs": secs}
            if candidate_requested:
                if task != "transcribe":
                    response["candidate_status"] = "unsupported_task"
                elif not cues and not candidate_empty_requested:
                    response["candidate_status"] = "empty_output"
                elif candidate_error:
                    response.update(candidate_status="receipt_failed", candidate_error=candidate_error)
                else:
                    try:
                        details.update(configured_device=STATE["device"],
                                       configured_compute_type=STATE["compute"])
                        actual_device, actual_compute = resolved_execution(STATE["model"])
                        response["candidate_receipt"] = candidate_api.build_asr_receipt(
                            cues, audio_sha256=candidate_api.hash_audio(src, expected_signature=signature),
                            model_id=STATE["name"], device=actual_device,
                            compute_type=actual_compute, details=details,
                            language=lang or details.get("detected_language") or "und",
                            model_revision="unknown", allow_empty=candidate_empty_requested)
                        response["candidate_status"] = "available" if cues else "available_empty"
                    except Exception as error:
                        response.update(candidate_status="receipt_failed",
                                        candidate_error=getattr(error, "code", "RECEIPT_BUILD_FAILED"))
            self._send(200, response)
        except Exception as e:
            self._send(500, {"error": repr(e)})
        finally:
            if tmp and os.path.exists(tmp):
                try: os.remove(tmp)
                except OSError: pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=os.environ.get(
        "ASR_MODEL", os.path.join(os.path.dirname(os.path.abspath(__file__)), "models", "anime-whisper-ct2")))
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8009)
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--compute", default="int8_float16")
    a = ap.parse_args()
    load_model(a.model, a.device, a.compute)
    srv = ThreadingHTTPServer((a.host, a.port), H)
    print(f"[asr_worker] listening on http://{a.host}:{a.port}  (POST /transcribe, GET /health)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[asr_worker] bye", flush=True)


if __name__ == "__main__":
    main()
