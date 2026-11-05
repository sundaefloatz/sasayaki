#!/usr/bin/env python3
"""
parakeet_transcribe.py  --  optional NVIDIA Parakeet (NeMo) backend, ENGLISH-ONLY.

Same JSON config contract as fw_transcribe.py, but Parakeet is an English ASR
model with no translation, so only the "transcribe" task / "srt_transcribe"
output is produced. Use this only for English-language audio.

Requires:  pip install -U "nemo_toolkit[asr]"
(Heavy install; CUDA strongly recommended. Whisper is the better default for
this library, which is mostly Japanese.)
"""
import sys
import os
import json


def fmt_ts(t, sep=","):
    if t is None or t < 0:
        t = 0.0
    h = int(t // 3600); m = int((t % 3600) // 60); s = int(t % 60)
    ms = int(round((t - int(t)) * 1000))
    if ms == 1000:
        s += 1; ms = 0
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def write_srt(segments, path):
    with open(path, "w", encoding="utf-8") as f:
        for i, seg in enumerate(segments, 1):
            text = (seg.get("segment") or seg.get("text") or "").strip()
            if not text:
                continue
            f.write(f"{i}\n{fmt_ts(seg['start'])} --> {fmt_ts(seg['end'])}\n{text}\n\n")


def main():
    cfg = json.load(open(sys.argv[1], encoding="utf-8"))
    try:
        import nemo.collections.asr as nemo_asr
    except Exception as e:  # noqa: BLE001
        print('Parakeet/NeMo not installed. Run:  pip install -U "nemo_toolkit[asr]"',
              file=sys.stderr)
        print(f"import error: {e!r}", file=sys.stderr)
        sys.exit(3)

    model_name = cfg.get("parakeet_model", "nvidia/parakeet-tdt-0.6b-v2")
    print(f"Loading {model_name} ...", file=sys.stderr, flush=True)
    asr = nemo_asr.models.ASRModel.from_pretrained(model_name)

    for n, item in enumerate(cfg["items"], 1):
        inp = item["input"]
        srt = item.get("srt_transcribe")
        if not srt:
            continue
        print(f"[{n}] {os.path.basename(inp)}", file=sys.stderr, flush=True)
        out = asr.transcribe([inp], timestamps=True)
        hyp = out[0]
        segs = []
        ts = getattr(hyp, "timestamp", None) or {}
        for seg in ts.get("segment", []):
            segs.append(dict(start=seg["start"], end=seg["end"], segment=seg["segment"]))
        if not segs:  # no segment timestamps -> one cue
            segs = [dict(start=0.0, end=0.0, segment=getattr(hyp, "text", str(hyp)))]
        write_srt(segs, srt)
        # no .vtt twin (2026-07-03 derived-layer): generated on demand from srt if ever needed
        print(f"    wrote {os.path.basename(srt)} ({len(segs)} cues)", file=sys.stderr, flush=True)

    print("DONE")


if __name__ == "__main__":
    main()
