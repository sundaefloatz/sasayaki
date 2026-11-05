#!/usr/bin/env python3
"""
train_anime_whisper.py -- fine-tune litagin/anime-whisper on THIS archive's (audio,text) pairs
(from build_asr_dataset.py's manifest). Audio segments are decoded on-the-fly with ffmpeg
(handles mp3/m4a/wav/opus), so no soundfile/librosa needed. Saves to models/anime-whisper-ft/.

  python train_anime_whisper.py --steps 8 --bs 1          # tiny validation run
  python train_anime_whisper.py --steps 2000 --bs 1 --grad-accum 8   # overnight run

CAVEAT: labels are ASR pseudo-labels (self-training). Convert the result to CT2 with
convert_anime_whisper.py before using it in the pipeline; spot-check vs the base model.
"""
import os, sys, re, json, argparse, subprocess, random
import numpy as np
import torch
from dataclasses import dataclass
from typing import Any, Dict, List
from transformers import (WhisperProcessor, WhisperForConditionalGeneration,
                          Seq2SeqTrainer, Seq2SeqTrainingArguments)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

SUB = os.path.dirname(os.path.abspath(__file__))
MODEL_ID = "litagin/anime-whisper"
MANIFEST = os.path.join(paths.WIKI, "asr_dataset.jsonl")
OUT = os.path.join(SUB, "models", "anime-whisper-ft")
SR = 16000


def load_seg(path, start, end):
    """Decode [start,end] to 16 kHz mono float32 via ffmpeg — robust to mp3/m4a/wav/opus."""
    try:
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", f"{start:.2f}", "-to", f"{end:.2f}", "-i", path,
             "-ar", str(SR), "-ac", "1", "-f", "f32le", "-"],
            capture_output=True, timeout=60).stdout
        a = np.frombuffer(raw, dtype=np.float32)
        return a if a.size else None
    except Exception:
        return None


class CueDS(torch.utils.data.Dataset):
    def __init__(self, rows, processor):
        self.rows, self.proc = rows, processor

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, i):
        for _ in range(4):                                  # skip unreadable/empty segments
            r = self.rows[i]
            a = load_seg(r["audio"], r["start"], r["end"])
            if a is not None and a.size >= SR * 0.4:
                feats = self.proc.feature_extractor(a, sampling_rate=SR).input_features[0]
                labels = self.proc.tokenizer(r["text"]).input_ids
                return {"input_features": feats, "labels": labels}
            i = (i + 1) % len(self.rows)
        # fallback: silence
        feats = self.proc.feature_extractor(np.zeros(SR, np.float32), sampling_rate=SR).input_features[0]
        return {"input_features": feats, "labels": self.proc.tokenizer(self.rows[i]["text"]).input_ids}


@dataclass
class Collator:
    processor: Any

    def __call__(self, feats: List[Dict[str, Any]]) -> Dict[str, torch.Tensor]:
        inp = [{"input_features": f["input_features"]} for f in feats]
        batch = self.processor.feature_extractor.pad(inp, return_tensors="pt")
        labs = self.processor.tokenizer.pad([{"input_ids": f["labels"]} for f in feats], return_tensors="pt")
        lab = labs["input_ids"].masked_fill(labs.attention_mask.ne(1), -100)
        if (lab[:, 0] == self.processor.tokenizer.bos_token_id).all().cpu().item():
            lab = lab[:, 1:]
        batch["labels"] = lab
        return batch


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", default=MANIFEST)
    ap.add_argument("--out", default=OUT)
    ap.add_argument("--steps", type=int, default=2000)
    ap.add_argument("--bs", type=int, default=1)
    ap.add_argument("--grad-accum", type=int, default=8)
    ap.add_argument("--lr", type=float, default=1e-5)
    ap.add_argument("--min-chars", type=int, default=3, help="skip very short cues for training")
    a = ap.parse_args()

    rows = [json.loads(l) for l in open(a.manifest, encoding="utf-8") if l.strip()]
    rows = [r for r in rows if len(r["text"].replace(" ", "")) >= a.min_chars]
    random.Random(0).shuffle(rows)
    print(f"{len(rows)} training pairs", flush=True)

    proc = WhisperProcessor.from_pretrained(MODEL_ID, language="japanese", task="transcribe")
    model = WhisperForConditionalGeneration.from_pretrained(MODEL_ID)
    model.generation_config.language = "japanese"
    model.generation_config.task = "transcribe"
    model.generation_config.forced_decoder_ids = None
    model.config.use_cache = False
    model.gradient_checkpointing_enable()

    args = Seq2SeqTrainingArguments(
        output_dir=a.out, per_device_train_batch_size=a.bs, gradient_accumulation_steps=a.grad_accum,
        learning_rate=a.lr, warmup_steps=min(50, a.steps // 10), max_steps=a.steps,
        fp16=True, gradient_checkpointing=True, logging_steps=10, save_steps=max(200, a.steps // 4),
        save_total_limit=2, report_to=[], dataloader_num_workers=2, remove_unused_columns=False)

    trainer = Seq2SeqTrainer(model=model, args=args, train_dataset=CueDS(rows, proc),
                             data_collator=Collator(proc), processing_class=proc.feature_extractor)
    trainer.train()
    trainer.save_model(a.out)
    proc.save_pretrained(a.out)
    print(f"\nsaved fine-tuned model -> {a.out}\nnext: convert_anime_whisper.py to CT2, spot-check vs base.", flush=True)


if __name__ == "__main__":
    main()
