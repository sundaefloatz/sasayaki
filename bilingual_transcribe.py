#!/usr/bin/env python3
r"""
bilingual_transcribe.py -- two-pass ASR for creators who mix English + Japanese speech in one
work. anime-whisper, being JA-tuned, silently drops/mangles English -- verified on Creator18:
9 bilingual [EN/日本語] works produced 0 Latin characters total, one ~40min work collapsed to a
single "..." cue.

Pass 1 (single decode, VAD on): a general multilingual model (default large-v3-turbo) transcribes
       the WHOLE file with language=None (auto-detect), VAD-segmented with the same tuned decode
       params fw_transcribe.py already uses for whispered ASMR. This gives real segment
       boundaries + a usable first-pass transcript for every segment -- EN segments are likely
       already correct here; JA segments need refinement.
Pass 2 (selective re-decode): each segment's pass-1 text is classified JA vs EN via the SAME
       script-based heuristic translate_subs.py's passthrough guard uses (_cue_src_lang) --
       no extra ML language-ID dependency, and faster-whisper's Segment has no per-segment
       language field to rely on instead (verified: only file-level TranscriptionInfo does).
       Segments that read as Japanese get re-decoded from just that audio slice
       (clip_timestamps -- no re-encode) using anime-whisper (JA-tuned, better for
       breathy/onomatopoeia ASMR than the general model).
Merge: one chronological cue list -- EN segments keep pass-1 text, JA segments use pass-2 text
       -- written as an ordinary .ja.srt (+ .vtt). translate_subs.py's existing passthrough guard
       (C1b) needs ZERO changes: it already treats pre-existing English cues as verbatim
       passthrough and translates only genuine JA cues.

Config-driven, like fw_transcribe.py:
{
  "en_model": "large-v3-turbo", "ja_model": "models/anime-whisper-ct2",
  "device": "cuda", "compute_type": "float16",
  "items": [{"input": "C:/path/audio.m4a", "srt_transcribe": "C:/path/audio.ja.srt"}]
}

  python bilingual_transcribe.py <config.json>
  python bilingual_transcribe.py --selftest
"""
import sys, os, json, argparse, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fw_transcribe import write_srt_atomic, write_vtt, _stretch_ends
from translate_subs import _cue_src_lang

_DECODE_BASE = dict(
    beam_size=5,
    condition_on_previous_text=False,          # ASMR: stops repeat-loop hallucinations
    temperature=[0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
    compression_ratio_threshold=2.4,
    no_speech_threshold=0.6,
    hallucination_silence_threshold=2.0,
)
_VAD_PARAMS = dict(min_silence_duration_ms=500, threshold=0.2)   # low: don't discard whispers


def pass1_segments(model, audio_path, use_vad=False):
    """Pass 1: general multilingual model, auto-detect language. VAD is OFF by default: verified
    on real Creator18 audio that Silero VAD (even at a lenient threshold=0.2) reports
    duration_after_vad=0.0 -- it discards breathy/quiet ASMR speech as non-speech entirely, the
    exact reason dispatch_transcribe.py already forces vad=False for anime-whisper in production.
    Without VAD the model still segments reasonably (its own natural pauses); resegment_subs.py
    already cleans up onomatopoeia-wall / long-block artifacts downstream, same as it does for
    anime-whisper's own no-VAD output today. Returns ([{start, end, text}], TranscriptionInfo)."""
    kw = dict(language=None, **_DECODE_BASE)
    if use_vad:
        kw.update(vad_filter=True, vad_parameters=_VAD_PARAMS)
    segments, info = model.transcribe(audio_path, **kw)
    out = [dict(start=s.start, end=s.end, text=s.text.strip()) for s in segments if s.text.strip()]
    return out, info


def classify_segments(segs):
    """Tag each pass-1 segment 'ja' or 'en' via the same script-based heuristic translate_subs.py
    uses for passthrough. Mutates and returns segs."""
    for s in segs:
        s['lang'] = _cue_src_lang(s['text'])
    return segs


SAMPLE_RATE = 16000


def load_audio(audio_path):
    """The whole file as 16 kHz mono samples, decoded ONCE per work."""
    from faster_whisper.audio import decode_audio
    return decode_audio(audio_path, sampling_rate=SAMPLE_RATE)


def redecode_ja_segments(model, audio, segs, pad=0.15, log=print, failures=None):
    """Re-decode every segment tagged 'ja' from its own audio slice with the JA-tuned model,
    replacing its text in place. Padded slightly so word onsets/codas at the pass-1 boundary aren't
    clipped; the timing stays pass 1's.

    `audio` is the decoded sample array and each segment is cut out of it in memory. The first
    version passed the FILE with clip_timestamps for every segment: faster-whisper then decodes the
    whole file and computes features for all of it on every call, so a two-hour work with 900
    Japanese-sounding segments (a trigger-heavy pack) took about four hours of CPU with the GPU idle
    (2026-10-10, first batch run). A slice costs a fraction of a second.

    A segment whose re-decode raises keeps its pass-1 text; pass a list as `failures` to learn which
    ones (their (start, end) are appended), so the caller can say so instead of calling the work clean."""
    ja_idx = [i for i, s in enumerate(segs) if s['lang'] == 'ja']
    for i in ja_idx:
        s = segs[i]
        c0, c1 = max(0.0, s['start'] - pad), s['end'] + pad
        clip = audio[int(c0 * SAMPLE_RATE):int(c1 * SAMPLE_RATE)]
        if len(clip) < SAMPLE_RATE // 10:          # under a tenth of a second: nothing to decode
            continue
        try:
            re_segs, _ = model.transcribe(clip, language="ja", **_DECODE_BASE)
            text = " ".join(t.text.strip() for t in re_segs if t.text.strip())
            if text:
                s['text'] = text
        except Exception as e:
            if failures is not None:
                failures.append((s['start'], s['end']))
            log(f"    ! re-decode segment [{s['start']:.1f}-{s['end']:.1f}] failed: {e!r}")
    return segs


def transcribe_bilingual(en_model, ja_model, audio_path, log=print, use_vad=False, audio=None):
    """Full pipeline: pass 1 (multilingual model) -> classify -> pass 2 (JA re-decode) -> merged,
    chronological cue list. Returns (cues, stats). `audio` (decoded samples) is for tests; normally
    the file is decoded here, once, and both passes use that array."""
    if audio is None:
        audio = load_audio(audio_path)
    segs, info = pass1_segments(en_model, audio, use_vad=use_vad)
    segs = classify_segments(segs)
    n_ja = sum(1 for s in segs if s['lang'] == 'ja')
    n_en = len(segs) - n_ja
    log(f"    pass1: {len(segs)} segments ({n_en} en, {n_ja} ja)  "
        f"file-level detected={info.language} p={info.language_probability:.2f}")
    failures = []
    segs = redecode_ja_segments(ja_model, audio, segs, log=log, failures=failures)
    if len(segs) > 1:
        _stretch_ends(segs)
    stats = {"segments": len(segs), "en": n_en, "ja": n_ja, "detected_language": info.language,
             "redecode_failed": len(failures)}
    return segs, stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("config", nargs="?", help="JSON config path")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        raise SystemExit(_selftest())
    if not a.config:
        print("usage: bilingual_transcribe.py <config.json>", file=sys.stderr)
        sys.exit(2)
    cfg = json.load(open(a.config, encoding="utf-8"))

    from faster_whisper import WhisperModel

    device = cfg.get("device", "cuda")
    compute = cfg.get("compute_type", "float16")
    use_vad = bool(cfg.get("vad", False))   # default OFF -- see pass1_segments() docstring
    en_name = cfg.get("en_model", "large-v3-turbo")
    ja_name = cfg.get("ja_model", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                               "models", "anime-whisper-ct2"))

    print(f"Loading EN model '{en_name}' + JA model '{ja_name}' on {device} ({compute}) ...",
          file=sys.stderr, flush=True)

    def _load(name):
        try:
            return WhisperModel(name, device=device, compute_type=compute)
        except Exception as e:
            if device == "cuda":
                print(f"CUDA load failed for {name} ({e!r}); falling back to CPU/int8.",
                      file=sys.stderr, flush=True)
                return WhisperModel(name, device="cpu", compute_type="int8")
            raise

    en_model = _load(en_name)
    ja_model = _load(ja_name)

    items = cfg["items"]
    # Works that did not come out right. A run with any of them exits 1: it used to print DONE and
    # exit 0 whatever happened, so a batch runner recorded the stage as done and never came back for
    # the failed works (found by review, 2026-10-11). One bad work still does not stop the batch.
    problems = 0
    for n, item in enumerate(items, 1):
        inp = item["input"]
        print(f"\n[{n}/{len(items)}] {os.path.basename(inp)}", file=sys.stderr, flush=True)
        if not os.path.exists(inp):
            print("    MISSING INPUT, skipping", file=sys.stderr, flush=True)
            problems += 1
            continue
        srt_path = item.get("srt_transcribe")
        if not srt_path:
            print(f'    ERROR on {os.path.basename(inp)}: no "srt_transcribe" output path in the config -- skipped',
                  file=sys.stderr, flush=True)
            problems += 1
            continue
        try:
            cues, stats = transcribe_bilingual(en_model, ja_model, inp, use_vad=use_vad,
                                               log=lambda m: print(m, file=sys.stderr, flush=True))
            failed = stats.get("redecode_failed", 0)
            if failed * 20 > stats['ja']:
                # More than one in twenty Japanese second passes failed (the card ran out of memory
                # part-way, say). Writing the transcript would mark the work as finished for good --
                # "has a transcript" is all that later runs check -- so it is NOT written: the work
                # stays pending and the next run does it again. (When a transcript from an earlier
                # run is already there, it is left alone and the work is NOT pending: say so.)
                kept = ("the transcript already there was left as it was; a run that lists works by a missing "
                        "transcript will not pick this one up, redo it by hand") if os.path.exists(srt_path) \
                    else "nothing written, the work stays pending"
                print(f"    ERROR on {os.path.basename(inp)}: {failed} of {stats['ja']} Japanese second passes "
                      f"failed -- {kept}", file=sys.stderr, flush=True)
                problems += 1
                continue
            # Whole file or nothing: a process stopped mid-write must not leave a cut-off transcript.
            # Windows refuses the swap while another program holds the old transcript open; readers
            # let go within milliseconds, so try a few times. If it still fails the old transcript
            # is kept and the work is reported -- never overwritten in place, which could leave half
            # a file that counts as finished.
            for attempt in range(5):
                try:
                    write_srt_atomic(cues, srt_path)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.2)
            # no .vtt twin (2026-07-03 derived-layer): generated on demand from srt if ever needed
            print(f"    wrote {os.path.basename(srt_path)} ({stats['segments']} cues: "
                  f"{stats['en']} en / {stats['ja']} ja)", file=sys.stderr, flush=True)
            if failed:
                # a few cues keep the general model's text: worth a line, but not an "ERROR on" line --
                # runners count those as a failed work, and this one was written and counts as done
                print(f"    WARNING on {os.path.basename(inp)}: {failed} of {stats['ja']} Japanese second passes "
                      f"failed; those cues keep the first-pass text", file=sys.stderr, flush=True)
        except Exception as e:
            print(f"    ERROR on {os.path.basename(inp)}: {e!r} -- skipped", file=sys.stderr, flush=True)
            problems += 1
            continue

    print("DONE" if not problems else f"DONE with {problems} work(s) needing attention")
    return 1 if problems else 0


def _selftest():
    """Offline test of classify_segments / redecode_ja_segments / merge logic with MOCK models
    (no GPU, no network, no real audio) -- proves the routing logic (which segments get
    re-decoded, which are left alone) is correct before ever pointing it at a real file."""

    class _Seg:
        def __init__(self, start, end, text):
            self.start, self.end, self.text = start, end, text

    class _Info:
        language, language_probability = "en", 0.9

    class MockModel:
        """model.transcribe(samples, ...) -> (segments, info). Pass-1 model returns a fixed
        mixed-language script; the JA re-decode model returns a distinguishable marker so we can
        verify it was invoked only for the JA-tagged segments, each time with just that slice."""
        def __init__(self, segments, tag):
            self._segments = segments
            self.tag = tag
            self.calls = []

        def transcribe(self, audio, **kw):
            self.calls.append(dict(kw, samples=len(audio)))
            if self.tag == "JA":
                # return one re-decoded segment tagged so the test can confirm this path ran
                return [_Seg(0.0, len(audio) / SAMPLE_RATE, f"[{self.tag}-redecoded]")], _Info()
            return self._segments, _Info()

    pass1_out = [
        _Seg(0.0, 2.0, "Okay so today we are doing ear cleaning"),   # clearly EN (0 cjk, >=3 latin)
        _Seg(2.0, 4.5, "いくよ、耳かきするね"),                          # clearly JA (has kana)
        _Seg(4.5, 6.0, "Ah"),                                        # too short (<3 latin) -> safe default ja
        _Seg(6.0, 8.0, "Thank you so much for listening today"),     # clearly EN
    ]
    en_model = MockModel(pass1_out, tag="EN")
    ja_model = MockModel([], tag="JA")

    fake_audio = [0.0] * (SAMPLE_RATE * 8)        # eight seconds of "samples"; never decoded from a file
    cues, stats = transcribe_bilingual(en_model, ja_model, "fake_audio.m4a", log=lambda *_: None, audio=fake_audio)

    ok = True
    ok &= stats["segments"] == 4
    ok &= stats["en"] == 2 and stats["ja"] == 2                      # kiss-sound + いくよ line both -> ja
    # EN segments must be UNTOUCHED (still their pass-1 text, never sent to the JA re-decode model)
    ok &= cues[0]["text"] == "Okay so today we are doing ear cleaning"
    ok &= cues[3]["text"] == "Thank you so much for listening today"
    # JA-tagged segments must show the re-decoded marker (proves redecode_ja_segments actually ran)
    ok &= "[JA-redecoded]" in cues[1]["text"]
    ok &= "[JA-redecoded]" in cues[2]["text"]
    # exactly 2 re-decode calls (one per ja-tagged segment), each given only its own padded slice
    # of the samples -- never the whole file, never clip_timestamps (see redecode_ja_segments)
    redecode_calls = ja_model.calls
    ok &= len(redecode_calls) == 2
    ok &= redecode_calls[0]["samples"] == int(4.65 * SAMPLE_RATE) - int(1.85 * SAMPLE_RATE)   # 2.0-0.15 .. 4.5+0.15
    ok &= redecode_calls[1]["samples"] == int(6.15 * SAMPLE_RATE) - int(4.35 * SAMPLE_RATE)   # 4.5-0.15 .. 6.0+0.15
    ok &= all("clip_timestamps" not in c for c in redecode_calls)
    ok &= redecode_calls[0]["language"] == "ja"
    # pass 1 saw the whole file's samples exactly once
    ok &= len(en_model.calls) == 1 and en_model.calls[0]["samples"] == len(fake_audio)
    # chronological order preserved
    ok &= [c["start"] for c in cues] == sorted(c["start"] for c in cues)

    print(f"selftest: segments={stats['segments']} en={stats['en']} ja={stats['ja']} "
          f"redecode_calls={len(redecode_calls)}  {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
