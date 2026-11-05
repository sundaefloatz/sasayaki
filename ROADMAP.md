# 囁き · Sasayaki — Roadmap

> **Sequencing, live status, and decision gates live in [`_brainstorm/ROADMAP-2026-H2.md`](./_brainstorm/ROADMAP-2026-H2.md) — read that first; status updates land there only.**
> This file keeps the product-phase depth (Phases 1–5 + "getting smarter"); `INTENT.md` keeps the guardrails.

> **North star:** an end user installs it once, **links their library folder**, and it
> **does everything** — finds it, grabs what they can access, subtitles + grades it,
> and serves it to a player on any device. Runs on **Windows, macOS, every Linux
> distro, and NAS boxes**; uses a GPU where there is one, CPU otherwise; can borrow
> GPU power from other machines. 100% local, nothing uploaded.

---

## Where it is today (built)
- ASR tuned for ASMR (**anime-whisper** CT2) — 98–100% coverage, no hallucination loops.
- Local-LLM JA→EN translation + Stage-2 onomatopoeia refine.
- Self-grading (CER/coverage) + LLM-as-judge + **AI self-reviewer** (ship/revise/redo).
- Roster **source discovery** (X/Niconico/YouTube/Fanbox/ci-en/Fantia/Twitcasting).
- **Dashboard + AI console** (prompt → skill → tracked job) + `/debug` page.
- Downloaders: Twitcasting (member streams), YouTube, Niconico covers.
- **Known blocker:** LM Studio model is a slow reasoning model — load a fast one (see below).

---

## Phase 1 — Auto-pilot ("link a folder → does everything")
The brain that turns the toolkit into an appliance. *(Pure Python — works on every OS day one.)*
- **Scan** the library → per-creator, per-file state (audio? subs? graded? researched?).
- **Smart defaults**, zero config: auto-detect language (JA → anime-whisper, **ZH/Creator04 → a Chinese ASR model**), pick engine accordingly.
- **Queue + process** what's missing; then **watch** the folder for new drops (*arr-style import).
- **Self-healing:** a reviewer "redo" verdict auto-re-runs that work with different settings.

## Phase 2 — Cross-platform + Docker (the all-distro enabler)
The single engineering task that unlocks "runs everywhere."
- **Port the PowerShell layer → Python** (dashboard server → FastAPI; `New-SubtitledVideo`
  orchestrator; downloaders). The Python pipeline already ports as-is.
- Replace Windows-only **DPAPI cookie scripts** with yt-dlp `--cookies-from-browser` (cross-platform).
- `pathlib` everywhere (no `\` literals).
- **Containerize:** one Linux image (CUDA base) + `ollama`. → runs on **Windows (Docker
  Desktop/WSL2), macOS (CPU), every Linux distro, Unraid/TrueNAS/Synology/QNAP.**
- GPU via NVIDIA Container Toolkit; **CPU fallback** when there's no GPU.

## Phase 3 — Distributed / hot-plug GPU (the Immich split)
- **Two roles:** light always-on **`core`** (library + dashboard + autopilot, on the NAS)
  and GPU **`worker`** (on the 3090 box). Main PC can stay off.
- **LLM offload = nearly free** — it's already an HTTP client; point `LLM_BASE` at a remote Ollama.
- **ASR worker service:** wrap `fw_transcribe` in a tiny HTTP service so transcription offloads too.
- **Job queue + heartbeat:** dispatch to N workers, parallelize, **re-queue on worker loss**.
- Workers **mount the NAS library share** (don't move GB over HTTP).
- **Portable hot-plug worker on a stick** *(scaffolded at `H:\Sasayaki-Worker`)* — Ollama +
  models on an external SSD; plug into any NVIDIA PC, `START`, **safely eject any time**
  (everything runs/writes to the drive; in-flight job re-queues). Optional Tailscale for
  any-network reach. (Use your own / borrowed-with-permission hardware.)

## Phase 4 — Consumption (turn it into something you *use*)
- **Built-in web player** modeled on **asmr.one / DLsite Play** — work browser (cover grid),
  track/folder tree, playlist, **synced bilingual subs** (JA/EN, karaoke highlight, click-to-seek), PWA for phone.
- **Plays in *established* players too** — generate **`.lrc`** (synced-lyrics) + `.vtt`/`.srt`
  sidecars + embed standard tags/cover, and expose a **Subsonic-compatible API** so every
  Subsonic client (Symfonium, DSub…) and Navidrome/Plex/foobar/VLC can stream the
  sub-synced library. One data layer → our player *and* universal compatibility.
- **Semantic search** over all transcripts ("find the ear-cleaning part") — embeddings already in `wiki.db`.

## Phase 5 — Acquisition (the archivist engine)
- **Authenticated connectors** using **your own logins/cookies** for content **you can
  legitimately access** (personal-use archiving — like the Twitcasting member grab):
  ci-en, Fanbox, Fantia, DLsite, Niconico channels. Most already covered by **gallery-dl +
  yt-dlp** with cookies. *(Boundary: your access, your archive — not bypassing paywalls or redistributing.)*
- **Pluggable connector system** (auth → list → download) over yt-dlp/gallery-dl so new sites slot in.
- **Monitor & auto-grab new releases** from discovered sources (*arr "monitored") — and
  **preservation** (catch content before it's deleted; `check_sources` already tracks "last copy").
- **Metadata layer** (cover art, dates, tags) → Sonarr-style cards.

---

## "Getting smarter" track (runs alongside)
- **Grounding/RAG corpus** — the library scan feeds embeddings + the wiki, so the LLM
  knows each creator's recurring phrases, names, lore → better, more consistent translation/research. *(This is the real "stronger Local AI" — RAG, not retraining.)*
- **Living per-creator glossary + translation memory** — improves every pass.
- **Calibration** — scan + grade the whole roster → data-driven best settings per creator-type.
- **Depth (later):** chapter/segment detection (the CLAP idea, via LLM-over-transcript),
  speaker diarization for multi-character works, emotion/intensity tags.
- **Fine-tuning (maybe):** anime-whisper on our ground-truth `.txt` scripts, or a Chinese
  ASR for Creator04 — real ML effort, marginal vs. the above; do last.

---

## Non-negotiable requirements
- ✅ **Cross-platform:** Windows + macOS + **all Linux distros** + NAS (one Docker image).
- ✅ **GPU where available, CPU fallback** otherwise.
- ✅ **Distributed + hot-plug GPU**, with **safe-eject / abort any time**.
- ✅ **100% local / private**; local-AI research never leaves the box.
- ✅ **Personal-use auth boundary** for paywalled sources (your access only).

## Ops polish (sprinkled in)
- Notifications (ntfy/Discord) on job done / source offline / "redo" flagged.
- Quiet-hours scheduling (hammer the GPU only when idle).
- Prometheus metrics off `/debug` for Grafana.

---
## References / decisions
- Player UX: **asmr.one**, **play.dlsite.com**.
- Distributed pattern: **Immich** `server` + `machine-learning` split.
- Compatibility layer: **`.lrc`** synced-lyrics + **Subsonic API**.
- LLM serving: **Ollama** (fast non-reasoning model, e.g. `qwen2.5-instruct` for CJK).
- Packaging: **Docker** (distro-agnostic by design) + NVIDIA Container Toolkit.
- **Chinese (ZH) source path** (backlog — no zh ASR/translation exists yet; the stack is JA-only,
  so Creator04 クリエイター04 is mis-decoded by anime-whisper and currently allowlisted in
  `_wiki/.lang_allow.json` to keep the drift metric honest). Researched 2026-06-27:
  - **Drop-in:** `XA9/Belle-faster-whisper-large-v3-zh-punct-int8` — already CT2/faster-whisper;
    run via `asr_worker.py` with `ASR_MODEL` (`asr_worker.py:126`). Zero new runtime. Start here.
  - **Upgrade for breathy/quiet ASMR:** `GLM-ASR-Nano-2512` (explicitly quiet/whisper-speech trained).
  - **Max Mandarin accuracy:** `FireRedASR2` (SOTA, +dialects/singing) — heaviest integration.
  - Translation zh→EN: try `huihui_ai/hunyuan-mt-abliterated` (already pulled locally) vs qwen.
  - Once a creator is re-transcribed from a correct ZH source, remove them from `.lang_allow.json`.
