# CPU runtime, imports and remote Sandbox records

## Ownership

- `background_jobs.ps1` launches processes with .NET's argument list (PowerShell 7). It applies hidden-window behavior on Windows, supplies the configured library/data/wiki roots, and returns immediately.
- `job_runner.py` owns one import status file from running through completed, partial or failed. Files live under `<SASAYAKI_DATA>/jobs/import/<id>.json`; each job also has a concise `.log.json`. Raw worker output and cookie contents are never exposed through the status route.
- `archive_meta.py` validates and canonicalizes YouTube video/playlist URLs, resolves local-runner cookies through the existing vault registry, and runs yt-dlp with `--skip-download` and `--ignore-config`.
- `remote_catalog.py` owns the metadata-only Sandbox catalog. Writers take a cross-process OS lock, merge, then atomically replace JSON. Published non-secret metadata and lockfiles use `paths.make_host_writable` so Linux container writes remain accessible to host tools. Readers need no Python process or lock. A crash releases the lock. No database or cache wipe is required.

`SASAYAKI_ROOT`, `SASAYAKI_DATA`, `SASAYAKI_WIKI` are passed to child processes; the HTTP server also accepts `-Root`, `-Data`, `-Wiki` for fixture isolation. `SASAYAKI_PYTHON` can select a specific interpreter.

## Import API

- `POST /import/youtube`: `{url, destination: "sandbox" | "wiki", light: boolean}`. Returns an import ID in the queued state, not a success receipt for completed work.
- `GET /import/job?id=<32 hex chars>`: public state, timestamps, exit code, safe error and result counts. Stops abandoned jobs remaining in queued/running after the worker disappears (or the 15-minute limit).
- `GET /sandbox/playlists.json`: saved source playlists and ordered `workIds`.
- `GET /library.json?realm=sandbox`: existing downloaded works plus remote catalog records.

The Import page remembers its recent job IDs and resumes status polling after navigation. Several submissions have independent status. Successful polling invalidates the 30-second Sandbox view cache.

Sandbox import enumerates source metadata and artwork URLs without downloading audio/video, captions or triggering research/ASR. Wiki preservation remains available separately; full mode saves thumbnails/descriptions/captions. A wiki subprocess returning no identifiable records is a failure even when old seeds already exist. Nonzero source return codes with usable records are partial results.

## Remote record contract

`id = remote:youtube:<videoId>`; `platform`, `videoId`, `channelId`, `title`, `creator`, `date`, `dur`, `sourceUrl`, `thumb`, `availability`, `artworkStatus`, `playlistIds` and optional `localAsset` describe the source. `remoteOnly: true`, `kind: remote`, `canPlay: false`, `canDownload: false` distinguish saved bookmarks from a downloaded file. The UI opens `sourceUrl`; local audio/download resolution explicitly rejects remote IDs. Existing downloaded IDs do not change.

The work dictionary deduplicates video identity. Playlist `workIds` retains source order, including repeated occurrences. Reimport merges user annotations. Missing items are retained at the end and reported in `missingFromLastSync`, rather than silently deleting saved entries. Missing prior items make the result partial even if the source process exited successfully. Partial retrieval does not advance `lastSuccessfulSync`; it includes a safe reason. Known private/deleted items keep prior good titles/art where available. Source artwork URLs can expire; the existing shared image fallback handles errors.

No remote playback extraction is implemented. Saving metadata does not promise future playback availability. Existing downloaded assets are not automatically reidentified or merged into remote records.

## Runtime

`_deploy/Dockerfile` pins the verified Microsoft PowerShell 7.4 / Ubuntu 22.04 manifest digest. Python runs in an isolated CPU venv; `_deploy/requirements-app.txt` pins yt-dlp to the existing acquisition version `2026.6.9`. FFmpeg/FFprobe come from the pinned distribution's security-updated packages. Image construction probes all required executables. This is a supported base/package combination, not a byte-identical apt snapshot. ML packages stay in worker images.

The local compose `/app` mount is unchanged. NAS deployment retains its current entrypoint unless separately migrated. Rebuilding only the Sasayaki service preserves app data and original media mounts.

## Download

`GET /download?id=<local work id>` uses the existing streaming pool, Range handling and validated file resolver. It permits media extensions only and returns `Content-Disposition: attachment` with sanitized ASCII plus UTF-8 filenames. It streams fixed-size chunks, supports HEAD, and does not change player state.

## Focused checks

- `python -m unittest discover -s _tests -p test_remote_import.py -v`: strict URL handling, concurrent processes, idempotent ordered memberships, partial/private retention, safe failure messages, missing dependency, isolated registry fixtures, and wiki success accounting.
- `pwsh -NoProfile -File _tests/background_jobs.test.ps1 -Python <python>`: spaces/apostrophes/Unicode/URL ampersands passed unchanged; job path containment; public status; abandoned worker detection.
- Live fixture API checks should verify remote rows, range downloads, Unicode attachment names and missing-worker failure; the requested playlist must be separately imported and its real counts reported.

## Remaining unrelated launch sites

The generic launcher is ready for gradual adoption. Existing launchers in GPU retriggering, wiki translation/enrichment, chat console, DLsite sync and playlist relay retain their older contracts and logs. They are not invoked by the metadata-only import path. External desktop-player launching is removed from the ordinary player flow separately. Do not indiscriminately convert GPU or download jobs while testing metadata imports.
