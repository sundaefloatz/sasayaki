#!/usr/bin/env python3
"""
convert_anime_whisper.py -- one-shot: fetch litagin/anime-whisper and convert it
to a CTranslate2 model directory that faster-whisper (and thus fw_transcribe.py /
New-SubtitledVideo.ps1 -Engine animewhisper) can load directly.

anime-whisper is a Whisper-large fine-tune on ~5,300 h of voice-acted / emotional
Japanese (anime, games) -> far better than vanilla large-v3 on breathy / whispered
/ non-lexical ASMR speech, and more hallucination-resistant on quiet audio.

The repo ships only the *slow* tokenizer (vocab.json + merges.txt); faster-whisper
wants tokenizer.json + preprocessor_config.json in the model dir, so we materialize
them from a WhisperProcessor before/after the CT2 convert.

Run once:  python convert_anime_whisper.py
Idempotent: re-running with the output present is a no-op unless --force.
"""
import argparse
import os
import shutil
import sys
import traceback

SRC = "litagin/anime-whisper"


def log(m):
    print(m, flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=SRC)
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                  "models", "anime-whisper-ct2"))
    ap.add_argument("--quantization", default="float16")  # 3090 -> float16
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    out = os.path.abspath(args.out)
    need = ("model.bin", "tokenizer.json", "preprocessor_config.json")
    if os.path.isdir(out) and all(os.path.exists(os.path.join(out, f)) for f in need) and not args.force:
        log(f"[skip] already converted: {out}")
        log("OK")
        return
    if args.force and os.path.isdir(out):
        shutil.rmtree(out, ignore_errors=True)
    os.makedirs(os.path.dirname(out), exist_ok=True)

    # 1) materialize fast tokenizer + feature extractor into a temp dir
    log(f"[1/3] loading WhisperProcessor from {args.src} (downloads tokenizer/preproc)...")
    from transformers import WhisperProcessor
    proc = WhisperProcessor.from_pretrained(args.src)
    proc_dir = out + ".proc"
    shutil.rmtree(proc_dir, ignore_errors=True)
    os.makedirs(proc_dir, exist_ok=True)
    proc.save_pretrained(proc_dir)  # writes tokenizer.json (fast) + preprocessor_config.json
    has_tok = os.path.exists(os.path.join(proc_dir, "tokenizer.json"))
    log(f"      tokenizer.json present: {has_tok}")

    # 2) convert weights to CTranslate2 (downloads model.safetensors)
    log(f"[2/3] converting {args.src} -> {out}  (quantization={args.quantization}) ...")
    from ctranslate2.converters import TransformersConverter
    conv = TransformersConverter(args.src, copy_files=[])
    conv.convert(out, quantization=args.quantization, force=True)

    # 3) drop the faster-whisper-required sidecars next to model.bin
    log("[3/3] copying tokenizer.json + preprocessor_config.json into CT2 dir ...")
    for f in ("tokenizer.json", "preprocessor_config.json", "vocabulary.json"):
        s = os.path.join(proc_dir, f)
        if os.path.exists(s):
            shutil.copy2(s, os.path.join(out, f))
    shutil.rmtree(proc_dir, ignore_errors=True)
    # preprocessor_config.json carries feature_size (n_mels=128 for large-v3-based
    # anime-whisper). save_pretrained doesn't always emit it on transformers 5.x,
    # so pull it straight from the repo to be safe — getting this wrong (default 80)
    # silently produces garbage transcripts.
    pcfg = os.path.join(out, "preprocessor_config.json")
    if not os.path.exists(pcfg):
        local_pp = os.path.join(args.src, "preprocessor_config.json")
        if os.path.isdir(args.src) and os.path.exists(local_pp):     # local fine-tune dir: copy its own sidecar
            shutil.copy2(local_pp, pcfg)
            log("      preprocessor_config.json copied from local src dir")
        else:                                                        # HF repo id: fetch it
            from huggingface_hub import hf_hub_download
            shutil.copy2(hf_hub_download(args.src, "preprocessor_config.json"), pcfg)
            log("      preprocessor_config.json fetched from HF repo")

    # anime-whisper is a 2-decoder-layer DISTIL model (kotoba-whisper-v2.0) but
    # ships large-v3's alignment_heads (layers 7-25) -> CTranslate2 word_timestamps
    # reads a non-existent layer and SEGFAULTS. Replace with distil-large-v3's
    # heads (all of layer 1) so alignment stays in-bounds. (We default to no
    # word-timestamps anyway — see fw_transcribe _stretch_ends — but keep the
    # model self-consistent in case it's used elsewhere.)
    import json
    cfgp = os.path.join(out, "config.json")
    cc = json.load(open(cfgp, encoding="utf-8"))
    ah = cc.get("alignment_heads")
    if (not ah) or max((h[0] for h in ah), default=99) > 1:
        cc["alignment_heads"] = [[1, h] for h in range(20)]
        json.dump(cc, open(cfgp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        log("      patched alignment_heads -> distil layer-1 (was out-of-range for a 2-layer model)")

    present = sorted(os.listdir(out))
    log(f"      output files: {present}")
    missing = [f for f in need if not os.path.exists(os.path.join(out, f))]
    if missing:
        log(f"ERROR: missing required files {missing}")
        sys.exit(1)
    sz = sum(os.path.getsize(os.path.join(out, f)) for f in present
             if os.path.isfile(os.path.join(out, f)))
    log(f"[done] CT2 model ready: {out}  (~{sz/1e9:.2f} GB)")
    log("OK")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        sys.exit(1)
