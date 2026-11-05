"""Explicit, resumable chunked ASR capture. Importing this module performs no IO.

Only the coordinator writes job receipts; workers never open the comparison store.
Each lane processes one bounded WAV at a time. Unconfirmed requests are never
repeated by an ordinary resume. All paths and fixtures are supplied by the caller.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from uuid import uuid4
import wave

VERSION = 1
DEFAULT_CHUNK_SECONDS = 300
MAX_CHUNK_SECONDS = 900
MAX_CHUNKS = 64
MAX_LANES = 16
MAX_WAV_BYTES = MAX_CHUNK_SECONDS * 16000 * 2 + 65536
MAX_RECEIPT_BYTES = 1024 * 1024
MAX_JOB_RECEIPT_BYTES = 6 * 1024 * 1024
EXTRACT_TIMEOUT = 180
WORKER_TIMEOUT = 1200


class ClusterJobError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def checked(value, *, missing=False, file=False):
    from ai_candidate_receipts import checked_path
    return checked_path(value, missing=missing, file=file)


def read_json(path, limit=MAX_RECEIPT_BYTES):
    from ai_candidate_receipts import read_json as read
    return read(path, maximum=limit)


def atomic_json(path, value):
    checked(path.parent)
    checked(path, missing=True, file=True)
    fd, name = tempfile.mkstemp(prefix=".checkpoint-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        if os.name == "posix":
            directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


@contextmanager
def file_lock(path):
    path = checked(path, missing=True, file=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "r+b") as stream:
        if os.fstat(stream.fileno()).st_size == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ClusterJobError("CLUSTER_JOB_BUSY") from None
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def job_lock(directory):
    return file_lock(directory / "job.lock")


def canonical_lock_path(destination):
    # Windows paths are case-insensitive; spelling aliases must share one lock.
    identity = os.path.normcase(os.path.abspath(destination))
    return Path(destination).parent / (".candidate-" + hashlib.sha256(identity.encode()).hexdigest()[:24] + ".lock")


def file_snapshot(path):
    from ai_candidate_receipts import file_signature, hash_audio
    path = checked(path, missing=True, file=True)
    if not path.exists():
        return {"exists": False}
    signature = file_signature(path)
    return {"exists": True, "signature": list(signature), "sha256": hash_audio(path, expected_signature=signature)}


def source_versions():
    names = ("cluster_candidate_job.py", "cluster_run.py", "fw_transcribe.py", "ai_candidate_receipts.py",
             "ai_evidence_receipts.py", "cluster_candidate_receipts.py", "local_asr_transport.py")
    return {name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest() for name in names}


def write_resume_files(directory, arguments):
    """Exclusive owned helpers; paths live in JSON/Python literals, never shell code."""
    from ai_candidate_receipts import immutable_json
    immutable_json(directory / "resume-args.json", arguments)
    source_directory = str(Path(__file__).resolve().parent)
    helper = ("# Owner-run resume entry point. Generated before any model requests.\n"
              "import argparse, json, sys\nfrom pathlib import Path\n"
              + "sys.path.insert(0, " + repr(source_directory) + ")\n"
              "from cluster_candidate_job import run_job\n"
              "parser = argparse.ArgumentParser()\n"
              "parser.add_argument('--retry-uncertain', action='store_true')\n"
              "options = parser.parse_args()\n"
              "arguments = json.loads(Path(__file__).with_name('resume-args.json').read_text(encoding='utf-8'))\n"
              "if options.retry_uncertain: arguments['retry_uncertain'] = True\n"
              "print(json.dumps(run_job(**arguments), ensure_ascii=False))\n")
    note = ("# Chunked ASR comparison\n#AI_written\n\nGoal: capture one complete source as a review candidate.\n\n"
            "From this job directory, launch or resume with exactly:\n```text\npython resume.py\n```\n"
            "Monitor the durable checkpoint with exactly:\n```text\npython -m json.tool state.json\n```\n"
            "Only after deciding to repeat an unconfirmed request:\n```text\npython resume.py --retry-uncertain\n```\n\n"
            "The helper loads fixed source/model/path arguments from resume-args.json; it never evaluates shell text. "
            "Use the same Python environment as the original coordinator. Source, model, processing code and chunk hashes are checked before resuming.\n\n"
            "Chunk receipts remain in this directory; final envelopes go to the outbox recorded in resume-args.json. "
            "Complete means every chunk has a verified receipt, the final candidate is spooled, and any requested canonical publication passes readback. "
            "A retry may repeat a request still running on the model server. Completed jobs only verify their outputs; they do not rewrite them.\n")
    for name, text in (("resume.py", helper), ("RESUME.md", note)):
        path = checked(directory / name, missing=True, file=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())


def check_duration(actual, expected, *, final=False):
    if (type(actual) not in (int, float) or not math.isfinite(actual) or actual <= 0
            or abs(actual - expected) > (.1 if final else .02) + 1e-9):
        raise ClusterJobError("CHUNK_DURATION_MISMATCH")


def probe_duration(source):
    result = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                             "-of", "csv=p=0", str(source)], capture_output=True, timeout=30)
    try:
        value = float(result.stdout)
        if result.returncode or not math.isfinite(value) or value <= 0:
            raise ValueError()
        return value
    except (ValueError, TypeError):
        raise ClusterJobError("AUDIO_DURATION_UNAVAILABLE") from None


def remote_lane(url, index=0):
    """Freeze intended model from bounded local health metadata, never a model call."""
    from local_asr_transport import transcription_url, _NoRedirect
    endpoint = transcription_url(url).removesuffix("/transcribe")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(endpoint + "/health", timeout=5) as response:
            raw = response.read(65537)
            if response.status != 200 or len(raw) > 65536:
                raise ValueError()
        health = json.loads(raw)
        model = health.get("model")
        if health.get("ok") is not True or not isinstance(model, str) or not 1 <= len(model) <= 256 or any(ord(c) < 32 for c in model):
            raise ValueError()
    except Exception:
        raise ClusterJobError("ASR_WORKER_HEALTH_UNAVAILABLE") from None
    return {"id": "remote-" + str(index), "kind": "remote", "url": endpoint, "model_id": model}


def validate_lanes(lanes):
    from local_asr_transport import transcription_url
    if not isinstance(lanes, list) or not 1 <= len(lanes) <= MAX_LANES:
        raise ClusterJobError("CLUSTER_LANES_INVALID")
    ids, endpoints = set(), set()
    local = 0
    for lane in lanes:
        if not isinstance(lane, dict) or set(lane) != {"id", "kind", "url", "model_id"}:
            raise ClusterJobError("CLUSTER_LANES_INVALID")
        if (not isinstance(lane["id"], str) or not lane["id"] or len(lane["id"]) > 64
                or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-" for c in lane["id"])
                or lane["id"] in ids or not isinstance(lane["model_id"], str)
                or not 1 <= len(lane["model_id"]) <= 256 or any(ord(c) < 32 for c in lane["model_id"])):
            raise ClusterJobError("CLUSTER_LANES_INVALID")
        ids.add(lane["id"])
        if lane["kind"] == "remote":
            endpoint = transcription_url(lane["url"])
            if endpoint in endpoints:
                raise ClusterJobError("DUPLICATE_WORKER_ENDPOINT")
            endpoints.add(endpoint)
        elif lane["kind"] == "local" and lane["url"] is None:
            local += 1
            if local > 1:
                raise ClusterJobError("DUPLICATE_LOCAL_LANE")
            checked(lane["model_id"])
        else:
            raise ClusterJobError("CLUSTER_LANES_INVALID")


def chunk_plan(duration, chunk_seconds, lanes):
    if (type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0
            or type(chunk_seconds) is not int or not 1 <= chunk_seconds <= MAX_CHUNK_SECONDS):
        raise ClusterJobError("CHUNK_DURATION_INVALID")
    count = math.ceil(duration / chunk_seconds)
    if not 1 <= count <= MAX_CHUNKS:
        raise ClusterJobError("CHUNK_COUNT_LIMIT")
    return [{"index": i, "start": float(i * chunk_seconds), "end": min(float((i + 1) * chunk_seconds), duration),
             "lane_id": lanes[i % len(lanes)]["id"]} for i in range(count)]


def extract_wav(source, chunk, scratch):
    fd, name = tempfile.mkstemp(prefix="chunk-", suffix=".wav", dir=scratch)
    os.close(fd)
    path = Path(name)
    try:
        result = subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", str(chunk["start"]),
                                 "-t", str(chunk["end"] - chunk["start"]), "-i", str(source),
                                 "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(path)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=EXTRACT_TIMEOUT)
        if result.returncode:
            raise ClusterJobError("CHUNK_EXTRACTION_FAILED")
        return path
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def wav_bytes(path, planned_duration, *, final=False):
    checked(path, file=True)
    size = path.stat().st_size
    if not 44 <= size <= MAX_WAV_BYTES:
        raise ClusterJobError("CHUNK_WAV_SIZE_INVALID")
    try:
        with wave.open(str(path), "rb") as audio:
            frames = audio.getnframes()
            if audio.getparams()[:3] != (1, 2, 16000) or audio.getcomptype() != "NONE" or frames <= 0:
                raise ValueError()
            duration = frames / 16000
            # Read bounded PCM to catch a truncated data chunk, even with a valid header.
            remaining = frames * 2
            while remaining:
                data = audio.readframes(min(32768, (remaining + 1) // 2))
                if not data or len(data) > remaining:
                    raise ValueError()
                remaining -= len(data)
    except (wave.Error, EOFError, ValueError):
        raise ClusterJobError("CHUNK_WAV_INVALID") from None
    check_duration(duration, planned_duration, final=final)
    with path.open("rb") as stream:
        body = stream.read(MAX_WAV_BYTES + 1)
    if len(body) != size:
        raise ClusterJobError("CHUNK_WAV_CHANGED")
    return body, duration


def decode_local(spec):
    from fw_transcribe import run_task, resolved_execution
    from faster_whisper import WhisperModel
    from ai_candidate_receipts import build_asr_receipt, file_signature, hash_audio
    model_path = checked(spec["model_id"])
    audio = checked(spec["wav"], file=True)
    signature = file_signature(audio)
    device, compute = "cuda", "int8_float16"
    try:
        model = WhisperModel(str(model_path), device=device, compute_type=compute, local_files_only=True)
    except Exception:
        device, compute = "cpu", "int8"
        model = WhisperModel(str(model_path), device=device, compute_type=compute, local_files_only=True)
    details = {}
    cues = run_task(model, str(audio), "transcribe", "ja", use_vad=False, details=details)
    details.update(configured_device=device, configured_compute_type=compute)
    actual_device, actual_compute = resolved_execution(model)
    audio_hash = hash_audio(audio, expected_signature=signature)
    if audio_hash != spec["audio_sha256"]:
        raise ClusterJobError("CHUNK_AUDIO_CHANGED")
    receipt = build_asr_receipt(cues, audio_sha256=audio_hash, model_id=spec["model_id"],
                                device=actual_device, compute_type=actual_compute, details=details,
                                language="ja", model_revision="unknown", allow_empty=True)
    return {"cues": cues, "candidate_status": "available" if cues else "available_empty", "candidate_receipt": receipt}


def request_worker(lane, wav, body):
    if lane["kind"] == "remote":
        from local_asr_transport import post_transcription
        return post_transcription(lane["url"], data=body, timeout=WORKER_TIMEOUT,
                                  headers={"Content-Type": "application/octet-stream", "X-Lang": "ja",
                                           "X-Task": "transcribe", "X-Name": "chunk.wav",
                                           "X-Candidate-Receipt": "1", "X-Candidate-Empty": "1"})
    fd, name = tempfile.mkstemp(prefix="local-request-", suffix=".json", dir=wav.parent)
    os.close(fd)
    request = Path(name)
    result = request.with_suffix(".result.json")
    try:
        atomic_json(request, {"model_id": lane["model_id"], "wav": str(wav), "audio_sha256": hashlib.sha256(body).hexdigest()})
        completed = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--local-decode", str(request),
                                    "--local-result", str(result)], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=WORKER_TIMEOUT,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if completed.returncode:
            raise ClusterJobError("LOCAL_CHUNK_DECODE_FAILED")
        return read_json(result)
    finally:
        request.unlink(missing_ok=True)
        result.unlink(missing_ok=True)


def validate_response(response, lane, audio_hash, duration):
    from ai_candidate_receipts import validate_receipt, normalized_cues
    if not isinstance(response, dict) or response.get("candidate_status") not in {"available", "available_empty"}:
        raise ClusterJobError("CHUNK_RECEIPT_REQUIRED")
    receipt = response.get("candidate_receipt")
    validate_receipt(receipt)
    cues = normalized_cues(response.get("cues"), allow_empty=True)
    details = receipt["parameters"]["details"]
    actual = details.get("decoded_duration")
    if (receipt["audio_sha256"] != audio_hash or receipt["cues"] != cues
            or receipt["engine"]["model_id"] != lane["model_id"] or receipt["language"] != "ja"
            or details.get("decode_completed") is not True or type(actual) not in (int, float)
            or not math.isfinite(actual) or actual <= 0 or abs(actual - duration) > .1
            or response["candidate_status"] != ("available" if cues else "available_empty")):
        raise ClusterJobError("CHUNK_RECEIPT_MISMATCH")
    if len(encoded(receipt)) > MAX_RECEIPT_BYTES:
        raise ClusterJobError("CHUNK_RECEIPT_TOO_LARGE")
    return receipt


def run_job(*, source, root, outbox, job_dir, lanes, canonical_path=None, candidate_only=False,
            chunk_seconds=DEFAULT_CHUNK_SECONDS, resume=False, retry_uncertain=False,
            duration_reader=probe_duration, extractor=extract_wav, worker=request_worker, prepare=None, spool=None):
    from ai_candidate_receipts import catalog_work_id, file_signature, hash_audio, immutable_json
    if retry_uncertain and not resume:
        raise ClusterJobError("RETRY_REQUIRES_RESUME")
    source, root = checked(source, file=True), checked(root)
    outbox = checked(outbox, missing=True)
    outbox.mkdir(parents=True, exist_ok=True)
    validate_lanes(lanes)
    directory = checked(job_dir, missing=True)
    if not resume:
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    else:
        checked(directory)
    if not candidate_only and canonical_path is None:
        raise ClusterJobError("CANONICAL_PATH_REQUIRED")
    signature = file_signature(source)
    audio_hash = hash_audio(source, expected_signature=signature)
    wid = catalog_work_id(source, root)
    with job_lock(directory):
        state_path = directory / "state.json"
        coordinator_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        if resume:
            state = read_json(state_path)
            plan = state["plan"]
            if (state.get("version") != VERSION or state.get("plan_sha256") != digest(plan)
                    or plan.get("source") != str(source) or plan.get("work_id") != wid
                    or plan.get("audio_sha256") != audio_hash or plan.get("source_signature") != list(signature)
                    or plan.get("lanes") != lanes or plan.get("chunk_seconds") != chunk_seconds
                    or plan.get("coordinator_sha256") != coordinator_hash
                    or plan.get("source_versions") != source_versions()
                    or plan.get("outbox") != str(outbox) or plan.get("candidate_only") != candidate_only
                    or plan.get("canonical_path") != (str(canonical_path) if canonical_path else None)):
                raise ClusterJobError("RESUME_INPUT_OR_SETTINGS_CHANGED")
        else:
            duration = duration_reader(source)
            chunks = chunk_plan(duration, chunk_seconds, lanes)
            plan = {"source": str(source), "work_id": wid, "audio_sha256": audio_hash,
                    "source_signature": list(signature), "duration": duration, "lanes": lanes,
                    "chunk_seconds": chunk_seconds, "chunks": chunks, "coordinator_sha256": coordinator_hash,
                    "source_versions": source_versions(),
                    "extraction": {"sample_rate": 16000, "channels": 1, "sample_width": 2,
                                   "codec": "pcm_s16le", "boundary_policy": "fixed_contiguous_no_overlap"},
                    "outbox": str(outbox), "candidate_only": candidate_only,
                    "canonical_path": str(canonical_path) if canonical_path else None,
                    "canonical_baseline": file_snapshot(canonical_path) if not candidate_only else None}
            state = {"version": VERSION, "run_id": uuid4().hex, "plan": plan, "plan_sha256": digest(plan),
                     "status": "paused", "chunks": [{"status": "pending"} for _ in chunks]}
            atomic_json(state_path, state)
            # This exists before extraction/model calls, so interruption costs a resume, not rediscovery.
            resume_args = {"source": str(source), "root": str(root), "outbox": str(outbox), "job_dir": str(directory),
                           "lanes": lanes, "canonical_path": str(canonical_path) if canonical_path else None,
                           "candidate_only": candidate_only, "chunk_seconds": chunk_seconds, "resume": True}
            write_resume_files(directory, resume_args)
        chunks = plan["chunks"]
        if chunks != chunk_plan(plan["duration"], chunk_seconds, lanes) or len(state["chunks"]) != len(chunks):
            raise ClusterJobError("CHUNK_PLAN_INVALID")
        by_lane = {lane["id"]: lane for lane in lanes}
        completed = {}
        receipt_bytes = 0

        def receipt_path(index):
            return directory / ("chunk-" + str(index).zfill(4) + ".json")

        def verify_envelope(envelope, chunk):
            if (not isinstance(envelope, dict) or set(envelope) != {"version", "plan_sha256", "lane_id", "chunk", "chunk_sha256"}
                    or envelope["version"] != VERSION or envelope["plan_sha256"] != state["plan_sha256"]
                    or envelope["lane_id"] != chunk["lane_id"] or envelope["chunk_sha256"] != digest(envelope["chunk"])):
                raise ClusterJobError("CHUNK_CHECKPOINT_INVALID")
            saved = envelope["chunk"]
            if set(saved) != {"index", "start", "end", "decoded_duration", "audio_sha256", "receipt"} or any(saved[k] != chunk[k] for k in ("index", "start", "end")):
                raise ClusterJobError("CHUNK_CHECKPOINT_INVALID")
            validate_response({"candidate_status": "available" if saved["receipt"]["cues"] else "available_empty",
                               "cues": saved["receipt"]["cues"], "candidate_receipt": saved["receipt"]},
                              by_lane[chunk["lane_id"]], saved["audio_sha256"], saved["decoded_duration"])
            check_duration(saved["decoded_duration"], chunk["end"] - chunk["start"], final=chunk["index"] == len(chunks) - 1)
            check_duration(saved["receipt"]["parameters"]["details"]["decoded_duration"],
                           chunk["end"] - chunk["start"], final=chunk["index"] == len(chunks) - 1)
            return saved

        for chunk in chunks:
            index = chunk["index"]
            path = receipt_path(index)
            if path.exists():
                envelope = read_json(path, MAX_RECEIPT_BYTES + 16384)
                if (state["chunks"][index].get("status") == "completed"
                        and state["chunks"][index].get("receipt_sha256") != digest(envelope)):
                    raise ClusterJobError("CHUNK_CHECKPOINT_DIGEST_MISMATCH")
                saved = verify_envelope(envelope, chunk)
                prior = state["chunks"][index]
                if prior.get("status") == "inflight":
                    if saved["audio_sha256"] != prior.get("audio_sha256"):
                        raise ClusterJobError("CHUNK_UPLOAD_DIGEST_MISMATCH")
                elif prior.get("status") != "completed":
                    raise ClusterJobError("UNEXPECTED_CHUNK_RECEIPT")
                completed[index] = saved
                receipt_bytes += len(encoded(envelope))
                state["chunks"][index] = {"status": "completed", "receipt_sha256": digest(envelope)}
            elif state["chunks"][index].get("status") == "completed":
                raise ClusterJobError("CHUNK_RECEIPT_MISSING")
            elif state["chunks"][index].get("status") == "inflight":
                if not retry_uncertain:
                    raise ClusterJobError("UNCERTAIN_CHUNK_REQUIRES_EXPLICIT_RETRY")
                prior = state["chunks"][index]
                state["chunks"][index] = {"status": "pending", "uncertain_audio_sha256": prior["audio_sha256"],
                                          "explicit_retries": prior.get("explicit_retries", 0) + 1}
        if receipt_bytes > MAX_JOB_RECEIPT_BYTES:
            raise ClusterJobError("JOB_RECEIPT_STORAGE_LIMIT")
        if state.get("status") == "completed":
            final = checked(state["candidate_path"], file=True)
            if final.parent != outbox or file_snapshot(final).get("sha256") != state.get("candidate_sha256"):
                raise ClusterJobError("FINAL_CANDIDATE_CHANGED")
            if not candidate_only and file_snapshot(canonical_path).get("sha256") != state.get("canonical_sha256"):
                raise ClusterJobError("CANONICAL_CHANGED_AFTER_COMPLETION")
            return {"status": "completed", "run_id": state["run_id"], "chunks": len(chunks),
                    "candidate_path": str(final), "canonical_changed": False, "job_dir": str(directory)}
        atomic_json(state_path, state)
        scratch = checked(directory / "scratch", missing=True)
        scratch.mkdir(exist_ok=True)
        mutex, stop, failures = threading.Lock(), threading.Event(), []

        def source_unchanged():
            if file_signature(source) != signature:
                raise ClusterJobError("SOURCE_CHANGED_DURING_JOB")

        def lane_work(lane):
            nonlocal receipt_bytes
            for chunk in chunks:
                index = chunk["index"]
                if chunk["lane_id"] != lane["id"] or index in completed:
                    continue
                if stop.is_set():
                    return
                wav = None
                try:
                    source_unchanged()
                    wav = extractor(source, chunk, scratch)
                    # Only files created inside this job's scratch directory are owned.
                    wav = checked(wav, file=True)
                    if wav.parent != scratch:
                        raise ClusterJobError("CHUNK_TEMP_PATH_REFUSED")
                    body, decoded_duration = wav_bytes(wav, chunk["end"] - chunk["start"], final=index == len(chunks) - 1)
                    wav_hash = hashlib.sha256(body).hexdigest()
                    with mutex:
                        if stop.is_set():
                            return
                        source_unchanged()
                        expected_hash = state["chunks"][index].get("uncertain_audio_sha256")
                        if expected_hash and wav_hash != expected_hash:
                            raise ClusterJobError("UNCERTAIN_CHUNK_AUDIO_CHANGED")
                        retries = state["chunks"][index].get("explicit_retries", 0)
                        state["chunks"][index] = {"status": "inflight", "audio_sha256": wav_hash, "explicit_retries": retries}
                        atomic_json(state_path, state)
                    response = worker(lane, wav, body)
                    receipt = validate_response(response, lane, wav_hash, decoded_duration)
                    check_duration(receipt["parameters"]["details"]["decoded_duration"],
                                   chunk["end"] - chunk["start"], final=index == len(chunks) - 1)
                    source_unchanged()
                    saved = {"index": index, "start": chunk["start"], "end": chunk["end"],
                             "decoded_duration": decoded_duration, "audio_sha256": wav_hash, "receipt": receipt}
                    envelope = {"version": VERSION, "plan_sha256": state["plan_sha256"], "lane_id": lane["id"],
                                "chunk": saved, "chunk_sha256": digest(saved)}
                    with mutex:
                        size = len(encoded(envelope))
                        if receipt_bytes + size > MAX_JOB_RECEIPT_BYTES:
                            raise ClusterJobError("JOB_RECEIPT_STORAGE_LIMIT")
                        immutable_json(receipt_path(index), envelope)
                        receipt_bytes += size
                        completed[index] = saved
                        state["chunks"][index] = {"status": "completed", "receipt_sha256": digest(envelope)}
                        atomic_json(state_path, state)
                except Exception as error:
                    with mutex:
                        stop.set()
                        failures.append(getattr(error, "code", "CHUNK_PROCESSING_FAILED"))
                finally:
                    if wav is not None and Path(wav).parent == scratch:
                        Path(wav).unlink(missing_ok=True)

        state["status"] = "running"
        state.pop("error", None)
        atomic_json(state_path, state)
        with ThreadPoolExecutor(max_workers=len(lanes)) as executor:
            list(executor.map(lane_work, lanes))
        if failures or len(completed) != len(chunks):
            state.update(status="interrupted", error=failures[0] if failures else "CHUNKS_INCOMPLETE")
            atomic_json(state_path, state)
            raise ClusterJobError(state["error"])
        try:
            source_unchanged()
            if hash_audio(source, expected_signature=signature) != audio_hash:
                raise ClusterJobError("SOURCE_CHANGED_DURING_JOB")
            if prepare is None:
                from cluster_candidate_receipts import prepare_cluster_candidate
                prepare = prepare_cluster_candidate
            prepared = prepare(work_id=wid, audio_sha256=audio_hash, duration=plan["duration"],
                               chunks=[completed[i] for i in range(len(chunks))], run_id=state["run_id"],
                               coordinator={"plan_sha256": state["plan_sha256"],
                                            "processing_code_sha256": digest(plan["source_versions"]),
                                            "lanes": [{key: lane[key] for key in ("id", "kind", "model_id")} for lane in lanes],
                                            "chunk_lane_ids": [chunk["lane_id"] for chunk in chunks]})
            if spool is None:
                from ai_evidence_receipts import spool_evidence_candidate
                spool = spool_evidence_candidate
            final = spool(prepared["payload"], outbox=outbox, raw_output=prepared["raw_output"])
            state.update(status="spooled", candidate_path=str(final), candidate_sha256=file_snapshot(final)["sha256"])
            atomic_json(state_path, state)
            canonical_changed = False
            if not candidate_only:
                from fw_transcribe import write_srt_atomic, _write_srt_stream
                destination = checked(canonical_path, missing=True, file=True)
                destination.parent.mkdir(parents=True, exist_ok=True)
                rendered = io.StringIO()
                _write_srt_stream(prepared["cues"], rendered)
                expected_hash = hashlib.sha256(rendered.getvalue().replace("\n", os.linesep).encode("utf-8")).hexdigest()
                target_lock = canonical_lock_path(destination)
                with file_lock(target_lock):
                    current = file_snapshot(destination)
                    if state.get("publication_intent") == expected_hash and current.get("sha256") == expected_hash:
                        pass  # Previous atomic publication succeeded before its checkpoint.
                    elif current != plan["canonical_baseline"]:
                        raise ClusterJobError("CANONICAL_PUBLICATION_CONFLICT")
                    else:
                        state["publication_intent"] = expected_hash
                        atomic_json(state_path, state)
                        write_srt_atomic(prepared["cues"], str(destination))
                        canonical_changed = True
                    observed = file_snapshot(destination)
                    if observed.get("sha256") != expected_hash:
                        raise ClusterJobError("CANONICAL_READBACK_MISMATCH")
                    state["canonical_sha256"] = expected_hash
            state["status"] = "completed"
            atomic_json(state_path, state)
            return {"status": "completed", "run_id": state["run_id"], "chunks": len(chunks),
                    "candidate_path": str(final), "canonical_changed": canonical_changed, "job_dir": str(directory)}
        except Exception as error:
            state.update(status="interrupted", error=getattr(error, "code", "FINALIZATION_FAILED"))
            atomic_json(state_path, state)
            raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--local-decode", required=True)
    parser.add_argument("--local-result", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    atomic_json(checked(args.local_result, missing=True, file=True), decode_local(read_json(args.local_decode)))


if __name__ == "__main__":
    main()
