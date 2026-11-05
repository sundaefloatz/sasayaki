<div align="center">

# 囁き · Sasayaki

**a fully-local, AI-driven pipeline that turns raw ASMR streams into graded, bilingual subtitles**

`download → transcribe → translate → grade → review → research` · 100% offline · on your own GPU

</div>

---

## why

Vanilla Whisper hears breathy, *non-verbal* ASMR — kisses, ear-licking, soft breaths — finds no dictionary words, and hallucinates **"thanks for watching"** on a loop. Sasayaki swaps in **anime-whisper** (a Whisper-large fine-tune on ~5,300 h of voice-acted Japanese), so it transcribes the *actual content* as text: `ちゅっ` (kiss), `ぺろぺろ` (lick lick), `ごくっ` (swallow), breaths and all.

> Benchmarked across 6 creators / styles: **98–100% coverage, zero hallucination loops.**

## what it does

- 🎙 **ASR tuned for ASMR** — anime-whisper via faster-whisper/CT2, a silence guard (won't hallucinate on muted sources), and cue-stretch timing.
- 🌐 **Bilingual subs** — local-LLM JA→EN with onomatopoeia rendered as italic stage directions (`*lick lick*`, `*soft breath*`).
- 📊 **It grades *and* reviews its own work** — objective CER/coverage vs ground-truth scripts, an LLM-as-judge for translations, and an **AI self-reviewer** that hands down a verdict (`ship` / `revise` / `redo`) with specific fixes.
- 🔎 **Research agent** — web-discovers each creator's links (X · Niconico · YouTube · Fanbox · ci-en · Fantia · Twitcasting), builds a grounded local wiki, and tracks which sources have gone offline (preservation).
- 🖥 **Live dashboard + AI console** — a web UI where you *type what you want* — `"transcribe a creator"`, `"grade Creator07"`, `"review a creator"` — and a local LLM routes it to the right skill and runs it. Plus a `/debug` metrics page (GPU, models, grades, jobs).
- ⬇ **Downloaders** — Twitcasting member streams, YouTube, Niconico cover art.

## stack

`faster-whisper` + `anime-whisper` (CT2) · `LM Studio` (local LLM) · a single PowerShell `HttpListener` dashboard · **nothing leaves the machine.**

## layout

| | |
|---|---|
| `Show-SubtitlerLog.ps1 -Serve` | the live dashboard (`:8787`) + AI console + `/debug` |
| `ai_console.py` · `ai_skills.json` | the prompt → skill agent (15 skills) |
| `New-SubtitledVideo.ps1` · `fw_transcribe.py` | the transcription core |
| `translate_subs.py` · `refine_subs.py` | JA→EN + onomatopoeia refinement |
| `grade_*.py` · `review_work.py` | grading + the self-reviewer |
| `discover_sources.py` | the roster source researcher |
| `models/` *(gitignored)* | the anime-whisper CT2 weights |

---

<div align="center"><sub>囁き — built mostly by talking to it.</sub></div>
