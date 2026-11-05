# Changelog

This project doesn't have numbered releases yet — it's one continuously-evolving v0.1 alpha,
built solo in about a month of "what's annoying me this week" sessions (see the README's
[how this was built](README.md#how-this-was-built)). This changelog exists because that pace
means even I lose track of what shipped when — it's grouped by rough date, newest first, and
covers only what's actually in **this public CPU-only core**. The private GPU comprehension
worker (ASR, translation, trigger detection, the research wiki, AI chat) has its own history
that isn't tracked here, since it isn't shipped in this repo.

## 2026-11-05 — the whole pipeline, published

Until now this repo held only the CPU-only core. This release publishes the full pipeline as it runs
privately (the GPU worker, transcription, translation, sound-cue detection, the research wiki, the
AI console, the sign-in gateway and the persistent-shell player), scrubbed of machine names,
addresses and performer names, with its test suites (`_tests/`, about 1,000 Python tests plus the
node and PowerShell ones). Since the last public state:

- **Player**: audio starts inside the tap that asked for it; a per-work loudness ceiling
  (`compute_loudness.py`, `/loudness`, the Normalize toggle); an honest message when a file cannot
  be played in the browser.
- **Translator**: a reply the model cut at its token cap is discarded and the batch retried in halves
  (it used to be written as a thousands-of-characters line); an over-long line is refused.
- **Transcriber** for English-and-Japanese works: decodes once and works on in-memory slices
  (sixteen minutes per two-hour work instead of four hours); reports works that did not come out right.
- **Integrity check**: counts every work the app can show before sweeping cached thumbnails.
- **NAS push**: the per-host statistics files are no longer pushed.
- **Sign-in gateway** (`auth_gateway.py`, `sasa_auth.py`): built and tested; not yet cut over.

Left out of the public copy on purpose: the owner's operational notes, scripts written for one
creator or one borrowed computer, browser-cookie readers, and the commercial fonts.

## 2026-10-08 — security fixes (update recommended)

Five holes in the server. All were open to anyone who could reach the port and — because nothing
checked where a request came from — to any web page open in a browser on the same network. If you
run this, pull this update.

- **`/audio` served any file under the library folder, not just media.** The app folder and its
  `_data/` and `_wiki/` live inside the library, so `/audio?id=_data/settings.json` returned your
  settings, and the same worked for any other file kept there. It now serves media files only.
- **Delete / restore / purge trusted the work id as a path.** An id containing `..` could move or
  permanently remove a folder outside the trash, and a plain id naming something that is not a work
  (`_data/settings.json`, `_data/derived`, the app's own files) went to the trash like a work and
  could then be purged. Ids are now validated, every path built from one must stay under its own
  root, and these three actions take media files only. With the provided compose file your original
  audio is mounted read-only and was not at risk; the app's own state, wiki cache and folder were.
  Run natively, anything the server process could reach was.
- **`/sandbox/promote` had the same unchecked id.** With `..` in the right place it moved settings
  and state files out of `_data/`. Every part of the id must now be a plain name.
- **`/open` handed any file under the library to the operating system to open.** On a native Windows
  run that launches scripts, shortcuts and programs. Media files only now. (Inside the provided
  container nothing can be launched.)
- **Any website could send commands through your browser.** State-changing requests that name
  another site as their `Origin` are now refused (`403`). Scripts and `curl` send no `Origin` and are
  unaffected. Behind a reverse proxy the forwarded host must be the one the browser used, port
  included: pass `X-Forwarded-Host`, or list your public origin in `SASAYAKI_TRUSTED_ORIGINS` (see
  `.env.example`). **This stops ordinary cross-site requests only.** It does not stop DNS rebinding,
  where an attacking page has its own name pointed at your server's address.

There is still **no login** — see the README. These close the unintended reach, not the intended
one: anyone on the network can still browse, play and manage the library, and only a login in front
of the server (a reverse proxy or VPN with its own authentication) changes that.

## 2026-07-20 — the persistent player

- **`/app`: a persistent player shell.** Previously the player lived on `library.html` alone —
  any real navigation killed it. `/app` is a thin shell around a full-viewport iframe: the
  player survives clicking anywhere in the app.
- **Real video playback.** Works classified `audio` vs `video` by extension; `.mp4`/`.mkv`/`.webm`
  now actually show their picture in the full player (previously `.mkv`/`.webm` likely didn't
  play at all — a real pre-existing content-type bug, also fixed).
- Shuffle added to the mini player (previously full-player only).
- `analyze_audio.py` / `source_scan.py` / `build_tags.py` / `process_ledger.py` fixed to respect
  `SASAYAKI_ROOT` and to not crash on a brand-new install with an empty `_wiki/`.
- `smoke_test.py` — a stdlib-only acceptance checklist for a running instance.

## 2026-07-16 – 2026-07-17 — full player transport + library management

- 15s rewind/forward, shuffle, repeat (off/all/one), keyboard shortcuts (J/L/S/R + space/arrows).
- Media Session API — OS-level media keys, lock-screen controls.
- Trigger/timeline seek markers and per-card trigger chips (renders `triggers.json` when the GPU
  worker has produced it — the CPU core never generates it, just displays it).
- Library management round-out: re-run pipeline from a card's Manage bar, per-work title
  override, folder/creator grouping view.

## 2026-07-09 – 2026-07-15 — browsing, DLsite, tags, sandbox

- Infinite scroll (replacing fixed pagination), sort pills, source-filter chips, search operators
  (`creator:` / `tag:` / `source:`).
- Two-tier tag UI: DLsite-official genres as the base tier, everything else as a special layer.
- DLsite integration: product metadata join, lossy/lossless variant dedup into one logical track,
  a product-preview modal on the wiki.
- Full realm split — Core vs Sandbox — with sandbox-only multi-site ingest surfacing
  (YouTube/ci-en/twitcasting/openrec/fanbox) and a promote-to-core action.
- Site-wide light/dark theme toggle; editorial JP type pass (Shippori Mincho + Zen Kaku Gothic).
- `/settings` page for server-side pipeline knobs.
- Live-merge of not-yet-indexed files as "pending" cards, so a freshly-dropped file is browsable
  immediately instead of waiting for the next index build.

## 2026-07-08 — the library, for real

- The first real library browser: card grid, volume control with persisted mute, the DLsite
  content-rating filter pass, search flags.

## 2026-06-24 — project start

- Sasayaki begins as a fork of a personal ASR/subtitling pipeline. The earliest commits are almost
  entirely the private GPU-side comprehension work — the CPU-only core in this repo didn't exist
  as a distinct, shippable thing until later staging carved it out.

---

**Known not-yet-implemented, tracked honestly in the pinned "known gaps" issue:** EQ presets and
a sleep timer exist in the full-player markup but aren't wired up; the track drawer and the
subtitle drawer haven't been ported into the `/app` shell yet (both work fine on `library.html`
directly).
