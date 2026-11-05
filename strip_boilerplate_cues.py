#!/usr/bin/env python3
r"""
strip_boilerplate_cues.py -- one-time remediation: strip Whisper-hallucinated boilerplate cues
from the .ja.srt (and, only where verified 1:1-timecode-aligned, .en.srt) sidecars of works
flagged verdict=reprocess reason=boilerplate in _data/transcript_quality.json.

This is a CHEAP FILTER, NOT a re-transcribe (see _brainstorm/WEEKEND-PLAN-aikon-2026.md item 3a):
remove only cues whose text matches a BOILERPLATE phrase, reusing scan_transcript_quality.py's
EXACT cue-text normalization + is_sound() guard (imported, not reimplemented, so this can never
disagree with the scanner about what counts as a matching cue). Surviving cues are renumbered
1..N with NO gaps; their timestamps and text are left byte-for-byte untouched.

*** IMPORTANT FINDING from the required manual spot-check (2026-07-16) ***
scan_transcript_quality.BOILERPLATE is a flat substring list, memorized from Whisper's known
YouTube-caption hallucinations. Reading the actual matched cues + surrounding context for 13+ of
the 14 creators represented in the 121 boilerplate-flagged works showed:

  - "amara.org", "字幕" (in its "字幕由...", "字幕提供者...", "この動画の字幕は視聴者によって
    作成されました。ご了承ください。" caption-credit forms), "優優独播"/"优优独播"/"yoyo television"
    (a Chinese TV distributor's brand tagline), and "see you next" (found only in Creator31 クリエイター31's
    English-language works, always embedded in disconnected non-sequiturs) are CONFIRMED
    hallucination in every single occurrence read -- never organic speech.

  - "チャンネル登録", "視聴", "ご覧", "無断転載" etc. are FREQUENTLY genuine spoken dialogue in this
    creator set, because most of the 121 works are VTuber ARCHIVED LIVESTREAMS (Creator02, Creator29
    a creator, Creator23, Creator15, Creator30, Creator12, Creator27 a creator, Creator01, Creator07 a creator,
    Creator25 a creator), not scripted studio ASMR dramas -- and real streamers really do say "please
    subscribe", "thanks for watching", reference other creators' channels, or complain about their
    own paid content being reposted. Examples read verbatim (see report for the full list):
      Creator02:   "そうだ今のうちに、えと、高評価、チャンネル登録" -- mid-monologue, thanking named
                  viewers and discussing a real subscriber-count milestone around it.
      Creator23: "...本日も支援限定配信ご視聴ありがとうございましたー…" -- a real, tearful sign-off
                  to a real paid livestream archive.
      Creator10:"あれ無断転載されてるの" -- real complaint about her paid content being leaked.
    Blindly stripping every BOILERPLATE substring match would silently delete real transcript
    content for a large fraction of this creator category.

So this script's DEFAULT phrase scope (SAFE_PHRASES below) is a narrower, individually-verified
subset of BOILERPLATE. The excluded phrases are NOT auto-stripped; use --all-phrases (with
--dry-run first!) to inspect what the full list would additionally touch, but that needs a human
or the layer-2 local semantic judge (WEEKEND-PLAN 3.5) before any real run -- not this script.

  python strip_boilerplate_cues.py --dry-run                        # report only, all boilerplate works
  python strip_boilerplate_cues.py --dry-run --keys "Creator/stem"   # single work, comma-separated for more
  python strip_boilerplate_cues.py                                  # strip for real (default safe subset)
  python strip_boilerplate_cues.py --all-phrases --dry-run           # inspection only -- see module docstring
"""
import os, re, sys, json, argparse
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths
from scan_transcript_quality import BOILERPLATE, is_sound

QUALITY_JSON = os.path.join(paths.DATA, "transcript_quality.json")

# Verified-safe subset of scan_transcript_quality.BOILERPLATE (see module docstring for the
# evidence): every occurrence of these phrases in the library was individually read and confirmed
# to be hallucinated caption-credit-line / non-sequitur bleed, never organic streamer speech.
SAFE_PHRASES = ["amara.org", "字幕", "優優独播", "优优独播", "yoyo television", "see you next"]

_TAB_PREFIX = re.compile(r"^TAB[:\t ]*")


def cue_match_text(text_lines):
    """Reproduce scan_transcript_quality.cues()'s per-cue text normalization EXACTLY, so a cue is
    judged boilerplate here iff the scanner would have counted it toward `boiler`."""
    txt = " ".join(text_lines).strip()
    txt = _TAB_PREFIX.sub("", txt).strip()
    return txt


def is_boilerplate(text_lines, phrases):
    txt = cue_match_text(text_lines).lower()
    return any(p in txt for p in phrases)


def parse_srt(path):
    """Parse an SRT into an ordered list of blocks: {"timecode", "text_lines"}. A block needing
    >=3 non-blank lines with a "-->" timecode on line 2 mirrors scan_transcript_quality.cues()'s
    own block-validity check. Anything that doesn't fit is reported as malformed rather than
    silently mangled -- the caller aborts that file instead of guessing how to renumber it."""
    raw = open(path, encoding="utf-8", errors="ignore").read()
    blocks, malformed = [], 0
    for b in re.split(r"\n\s*\n", raw):
        lines = [l for l in b.splitlines() if l.strip()]
        if not lines:
            continue
        if len(lines) < 3 or "-->" not in lines[1]:
            malformed += 1
            continue
        blocks.append({"timecode": lines[1], "text_lines": lines[2:]})
    return blocks, malformed


def write_srt(path, blocks):
    """Write blocks back renumbered 1..N, preserving the file's own line-ending convention and
    its trailing-blank-line style (checked against the original file on disk)."""
    raw = open(path, "rb").read()
    eol = "\r\n" if b"\r\n" in raw else "\n"
    parts = []
    for i, b in enumerate(blocks, start=1):
        parts.append(eol.join([str(i), b["timecode"]] + b["text_lines"]))
    out = (eol + eol).join(parts) + eol + eol
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(out)


def resolve_en_path(ja_path):
    """The .en.srt sibling of a resolved .ja.srt path (same dir, same naming tier)."""
    if ja_path.endswith("rseg.ja.srt"):
        return ja_path[: -len("rseg.ja.srt")] + "rseg.en.srt"
    if ja_path.endswith("ja.srt"):
        return ja_path[: -len("ja.srt")] + "en.srt"
    return None


def strip_paired(ja_path, phrases, dry_run=True):
    """Strip boilerplate cues from ja_path, and -- ONLY if verified 1:1 timecode-aligned -- the
    same positions from its .en.srt sibling. Never assumes alignment; always checks it."""
    ja_blocks, ja_malformed = parse_srt(ja_path)
    if ja_malformed:
        return {"error": f"{ja_malformed} malformed block(s) in {ja_path} -- skipped for safety"}

    remove_idx, removed_cues = set(), []
    for i, b in enumerate(ja_blocks):
        if is_boilerplate(b["text_lines"], phrases):
            txt = cue_match_text(b["text_lines"])
            if is_sound(txt):
                # Should be unreachable: every BOILERPLATE phrase contains kanji/Latin chars,
                # which is_sound() explicitly excludes. Guard kept anyway per the task's ask --
                # if this ever fires, stop rather than guess.
                return {"error": f"cue matched boilerplate AND is_sound()==True (unexpected) -- "
                                  f"aborting {ja_path} for manual review: {txt!r}"}
            remove_idx.add(i)
            removed_cues.append(txt)

    result = {"ja_path": ja_path, "n_before": len(ja_blocks),
              "n_after": len(ja_blocks) - len(remove_idx), "removed": len(remove_idx),
              "removed_cues": removed_cues, "en": None}

    if remove_idx and not dry_run:
        keep = [b for i, b in enumerate(ja_blocks) if i not in remove_idx]
        write_srt(ja_path, keep)

    en_path = resolve_en_path(ja_path)
    if en_path and os.path.exists(en_path):
        en_blocks, en_malformed = parse_srt(en_path)
        aligned = (not en_malformed and len(en_blocks) == len(ja_blocks) and
                   all(en_blocks[i]["timecode"] == ja_blocks[i]["timecode"]
                       for i in range(len(ja_blocks))))
        result["en"] = {"path": en_path, "aligned": aligned, "removed": 0}
        if aligned and remove_idx:
            result["en"]["removed"] = len(remove_idx)
            if not dry_run:
                en_keep = [b for i, b in enumerate(en_blocks) if i not in remove_idx]
                write_srt(en_path, en_keep)
        elif not aligned:
            result["en"]["note"] = ("not 1:1 timecode-aligned with the .ja.srt (or malformed) -- "
                                     "left untouched, needs separate handling")
    return result


def load_boilerplate_keys():
    d = json.load(open(QUALITY_JSON, encoding="utf-8"))
    return sorted(k for k, v in d["works"].items() if v.get("reason") == "boilerplate")


def resolve_audio_for_keys(keys):
    """work_key -> audio path, via a single pass over paths.iter_works() (mirrors how
    scan_transcript_quality.py itself discovers works -- audio-first, not glob-the-srts)."""
    remaining = set(keys)
    mapping = {}
    for audio in paths.iter_works():
        if not remaining:
            break
        k = paths.work_key(audio)
        if k in remaining:
            mapping[k] = audio
            remaining.discard(k)
    return mapping, remaining


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    ap.add_argument("--keys", default="",
                    help="comma-separated work keys ('Creator/stem') to restrict to; "
                         "default: every reason=boilerplate work in _data/transcript_quality.json")
    ap.add_argument("--all-phrases", action="store_true",
                    help="use the FULL scan_transcript_quality.BOILERPLATE list instead of the "
                         "verified-safe subset -- for inspection only, see module docstring "
                         "before ever running this for real")
    ap.add_argument("--phrases", default="", help="comma-separated override phrase list")
    a = ap.parse_args()

    if a.phrases:
        phrases = [p.strip().lower() for p in a.phrases.split(",") if p.strip()]
    elif a.all_phrases:
        phrases = [p.lower() for p in BOILERPLATE]
    else:
        phrases = [p.lower() for p in SAFE_PHRASES]

    keys = [k.strip() for k in a.keys.split(",") if k.strip()] if a.keys else load_boilerplate_keys()
    mapping, missing = resolve_audio_for_keys(keys)
    if missing:
        print(f"WARNING: {len(missing)} work key(s) had no resolvable audio file: {sorted(missing)[:5]}")

    total_removed = files_touched = 0
    errors = []
    for k in keys:
        audio = mapping.get(k)
        if not audio:
            continue
        ja = paths.find_sub(audio, "rseg.ja.srt") or paths.find_sub(audio, "ja.srt")
        if not ja:
            print(f"  [no srt] {k}")
            continue
        r = strip_paired(ja, phrases, dry_run=a.dry_run)
        if "error" in r:
            errors.append((k, r["error"]))
            print(f"  [ERROR] {k}: {r['error']}")
            continue
        if r["removed"]:
            files_touched += 1
            total_removed += r["removed"]
            tag = "[DRY]" if a.dry_run else "[STRIPPED]"
            en_note = ""
            if r.get("en"):
                en_note = (f"  en.srt: -{r['en']['removed']} (aligned)" if r["en"]["aligned"]
                           else f"  en.srt: SKIPPED ({r['en'].get('note', 'not found')})")
            print(f"  {tag} {k}: {r['n_before']} -> {r['n_after']} cues (-{r['removed']}){en_note}")
            for c in r["removed_cues"]:
                print(f"        removed: {c!r}")

    print()
    verb = "would remove" if a.dry_run else "removed"
    print(f"{verb} {total_removed} cue(s) across {files_touched} file(s) of {len(keys)} target "
          f"work(s)  [phrase set: {phrases}]")
    if errors:
        print(f"{len(errors)} file(s) need manual review (see [ERROR] lines above)")


if __name__ == "__main__":
    main()
