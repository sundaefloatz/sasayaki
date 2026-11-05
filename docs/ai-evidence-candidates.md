# Compare what each AI actually did
#AI_written

Keep a separate candidate for each run, then compare it in **Library → card menu
→ Compare AI outputs**. Listening and your judgment decide quality. Accepting a
candidate records a review; it does **not** replace playback subtitles, research,
or sound cues.

| Role | Evidence | What to judge |
|---|---|---|
| Transcription | ASR heard audio | Words, omissions and timing |
| Translation | An LLM read subtitles | Meaning, naturalness and missing lines |
| Research | An LLM read supplied text/metadata | Grounding and unsupported claims |
| Sound cues | Acoustic detection, or explicitly labeled text inference | Whether the sound exists and when |

The new sound adapter uses **CLAP**, independently of the Qwen/vLLM endpoint.
The new context adapter produces a **preprocessing brief** from titles, creator
material and sidecar metadata. It neither hears audio nor performs a fresh web
search. A text suggestion about a sound is not acoustic detection.

These are opt-in source integrations, not a completed model-quality benchmark.
No inference job, schedule, transfer or model download is activated by publishing
the files. Use the updated source in an existing local Python environment with
its dependencies. CLAP must already be cached; candidate mode forbids downloads.
Running processes must load the updated source before using it.

## One selected file, candidate only

Run these yourself in the local environment that can access the selected media.
Examples use a Linux shell from the Sasayaki checkout. Adjust the library/outbox
paths and exact relative file ID for that machine; preserve the extension and
case. Choose a short file first: `--limit 1` limits files, not audio duration or
total runtime. Keep media, receipts and outputs local.

```sh
export SASAYAKI_ROOT='/media'
WORK_ID='Creator/Album/Track.flac'
OUTBOX='/app/_data/ai-candidate-inbox'

python trigger_scan.py --id "$WORK_ID" --limit 1 \
  --candidate-outbox "$OUTBOX" --candidate-only
```

This scans the selected file and leaves `triggers.json` unchanged. Device choice
uses the existing Torch runtime unless you supply `--device`. Successful no-hit
scans retain decoded duration and scored/skipped window counts, without invented
cues. Silence-gated windows may all be skipped. “No detections” means this scan
found no retained events; it does not prove silence or absence of every sound.
CLAP's relative class scores are uncalibrated, not event probabilities.

For a context brief, set `MODEL_API` yourself to the existing local server's
numeric-IP OpenAI-compatible `/v1` endpoint. Do not assume the NAS can reach the
desktop endpoint. The model ID below is an example for the existing Qwen setup;
use the exact ID served by your selected endpoint.

```sh
: "${MODEL_API:?Set MODEL_API to your existing local numeric-IP /v1 endpoint}"
MODEL_ID='qwen3.8-27b'
PATHS_FILE='/app/_data/ai-candidate-one.txt'
printf '%s\n' "$SASAYAKI_ROOT/$WORK_ID" > "$PATHS_FILE"

python context_pack.py --root "$SASAYAKI_ROOT" \
  --paths-file "$PATHS_FILE" --limit 1 \
  --candidate-outbox "$OUTBOX" --candidate-only \
  --candidate-endpoint "$MODEL_API" --candidate-model "$MODEL_ID" \
  --candidate-endpoint-id desktop3090-vllm --candidate-runtime vllm
```

The paths file above is replaced with that one selected path. Choose an unused
filename if it already exists. `context.json` stays unchanged. If authentication
is required, add `--candidate-api-key-env SASAYAKI_LOCAL_API_KEY` after setting
that environment variable locally; do not put the key in the command or notes.
Capture rejects public endpoints and redirects, bypasses proxies, and requires
matching same-response model IDs. Cached briefs and title-only fallbacks are not presented
as fresh model results.

Runtime labels are configured claims. Revisions stay `unknown` unless the local
CLAP config supplies a commit or you know the context model's exact revision and
pass `--candidate-model-revision`. A model name alone does not establish weights.

## Import only the selected receipts on the NAS

If generated elsewhere, copy only your chosen `.candidate.json` files to the NAS
inbox through your existing authenticated connection. Do not synchronize the
SQLite database. Run the collector in the authoritative NAS app, using its real
data root:

```sh
python collect_ai_candidates.py \
  --inbox /app/_data/ai-candidate-inbox --data-root /app/_data \
  --receipt 0123456789abcdef0123456789abcdef.candidate.json
```

Replace that example filename with the exact selected receipt basename; repeat
`--receipt` for another selected file. There is no inbox scan. Console output is
counts only. An adjacent `.ack.json` binds the envelope, payload and stored
artifact. Identical retries verify the existing record; conflicts stay pending.
Both existing ASR receipts and new evidence receipts are supported. The Linux
guard does not authenticate the NAS: do not point another Linux/WSL machine at a
new production store. `--synthetic` is for isolated fixture tests only.

Compare runs with matching input hashes and the same role. A revision of another
model's result is a dependent run, not an independent translation. Capture and
import validate structure and provenance consistency, not correctness; there is
no automatic acceptance or canonical promotion. See also
[the worker guide](ai-worker-candidates.md) for ASR and translation entry points.
