# 囁き · Sasayaki — project map

This is the operational map for AI assistants working in this repo. For product vision
read [README.md](README.md); for phased roadmap + live status read
[ROADMAP.md](ROADMAP.md) → [`_brainstorm/ROADMAP-2026-H2.md`](_brainstorm/ROADMAP-2026-H2.md).
This file exists so a fresh session doesn't have to re-derive conventions that already
cost real debugging time once — don't duplicate what the code/git history already
records; this is for things that aren't obvious from reading one file in isolation.

## Layout (as of 2026-09)

Python, PowerShell, and HTML files mostly live in the project root — **no `src/`
structure**. Nearly every script does
`sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))` to import siblings, and
the Docker/Zettlab deploy paths assume this flat layout. Restructuring into
`src/{ingest,audio,subs,archive,orchestration}/` would be a real, valuable migration —
but touch it last, deliberately, with the same care as the "Derived Layer" migration
below, not as a drive-by cleanup. It'll break every sibling import and every deploy path
in one shot if done casually.

The app lives separately from the media library. `paths.APP` is this checkout;
`paths.ROOT` is the input library (`SASAYAKI_ROOT`). Local Docker mounts these at `/app`
and `/media` respectively. `_data/` and `_wiki/` live beside the app after the layout
marker is present; `SASAYAKI_DATA` and `SASAYAKI_WIKI` explicitly override those locations.
Use all three overrides for isolated fixtures. `python paths.py config` is a read-only
path report; it does not scan or mutate media.

Data lives outside git: `_data/` (derived artifacts — catalog, audio index, per-work
sidecars) and `_wiki/` (research profiles, `tags_i18n.json`, DLsite products) are
gitignored. `_secrets/` (cookies, tokens) is gitignored and must never be committed,
pasted into chat, or handed to an external tool (GLM briefs, etc).

## Subsystem map

- **Ingest** — `Ingest-*.ps1` (per-creator orchestrators, e.g. `Ingest-Creator12.ps1`),
  `yt_grab.py`/`yt_chapters.py`/`ingest_playlists.py`/`cien_grab.py`/`dlsite_grab.py`/
  `regrab_twitcasting.py` (downloaders), `source_scan.py` (platform tagging +
  `.source.json` sidecar writer), `cookie_liveness.py` + `_secrets/cookie_registry.json`.
- **Audio analysis** — `analyze_audio.py`, `asr_worker.py`, `fingerprint_dedup.py`
  (duplicate detection only — no cue/timecode extraction; see `yt_chapters.py` for real
  per-video timestamp cues pulled from YouTube's native chapter markers instead).
- **Subtitling** — `New-SubtitledVideo.ps1` (transcribe orchestrator), `fw_transcribe.py`,
  `translate_subs.py` (local-Ollama JA/ZH→EN), `refine_subs.py`, `split_cues.py`,
  `grade_transcripts.py`/`verify_translations.py` (QC), `subs_for.py` (the dashboard's
  subtitle resolver/merger).
- **Archive/player** — `Show-SubtitlerLog.ps1` (the dashboard: `HttpListener` server +
  every `/route`), `library.html`/`wiki.html`/`sandbox.html`/`import.html`/`metrics.html`
  + `realm.js` (shared Core/Sandbox nav shell), `paths.py` (**the** load-bearing module —
  mirror-first derived-layer path resolution, read this before touching any path logic),
  `library_stats.py` (builds `catalog.json`/`stats.json`), `check_sources.py`
  (preservation/liveness tracking, mirrors asmrchive.moe's "unavailable" metric).
- **Artwork/cache** — `artwork.ps1` (fast cache/fallback + queue), `artwork_worker.py`
  (bounded extraction and known-source thumbnails), `artwork-retry.js` (shared UI retry),
  `catalog_cache.ps1` (input signatures + filesystem notification invalidation),
  `library_watchdog.py` (verified media inventory for catalog maintenance). Generated art
  stays in `_wiki/thumbs`; status/queue files stay under `_data/artwork`. Never restore
  synchronous ffmpeg work inside an HTTP route or copy the resolver into a one-off script.
- **Orchestration** — `autopilot.py`, `overnight_pipeline.ps1`, `ai_console.py` +
  `ai_skills.json` (prompt → skill router), `console.py`/`console.html`.
- **Deploy** — `_deploy/Dockerfile` (Zettlab NAS container), `_remote/` (distributed-GPU
  worker registration).
- **Playground** — `_redesign/` — an isolated frontend-redesign sandbox for trying other
  models (GLM) on visual design. Self-contained, never touches the live app. The
  `BRIEF.md` → `round2/PROMPT2.txt` → `round3/PROMPT3.txt` chain is the pattern to copy:
  the prompts capture *intent*, which the HTML output alone doesn't.

## Load-bearing conventions (cost real debugging time once — don't re-derive)

1. **Mirror-first resolution.** Derived artifacts (subs, quality reports) live in
   `_data/derived/<creator>/<stem>/`, not as library siblings, since the "Derived Layer"
   migration. Always resolve via `paths.art()`/`paths.find_sub()` — never hardcode or
   glob `**/*.ja.srt` directly; legacy-sibling fallback is handled there for older content.
2. **Cross-platform path separators.** Work-ids/paths built on Windows are backslash-
   separated; the Zettlab container is Linux. Any code turning an id into a filesystem
   path must normalize **both** `/` and `\` to `os.sep` (see `subs_for.py:resolve()`, the
   PowerShell `Resolve-AudioPath`) — normalizing only one silently breaks the other OS.
3. **Subtitle language convention.** `<basename>.<lang>.srt`, lang ∈ `{ja, en, zh, ko}`.
   `ko` is always a real, creator-provided track (never our own ASR/translation) — see
   `subs_for.py:merge()` for why it's merged by timestamp, never index-zipped like ja/en.
4. **Core vs Sandbox GPU-treatment policy.** Core creators get the full pipeline
   (fingerprint/dedup scan, transcribe, translate, research). Sandbox creators
   (`_data/yt_ingest/` audition library) get research-only. Exception: a creator with
   real premade multi-language subs (confirmed via `yt-dlp --list-subs`, never the
   auto-translate variants) skips transcribe+translate entirely regardless of realm —
   see `yt_grab.py --subs`.
5. **ci-en cookie selection.** Media-minting rides `ci-en.dlsite.com_cookies.txt`
   (`ci_en_session`/`XSRF-TOKEN`), **not** `www.dlsite.com_cookies.txt` (storefront login
   only, wrong session) — see `cien_grab.py:_pick_cookie()`.
6. **Container deploy needs all three of:** a `python` → `python3` symlink,
   `SASAYAKI_ROOT` set explicitly (paths.py's default is a Windows path), and the
   separator-normalization from #2. Missing any one silently breaks `/subs`.
7. **Realm switcher.** `?realm=sandbox` + localStorage; one shared `realm.js` shell
   injected via a `#realmnav` hook on every page. **Core = rose `#e4405f`, Sandbox =
   cyan `#22d3ee`** — this is a locked brand contract, referenced by `_redesign/` briefs
   too, not just a CSS default.
8. **Optional research code.** Resolve it with `paths.WIKI_SKILL` (override
   `SASAYAKI_WIKI_SKILL`, default `~/.claude/skills/_archive/local-wiki`). Do not
   hardcode a personal home directory. Import-only consumers can call
   `paths.require_wiki_skill('wiki_refs.py')` for a clear missing-installation error.
   Never inspect the external skill's credentials or research output while testing paths.

## Read-only smoke checks

`python smoke_test.py --base http://localhost:8080 --timeout 60` checks player/stats,
catalog, byte-range audio, artwork fallbacks, history index, and optional feature responses.
It reports first/repeat catalog latency (the first request may already be cached), never
posts a listening beat, and never starts the media pipeline. Fixture unit tests live in
`_tests/`; run Python tests with `python -m unittest discover -s _tests -p 'test_*.py'`
and the stats tests with `node --test _tests/stats_math.test.mjs`.

## Ask before

- **Committing.** There's often a long-held, intentionally-uncommitted diff in flight
  (e.g. a `Show-SubtitlerLog.ps1` dashboard redesign) — confirm scope before resolving it.
- **Rerunning a broad scraper/resolver without checking for a merge guard.** Scripts that
  cache resolved external state (e.g. `dlsite_products.py`'s RJ-code resolution) can wipe
  prior work on rerun if they lack a `_load_prior()`-style merge step — check first.
- **`.claude/worktrees/`** may hold stale agent worktrees — investigate before deleting,
  they may be in-progress work, not abandoned.
