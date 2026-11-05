#!/usr/bin/env python3
r"""
retrigger_pipeline.py -- manual per-work retrigger of the existing ASR -> resegment -> translate
chain (issue #111, the library Manage bar's "re-run pipeline" button).

NOT a new pipeline: this just shells out to the SAME scripts process_creator.py / the overnight
arc already call (fw_transcribe.py via a generated config, translate_subs.py [refreshes the BASE
en.srt -- without this a force re-transcribe leaves it translating the OLD ja.srt content, and
verify_translations.py misreports the work as DEAD], resegment_subs.py --translate [shells to
translate_subs.py again for the rseg pair], verify_translations.py, eta.py) -- scoped to SPECIFIC
work ids instead of a whole creator, and always FORCING a re-run (this is a manual retry button
for a work whose subs came out wrong, not a skip-if-done batch job like dispatch_transcribe.py/
process_creator.py use for "process anything new").

Launched DETACHED by Show-SubtitlerLog.ps1's Invoke-LibRetrigger (Start-Process, same idiom as
Invoke-AiChat) so the single-threaded HTTP listener never blocks on GPU-length work. Writes
progress to _jobs/<job>.log and flips _jobs/<job>.json's status to done/failed when finished --
same job-record shape ai_console.py's launch()/_exec() use, so this shows up in the existing
"ai jobs" console panel (Get-AiJobs) for free; no new UI plumbing needed to see it running.

Usage:
  python retrigger_pipeline.py --file <args.json> --job <jobid>

args.json: {"ids": ["Creator\\file.m4a", ...], "wiki": false, "root": "D:\\...\\Asmr"}
"""
import os
import sys
import json
import time
import argparse
import subprocess

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths  # noqa: E402

PY = sys.executable or "python"
JOBS = os.path.join(SUB, "_jobs")
SKILL_DIR = paths.WIKI_SKILL   # optional research_agent.py / local_wiki.py installation


def _log(logf, text):
    logf.write(text.rstrip("\n") + "\n")
    logf.flush()


def _run_stage(logf, cmd, label):
    _log(logf, f"\n=== {label} ===\n$ {' '.join(str(c) for c in cmd)}")
    try:
        p = subprocess.run(cmd, cwd=SUB, stdout=logf, stderr=subprocess.STDOUT, text=True)
        ok = p.returncode == 0
    except Exception as e:
        _log(logf, f"[error] {e!r}")
        ok = False
    _log(logf, f"--- {label}: {'OK' if ok else 'FAILED'} ---")
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True, help="job args JSON: {ids, wiki, root}")
    ap.add_argument("--job", required=True, help="job id (matches _jobs/<job>.json / .log)")
    a = ap.parse_args()

    meta_path = os.path.join(JOBS, f"{a.job}.json")
    log_path = os.path.join(JOBS, f"{a.job}.log")
    args = json.load(open(a.file, encoding="utf-8"))
    ids = args.get("ids") or []
    wiki = bool(args.get("wiki"))
    root = args.get("root") or paths.ROOT

    errors = []
    creators = []
    with open(log_path, "a", encoding="utf-8") as logf:
        _log(logf, f"retrigger job {a.job}: {len(ids)} work(s) requested, wiki={wiki}")
        for wid in ids:
            audio = os.path.normpath(os.path.join(root, wid.replace("/", os.sep)))
            if not os.path.isfile(audio):
                errors.append(f"{wid}: file not found")
                _log(logf, f"[skip] {wid}: not found at {audio}")
                continue
            creator = paths.creator_of(audio)
            if creator not in creators:
                creators.append(creator)
            ja = paths.art(audio, "ja.srt", make=True)

            # stage 1: ASR, force re-transcribe (fw_transcribe.py overwrites its srt_transcribe
            # target unconditionally -- this IS the force, no separate flag needed). Same model/
            # device/compute_type dispatch_transcribe.py's local lane uses.
            cfg = {"model": os.path.join(SUB, "models", "anime-whisper-ct2"), "device": "cuda",
                   "compute_type": "int8_float16", "language": "ja", "tasks": ["transcribe"],
                   "vad": False, "word_timestamps": False,
                   "items": [{"input": audio, "srt_transcribe": ja}]}
            cfgp = os.path.join(JOBS, f"{a.job}-cfg-{len(errors) + len(creators)}.json")
            json.dump(cfg, open(cfgp, "w", encoding="utf-8"), ensure_ascii=False)
            ok = _run_stage(logf, [PY, os.path.join(SUB, "fw_transcribe.py"), cfgp], f"transcribe :: {wid}")
            try:
                os.remove(cfgp)
            except OSError:
                pass
            if not ok:
                errors.append(f"{wid}: transcribe failed")
                continue

            # stage 2: re-derive the BASE en.srt too (ja.srt -> en.srt, timing preserved 1:1).
            # Without this, a force re-transcribe leaves en.srt as a translation of the OLD ja.srt
            # content -- verify_translations.py then compares the fresh ja.srt against that stale
            # en.srt and misreports the work as DEAD (100% "placeholder"), even though the derived
            # rseg pair (stage 3, what the player actually serves) is correct. Found during the
            # item-3b pilot: Creator32_zz's retrigger looked "failed" in verify output despite rseg.en.srt
            # containing genuinely good translations.
            ok = _run_stage(logf, [PY, os.path.join(SUB, "translate_subs.py"), "--path", ja,
                                    "--force"], f"translate (base) :: {wid}")
            if not ok:
                errors.append(f"{wid}: base translate failed")

            # stage 3: resegment + re-derive the EN translation. resegment_subs.py's own --translate
            # flag shells to translate_subs.py internally (--force there too) -- same "reseg" stage
            # process_creator.py's chain uses, just pointed at this one file instead of a whole creator.
            ok = _run_stage(logf, [PY, os.path.join(SUB, "resegment_subs.py"), "--path", ja,
                                    "--force", "--translate"], f"reseg+translate :: {wid}")
            if not ok:
                errors.append(f"{wid}: resegment/translate failed")

        # stage 4: coverage check, once per creator actually touched
        for c in creators:
            _run_stage(logf, [PY, os.path.join(SUB, "verify_translations.py"), "--root", root,
                               "--creators", c], f"verify :: {c}")

        # stage 5: refresh the dashboard ETA tile
        _run_stage(logf, [PY, os.path.join(SUB, "eta.py"), "--root", root], "eta refresh")

        # optional: retry local-AI wiki research for the touched creator(s) -- research_agent.py's
        # discovery pass, then local_wiki.py --refs --force to regenerate the grounded work notes.
        if wiki and creators:
            for c in creators:
                _run_stage(logf, [PY, os.path.join(SKILL_DIR, "research_agent.py"), "--root", root,
                                   "--creators", c, "--rounds", "2"], f"wiki research :: {c}")
                _run_stage(logf, [PY, os.path.join(SKILL_DIR, "local_wiki.py"), "--root", root,
                                   "--creators", c, "--refs", "--force"], f"wiki build :: {c}")

        _log(logf, f"\n=== retrigger job {a.job} DONE. {len(errors)} error(s) ===")

    try:
        meta = json.load(open(meta_path, encoding="utf-8"))
    except Exception:
        meta = {"id": a.job, "skill": "retrigger-pipeline"}
    meta["status"] = "failed" if errors else "done"
    meta["ended"] = time.strftime("%Y-%m-%d %H:%M:%S")
    meta["exit"] = 1 if errors else 0
    meta["errors"] = errors
    json.dump(meta, open(meta_path, "w", encoding="utf-8"), ensure_ascii=False)

    try:
        os.remove(a.file)
    except OSError:
        pass


if __name__ == "__main__":
    main()
