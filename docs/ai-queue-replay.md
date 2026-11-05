# Resume one parked transcription

#AI_written

`autopilot.py` parks unavailable or failed transcriptions in
`_data/_queue/transcribe.jsonl`. A fresh library scan does not inherit that row's
comparison settings. `replay_transcribe_queue.py` explicitly resumes one selected
row and keeps its receipt requirements. It does not drain or rewrite the queue.

Use this on the computer that created the row, with the same configured media
and data roots. Windows paths cannot be replayed as NAS paths. Old destinations
that no longer match `paths.art()` require a separate deliberate migration.

## Pick a row

From the Sasayaki source directory, replace the uppercase placeholders:

```sh
python replay_transcribe_queue.py inspect --queue /app/_data/_queue/transcribe.jsonl
```

Inspection prints row IDs, line numbers and whether comparison capture was
requested. It does not contact a worker, read media, or display subtitle content.
Inspect the selected line privately if you need to identify its work.

```sh
python replay_transcribe_queue.py replay \
  --queue /app/_data/_queue/transcribe.jsonl --row-id SELECTED_ROW_ID \
  --root /media --worker-url http://WORKER_LAN_IP:8009 \
  --model-id EXACT_WORKER_MODEL_ID
```

Use a numeric LAN or loopback IP and the exact model identity from that ASR
worker's `/health` response. This endpoint is the faster-whisper worker, not a
vLLM chat endpoint. The worker must have the current candidate receipt code
loaded. Replay does not download/start a model or change worker schedules.

The command writes the Japanese playback SRT only after saving and validating
the worker receipt. A row that requested a candidate also publishes the same
receipt to its original outbox. Legacy rows keep a private recovery receipt;
they do not create an extra comparison candidate in a global inbox.

## If it stops

The job directory is `_data/_queue/replay/SELECTED_ROW_ID/`. It contains fixed
resume arguments, progress and its own `RESUME.md`. From that directory:

```sh
python resume.py
python -m json.tool state.json
```

If it stopped before `intent.json` was created, repeat the original replay
command. If `intent.json` exists but the helper was not yet written, repeat the
original command with `--resume`. Both cases occur before a model request.

Confirmed receipts are reused without inference. If an interrupted request has
no receipt, normal resume stops. After deciding to repeat it, use:

```sh
python resume.py --retry-uncertain
```

The earlier request might still be running on the worker. Retry creates a new
attempt; it never merges an uncertain result into a new response. Completed
replay verifies existing files and does not overwrite later subtitle edits.

Existing subtitles are protected by default. Only use `--replace-existing` on
the initial replay command when replacing that subtitle is intentional. A
change made after the job starts causes a conflict even with that option.

## Bounds and meaning

One row and one worker per invocation; input at most 256 MiB; socket timeout
20 minutes (not a total job deadline). Larger recordings can use the explicit chunked candidate workflow
in [ai-worker-candidates.md](ai-worker-candidates.md). Queue inspection is capped
at 32 MiB and 10,000 rows. An incomplete last row is not silently discarded.

A completion acknowledgment binds the selected row, source, receipt, optional
candidate and published SRT. Missing results, wrong model IDs, changed sources
or publication failures remain incomplete. There is no automatic requeue or
second database. The original JSONL history remains intact.

Old queue rows do not contain an enqueue-time audio hash. Replay verifies the
source from the moment it is admitted; it cannot prove those are the same bytes
that existed when the row was originally parked. Worker identities are reported
provenance, not cryptographic proof of model weights or transcription quality.
