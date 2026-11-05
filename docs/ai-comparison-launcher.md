# Try a model on one subtitle sample
#AI_written

1. In Library, open a work's menu → **Compare AI outputs** → **Translation**.
2. Expand **Generate a translation sample**, then **Check source & models**.
3. Choose a saved comparison connection or an app model and cue range. The default is 24 cues; the maximum
   is 60. **Generate sample** starts the job on the NAS.
4. When it finishes, choose **Show saved sample**. Listen at its cues and record
   your judgments. Your regular subtitles stay unchanged.

To compare models independently, keep the same source and cue range, change the
model and generate another direct translation. To test a two-model workflow,
choose **Revise this run** under your chosen candidate, then choose the connection
that should revise it. Its source language and exact cue range are copied for you.
You can also select a matching draft under **Comparison method**. After completion,
**Show saved sample** opens the revision on A and its actual parent on B, even when
the parent is outside the newest page of runs. Refreshing and paging preserve your
chosen A/B pair. A direct translation preserves your selected baseline.

**Paused** means some batches are saved, but the selected sample is unfinished.
Choose **Continue sample** to run the next part. Each click allows two batches and
a two-minute local worker budget. Only one comparison job runs at a time.
If the last model request has an uncertain result, a separate retry checkbox is
required. A stopped client does not prove the model server stopped processing its
last request. Reloading the page or checking progress never starts a model call.

**Sample complete** covers only the selected cues. It does not mean the full work
has been translated or that the translation is correct. Input hashes, original
cue IDs/times, model identity, direct/revision relationship and your judgments
remain attached to the saved result. Runtime/revision metadata stays `unknown`
where it has not been established.

## Local setup

In **Settings → Comparison connections**, add a name, API endpoint and exact model
ID for each server/model pair. **List models** queries that endpoint only when you
click it; it does not load a model or start generation. Save the connections,
then choose one on the comparison page. The same model ID on two machines remains
two separate choices. Up to eight connections are supported.

These connections are independent of the app's translation/revision/Chinese fields.
Existing app model choices continue to work. A named comparison job remains bound
to its chosen connection; changing another connection or the global settings does
not reroute it. Renaming a connection is safe; changing its model/auth or deleting it
blocks continuation of an unfinished job. The job retains the name used at launch.

Generation requires a local numeric-IP
OpenAI-compatible endpoint (`localhost` becomes `127.0.0.1`); public hosts,
redirects and inherited proxies are refused. No automatic model download or
cloud fallback is performed. **Localhost means the Sasayaki server/container, not
your browser's PC.** Use the other PC's LAN IP address. To change a saved endpoint,
remove its connection and add a new one; credentials cannot follow an old ID to a
different address.

For a named endpoint requiring a key, select **Requires an API key**, enter its
model ID manually, and save it. **Server key setup** shows the unique environment
variable to configure in the Sasayaki app's local deployment; restart the app after
adding it. Missing keys disable that connection for generation. Each connection
uses only its own key; the value never enters the browser or job metadata. The
legacy app model choices continue to use `SASAYAKI_CANDIDATE_API_KEY`. Key rotation
does not change the job's model/source identity.

If another tab saves connections while you edit, a stale save preserves your form
and asks you to explicitly reload. Source subtitle changes require a fresh sample.

Jobs and exact response receipts stay under the authoritative app data directory.
There is no automatic cleanup or acceptance. Retention limits stop new jobs
before unbounded growth; existing evidence is preserved for owner review.
This button currently handles subtitle translation and revision. ASR, research
and sound scan capture are described in [the worker guide](ai-worker-candidates.md)
and [the evidence guide](ai-evidence-candidates.md).
