#!/usr/bin/env python3
r"""
process_creator.py -- ONE manual command to run the whole AI pipeline on a single creator folder.

The "I added a new creator, process it" button, offline, no Claude in the loop. Drop a creator's
audio under the library root, then:

    python process_creator.py "Creator23 クリエイター23"          # full chain
    python process_creator.py "Creator23 クリエイター23" --dry-run  # show the plan + what's already done
    python process_creator.py --list                          # creators with unprocessed work
    python process_creator.py "X" --steps transcribe,reseg    # just some stages

Stages (each shells to the existing, resumable tool; skip-if-done is the tools' own job):
    1. index      analyze_audio.py   -- metadata + tags into _wiki/audio_index.json
    2. transcribe dispatch_transcribe.py -- JA subtitles (GPU; needs the ASR model)
    3. reseg      resegment_subs.py --translate -- natural cue timing + EN via the local LLM

Everything writes to the derived mirror (_data/derived/); originals are never touched. GPU stages
run serially. This is the CLI face of the ML sub-app: the same steps a future watch-folder daemon
would run per work, exposed as a manual command you can run by hand any time.
"""
import os, sys, subprocess, argparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

SUB = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable or "python"
OLLAMA = os.environ.get("SASAYAKI_LLM", "http://localhost:11434/v1")

AUD = paths.AUD


def creator_dir(name):
    d = os.path.join(paths.ROOT, name)
    return d if os.path.isdir(d) else None


def audio_files(name):
    d = creator_dir(name)
    if not d:
        return []
    out = []
    for dp, dns, fs in os.walk(d):
        for f in fs:
            if os.path.splitext(f)[1].lower() in AUD and ".subbed." not in f:
                out.append(os.path.join(dp, f))
    return out


def status(name):
    """(n_audio, n_ja, n_rseg, n_en) for a creator -- what's already done."""
    auds = audio_files(name)
    ja = sum(1 for a in auds if paths.find_sub(a, "ja.srt"))
    rseg = sum(1 for a in auds if paths.find_sub(a, "rseg.ja.srt"))
    en = sum(1 for a in auds if paths.find_sub(a, "rseg.en.srt") or paths.find_sub(a, "en.srt"))
    return len(auds), ja, rseg, en


def list_creators():
    print(f"{'creator':44} {'audio':>6} {'ja':>5} {'rseg':>5} {'en':>5}   next")
    print("-" * 84)
    for name in sorted(os.listdir(paths.ROOT)):
        d = os.path.join(paths.ROOT, name)
        if not os.path.isdir(d) or name in paths.SKIP or name.startswith((".", "_")) or name == "DLsite":
            continue
        n, ja, rseg, en = status(name)
        if n == 0:
            continue
        nxt = "transcribe" if ja < n else ("reseg+translate" if rseg < ja else "done")
        flag = "" if nxt == "done" else "  <--"
        print(f"{name[:44]:44} {n:6} {ja:5} {rseg:5} {en:5}   {nxt}{flag}")


def run(cmd, label):
    print(f"\n=== {label} ===\n$ {' '.join(str(c) for c in cmd)}")
    r = subprocess.run(cmd, cwd=SUB)
    ok = r.returncode == 0
    print(f"--- {label}: {'OK' if ok else 'exit ' + str(r.returncode)} ---")
    return ok


def wait_transcription(name, target, poll=30, stall=6):
    """dispatch_transcribe.py launches ASYNC background lanes and returns immediately, so we must
    WAIT for the ja.srt count to reach `target` before the reseg stage (else reseg runs on an empty
    library). Poll status(); proceed when all transcribed, or after `stall` polls with no progress
    (a genuinely stuck/failed file shouldn't hang the whole run forever)."""
    import time
    print(f"\n=== waiting for transcription ({target} files) ===")
    last, flat = -1, 0
    while True:
        ja = status(name)[1]
        print(f"    transcribed {ja}/{target} ...")
        if ja >= target:
            print("    transcription complete."); return True
        flat = flat + 1 if ja == last else 0
        if flat >= stall:
            print(f"    no progress for {stall} polls -- proceeding with {ja}/{target} (rest may have failed)."); return ja > 0
        last = ja
        time.sleep(poll)


STAGES = ["index", "transcribe", "reseg"]


def process(name, steps, dry, api):
    if not creator_dir(name):
        print(f"no folder '{name}' under {paths.ROOT}"); return 2
    n, ja, rseg, en = status(name)
    print(f"'{name}': {n} audio  |  ja {ja}/{n}  rseg {rseg}/{n}  en {en}/{n}")
    plan = []
    if "index" in steps:
        plan.append(("index", [PY, os.path.join(SUB, "analyze_audio.py"), "--creators", name]))
    if "transcribe" in steps and ja < n:
        plan.append(("transcribe", [PY, os.path.join(SUB, "dispatch_transcribe.py"), "--creators", name]))
    elif "transcribe" in steps:
        print("  transcribe: all audio already has ja.srt -- skipping")
    if "reseg" in steps and rseg < n:   # run if any track lacks rseg
        plan.append(("reseg+translate", [PY, os.path.join(SUB, "resegment_subs.py"),
                                          "--creator", name, "--translate", "--api", api]))
    elif "reseg" in steps:
        print("  reseg: all tracks already resegmented -- skipping")
    if dry:
        print("\nPLAN (dry-run):")
        for lbl, cmd in plan:
            print(f"  {lbl:16} {' '.join(str(c) for c in cmd)}")
        if not plan:
            print("  (nothing to do -- creator is fully processed)")
        return 0
    for lbl, cmd in plan:
        if not run(cmd, lbl):
            print(f"\nSTOPPED at '{lbl}' (nonzero exit). Fix, then re-run -- earlier stages skip themselves.")
            return 1
        if lbl == "transcribe":                       # dispatch_transcribe is async -> block until done
            wait_transcription(name, n)
    n2, ja2, rseg2, en2 = status(name)
    print(f"\nDONE '{name}': ja {ja2}/{n2}  rseg {rseg2}/{n2}  en {en2}/{n2}")
    return 0


def main():
    ap = argparse.ArgumentParser(description="Run the AI pipeline on one creator folder.")
    ap.add_argument("creator", nargs="?", help="creator folder name under the library root")
    ap.add_argument("--list", action="store_true", help="list creators + what stage they need next")
    ap.add_argument("--dry-run", action="store_true", help="show the plan, run nothing")
    ap.add_argument("--steps", default=",".join(STAGES), help="comma list: index,transcribe,reseg")
    ap.add_argument("--api", default=OLLAMA, help="local LLM endpoint for translation")
    a = ap.parse_args()
    if a.list:
        list_creators(); return
    if not a.creator:
        ap.print_help(); return
    steps = [s.strip() for s in a.steps.split(",") if s.strip()]
    sys.exit(process(a.creator, steps, a.dry_run, a.api))


if __name__ == "__main__":
    main()
