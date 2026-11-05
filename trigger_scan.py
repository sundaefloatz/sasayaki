#!/usr/bin/env python3
"""
trigger_scan.py -- zero-shot ASMR trigger detection (binaural-ML container, S2 / checklist E).

Tags TIME-RANGES per trigger class (ear cleaning, mouth sounds, whispering, tapping, ...) using
CLAP (laion/clap-htsat-unfused via transformers -- already installed, no new heavy deps). Audio is
decoded by ffmpeg as a STREAM (f32le mono 48k on stdout), keeping decode/window memory bounded.
Result storage grows with detected ranges. 10s windows, 5s hop, batched on the GPU; windows quieter than the RMS gate are skipped
(silence dominates sleep ASMR -- scoring it wastes GPU and invites false positives).

Per work it writes  <derived>/<creator>/<stem>/triggers.json   (paths.art -- the mirror-first rule):
  { version, model, ranges:[{c,t0,t1,p}], profile:{class: seconds}, scanned, durSec }
Ranges = adjacent same-class windows merged; profile = seconds per class (the work's trigger DNA,
for cards/radar/discover). Contrast classes (talking, music) are scored but never emitted -- they
exist so real speech/BGM doesn't get shoehorned into the nearest trigger.

  python trigger_scan.py --id "Creator\\...\\file.mp3"     # one work (root-relative id, either slash)
  python trigger_scan.py --creator "Creator23 クリエイター23" --limit 5
  python trigger_scan.py --all --limit 50                # resumable: skips works with triggers.json
  python trigger_scan.py --id "Creator/file.mp3" --candidate-outbox /private/outbox --candidate-only

Candidate capture is opt-in and uses cached local model files only. A complete decode can
have no detections; coverage records distinguish scored windows from RMS-gated skips.
The compatibility field "p" is an uncalibrated relative class score, not confidence.
"""
import os, sys, json, time, argparse, subprocess, hashlib, math
from importlib import metadata
from uuid import uuid4
import numpy as np
import paths

SR = 48000
WIN_S, HOP_S = 10, 5
RMS_GATE_DB = -62.0          # skip windows quieter than this (near-silence)
PROB_KEEP = 0.45             # relative softmax class-score threshold, NOT calibrated confidence
MODEL_ID = "laion/clap-htsat-unfused"

# Trigger classes -> prompt sets (mean text embedding per class). Contrast classes soak up
# ordinary speech/music so triggers only fire on trigger-like audio; they are never emitted.
CLASSES = {
    "ear-cleaning": ["ear cleaning sounds, a cotton swab scratching inside an ear",
                     "ear pick scraping and brushing sounds close to a microphone"],
    "mouth-sounds": ["wet mouth sounds and licking recorded very close to a microphone",
                     "tongue licking and kissing sounds in the ear"],
    "whispering":   ["a woman whispering very softly into a microphone",
                     "unintelligible soft whispering close to the ear"],
    "breathing":    ["slow soft breathing close to the microphone",
                     "gentle sleeping breath sounds"],
    "tapping":      ["fingernails tapping slowly on a hard surface",
                     "light rhythmic tapping and scratching on wood"],
    "massage":      ["hands rubbing skin and fabric, slow massage friction sounds"],
    "liquid":       ["water sounds, liquid sloshing and dripping gently"],
    "heartbeat":    ["a slow steady heartbeat thumping softly"],
    "_talking":     ["a woman talking normally at conversational volume"],   # contrast
    "_music":       ["background music playing"],                            # contrast
}
AUDIO_EXT = (".mp3", ".m4a", ".wav", ".flac", ".opus", ".ogg", ".aac", ".mp4", ".mkv", ".webm")


def _feat(out):
    # transformers 4.x returns a tensor; 5.x returns a ModelOutput -- take the embedding either way
    import torch
    if torch.is_tensor(out):
        return out
    for k in ("text_embeds", "audio_embeds", "pooler_output"):
        v = getattr(out, k, None)
        if v is not None:
            return v
    return out[0]


def load_model(device, *, local_files_only=False):
    import torch
    from transformers import ClapModel, ClapProcessor
    model = ClapModel.from_pretrained(MODEL_ID, local_files_only=local_files_only).to(device).eval()
    proc = ClapProcessor.from_pretrained(MODEL_ID, local_files_only=local_files_only)
    names, prompts, spans = [], [], []
    for c, ps in CLASSES.items():
        names.append(c); spans.append((len(prompts), len(prompts) + len(ps))); prompts.extend(ps)
    with torch.no_grad():
        t = proc(text=prompts, return_tensors="pt", padding=True)
        emb = _feat(model.get_text_features(**{k: v.to(device) for k, v in t.items()}))
        emb = emb / emb.norm(dim=-1, keepdim=True)
        cls_emb = torch.stack([emb[a:b].mean(0) for a, b in spans])
        cls_emb = cls_emb / cls_emb.norm(dim=-1, keepdim=True)
    return model, proc, names, cls_emb


def windows(audio_path, coverage=None):
    """Yield (t0, float32[WIN_S*SR]) windows from a streaming ffmpeg decode -- constant memory.

    2026-07-12 incident: an overnight --all run silently wrote "successful" triggers.json (durSec:0,
    ranges:[]) for 27 works after a transient stall (ffmpeg producing zero bytes -- root cause
    unconfirmed, e.g. a momentary resource hiccup; the SAME files decode fine on a fresh re-run).
    Because main() only treats a raised exception as failure, a zero-byte decode looked identical to
    "processed, no triggers" and a resume would skip these forever. Fix: treat zero decoded bytes as
    a hard failure so it surfaces as a normal "!" error line and gets retried on the next --all pass.
    """
    cmd = ["ffmpeg", "-v", "error", "-i", audio_path, "-f", "f32le", "-ac", "1", "-ar", str(SR), "-"]
    coverage = coverage if coverage is not None else {}
    coverage.update(decoded_complete=False, decoded_samples=0, decoded_duration_ms=0)
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    win, hop = WIN_S * SR, HOP_S * SR
    buf = np.zeros(0, dtype=np.float32); t0 = 0; total = 0; pending_bytes = b""
    try:
        while True:
            chunk = p.stdout.read(hop * 4)
            if chunk:
                total += len(chunk)
                pending_bytes += chunk
                aligned = len(pending_bytes) // 4 * 4
                if aligned:
                    buf = np.concatenate([buf, np.frombuffer(pending_bytes[:aligned], dtype=np.float32)])
                    coverage["decoded_samples"] += aligned // 4
                    pending_bytes = pending_bytes[aligned:]
            while len(buf) >= win:
                yield t0 / SR, buf[:win]
                buf = buf[hop:]; t0 += hop
            if not chunk:
                if pending_bytes:
                    raise RuntimeError("ffmpeg returned a truncated float32 sample")
                if len(buf):                               # include short tails; score only real samples for RMS
                    yield t0 / SR, np.pad(buf, (0, win - len(buf)))
                break
        rc = p.wait(timeout=10)
        if rc != 0:
            raise RuntimeError(f"ffmpeg decode failed (rc={rc}); partial output is not complete coverage")
        if total == 0:
            raise RuntimeError("ffmpeg decoded 0 bytes; not a successful silent scan")
        coverage["decoded_duration_ms"] = round(coverage["decoded_samples"] * 1000 / SR)
        coverage["decoded_complete"] = True
    finally:
        p.stdout.close()
        if p.poll() is None:
            p.kill()
            p.wait(timeout=10)


def score_windows(wbuf, model, proc, cls_emb, device):
    """Relative scores across this prompt set; these are not event probabilities."""
    import torch
    with torch.no_grad():
        a = proc(audio=wbuf, sampling_rate=SR, return_tensors="pt", padding=True)
        e = _feat(model.get_audio_features(**{k: v.to(device) for k, v in a.items()}))
        e = e / e.norm(dim=-1, keepdim=True)
        return (e @ cls_emb.T * 33.0).softmax(-1).cpu().numpy()


def scan_one(audio_path, model, proc, names, cls_emb, device, batch=16):
    if not isinstance(batch, int) or isinstance(batch, bool) or not 1 <= batch <= 256:
        raise ValueError("batch must be between 1 and 256")
    ranges = []; wbuf = []; tbuf = []
    decoded = {}
    total_windows = scored_windows = skipped_windows = 0

    def flush():
        nonlocal scored_windows
        if not wbuf:
            return
        scores = score_windows(wbuf, model, proc, cls_emb, device)
        if len(scores) != len(tbuf):
            raise RuntimeError("CLAP did not score every submitted window")
        for t, row in zip(tbuf, scores):
            if len(row) != len(names) or not all(math.isfinite(float(v)) for v in row):
                raise RuntimeError("CLAP returned invalid class scores")
            i = max(range(len(row)), key=lambda j: row[j])
            score, label = float(row[i]), names[i]
            if score >= PROB_KEEP and not label.startswith("_"):
                # Windows arrive in order. Merge while streaming instead of retaining a hit per window.
                if ranges and ranges[-1]["c"] == label and t - ranges[-1]["t1"] <= HOP_S:
                    ranges[-1]["t1"] = t + WIN_S
                    ranges[-1]["p"] = max(ranges[-1]["p"], round(score, 3))
                else:
                    ranges.append({"c": label, "t0": t, "t1": t + WIN_S, "p": round(score, 3)})
        scored_windows += len(wbuf)
        wbuf.clear(); tbuf.clear()

    for t0, w in windows(audio_path, decoded):
        total_windows += 1
        real_samples = min(len(w), decoded["decoded_samples"] - round(t0 * SR))
        rms = float(np.sqrt((w[:real_samples] ** 2).mean()) + 1e-12)
        if not math.isfinite(rms):
            raise RuntimeError("Decoded audio contains non-finite sample values")
        if 20 * np.log10(rms) < RMS_GATE_DB:
            skipped_windows += 1
            continue
        wbuf.append(w); tbuf.append(t0)
        if len(wbuf) >= batch:
            flush()
    flush()

    # Clamp zero-padded final windows to decoded samples, not an invented full window.
    duration_ms = decoded["decoded_duration_ms"]
    for r in ranges:
        r["t0"] = round(r["t0"] * 1000) / 1000
        r["t1"] = min(round(r["t1"] * 1000), duration_ms) / 1000
    ranges = [r for r in ranges if r["t1"] > r["t0"]]
    profile = {}
    for r in ranges:
        profile[r["c"]] = round(profile.get(r["c"], 0) + (r["t1"] - r["t0"]), 1)
    coverage = {"decoded_complete": decoded["decoded_complete"], "decoded_duration_ms": duration_ms,
                "windows_total": total_windows, "windows_scored": scored_windows,
                "windows_skipped": skipped_windows,
                "outcome": "detections" if ranges else "no_detections"}
    return {"version": 2, "model": MODEL_ID, "durSec": duration_ms / 1000,
            "decoded_samples": decoded["decoded_samples"], "coverage": coverage,
            "score_semantics": "uncalibrated_relative_class_softmax; p is not event confidence",
            "ranges": ranges, "profile": profile, "scanned": time.strftime("%Y-%m-%d %H:%M")}


def candidate_payload(result, *, work_id, audio_sha256, model, device):
    versions = {}
    for package in ("torch", "transformers"):
        try:
            versions[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            versions[package] = "unknown"
    prompts = {"classes": [{"name": name, "prompts": prompts} for name, prompts in CLASSES.items()],
               "aggregation": "mean_normalized_prompt_embeddings", "logit_scale": 33.0}
    prompt_hash = hashlib.sha256(json.dumps(prompts, ensure_ascii=False, sort_keys=True,
                                          separators=(",", ":")).encode("utf-8")).hexdigest()
    revision = getattr(getattr(model, "config", None), "_commit_hash", None) or "unknown"
    cues = [{"cue_id": str(i), "start_ms": round(r["t0"] * 1000), "end_ms": round(r["t1"] * 1000),
             "text": f"{r['c']} (relative class score {r['p']:.3f}; uncalibrated)"}
            for i, r in enumerate(result["ranges"], 1)]
    return {"run_id": uuid4().hex, "work_id": work_id, "role": "sound_cues",
            "engine": {"model_id": MODEL_ID, "runtime": "transformers-clap", "revision": str(revision)},
            "parameters": {"operation": "acoustic_scan", "device": str(getattr(model, "device", None) or "unknown"),
                           "configured_device": str(device), "runtime_versions": versions,
                           "sample_rate_hz": SR, "window_seconds": WIN_S, "hop_seconds": HOP_S,
                           "rms_gate_db": RMS_GATE_DB, "relative_score_threshold": PROB_KEEP,
                           "score_aggregation": "max_window_relative_class_score", "merge_gap_seconds": HOP_S,
                           "logit_scale": 33.0, "score_semantics": result["score_semantics"],
                           "decoded_samples": result["decoded_samples"]},
            "prompt_sha256": prompt_hash, "inputs": [{"kind": "audio", "sha256": audio_sha256}],
            "evidence_kind": "acoustic_detection", "language": "und", "status": "completed",
            "coverage": result["coverage"], "output": {"cues": cues, "text": ""}}


def write_json_atomic(value, path):
    """A failed candidate publication must not leave a resumable-job completion marker."""
    directory = os.path.dirname(os.path.abspath(path))
    temporary = os.path.join(directory, ".triggers-" + uuid4().hex + ".tmp")
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(value, output, ensure_ascii=False, allow_nan=False)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--id", help="one work: ROOT-relative audio path (either slash style)")
    ap.add_argument("--creator", help="scan one creator folder")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--force", action="store_true", help="rescan even if triggers.json exists")
    ap.add_argument("--device", default=None)
    ap.add_argument("--candidate-outbox", help="explicit private receipt outbox; collector runs on the authoritative NAS")
    ap.add_argument("--candidate-only", action="store_true", help="record candidates without changing canonical triggers.json")
    a = ap.parse_args()
    if a.candidate_only and not a.candidate_outbox:
        ap.error("--candidate-only requires --candidate-outbox")
    candidate_api = evidence_api = None
    if a.candidate_outbox:
        import ai_candidate_receipts as candidate_api
        import ai_evidence_receipts as evidence_api
        candidate_api.checked_path(a.candidate_outbox, missing=True)

    import torch
    device = a.device or ("cuda" if torch.cuda.is_available() else "cpu")
    targets = []
    if a.id:
        targets = [os.path.join(paths.ROOT, a.id.replace("\\", os.sep).replace("/", os.sep))]
    elif a.creator or a.all:
        for f in paths.iter_works():
            if f.lower().endswith(AUDIO_EXT) and (a.all or paths.creator_of(f) == a.creator):
                targets.append(f)
    else:
        ap.print_help(); return
    todo = []
    for f in targets:
        out = paths.art(f, "triggers.json")
        if a.candidate_only or a.force or not os.path.exists(out):
            todo.append(f)
        if a.limit and len(todo) >= a.limit:
            break
    print(f"{len(todo)} works to scan (device={device})", flush=True)
    if not todo:
        return
    model, proc, names, cls_emb = load_model(device, local_files_only=bool(candidate_api))
    failures = 0
    for i, f in enumerate(todo, 1):
        t0 = time.time()
        try:
            signature = candidate_api.file_signature(f) if candidate_api else None
            work_id = candidate_api.catalog_work_id(f, paths.ROOT) if candidate_api else None
            res = scan_one(f, model, proc, names, cls_emb, device)
            if candidate_api:
                payload = candidate_payload(res, work_id=work_id,
                    audio_sha256=candidate_api.hash_audio(f, expected_signature=signature), model=model, device=device)
                evidence_api.spool_evidence_candidate(payload, outbox=a.candidate_outbox, raw_output=res)
                print("    candidate_status=spooled", flush=True)
            if not a.candidate_only:
                out = paths.art(f, "triggers.json", make=True)
                if candidate_api:
                    write_json_atomic(res, out)
                else:
                    with open(out, "w", encoding="utf-8") as output:
                        json.dump(res, output, ensure_ascii=False)
        except Exception as e:
            failures += 1
            print(f"  [{i}/{len(todo)}] ! {paths.work_key(f)}: {e!r}", flush=True)
            continue
        top = sorted(res["profile"].items(), key=lambda kv: -kv[1])[:3]
        print(f"  [{i}/{len(todo)}] {paths.work_key(f)[:60]:60} {len(res['ranges'])} ranges "
              f"{dict(top)} ({time.time()-t0:.0f}s)", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
