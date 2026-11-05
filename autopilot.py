#!/usr/bin/env python3
"""
autopilot.py -- the "link a folder, it does everything" brain.

Scans the library (mirror-aware via paths.py), auto-detects each creator's LANGUAGE,
works out what's MISSING (transcribe / translate), and either reports the plan
(default, GPU-free) or executes it (--run).

  python autopilot.py                           # plan only -- prints the table, writes plan JSON
  python autopilot.py --run                     # dispatch: translate queue now, transcribe queue now or park
  python autopilot.py --run --only "Creator29 クリエイター29"  # limit to one creator (good for smoke test)
  python autopilot.py --run --dry-run           # show what would run, no writes
"""
import os, re, json, glob, argparse, subprocess, sys, time, urllib.request, hashlib

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
from paths import ROOT, DATA, iter_works, find_sub, art, creator_of

SKIP = {"DLsite"}
QUEUE  = os.path.join(DATA, "_queue", "transcribe.jsonl")
ROSTER = os.path.join(SUB, "_jobs", "discovered.json")


# ----------------------------- language detection ----------------------------

def detect_lang(cdir):
    """Sample .txt / .ja.srt files in a creator dir to pick ja vs zh. ja.srt is resolved
    mirror-first via find_sub() (audio-first discovery via iter_works()) instead of a raw
    glob(cdir/**/*.ja.srt), which goes blind once a work's subs move to the app-data mirror."""
    candidates = glob.glob(os.path.join(cdir, "*.txt"))
    if len(candidates) < 6:
        for audio in iter_works(cdir):
            p = find_sub(audio, "ja.srt")
            if p:
                candidates.append(p)
            if len(candidates) >= 6:
                break
    for p in candidates[:6]:
        if ".subbed." in os.path.basename(p):
            continue
        try:
            t = open(p, encoding="utf-8", errors="ignore").read(4000)
        except Exception:
            continue
        kana = sum(1 for c in t if "぀" <= c <= "ヿ")
        han  = sum(1 for c in t if "一" <= c <= "鿿")
        if kana >= 5:
            return "ja"
        if han >= 20 and kana < 3:
            return "zh"
    return "ja"


# ----------------------------- library scan ----------------------------------

def scan_library(root=None, creator_filter=None):
    """Audio-first scan using iter_works() + find_sub() — fully mirror-aware.

    Returns {creator: {"lang", "need_transcribe": [audio_path, ...],
                                "need_translate":  [audio_path, ...]}}
    """
    by_creator = {}
    for audio in iter_works(root):
        c = creator_of(audio)
        if c in SKIP:
            continue
        if creator_filter and creator_filter.lower() not in c.lower():
            continue  # substring match: --only "Creator23" should hit folder "Creator23 クリエイター23"
        if c not in by_creator:
            cdir = os.path.join(root or ROOT, c)
            by_creator[c] = {
                "lang": detect_lang(cdir),
                "need_transcribe": [],
                "need_translate":  [],
            }
        has_ja = find_sub(audio, "ja.srt") is not None
        has_en = find_sub(audio, "en.srt") is not None
        if not has_ja:
            by_creator[c]["need_transcribe"].append(audio)
        elif not has_en:
            by_creator[c]["need_translate"].append(audio)
    return by_creator


# ----------------------------- ASR worker helpers ----------------------------

def _lan_first(url):
    return 0 if re.search(r"192\.168\.|^10\.|^172\.(1[6-9]|2\d|3[01])\.", url or "") else 1


def live_asr_workers():
    """Return list of live ASR worker base-URLs from the roster, LAN-preferred."""
    try:
        data = json.load(open(ROSTER, encoding="utf-8"))
    except Exception:
        return []
    candidates = sorted(
        (w["asr"] for w in data.values() if w.get("asr")),
        key=_lan_first,
    )
    live = []
    for url in candidates:
        try:
            with urllib.request.urlopen(url.rstrip("/") + "/health", timeout=3) as r:
                if json.loads(r.read()).get("ok"):
                    live.append(url)
        except Exception:
            pass
    return live


def _fmt_ts(s):
    h, r = divmod(s, 3600)
    m, r = divmod(r, 60)
    ms = int((r % 1) * 1000)
    return f"{int(h):02d}:{int(m):02d}:{int(r):02d},{ms:03d}"


def _srt_of(cues):
    out, i = [], 1
    for c in sorted(cues, key=lambda x: x["start"]):
        t = (c.get("text") or "").strip()
        if not t:
            continue
        out.append(f"{i}\n{_fmt_ts(c['start'])} --> {_fmt_ts(c['end'])}\n{t}\n")
        i += 1
    return "\n".join(out)


def _transcribe_remote(url, audio_path, *, candidate_outbox=None, catalog_root=None,
                       timeout=3600, heartbeat=True, max_audio_bytes=None):
    import threading
    from urllib.parse import quote

    if type(timeout) is not int or not 1 <= timeout <= 3600 or type(heartbeat) is not bool:
        raise ValueError("INVALID_TRANSCRIPTION_OPTIONS")
    if max_audio_bytes is not None and (type(max_audio_bytes) is not int or max_audio_bytes < 1):
        raise ValueError("INVALID_TRANSCRIPTION_OPTIONS")
    if candidate_outbox:
        from ai_candidate_receipts import catalog_work_id, spool_remote_asr_response
        from local_asr_transport import transcription_url, _NoRedirect
        if not catalog_root:
            raise ValueError("Candidate recording requires catalog_root.")
        transcription_url(url)  # Validate before reading the source or starting a heartbeat.
        wid = catalog_work_id(audio_path, catalog_root)
    size_bytes = os.path.getsize(audio_path)
    if max_audio_bytes is not None and size_bytes > max_audio_bytes:
        raise ValueError("TRANSCRIPTION_SOURCE_TOO_LARGE")
    size_mb = size_bytes / 1024 / 1024
    t0 = time.time()
    print(f"    [{size_mb:.0f} MB] sending...", end=" ", flush=True)
    with open(audio_path, "rb") as audio_file:
        body = audio_file.read() if max_audio_bytes is None else audio_file.read(max_audio_bytes + 1)
    if max_audio_bytes is not None and len(body) > max_audio_bytes:
        raise ValueError("TRANSCRIPTION_SOURCE_TOO_LARGE")
    t_sent = time.time()
    print(f"sent ({t_sent - t0:.0f}s)  transcribing", end="", flush=True)

    # Heartbeat: print a dot every 30s so the log shows the worker is alive
    _stop = threading.Event()
    def _beat():
        open_health = (urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect()).open
                       if candidate_outbox else urllib.request.urlopen)
        while not _stop.wait(30):
            try:
                with open_health(url.rstrip("/") + "/health", timeout=3) as r:
                    raw = r.read(65537)
                    if len(raw) > 65536:
                        raise ValueError("HEALTH_RESPONSE_TOO_LARGE")
                    h = json.loads(raw)
                    served = h.get("served", "?")
                    print(f" .({served}served)", end="", flush=True)
            except Exception:
                print(" .", end="", flush=True)
    if heartbeat:
        threading.Thread(target=_beat, daemon=True).start()

    headers = {"X-Lang": "ja", "X-Task": "transcribe",
               "X-Name": quote(os.path.basename(audio_path)),
               "Content-Type": "application/octet-stream"}
    if candidate_outbox:
        headers["X-Candidate-Receipt"] = "1"
    req = urllib.request.Request(
        url.rstrip("/") + "/transcribe", data=body, method="POST",
        headers=headers)
    try:
        if candidate_outbox:
            from local_asr_transport import post_transcription
            result = post_transcription(url, data=body, headers=headers, timeout=timeout)
        else:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                result = json.loads(r.read())
        cues = result.get("cues", [])
        if candidate_outbox:
            spool_remote_asr_response(result, audio_sha256=hashlib.sha256(body).hexdigest(),
                                      work_id=wid, outbox=candidate_outbox)
    finally:
        _stop.set()
    t_total = time.time() - t0
    print(f"  → {len(cues)} cues  total {t_total:.0f}s", flush=True)
    return cues


def _queue_transcribe(audio_path, *, candidate_outbox=None, catalog_root=None):
    os.makedirs(os.path.dirname(QUEUE), exist_ok=True)
    with open(QUEUE, "a", encoding="utf-8") as f:
        queued = {"audio": audio_path, "out": art(audio_path, "ja.srt"),
                  "queued": int(time.time())}
        if candidate_outbox:
            queued.update(candidate_outbox=candidate_outbox, catalog_root=catalog_root)
        f.write(json.dumps(queued) + "\n")


MODEL_PATH = next(
    (p for p in [os.path.join(SUB, "models", "anime-whisper-ft-ct2"),
                 os.path.join(SUB, "models", "anime-whisper-ct2")]
     if os.path.isdir(p)),
    None,
)

_LOCAL_MODEL = {}  # lazy-loaded: {"model": WhisperModel instance}


def _load_local_model():
    if "model" not in _LOCAL_MODEL:
        from faster_whisper import WhisperModel
        print(f"  [local] loading {os.path.basename(MODEL_PATH)} on cuda ...", flush=True)
        try:
            _LOCAL_MODEL["model"] = WhisperModel(MODEL_PATH, device="cuda",
                                                  compute_type="int8_float16")
            _LOCAL_MODEL.update(device="cuda", compute_type="int8_float16")
        except Exception as e:
            print(f"  [local] CUDA failed ({e!r}); cpu/int8", flush=True)
            _LOCAL_MODEL["model"] = WhisperModel(MODEL_PATH, device="cpu",
                                                  compute_type="int8")
            _LOCAL_MODEL.update(device="cpu", compute_type="int8")
    return _LOCAL_MODEL["model"]


def _transcribe_local(audio_path, *, candidate_outbox=None, catalog_root=None):
    import fw_transcribe as _fw
    if candidate_outbox:
        from ai_candidate_receipts import (catalog_work_id, file_signature, hash_audio,
                                            build_asr_receipt, spool_asr_receipt)
        if not catalog_root:
            raise ValueError("Candidate recording requires catalog_root.")
        wid = catalog_work_id(audio_path, catalog_root)
        signature = file_signature(audio_path)
    model = _load_local_model()
    details = {} if candidate_outbox else None
    kwargs = {"details": details} if candidate_outbox else {}
    cues = _fw.run_task(model, audio_path, "transcribe", "ja", use_vad=False, **kwargs)
    if candidate_outbox:
        actual_device, actual_compute = _fw.resolved_execution(model)
        details.update(configured_device=_LOCAL_MODEL["device"],
                       configured_compute_type=_LOCAL_MODEL["compute_type"])
        receipt = build_asr_receipt(
            cues, audio_sha256=hash_audio(audio_path, expected_signature=signature),
            model_id=os.path.basename(MODEL_PATH),
            device=actual_device, compute_type=actual_compute,
            details=details, language=details.get("detected_language") or "ja")
        spool_asr_receipt(receipt, work_id=wid, outbox=candidate_outbox)
    return cues


# ----------------------------- run helpers -----------------------------------

def run_transcribe(audios, workers, *, candidate_outbox=None, catalog_root=None):
    """Transcribe audio files.  Priority: local GPU (fast, no network) > HTTP workers > queue."""
    if not audios:
        return
    candidate_options = ({"candidate_outbox": candidate_outbox, "catalog_root": catalog_root}
                         if candidate_outbox else {})
    if MODEL_PATH:
        import fw_transcribe as _fw
        print(f"  [transcribe] local GPU — {len(audios)} file(s)  model={os.path.basename(MODEL_PATH)}",
              flush=True)
        for i, audio in enumerate(audios, 1):
            out = art(audio, "ja.srt", make=True)
            try:
                t0 = time.time()
                cues = _transcribe_local(audio, **candidate_options)
                (_fw.write_srt_atomic if candidate_outbox else _fw.write_srt)(cues, out)
                print(f"  [{i}/{len(audios)}] {os.path.basename(audio)[:55]:55}  "
                      f"{len(cues):4} cues  {time.time()-t0:.0f}s", flush=True)
            except Exception as e:
                print(f"  [{i}/{len(audios)}] FAILED ({e!r}): {os.path.basename(audio)}", flush=True)
                _queue_transcribe(audio, **candidate_options)
    elif workers:
        url = workers[0]
        print(f"  [transcribe] HTTP worker {url} — {len(audios)} file(s)", flush=True)
        for i, audio in enumerate(audios, 1):
            out = art(audio, "ja.srt", make=True)
            print(f"  [{i}/{len(audios)}] {os.path.basename(audio)[:55]}", flush=True)
            try:
                cues = _transcribe_remote(url, audio, **candidate_options)
                if candidate_outbox:
                    from fw_transcribe import write_srt_atomic
                    write_srt_atomic(cues, out)
                else:
                    with open(out, "w", encoding="utf-8") as subtitle_file:
                        subtitle_file.write(_srt_of(cues))
            except Exception as e:
                print(f"    FAILED ({e!r}); queued", flush=True)
                _queue_transcribe(audio, **candidate_options)
    else:
        print(f"  [transcribe] no GPU available — queuing {len(audios)} job(s) -> {QUEUE}",
              flush=True)
        for audio in audios:
            _queue_transcribe(audio, **candidate_options)


def run_translate(audios):
    if not audios:
        return
    print(f"  [translate] {len(audios)} file(s)", flush=True)
    for audio in audios:
        ja = find_sub(audio, "ja.srt")
        if not ja:
            print(f"    skip (no ja.srt): {os.path.basename(audio)}", flush=True)
            continue
        cmd = [sys.executable, os.path.join(SUB, "translate_subs.py"), "--path", ja]
        print(f"    {os.path.basename(audio)}", flush=True)
        subprocess.run(cmd, check=False)


# ----------------------------- main ------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=ROOT)
    ap.add_argument("--run", action="store_true",
                    help="execute: translate now, transcribe via worker or queue")
    ap.add_argument("--only", default="", help="limit to one creator (e.g. 'Creator29 クリエイター29')")
    ap.add_argument("--dry-run", action="store_true",
                    help="with --run: show what would dispatch, no writes")
    ap.add_argument("--asr-url", default="",
                    help="force HTTP dispatch to this ASR worker URL (skips local GPU)")
    ap.add_argument("--exclude", default="",
                    help="skip this creator (exact folder name)")
    ap.add_argument("--candidate-outbox", help="also save immutable ASR review receipts; import them on the NAS")
    a = ap.parse_args()

    by_creator = scan_library(a.root, a.only or None)
    if a.exclude:
        by_creator = {c: v for c, v in by_creator.items() if c != a.exclude}
    creators   = sorted(by_creator)
    tot        = {"transcribe": 0, "translate": 0}

    print(f"{'creator':36} {'lang':4} {'→transcribe':>12} {'→translate':>11}")
    print("-" * 70)
    for c in creators:
        s  = by_creator[c]
        nt = len(s["need_transcribe"])
        nl = len(s["need_translate"])
        tot["transcribe"] += nt
        tot["translate"]  += nl
        flag = "  ⚠ZH" if s["lang"] == "zh" else ""
        print(f"{c[:36]:36} {s['lang']:4} {nt:12} {nl:11}{flag}")
    print("-" * 70)
    print(f"TOTAL:  transcribe {tot['transcribe']}  ·  translate {tot['translate']}")

    plan_out = os.path.join(DATA, "autopilot_plan.json")
    os.makedirs(os.path.dirname(plan_out), exist_ok=True)
    json.dump(
        {"plan": {c: {"lang": v["lang"],
                      "need_transcribe": [os.path.basename(x) for x in v["need_transcribe"]],
                      "need_translate":  [os.path.basename(x) for x in v["need_translate"]]}
                  for c, v in by_creator.items()},
         "totals": tot},
        open(plan_out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\nplan -> {plan_out}")

    if not a.run:
        return

    if a.dry_run:
        print("\n[dry-run] would dispatch:")
        workers = live_asr_workers()
        print(f"  ASR workers: {workers or ['none → would queue']}")
        for c, s in by_creator.items():
            for audio in s["need_transcribe"]:
                print(f"  transcribe  {c} / {os.path.basename(audio)}")
            for audio in s["need_translate"]:
                print(f"  translate   {c} / {os.path.basename(audio)}")
        return

    all_transcribe = [p for s in by_creator.values() for p in s["need_transcribe"]]
    all_translate  = [p for s in by_creator.values() for p in s["need_translate"]]

    if not all_transcribe and not all_translate:
        print("\nNothing to do — library is fully processed.")
        return

    print(f"\n-- run: {len(all_transcribe)} to transcribe  ·  {len(all_translate)} to translate")
    forced_workers = [a.asr_url] if a.asr_url else None
    workers = forced_workers or live_asr_workers()
    label = f"forced → {a.asr_url}" if a.asr_url else (workers or ["none"])
    print(f"   ASR workers: {label}")

    # --asr-url bypasses local model so we can dedicate a remote GPU without touching the local one
    effective_model = None if a.asr_url else MODEL_PATH
    _orig = globals().get("MODEL_PATH")
    if a.asr_url:
        globals()["MODEL_PATH"] = None  # suppress local GPU for this run
    candidate_options = ({"candidate_outbox": os.path.abspath(a.candidate_outbox),
                          "catalog_root": os.path.abspath(a.root)} if a.candidate_outbox else {})
    run_transcribe(all_transcribe, workers, **candidate_options)
    if a.asr_url:
        globals()["MODEL_PATH"] = _orig
    run_translate(all_translate)
    print("\nautopilot done.")


if __name__ == "__main__":
    main()
