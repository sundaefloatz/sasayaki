# Review AI work separately
#AI_written

Open a Library card's menu → **Compare AI outputs**. Pick two runs for the same
work and role, choose the comparison scope, and record your judgment. Acceptance is
a review receipt; it does not replace the subtitles used during playback.

- **Selected cues** compares one chosen line on each side. Check their timing and
  meaning; matching cue numbers alone do not prove they describe the same moment.
- **Entire saved runs** compares both saved outputs, including pages not currently
  displayed. Use this for research text or an audio scan with no detections. A
  saved sample still represents only that sample, not the full recording.
- Add a short reason when useful. Pair preferences stay separate from individual
  correctness assessments. Neither a preference nor a whole-run judgment changes
  playback subtitles, research, or future model routing automatically.

Review the recorded inputs, model, runtime, and pass before attributing a result
to a particular model. Different inputs or a revision pass are different test
conditions. A completed scan with zero detections is reviewable evidence; it does
not prove that the relevant sounds were absent.

| Work | Evidence | What to judge |
|---|---|---|
| Transcription | Whisper hears the audio | Words, omissions, hallucinations and timing |
| Translation | An LLM reads the source subtitles | Meaning, naturalness and missing lines |
| Research | A model reads transcripts and source material | Grounding, useful detail and unsupported claims |
| Sound cues | An audio detector, or a separately labeled text inference | Whether the sound exists and its timing |

A model describing a sound from text has not heard it. Whole-recording acoustic
statistics are not timed sound cues. Model comparison needs the same input; a
revision of another model's output is a separate run with a parent, not an
independent translation.

## Current connection status

- `generate_translation_candidate.py` already produces separate local translation
  and revision candidates. Use its `--help` and the existing comparison guide.
- Whole-file faster-whisper can now emit an immutable ASR receipt. The batch
  runner, distributed dispatcher and autopilot can opt in to retaining it before
  writing their normal subtitle output. Existing schedules remain unchanged.
- The registered console **transcribe** job now retains its own receipts. On the
  existing NAS app it imports those job-specific results for review. Other jobs
  use the collector's **explicitly selected receipts**. No collector schedule or
  automatic cross-machine file transfer is installed.
- Research preprocessing briefs and acoustic sound scans now have opt-in candidate
  adapters; see [the evidence guide](ai-evidence-candidates.md). These are source-only
  integrations: no local inference job or schedule is activated by publishing them.
  Chunked multi-worker ASR also supports explicit candidate capture, described
  below. Parked whole-file jobs have [explicit replay](ai-queue-replay.md).
  Parakeet remains outside candidate capture.
  Existing outputs have not been backfilled. A missing model revision
  stays `unknown`.

## Normal console transcription

Select one creator and confirm the console's **transcribe** action as usual.
It now retains separate, model-labeled candidates while producing its normal
subtitles. **This remains the existing forced transcription action: it replaces
that job's normal subtitles.** A later review judgment does not replace anything.

Before starting, the job writes a private `RESUME.md` with its launch command,
monitor commands, output locations and completion criteria. Its receipts are kept
in a dedicated job folder under `ai-candidate-inbox`; unrelated receipts are not
collected. A failed job still retains completed receipts for review and recovery.

On the authoritative NAS app (`/app`, media `/media`, data `/app/_data`), completed
receipts are imported after processing. Then open **Compare AI outputs →
Transcription** for that exact work. Importing records evidence; it neither reruns
Whisper nor assigns a quality verdict. Import conflicts remain pending.

On Windows or another Linux installation, the job keeps its receipts and reports
`needs_attention` when NAS import is pending. Follow its local resume note to transfer only the
selected receipt files and import them on the NAS. The PC does not create another
authoritative comparison database. Preserve that note and the receipt files;
there is no automatic cleanup or cross-machine transfer.

With capture enabled, the console's prompt router and its recommendations use a
validated local model endpoint. Local fallback is supported; public endpoints,
redirects and inherited proxies cannot receive the creator list or review input.

For a direct PowerShell launch, add **both** `-CandidateOutbox` and `-CatalogRoot`.
Use absolute paths, with `-CatalogRoot` matching the configured library root and
the outbox separate from media and derived subtitle output. Capture supports
Whisper transcription and anime-whisper; it rejects Parakeet and translation-only
requests. Leaving both parameters out preserves the previous launcher behavior.
Existing subtitles skipped without `-Force` do not become new candidates.

Changing the registry's `capture_candidates` flag to false disables the console
adapter for future jobs. It does not delete stored candidates. This integration
does not change worker allocation, install a model, or start a library batch.

## Owner-run whole-file capture

Keep real media, receipts and model outputs local. These are operational commands
for the owner, not a request to send transcript contents to a cloud assistant.

Prefer a NAS coordinator with remote GPUs. On the NAS/container, use explicit
paths and a selected creator; replace the worker's private IP with the intended
machine. This retains the usual pipeline behavior of transcribing pending work
and writing normal subtitles, while also preserving its candidate receipt:

```sh
python dispatch_transcribe.py --root /media --lanes 0 \
  --remote-asr http://WORKER_LAN_IP:8009 --creators 'SELECTED_CREATOR' \
  --candidate-outbox /app/_data/ai-candidate-inbox
```

`WORKER_LAN_IP` must be a literal loopback or private LAN address, not that literal
placeholder or a hostname. Receipt-mode audio requests bypass proxies, refuse
redirects and bound the response. The selected worker needs the updated
`asr_worker.py`, `fw_transcribe.py` and `ai_candidate_receipts.py` loaded in its
process. Existing running worker processes do not reload Python source magically.
Do not enable capture against an old worker: a missing receipt leaves the item
unfinished, so the owner can update the worker and retry it.

For a direct `fw_transcribe.py` config, add absolute `candidate_outbox` and
`catalog_root` together. Optional `candidate_model_id`, `candidate_model_revision`
and `candidate_endpoint_id` supply known identities; endpoint IDs are short labels,
not URLs. Only the `transcribe` task is recorded by this adapter. Whisper's direct
audio-to-English `translate` task is explicitly unsupported by the current role
schema. `autopilot.py --candidate-outbox ABSOLUTE_DIRECTORY` also supports capture.

## Import on the authoritative NAS

Choose the returned `32hex.candidate.json` filename and run on the NAS:

```sh
python collect_ai_candidates.py \
  --inbox /app/_data/ai-candidate-inbox --data-root /app/_data \
  --receipt 32_HEX_RECEIPT_ID.candidate.json
```

The filename above is a placeholder. Repeat `--receipt` for another selected file.
Console output is aggregate counts only. Acknowledgments are adjacent `.ack.json`
files bound to the receipt, candidate and stored artifact hashes. Repeating the
same import verifies the existing record and reports it as replayed. Conflicts
remain pending; no existing candidate is replaced.

There is one production database: `/app/_data` in the existing NAS app. The Linux
CLI guard prevents ordinary Windows production imports; it does not authenticate
the NAS host. Do not run it against another Linux/WSL data root. `--synthetic` is
only for invented tests in temporary directories.

If Windows coordinates the job, receipts stay in that PC's explicit outbox until
the owner copies selected files through an authenticated channel. The existing
Syncthing rules exclude `_data` and `_jobs`; do not synchronize `outputs.sqlite3`.

## What the receipt preserves

The exact full catalog path, including nested directories, case and extension;
audio SHA-256; model/runtime; actual resolved device and compute type when exposed
by CTranslate2; configured settings separately; successful VAD/decode options;
package versions; cue-cleanup source hash; hashed hotwords; raw cue seconds and
deterministic millisecond conversion. The worker reports provenance; a receipt
is not cryptographic attestation of the machine/model.

Raw cues may differ from the line wrapping in the normal SRT, but preserve the
decoder result. No inference quality verdict is assigned automatically. A catalog
card using another preferred format twin is a different exact ID until explicitly
mapped; IDs are not silently collapsed to creator/stem.

Receipt capture must succeed before atomic SRT publication. This prevents a crash
from leaving a partial SRT that a later job mistakes for completed work. A receipt
can therefore exist even if final SRT publication fails; it remains reviewable.
Outbox files are never automatically deleted or auto-accepted.

## One long recording across several workers

Use candidate mode explicitly. It divides one selected recording into bounded
chunks, keeps every completed worker receipt, and merges their timings into one
review candidate. The default is five-minute chunks, with at most 64 chunks.
The per-chunk maximum is 15 minutes. Every worker needs the updated ASR source
loaded before capture; merely copying a Python file does not update a running
worker. No existing worker or schedule is activated by this source release.

For a NAS coordinator with two GPU workers, replace the uppercase placeholders:

```sh
python cluster_run.py --mode intratask --root /media \
  --file '/media/SELECTED_CREATOR/SELECTED_WORK.m4a' --no-local \
  --candidate-worker http://FIRST_WORKER_LAN_IP:8009 \
  --candidate-worker http://SECOND_WORKER_LAN_IP:8009 \
  --candidate-outbox /app/_data/ai-candidate-inbox \
  --candidate-job /app/_data/ai-candidate-jobs/SELECTED_JOB \
  --candidate-only
```

Use literal private numeric IP addresses. `--candidate-only` keeps normal
subtitles unchanged. Candidate mode uses the explicitly selected workers, not
the old auto-discovery roster. Each lane runs one request at a time. This is
parallel transcription of audio excerpts; it does not combine GPU memory for
one LLM. Current chunk transcription is Japanese.

The job writes a `RESUME.md`, `state.json`, and individual chunk receipts under
the selected job directory before/after work. For a stopped job, repeat the same
command with `--resume`. Confirmed chunks are reused. If a sent request lacks a
confirmed result, ordinary resume stops; `--retry-uncertain` explicitly allows
another attempt. The first request may already have consumed GPU work. Changed
source or processing settings require a new job, not silently mixed results.

Import the returned final `.candidate.json` with the collector command above.
Failed or missing chunks cannot produce a completed merged candidate. A fully
decoded chunk with no returned words is retained as **zero cues**, which is not
proof of silence; whispering, nonverbal audio, or cleanup may explain it. A work
with zero cues in every chunk does not become a completed transcription.

The review result shows one model identity when every chunk reports that same
model/runtime/revision, or an explicit mixed-model label otherwise. Revision
`unknown` remains unknown. Exact per-chunk identities and receipts remain in the
local evidence envelope. Cue IDs such as `c0001.3` mean the third returned cue
from the second chunk, so provenance survives offsetting and sorting.

Fixed chunk boundaries can cut a phrase. Capture preserves the worker's existing
postprocessing, including tail cleanup applied per chunk; these are not raw,
unfiltered decoder tokens or proof of equivalence to a whole-file run. Equal
adjacent words are kept. Small end overshoots from timing cleanup are clamped to
the chunk's actual duration and recorded. Larger out-of-bounds cues, incomplete
WAV extraction, model mismatch, or changed audio stop completion.

Canonical playback subtitles change only when explicitly running capture without
`--candidate-only`; a review judgment never performs that publication. Keep the
job and outbox until you have imported and reviewed the result. Retention is
bounded per job; there is no automatic deletion or collector schedule.

For an already parked whole-file job, see
[Resume one parked transcription](ai-queue-replay.md). Its explicit replay keeps
the row's original capture settings and recovers confirmed receipts without
repeating inference. A fresh library scan does not replay parked-row settings.
