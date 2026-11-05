<div align="center">

# Sasayaki · 囁き

**a private, fully-local engine that subtitles, translates, grades, and writes a wiki about your niche-audio collection**

`anime-whisper` (ASR) · `Ollama` abliterated-Qwen (research + JA▸EN) · PowerShell dashboard · 100% offline

</div>

---

> **Personal project. Not affiliated with any creator, circle, ci-en, DLsite, niconico, or Twitcasting.**
> It runs entirely on your own PC over content **you already legally own**. It never claims official
> status, never redistributes copyrighted scripts, does no voice cloning, and keeps everything — including
> the AI's own research notes — on the local machine. NSFW adult material is indexed for the owner's
> **private** search only.

> **This folder is the app repository.** Since September 2026, code lives separately from
> the media library. `_data/` and `_wiki/` belong beside the app; original audio remains
> in the library selected by `SASAYAKI_ROOT`. See `RESUME.md` for local deployment details.

## What it is

Think **Jellyfin, but it subtitles, translates, grades, and writes a wiki about your collection — locally.**

Point it at a pile of raw niche audio — ASMR streams, ci-en / DLsite doujin voice works, foreign audio
dramas — and it turns the pile into a **graded, bilingual, fully-researched, browsable archive**, then
researches itself. Nothing touches the cloud; an RTX 3090 (optionally a household cluster) does all the
work.

The pipeline, end to end:

| Stage | What happens |
|---|---|
| **1. Transcribe** | `anime-whisper` (CT2) ASR tuned for breathy/erotic Japanese — no "thank you for watching" hallucinations, catches onomatopoeia. Silence + VAD guards quarantine dead/member-gated audio. |
| **2. Translate** | local abliterated-Qwen writes natural JA▸EN subtitle tracks, with retry/split so it **never drops a cue**; an oracle pass verifies coverage. |
| **3. Grade** | CER/coverage vs. ground-truth scripts + an LLM judge (accuracy/fluency/completeness) → quality panel. |
| **4. Research** | the local AI writes a **frank, uncensored, content-accurate** wiki for every creator and work — grounded in the transcripts and bundled readmes / 台本 scripts, not generic filler. |
| **5. Browse** | a clean web dashboard: live activity stream, durable stats, GPU/net metrics, an **audio player** (HTTP-Range, generated cover art, EN/JA toggle), a **wiki portal** (creator profiles + images, DLsite products w/ RJ codes), and an AI console recommender. |

**Privacy boundary that makes it shippable:** the cloud assistant that *builds* the tooling never *reads*
the AI's research output — notes go file→browser only; metadata (names, counts, paths) is all that crosses
the wire. The owner's library and the model's opinions about it stay on the owner's disk.

## Quick start

For the CPU web player, use `_deploy/docker-compose.yml` locally. It mounts the app at `/app`
and the read-only media library at `/media`. The NAS has its own compose configuration;
changing local mounts does not redeploy it.

After starting the server, run `python smoke_test.py --base http://localhost:8080 --timeout 60`.
This checks routes and small audio ranges, reports catalog timing, and never submits a job.
For isolated fixture runs, set all three `SASAYAKI_ROOT`, `SASAYAKI_DATA`, and `SASAYAKI_WIKI`
to temporary directories before starting the server or Python tools. `python paths.py config`
prints the resolved locations without scanning the media library.

Optional local research tools resolve through `SASAYAKI_WIKI_SKILL`, defaulting to
`~/.claude/skills/_archive/local-wiki`. A container or another machine must supply its own
installation and override; these tools and their credentials are not bundled in the image.

### Artwork and catalog maintenance

`/thumb` checks local images and cached artwork immediately. Missing art queues one job per
normalized work ID under `_data/artwork/`; a single locked Python worker performs image extraction.
The queue accepts at most 256 pending works, each subprocess/network step has a timeout, and
replacement images are published atomically. Existing good thumbnails remain available if refresh
fails. A successful probe with no art retries after six hours; a failed tool/network request retries
after five minutes. Changing a source file or its cover directory invalidates the cooldown.

### Loudness normalization (player, EBU R128)

`python compute_loudness.py` runs one ffmpeg `ebur128` pass over each FULL work and writes
`loudness.json` (`i` integrated LUFS, `tp` true peak dBTP, `lra` LU, `_sig` size:mtime) to the
derived mirror via `paths.art()`; a work is skipped while its `_sig` still matches, so reruns are
cheap and a killed run resumes (`--limit`, `--creator`, `--force` as in `compute_waveform_peaks.py`;
a silent work gets `i: null`). The server answers `GET /loudness?id=` with that JSON (same lookup
and blank default as `/peaks`). With the full player's "Normalize loudness" toggle on (persisted as
`sasa_normalize`), `app.html` fetches it when a work loads and calls `playerMix.setNorm('A', g)` with
`g = 10^((-23 - i)/20)` clamped to `[0.1, 1]`: a ceiling, never a boost. The term multiplies gain
inside the engine's `apply()`, so `applyVol()` stays the one writer of `au.volume`; it resets to 1
when the toggle is off, the file is missing or the fetch fails.

Known YouTube IDs in acquisition metadata can fetch a thumbnail from `i.ytimg.com`; this does not
download audio, use cookies, search for creators, or write beside original media. Browser artwork
falls back immediately and checks queued work through `/thumb?id=…&status=1`, with bounded retries.
The old one-off `_jobs/prewarm-thumbs.ps1` copy is obsolete; do not use it to maintain this cache.

The core library reuses serialized JSON until catalog inputs or filesystem events change, with a
five-minute safety refresh for missed network-filesystem events. A read-only filesystem snapshot
uses at most eight Python workers to collect media existence, subtitle presence and trigger profiles.
Recursive watcher registration runs off the request thread; its completion invalidates snapshots
created before watcher coverage was ready. Dashboard rollups avoid staging/app/personal-music folders and reuse results while
inputs remain unchanged. `library_watchdog.py` additionally maintains a verified filesystem inventory
beside `catalog.json`, so old-timestamp imports and deleted files trigger a rebuild. Its first run
without an inventory performs a rebuild; it is an operational maintenance command, not a smoke test.
`/library.json` supports gzip and conditional ETag requests; an unchanged catalog can return 304
without resending the full library. In fresh read-only Linux test containers over the actual Windows
library, first assembly fell from 61.49 seconds to 7.19 seconds; the 1,826 normalized records matched
the deployed baseline exactly. Repeated requests remained 28–35 ms. Timings depend on storage.
Snapshots are in memory and rebuilt from current files after a restart; no persisted stale catalog
is trusted. If Python is unavailable or a snapshot fails, the earlier PowerShell lookup path remains
available. Missing indexed media is omitted without rewriting the audio index or deleting files.

```powershell
# dashboard (audio player + wiki portal + live activity stream)  ->  http://localhost:8787
.\Show-SubtitlerLog.ps1

# transcribe a batch (anime-whisper CT2)
python fw_transcribe.py _jobs\transcribe_dlsite.json

# translate JA -> EN, then verify nothing was dropped
python dispatch_translate.py            # parallel, one lane per GPU
python verify_translations.py           # oracle coverage check

# let the local AI research the catalogue (private notes, frank summaries)
python local_wiki.py --model auto       # adaptive 14B <-> 7B <-> phi4 by GPU load

# grade the run
python grade_transcripts.py ; python grade_translations.py
```

## Layout (the real repo)

| | |
|---|---|
| `Show-SubtitlerLog.ps1` | the dashboard: HttpListener :8787, audio player + wiki portal + live activity stream + stats/GPU/net metrics, AI console |
| `fw_transcribe.py` · `models/anime-whisper-ct2` | breathy-JA ASR engine + config-driven batch runner |
| `translate_subs.py` · `verify_translations.py` · `dispatch_translate.py` | never-drop JA▸EN translate · oracle verify · multi-GPU dispatch |
| `local_wiki.py` *(skill)* · `research_agent.py` | uncensored adaptive cataloguer + creator-profile researcher (frank, grounded) |
| `grade_transcripts.py` · `grade_translations.py` | CER/coverage + LLM-judge quality grades |
| `analyze_audio.py` · `embed_covers.py` | acoustic tags (binaural width, silence…) → `audio_index.json` · generated cover art embedded losslessly |
| `ai_console.py` · `ai_skills.json` | dashboard prompt box: local LLM routes free text → one of ~15 project skills (grounded recommender) |
| `dispatch_transcribe.py` · `asr_worker.py` | N parallel local lanes + HTTP ASR so other cluster GPUs transcribe too |
| `extract_cien_audio.py` · `dlsite_products.py` · `grab_wiki_images.py` | connectors: ci-en member audio · DLsite RJ-code enumeration · creator avatars (X/YT pfp, DLsite logo) |
| `reorganize_works.py` · `migrate_index.py` · `fix_mojibake.py` | per-work folder layout · re-key the index without re-encoding · Shift-JIS mojibake repair (dry-run first) |
| `_wiki/` | research notes + grades + indices (private; served to the browser, never read by the cloud assistant) |
| `_jobs/` | transcribe/translate job configs + run logs |

## Compute

RTX 3090 primary, with an **adaptive model pick** — 14B abliterated Qwen when the GPU is free, 7B under
external load, phi4 fallback (signal is `nvidia-smi` compute-apps, not free-VRAM, because Ollama evicts its
own models). Scales out to the household cluster (`node-a` / `node-b`) for parallel transcription/
translation when those boxes are up and consented. ci-en / DLsite pulls are the owner's own paid
memberships — rate-limited, never hammered.

## Roadmap (later)
- Self-hosted **Docker** app (Jellyfin-adjacent) for the niche-foreign-audio community — cross-platform,
  all-distro, authenticated connectors, asmr.one-style player.
- Instant page loads (cache warm-up + precomputed indices) across the wiki + library.
- Benchmark **shisa-v2** / **Swallow** against the current backbone on real transcripts before adopting.
- Make the legacy `New-SubtitledVideo` / dispatch paths fully recursive over the per-work folder layout.

---
<div align="center"><sub>Private, local, frank · 囁き = "whisper"</sub></div>
