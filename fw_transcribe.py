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
fw_transcribe.py  --  faster-whisper batch transcriber/translator for New-SubtitledVideo.ps1

Reads a JSON config:
{
  "model": "large-v3",
  "device": "cuda",
  "compute_type": "float16",
  "language": "ja",          # source language, "" / null = auto-detect
  "tasks": ["transcribe", "translate"],
  "vad": true,
  "items": [
     { "input": "C:/path/audio.wav",
       "srt_transcribe": "C:/path/audio.ja.srt",
       "srt_translate":  "C:/path/audio.en.srt" }
  ]
}

Loads the model once per batch, runs requested tasks, and writes SRT files.
Optional candidate_outbox + catalog_root config keys enable immutable transcription
receipts before atomic SRT publication. The outbox is local, private, and requires
separate transfer to the authoritative comparison-store collector; no SQLite is
opened here. candidate_endpoint_id, candidate_model_id and candidate_model_revision
can label a known execution identity; absent revisions stay explicitly unknown.
Whisper's audio-translation task does not emit a transcription receipt.
Progress is printed to stderr; the literal line "DONE" is printed to stdout on success.
"""
import sys
import os
import json
import hashlib
import math
import numbers
from importlib import metadata
from uuid import uuid4


def resolved_execution(model):
    """Use the loaded CTranslate2 object's actual settings, never guess from 'auto'."""
    loaded = getattr(model, "model", None)
    device = getattr(loaded, "device", None)
    compute = getattr(loaded, "compute_type", None)
    return (device if isinstance(device, str) and device else "unknown",
            compute if isinstance(compute, str) and compute else "unknown")


# Fingerprints the cue shaping/cleanup implementation, not private transcript text.
with open(__file__, "rb") as _source_file:
    _POSTPROCESS_SOURCE_SHA256 = hashlib.sha256(_source_file.read()).hexdigest()


def runtime_versions():
    """Read installed package metadata without importing or loading GPU runtimes."""
    versions = {}
    for package in ("faster-whisper", "ctranslate2"):
        try:
            versions[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            versions[package] = "unknown"
    return versions


def _record_decode_details(details, options, info, *, language, use_vad,
                           use_word_ts, hotwords, attempt):
    if details is None:
        return
    probability = getattr(info, "language_probability", None)
    if not isinstance(probability, (int, float)) or not math.isfinite(probability):
        probability = None
    duration = getattr(info, "duration", None)
    if type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0:
        duration = None
    details.clear()
    details.update({
        "requested_vad": bool(use_vad),
        "effective_vad": bool(options.get("vad_filter", False)),
        "vad_fallback": bool(use_vad and not options.get("vad_filter", False)),
        "requested_word_timestamps": bool(use_word_ts),
        "successful_decode_options": {key: value for key, value in options.items()
                                      if key != "hotwords"},
        "source_language": language,
        "detected_language": getattr(info, "language", None),
        "language_probability": probability,
        "hotwords_sha256": hashlib.sha256(hotwords.encode("utf-8")).hexdigest() if hotwords else None,
        "postprocess_source_sha256": _POSTPROCESS_SOURCE_SHA256,
        "runtime_versions": runtime_versions(),
        "successful_attempt": attempt + 1,
        "decode_completed": True,
        "decoded_duration": duration,
    })


def fmt_ts(t, sep=","):
    if t is None or t < 0:
        t = 0.0
    total_ms = int(round(t * 1000))
    h, total_ms = divmod(total_ms, 3600000)
    m, total_ms = divmod(total_ms, 60000)
    s, ms = divmod(total_ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def _is_cjk(ch):
    o = ord(ch)
    return (0x3040 <= o <= 0x30FF) or (0x3400 <= o <= 0x9FFF) or (0xFF00 <= o <= 0xFFEF)


def wrap_text(s, width=24):
    """Hard-wrap spaceless CJK lines so they don't overflow horizontally
    (this ffmpeg's libass lacks ASS_FEATURE_WRAP_UNICODE). Latin text with
    spaces is left alone for libass to wrap normally."""
    s = s.strip()
    cjk = sum(_is_cjk(c) for c in s)
    if cjk < max(8, len(s) * 0.3):
        return s
    return "\n".join(s[i:i + width] for i in range(0, len(s), width))


def write_srt(segments, path):
    with open(path, "w", encoding="utf-8") as f:
        _write_srt_stream(segments, f)


def _write_srt_stream(segments, f):
    i = 1
    for seg in segments:
        text = wrap_text(seg["text"])
        if not text:
            continue
        f.write(f"{i}\n{fmt_ts(seg['start'])} --> {fmt_ts(seg['end'])}\n{text}\n\n")
        i += 1


def write_srt_atomic(segments, path):
    """Publish a complete SRT only; interrupted candidate jobs stay eligible for retry."""
    directory = os.path.dirname(os.path.abspath(path))
    temporary = os.path.join(directory, ".srt-" + uuid4().hex + ".tmp")
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            _write_srt_stream(segments, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)


def write_vtt(segments, path):
    with open(path, "w", encoding="utf-8") as f:
        f.write("WEBVTT\n\n")
        for seg in segments:
            text = wrap_text(seg["text"])
            if not text:
                continue
            f.write(f"{fmt_ts(seg['start'], '.')} --> {fmt_ts(seg['end'], '.')}\n{text}\n\n")


_BREAK_PUNCT = ("。", "！", "？", "!", "?", "．", "♪")


class DecoderTimingError(ValueError):
    word_evidence_fatal = True


def _plain_span(start, end):
    """Return portable JSON/receipt floats, or None for an unusable decoder span."""
    if (isinstance(start, bool) or isinstance(end, bool)
            or not isinstance(start, numbers.Real) or not isinstance(end, numbers.Real)):
        return None
    start, end = float(start), float(end)
    if not math.isfinite(start) or not math.isfinite(end) or not 0 <= start < end:
        return None
    return start, end


def _segment_to_cues(s, use_word_ts, max_chars=42, max_dur=8.0):
    """One segment -> one or more cues. With word timestamps, split long
    segments at sentence boundaries (keeping ASMR's mid-phrase … intact) and
    time each cue from its real first/last word, so cues no longer collapse to
    <1s or pile a whole 30s window of text onto one line."""
    parent_span = _plain_span(getattr(s, "start", None), getattr(s, "end", None))
    if parent_span is None:
        raise DecoderTimingError("INVALID_DECODER_SEGMENT_TIMING")
    words = getattr(s, "words", None) if use_word_ts else None
    if not words:
        return [dict(start=parent_span[0], end=parent_span[1], text=s.text)]
    word_spans = [_plain_span(getattr(word, "start", None), getattr(word, "end", None)) for word in words]
    ordered = all(word_spans[i] is not None and (i == 0 or word_spans[i-1][0] <= word_spans[i][0])
                  for i in range(len(word_spans)))
    if not ordered:
        # Raw word evidence still records the invalid spans and therefore cannot
        # authorize word layout. The ordinary ASR cue safely retains the complete
        # parent segment text and its decoder-provided segment timing.
        return [dict(start=parent_span[0], end=parent_span[1], text=s.text)]
    span_by_id = {id(word): span for word, span in zip(words, word_spans)}
    cues, cur = [], []

    def flush():
        if cur:
            text = "".join(w.word for w in cur).strip()
            if text:
                first=span_by_id[id(cur[0])][0]
                last=span_by_id[id(cur[-1])][1]
                cues.append(dict(start=first, end=last, text=text))
        cur.clear()

    for w in words:
        cur.append(w)
        chars = sum(len(x.word) for x in cur)
        dur = span_by_id[id(w)][1] - span_by_id[id(cur[0])][0]
        if w.word.strip().endswith(_BREAK_PUNCT) or chars >= max_chars or dur >= max_dur:
            flush()
    flush()
    return cues or [dict(start=s.start, end=s.end, text=s.text)]


def _stretch_ends(cues, max_span=30.0, min_span=1.2):
    """No-VAD emits one ~30s-window cue whose END timestamp collapses to <1s.
    Span each cue until the next one starts (capped) so the text stays on screen
    for its whole window instead of flashing. Robust + deterministic; needs no
    word-level alignment (which the distil anime-whisper model mis-supports)."""
    n = len(cues)
    for i in range(n - 1):
        nxt = cues[i + 1]["start"]
        if nxt > cues[i]["start"]:
            cues[i]["end"] = min(nxt - 0.02, cues[i]["start"] + max_span)
        if cues[i]["end"] - cues[i]["start"] < min_span:
            cues[i]["end"] = cues[i]["start"] + min_span
    if n and cues[-1]["end"] - cues[-1]["start"] < min_span:
        cues[-1]["end"] = cues[-1]["start"] + min_span
    return cues


# Tail-hallucination guard. Whisper's repeat-LOOP variant is suppressed by
# condition_on_previous_text=False above, but a SINGLE spurious end-of-file cue
# ("thank you for watching", "ありがとうございました", etc.) slips through and ships
# into the .ja.srt → training data. Drop a trailing cue when it sits near the
# audio end AND matches a known tail-hallucination blocklist (any language).
#
# NOTE: an earlier draft also dropped tail cues with an extreme char-compression
# ratio (≤3 unique chars). That was removed — it false-positives on legitimate
# ASMR onomatopoeia that the pipeline exists to capture: ぺろぺろぺろぺろ (2 unique),
# ちゅっちゅっ (3 unique), ちゅるちゅる (4). The blocklist alone is safe because every
# entry is an unambiguous closing phrase, never a trigger sound.
_TAIL_HALLUC = (
    "thank you for watching", "please subscribe", "thanks for watching",
    "don't forget to subscribe", "please like and subscribe",
    "subscribe to my channel", "see you next time", "bye bye",
    "ありがとうございました", "ご視聴ありがとうございました", "チャンネル登録",
    "お疲れ様でした", "またね",
    "谢谢观看", "感谢您的收看", "请订阅",
)


def _is_tail_hallucination(text):
    t = (text or "").strip().lower()
    if not t:
        return False
    return any(h in t for h in _TAIL_HALLUC)


def sanitize_tail(cues, dur=0.0):
    """Drop a trailing hallucinated cue. dur = audio duration in seconds (0 = unknown).
    'Near the end' = within the last 3% of audio, or the last 10s if duration unknown."""
    if not cues:
        return cues
    last = cues[-1]
    near_end = False
    if dur and dur > 0:
        near_end = last["start"] >= dur * 0.97
    else:
        near_end = True  # unknown duration: be conservative, check the tail cue regardless
    if near_end and _is_tail_hallucination(last.get("text", "")):
        print(f"    (tail-hallucination guard: dropped final cue \"{last.get('text','')[:40]}\")",
              file=sys.stderr, flush=True)
        return cues[:-1]
    return cues


def _norm_hint(t):
    return "".join(ch for ch in (t or "") if ch.isalnum())


def drop_hint_echoes(cues, hotwords):
    """A hint the decoder was primed with can come back verbatim during silence (the classic
    prompt-echo hallucination). Drop cues whose whole text is just a run of the hint. Short cues
    are kept on purpose: 耳かき / ぺろぺろ ARE the words we primed for and are really spoken."""
    if not hotwords or not cues:
        return cues
    hint = _norm_hint(hotwords)
    kept, dropped = [], 0
    for c in cues:
        t = _norm_hint(c.get("text", ""))
        if len(t) >= 8 and t in hint:
            dropped += 1
            continue
        kept.append(c)
    if dropped:
        print(f"    (hint-echo guard: dropped {dropped} cue(s) that only repeated the title hint)",
              file=sys.stderr, flush=True)
    return kept


def run_task(model, path, task, language, use_vad, use_word_ts=False, hotwords=None, details=None,
             word_evidence=None):
    """Decode cues; optionally capture successful options without changing the list return."""
    if details is not None:
        details.clear()
    base = dict(
        task=task,
        beam_size=5,
        condition_on_previous_text=False,           # ASMR: stops repeat-loop hallucinations
        temperature=[0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
        compression_ratio_threshold=2.4,
        no_speech_threshold=0.6,
        hallucination_silence_threshold=2.0,
        word_timestamps=use_word_ts,                # real per-cue timing (no <1s collapse)
    )
    if language:
        base["language"] = language
    if hotwords:
        base["hotwords"] = hotwords                # the title + researcher brief, every window

    attempts = []
    if use_vad:
        # low threshold so whispered ASMR isn't discarded as silence by the VAD
        attempts.append(dict(base, vad_filter=True,
                             vad_parameters=dict(min_silence_duration_ms=500, threshold=0.2)))
    attempts.append(base)  # no-VAD fallback (also used if VAD yields nothing)

    last_err = None
    for idx, kw in enumerate(attempts):
        is_last = idx == len(attempts) - 1
        try:
            segments, info = model.transcribe(path, **kw)
            out = []
            evidence_attempt = word_evidence.begin() if word_evidence is not None else None
            dur = getattr(info, "duration", 0) or 0
            for s in segments:
                if evidence_attempt is not None:
                    word_evidence.observe(evidence_attempt, s)
                out.extend(_segment_to_cues(s, use_word_ts))
                pct = f"{(s.end / dur * 100):5.1f}%" if dur else "  ?? "
                snippet = s.text.strip().replace("\n", " ")[:64]
                print(f"    [{task} {pct}] {fmt_ts(s.start)}  {snippet}", file=sys.stderr, flush=True)
            if not use_word_ts and len(out) > 1:
                _stretch_ends(out)                  # fix collapsed no-VAD cue ends
            out = sanitize_tail(out, dur)           # drop a lone tail-hallucination cue
            out = drop_hint_echoes(out, hotwords)   # and any cue that is only the hint echoed back
            if out or is_last:
                if evidence_attempt is not None:
                    word_evidence.commit(evidence_attempt, idx + 1)
                _record_decode_details(details, kw, info, language=language, use_vad=use_vad,
                                       use_word_ts=use_word_ts, hotwords=hotwords, attempt=idx)
                if out and "vad_filter" not in kw:
                    print("    (note: produced via no-VAD fallback)", file=sys.stderr, flush=True)
                return out
            print("    VAD pass yielded 0 segments; retrying without VAD...", file=sys.stderr, flush=True)
        except Exception as e:  # noqa: BLE001
            if getattr(e, "word_evidence_fatal", False):
                raise
            last_err = e
            if details is not None:
                details.clear()
            print(f"    pass failed ({e!r}); retrying without VAD..." if not is_last
                  else f"    decode failed: {e!r}", file=sys.stderr, flush=True)
    raise last_err

def finalize_candidate(candidate_api,segs,details,*,audio_sha256,model_id,device,compute_type,
                       language,endpoint_id,revision,receipt_id,work_id,outbox,
                       evidence=None,evidence_outbox=None):
    base=dict(audio_sha256=audio_sha256,model_id=model_id,device=device,compute_type=compute_type,
              details=details,language=language,endpoint_id=endpoint_id,model_revision=revision,
              receipt_id=receipt_id)
    candidate_api.build_asr_receipt(segs,**base)
    descriptor=None; engine={"model_id":model_id,"revision":revision,"runtime":"faster-whisper"}
    try:
        if evidence is not None:
            from word_evidence import publish
            descriptor=publish(evidence,evidence_outbox,receipt_id=receipt_id,audio_sha256=audio_sha256,
                               model_id=model_id,revision=revision)
            details["word_evidence"]=descriptor
        receipt=candidate_api.build_asr_receipt(segs,**base)
        return candidate_api.spool_asr_receipt(receipt,work_id=work_id,outbox=outbox,endpoint_id=endpoint_id)
    except BaseException as original:
        if descriptor is not None:
            candidate_uncertain=True
            try:
                candidate_root=candidate_api.checked_path(outbox)
                candidate_path=candidate_api.checked_path(candidate_root/(receipt_id+".candidate.json"),missing=True,file=True)
                candidate_uncertain=candidate_path.exists()
            except BaseException:
                candidate_uncertain=True
            if candidate_uncertain:
                error=RuntimeError("CANDIDATE_SPOOL_RECONCILIATION_REQUIRED")
                error.code="CANDIDATE_SPOOL_RECONCILIATION_REQUIRED"
                raise error from original
            from word_evidence import rollback_exact
            try:
                rollback_exact(evidence_outbox,descriptor,receipt_id=receipt_id,
                               audio_sha256=audio_sha256,expected_engine=engine)
            except BaseException as cleanup_error:
                error=RuntimeError("CANDIDATE_SPOOL_RECONCILIATION_REQUIRED")
                error.code="CANDIDATE_SPOOL_RECONCILIATION_REQUIRED"
                raise error from cleanup_error
        raise


def main():
    if len(sys.argv) < 2:
        print("usage: fw_transcribe.py <config.json>", file=sys.stderr)
        sys.exit(2)
    with open(sys.argv[1], encoding="utf-8") as config_stream:
        cfg = json.load(config_stream)

    candidate_outbox = cfg.get("candidate_outbox")
    catalog_root = cfg.get("catalog_root")
    word_evidence_outbox = cfg.get("word_evidence_outbox")
    if bool(candidate_outbox) != bool(catalog_root):
        raise ValueError("candidate_outbox and catalog_root must be configured together")
    candidate_api = None
    if candidate_outbox:
        import ai_candidate_receipts as candidate_api

    from faster_whisper import WhisperModel  # imported here so usage error is fast

    model_name = cfg.get("model", "large-v3")
    device = cfg.get("device", "cuda")
    compute = cfg.get("compute_type", "float16")
    language = cfg.get("language") or None
    tasks = cfg.get("tasks", ["transcribe"])
    use_vad = bool(cfg.get("vad", True))
    use_word_ts = bool(cfg.get("word_timestamps", False))
    if word_evidence_outbox and (not candidate_outbox or not use_word_ts):
        raise ValueError("word_evidence_outbox requires candidate capture and word_timestamps")
    if word_evidence_outbox:
        from word_evidence import preflight
        word_evidence_outbox = preflight(
            word_evidence_outbox, model_id=cfg.get("candidate_model_id") or model_name,
            revision=cfg.get("candidate_model_revision") or "unknown")

    print(f"Loading model '{model_name}' on {device} ({compute}) ...", file=sys.stderr, flush=True)
    try:
        model = WhisperModel(model_name, device=device, compute_type=compute)
    except Exception as e:  # noqa: BLE001
        if device == "cuda":
            print(f"CUDA load failed ({e!r}); falling back to CPU/int8.", file=sys.stderr, flush=True)
            model = WhisperModel(model_name, device="cpu", compute_type="int8")
            device, compute = "cpu", "int8"
        else:
            raise

    items = cfg["items"]
    candidate_failures = 0
    for n, item in enumerate(items, 1):
        inp = item["input"]
        print(f"\n[{n}/{len(items)}] {os.path.basename(os.path.dirname(inp))} :: {os.path.basename(inp)}", file=sys.stderr, flush=True)
        if not os.path.exists(inp):
            print(f"    MISSING INPUT, skipping: {inp}", file=sys.stderr, flush=True)
            if candidate_api:
                candidate_failures += 1
            continue
        try:
            for task in tasks:
                key = "srt_transcribe" if task == "transcribe" else "srt_translate"
                srt_path = item.get(key)
                if not srt_path:
                    continue
                # translate source language = provided language; transcribe uses provided/auto
                hot = (item.get("hotwords") or "").strip() or None
                if hot:
                    print(f"    hint: {len(hot)} chars", file=sys.stderr, flush=True)
                record_candidate = candidate_api is not None and task == "transcribe"
                details = {} if record_candidate else None
                signature = candidate_api.file_signature(inp) if record_candidate else None
                evidence = None
                if record_candidate and word_evidence_outbox:
                    from word_evidence import Capture
                    evidence = Capture()
                segs = run_task(model, inp, task, language, use_vad, use_word_ts,
                                hotwords=hot, details=details, word_evidence=evidence)
                if record_candidate:
                    details.update(configured_device=device, configured_compute_type=compute)
                    actual_device, actual_compute = resolved_execution(model)
                    audio_hash = candidate_api.hash_audio(inp, expected_signature=signature)
                    receipt_id = uuid4().hex
                    model_id = cfg.get("candidate_model_id") or model_name
                    revision = cfg.get("candidate_model_revision") or "unknown"
                    if evidence is not None:
                        pending=candidate_api.checked_path(candidate_outbox,missing=True)
                        pending.mkdir(parents=True,exist_ok=True,mode=0o700); candidate_api.checked_path(pending)
                    work_id=candidate_api.catalog_work_id(inp,catalog_root)
                    finalize_candidate(candidate_api,segs,details,audio_sha256=audio_hash,model_id=model_id,
                        device=actual_device,compute_type=actual_compute,
                        language=language or details.get("detected_language") or "und",
                        endpoint_id=cfg.get("candidate_endpoint_id"),revision=revision,receipt_id=receipt_id,
                        work_id=work_id,outbox=candidate_outbox,evidence=evidence,evidence_outbox=word_evidence_outbox)
                    print("    candidate_status=spooled", file=sys.stderr, flush=True)
                elif candidate_api:
                    print("    candidate_status=unsupported_task (audio translation is not transcription)",
                          file=sys.stderr, flush=True)
                (write_srt_atomic if record_candidate else write_srt)(segs, srt_path)
                # no .vtt twin (2026-07-03 derived-layer): nothing consumes vtt -- the player
                # serves JSON cues; vtt is generated on demand from srt if ever needed.
                print(f"    wrote {os.path.basename(srt_path)} ({len(segs)} cues)", file=sys.stderr, flush=True)
        except Exception as e:  # one bad file (e.g. no audio stream) must not kill the batch
            if candidate_api:
                candidate_failures += 1
            print(f"    ERROR on {os.path.basename(inp)}: {e!r} -- skipped", file=sys.stderr, flush=True)
            continue

    if candidate_failures:
        print(f"CANDIDATE_FAILURES={candidate_failures}; failed items remain resumable", file=sys.stderr)
        return 1
    print("DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
