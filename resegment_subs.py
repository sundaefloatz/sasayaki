#!/usr/bin/env python3
r"""
resegment_subs.py -- Step 1: fix the 30s-block / SFX-onomatopoeia-wall problem.

Post-processes machine .ja.srt files (anime-whisper no-VAD output) NON-DESTRUCTIVELY.
Writes .rseg.ja.srt siblings. NEVER overwrites originals, NEVER touches DLsite official subs.

Three passes per cue (the only new logic is the SFX collapse; rest reuses split_cues.py):
  1. Ono wall collapse: カリカリカリカリ... -> カリカリ  (one cue across the span)
  2. SFX-list dedup:   はぁ…すぅ…はぁ…ちゅっ -> はぁ / すぅ / ちゅっ (3 timed cues)
  3. Long speech split: reuses split_cues.split_text() at sentence boundaries + ♡
  Timestamps redistributed proportionally by char count.

Calibrated to the professional DLsite fine-subset target: median ~4.6s/cue, ~28 chars/cue.

Usage:
  python resegment_subs.py --dry-run                          # preview stats, no writes
  python resegment_subs.py --creator "Creator23 クリエイター23"   # one creator
  python resegment_subs.py --path <file.ja.srt>               # one file
  python resegment_subs.py                                     # whole library
  python resegment_subs.py --translate                         # + re-derive .rseg.en.srt
  python resegment_subs.py --force --translate                 # overwrite + translate all
"""
import os, re, sys, glob, json, time, argparse, subprocess, statistics

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths
from paths import ROOT, DATA, DERIVED, sidecar_art as _sidecar_art
TRANSLATE_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "translate_run.log")
SKIP = {"_data", "_wiki", "Sasayaki", "_secrets", "_remote", "covers", "models",
        "DLsite", "_font_backup"}
SUB = os.path.dirname(os.path.abspath(__file__))
SUFFIX = ".rseg"
SFX_CAP_SEC = 4.0      # orphan SFX (only content in a 30s window) capped to this; a breath ≠ 30s

import split_cues as SC          # parse_srt:17  split_text:37  fmt:58
import asmr_radar                # sfx_vocab():53

_SEP = re.compile(r'[…。、！？!?♡\s]+')


def sfx_vocab_all():
    breath, trig = asmr_radar.sfx_vocab()
    return breath | trig


# ---------------------------------------------------------------------------
# Onomatopoeia wall detection
# ---------------------------------------------------------------------------

def is_ono_wall(bare):
    """True if stripped text is dominated by character-level repetition of a short pattern."""
    if len(bare) < 8:
        return False
    freq = {}
    for c in bare:
        freq[c] = freq.get(c, 0) + 1
    top_freq = max(freq.values())
    if top_freq / len(bare) > 0.5:       # single char >50% (e.g. カカカカカ)
        return True
    for n in (2, 3):                      # 2- or 3-char unit repeats densely
        unit = bare[:n]
        count = 0
        i = 0
        while i + n <= len(bare):
            if bare[i:i+n] == unit:
                count += 1
                i += n
            else:
                i += 1
        if count >= 4 and count * n >= 0.5 * len(bare):
            return True
    return False


def extract_ono_unit(bare):
    """Return the repeating unit of an ono-wall cue (shortest that appears ≥3×)."""
    for n in (2, 3, 4):
        if len(bare) < n * 3:
            continue
        unit = bare[:n]
        count = 0
        i = 0
        while i + n <= len(bare):
            if bare[i:i+n] == unit:
                count += 1
                i += n
            else:
                i += 1
        if count >= 3:
            return unit
    # fallback: first 4 chars
    return bare[:4] if len(bare) >= 4 else bare

# ---------------------------------------------------------------------------
# Core resegmentation
# ---------------------------------------------------------------------------

def is_kana_token(t):
    return bool(t and re.match(r'^[ぁ-ゟ゠-ヿ]+$', t))


def _split_repeated_kana(token):
    """If a single pure-kana token is a dense repetition of a short unit (e.g.
    'はぁむはむはむはむ' -> ['はぁむ','はぁむ','はぁむ','はぁむ']), return the split list; else None.
    Catches SFX runs that contain no … separator so the SFX-list tokenizer kept them as one
    fat token -- without this they'd inherit the full 30s parent span as a single cue.
    Tries each starting offset 0..n-1 so a leading partial ('はぁ' before the real 'むは'×N
    unit in 'はぁむはむはむ…') doesn't block detection."""
    if len(token) < 6 or not is_kana_token(token):
        return None
    for n in (2, 3, 4):
        if len(token) < n * 3:
            continue
        for offset in range(n):
            if offset + n * 3 > len(token):
                break
            unit = token[offset:offset+n]
            count = 0
            i = offset
            while i + n <= len(token) and token[i:i+n] == unit:
                count += 1
                i += n
            covered = count * n
            # ≥3 clean reps AND covers most of the token from this offset
            if count >= 3 and offset + covered >= len(token) - n:
                head = token[:offset] if offset else ""
                tail = token[offset + covered:]
                units = [unit] * count
                # A head/tail shorter than the unit itself (e.g. a dangling single mora left
                # over because the run doesn't divide evenly by n) isn't a real standalone
                # burst -- fold it into the nearest whole unit instead of emitting it as its
                # own orphan cue (this produced a bare 'む'/'す' cue in practice).
                if head and len(head) < n:
                    units[0] = head + units[0]
                    head = ""
                if tail and len(tail) < n:
                    units[-1] = units[-1] + tail
                    tail = ""
                parts = ([head] if head else []) + units + ([tail] if tail else [])
                return [p for p in parts if p]
    return None


def resegment_cue(text, sfx_all, maxchars):
    """Return a list of output text segments for one input cue."""
    text = text.strip()
    if not text:
        return []

    bare = _SEP.sub('', text)

    # --- Pass 1: onomatopoeia wall collapse ---
    # Only collapse a TRUE wall -- a run with NO internal … / 、 / sentence separators.
    # 'どんどん…どんどん…どんどん' is three SEPARATE bursts (the … marks the gaps), not a
    # wall; stripping … first (as `bare` does) made it look like 'どんどんどんどんどんどん'
    # and collapsed it to a single 'どん' that then inherited the full 30s parent span. If the
    # original text has … or 、, it's a list of events -> skip the wall path, fall through to SFX
    # dedup / speech split which will keep each burst as its own timed cue.
    if '…' not in text and '、' not in text and is_ono_wall(bare):
        unit = extract_ono_unit(bare)
        return [unit]

    # --- Tokenize by ASMR separators ---
    tokens = [t for t in _SEP.split(text) if t.strip()]
    if not tokens:
        return [text]

    # Expand any single token that is itself a repeated kana unit (はぁむはむはむ… -> はぁむ ×N).
    # These have no … separator so they survived tokenization as one fat token and would
    # otherwise inherit the full 30s parent span as a single cue.
    expanded = []
    for t in tokens:
        rep = _split_repeated_kana(t)
        expanded.extend(rep if rep else [t])
    tokens = expanded or tokens

    # --- Pass 2: SFX-list -> one timed cue per burst (NOT collapsed to distincts) ---
    # A token is SFX if it's in the vocab OR it's a very short pure-kana burst (≤3 chars).
    # We keep the threshold tight (≤3) so speech tokens like しましょうね or ゆっくり don't
    # get mis-classified; genuine SFX (はぁ, すぅ, ちゅっ) are ≤3 chars or in sfx_all.
    is_sfx = [t in sfx_all or (len(t) <= 3 and is_kana_token(t)) for t in tokens]
    sfx_count = sum(is_sfx)
    all_sfx = all(is_sfx)
    sfx_ratio = sfx_count / max(len(tokens), 1)

    # Trigger if: every token is SFX (even 2 tokens), or ≥70% SFX with ≥4 tokens.
    # OLD behavior deduped to DISTINCT tokens -- but どんどん…どんどん…どんどん (3 bursts
    # across a 30s parent) would collapse to ONE 'どんどん' cue that then inherited the
    # full 30s span. Three separate SFX events are THREE cues, not one. Each burst stays
    # its own timed cue; only IMMEDIATE consecutive duplicates collapse (はぁ…はぁ…すぅ
    # -> はぁ,すぅ), since a back-to-back repeat is one sustained event, not two.
    if (all_sfx and len(tokens) >= 2) or (sfx_ratio >= 0.7 and len(tokens) >= 4):
        result = []
        for t in tokens:
            if not result or result[-1] != t:    # collapse only adjacent repeats
                result.append(t)
        return result or [text]

    # --- Pass 3: speech split at sentence boundaries ---
    # Pre-split on ♡ and … (neither is in split_text's ender set), then use split_text.
    # Pre-splitting on … is what fixes the "long cue with no 。 ender stays at 30s" case:
    # a 93c cue like 'あーん…はい、あーん…んー…ふむ…' has no sentence ender, so split_text
    # (which only secondary-splits at … when len > maxchars*1.8=108) leaves it unsplit. By
    # pre-splitting on … here, each breath-mark segment goes through split_text independently
    # and lands at natural granularity. After splitting, re-apply ono-wall collapse on each
    # piece — catches mixed walls (カリカリ…ペタペタ…) that get split apart by split_text.
    raw_parts = []
    # Don't split right after … or ♡ when a hard sentence-ender (。！？!?) immediately follows --
    # '…。' is one "trail off then stop" unit, not two. Splitting there stranded the '。' as the
    # first char of the NEXT segment, and split_text's own ender-boundary split then peeled it
    # off as a standalone punctuation-only cue (a bare '。' with no content, wrong timing).
    for seg in re.split(r'(?<=[♡…])(?![。！？!?])', text):
        seg = seg.strip().rstrip('…♡').strip()       # drop a trailing ellipsis/heart so a
        if not seg:                                    # murmur like 'はぁむはむ…' is still pure kana
            continue
        # A pure-kana segment that is itself a repeated unit (はぁむはむはむ, no … left after the
        # rstrip) won't be split by split_text (no ender, under length gate) -> expand it here.
        rep = _split_repeated_kana(seg) if is_kana_token(seg) else None
        if rep:
            raw_parts.extend(rep)
        else:
            raw_parts.extend(SC.split_text(seg, maxchars))
    pieces = raw_parts or SC.split_text(text, maxchars)

    # A segment with no sentence ender that exceeded maxchars*1.8 got split by split_text at 、;
    # a no-ender segment BETWEEN maxchars and that 1.8x gate (e.g. a 45c clause) was left whole.
    # Split those at 、 too -- but the threshold has to stay at maxchars, not some low absolute
    # floor: an 8c floor fired on ordinary short clauses ('はい、こっち見て', 10c) that read fine
    # as one caption, fragmenting the output to a median of 5c/cue (vs the 28c professional
    # target) -- worse than the 30s-block problem this whole pipeline exists to fix.
    split_more = []
    for p in pieces:
        if len(p) > maxchars and '、' in p and not re.search(r'[。！？!?]', p):
            sub = [s.strip() for s in p.split('、') if s.strip()]
            if len(sub) >= 2:
                split_more.extend(sub)
            else:
                split_more.append(p)
        else:
            split_more.append(p)
    pieces = split_more or pieces
    result = []
    for p in pieces:
        p_bare = _SEP.sub('', p)
        if is_ono_wall(p_bare):
            result.append(extract_ono_unit(p_bare))
        else:
            # Check if all …-separated sub-tokens are each independently ono-walls.
            # Catches mixed walls like カリカリカリ…ペタペタペタ… that didn't reach
            # the split_text threshold but each sub-token is clearly a wall.
            subtoks = [t.strip() for t in p.split('…') if t.strip()]
            sub_bare = [_SEP.sub('', t) for t in subtoks]
            if len(subtoks) >= 2 and all(b and is_ono_wall(b) for b in sub_bare):
                for b in sub_bare:
                    result.append(extract_ono_unit(b))
            else:
                result.append(p)
    return result


def distribute_times(t0, t1, segments):
    """Assign timestamps proportionally by char count; ≥MIN_CUE_SEC per cue, non-overlapping."""
    span = max(0.0, t1 - t0)
    total = sum(len(s) for s in segments) or 1
    out = []
    cur = t0
    for i, s in enumerate(segments):
        if i == len(segments) - 1:
            pend = t1
        else:
            pend = min(t1, cur + span * len(s) / total)
            pend = min(t1, max(pend, cur + SC.MIN_CUE_SEC))   # enforce floor, capped at cue end
        out.append((cur, max(pend, cur), s))
        cur = pend                                            # advance to this cue's end -> no overlap
    return out


def process_srt(path, sfx_all, maxchars):
    """Load a .ja.srt and return resegmented [(t0, t1, text), ...] cues."""
    raw = SC.parse_srt(path)   # [[start, end, text], ...]
    out = []
    for start, end, text in raw:
        segs = resegment_cue(text, sfx_all, maxchars)
        if not segs:
            continue
        if len(segs) == 1:
            txt = segs[0]
            # An orphan SFX (a single short kana burst that was the only content in a 30s
            # Whisper decode window -- 'はぁ', 'すぅー', 'むぎゅー') shouldn't be shown for the
            # full 30s; a breath lasts ~3s, not 30. Cap the cue duration and leave the rest as
            # dead air (the speaker was likely silent). Speech / longer cues keep the full span.
            span = end - start
            if (span > SFX_CAP_SEC and len(_SEP.sub('', txt)) <= 4
                    and (txt in sfx_all or is_kana_token(txt))):
                out.append((start, start + SFX_CAP_SEC, txt))
            else:
                out.append((start, end, txt))
        else:
            out.extend(distribute_times(start, end, segs))
    return out


# ---------------------------------------------------------------------------
# I/O helpers
# ---------------------------------------------------------------------------

def write_srt(cues, dst):
    with open(dst, "w", encoding="utf-8") as f:
        for i, (s, e, t) in enumerate(cues, 1):
            f.write(f"{i}\n{SC.fmt(s)} --> {SC.fmt(e)}\n{t}\n\n")


def cue_stats(cues):
    if not cues:
        return {"n": 0, "median_sec": 0, "median_chars": 0, "max_sec": 0}
    durs = [e - s for s, e, _ in cues]
    chars = [len(t) for _, _, t in cues]
    return {"n": len(cues),
            "median_sec": round(statistics.median(durs), 1),
            "median_chars": round(statistics.median(chars), 1),
            "max_sec": round(max(durs), 1)}


def _stat(xs):
    """median/p10/p90/mean -- same shape build_translation_dataset.py writes for the target."""
    xs = sorted(xs)
    n = len(xs)
    if not n:
        return {"n": 0, "median": 0, "p10": 0, "p90": 0, "mean": 0}
    return {"n": n, "median": round(statistics.median(xs), 1),
            "p10": round(xs[n // 10], 1), "p90": round(xs[n * 9 // 10], 1),
            "mean": round(statistics.mean(xs), 1)}


def calibration_report(rseg_paths, out_path=None, log=print):
    """Aggregate secs/chars-per-cue across resegmented output and diff vs the professional target
    in _data/seg_stats.json. Writes _data/reseg_calibration.json; returns the report. This closes
    the resegment->seg_stats loop so maxchars becomes a MEASURED, fittable parameter instead of a
    printed reminder: rerun after changing --maxchars and watch delta_vs_target shrink."""
    secs, chars, files = [], [], 0
    for p in rseg_paths:
        cues = SC.parse_srt(p)
        if not cues:
            continue
        files += 1
        for s, e, t in cues:
            secs.append(max(0.0, e - s))
            chars.append(len(t))
    rep = {"files": files, "cues": len(secs),
           "secs_per_cue": _stat(secs), "chars_per_cue": _stat(chars)}

    # The professional target lives under _data/translation_dataset/seg_stats.json (written by
    # build_translation_dataset.py), not _data/seg_stats.json -- the bare path was a typo that
    # silently made every --report print "(no target yet)" even though the file exists.
    seg_path = os.path.join(DATA, "translation_dataset", "seg_stats.json")
    target = None
    if os.path.exists(seg_path):
        try:
            target = json.load(open(seg_path, encoding="utf-8")).get("professional_target")
        except Exception:
            target = None
    if target and target.get("secs_per_cue") and target.get("chars_per_cue"):
        rep["professional_target"] = {"secs_per_cue": target["secs_per_cue"],
                                      "chars_per_cue": target["chars_per_cue"]}
        rep["delta_vs_target"] = {
            "median_secs": round(rep["secs_per_cue"]["median"] - target["secs_per_cue"]["median"], 1),
            "median_chars": round(rep["chars_per_cue"]["median"] - target["chars_per_cue"]["median"], 1),
            "p90_chars": round(rep["chars_per_cue"]["p90"] - target["chars_per_cue"]["p90"], 1)}

    out_path = out_path or os.path.join(DATA, "reseg_calibration.json")
    try:
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        json.dump(rep, open(out_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    except Exception as ex:
        log(f"  ! could not write {out_path}: {ex!r}")

    sc, cc = rep["secs_per_cue"], rep["chars_per_cue"]
    log(f"  reseg calibration: {rep['cues']} cues / {files} files  "
        f"median {sc['median']}s/{cc['median']}c  p90 {cc['p90']}c")
    if "delta_vs_target" in rep:
        d = rep["delta_vs_target"]
        t = rep["professional_target"]
        log(f"    vs target median {t['secs_per_cue']['median']}s/{t['chars_per_cue']['median']}c "
            f"(p90 {t['chars_per_cue']['p90']}c)  ->  delta {d['median_secs']:+}s / "
            f"{d['median_chars']:+}c (p90 {d['p90_chars']:+}c)")
    else:
        log("    (no _data/seg_stats.json target yet -- run build_translation_dataset.py to set it)")
    return rep


def find_targets(root, creator_filter=None):
    """Every work's machine ja.srt (mirror-first via paths.find_sub, legacy sibling fallback);
    skips DLsite official subs and works with no base ja.srt yet. Audio-first discovery
    (paths.iter_works) so this sees migrated works whose subs live only in the derived
    mirror, not just old legacy .ja.srt siblings next to the audio."""
    targets = []
    for audio in paths.iter_works(root):
        if "DLsite" in audio:
            continue
        cr = paths.creator_of(audio)
        if creator_filter and cr != creator_filter:
            continue
        p = paths.find_sub(audio, "ja.srt")
        if p:
            targets.append(p)
    return targets


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--path", default="", help="single .ja.srt file")
    ap.add_argument("--creator", default="", help="one creator directory")
    ap.add_argument("--maxchars", type=int, default=60,
                    help="max chars/cue for speech split (default 60, p90 of fine official subs)")
    ap.add_argument("--dry-run", action="store_true", help="print stats only, no writes")
    ap.add_argument("--force", action="store_true", help="overwrite existing .rseg. files")
    ap.add_argument("--translate", action="store_true",
                    help="also re-derive .rseg.en.srt via translate_subs.py (streams to translate_run.log)")
    # Default from settings.json (the golden abliterated model) -- the old hardcoded
    # "qwen2.5:14b" default silently translated rseg tiers with the CENSORED base model,
    # since translate_subs treats any explicit --model as authoritative.
    try:
        _set = json.load(open(os.path.join(DATA, "settings.json"), encoding="utf-8"))
    except Exception:
        _set = {}
    ap.add_argument("--model", default=_set.get("llmModel", "huihui_ai/qwen2.5-abliterate:14b"),
                    help="translator model for --translate (default: settings.json llmModel)")
    ap.add_argument("--api", default="", help="OpenAI-compatible base URL for --translate (else $SASAYAKI_LLM)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--report", action="store_true",
                    help="aggregate all resegmented output vs the professional target, "
                         "write _data/reseg_calibration.json, and exit")
    a = ap.parse_args()

    if a.report:
        rseg = glob.glob(os.path.join(DERIVED, "**", "*rseg.ja.srt"), recursive=True)
        print(f"reseg calibration report over {len(rseg)} .rseg file(s):")
        calibration_report(rseg)
        return

    sfx_all = sfx_vocab_all()

    if a.path:
        targets = [a.path]
    else:
        targets = find_targets(ROOT, a.creator or None)
    if a.limit:
        targets = targets[:a.limit]

    print(f"resegment_subs: {len(targets)} target(s)  maxchars={a.maxchars}"
          + ("  [DRY RUN]" if a.dry_run else ""))

    n_written = n_skip = 0
    total_before = total_after = 0

    for ja in targets:
        out_ja = _sidecar_art(ja, "rseg.ja.srt", make=True)

        if os.path.exists(out_ja) and not a.force and not a.dry_run:
            n_skip += 1
            continue

        raw = SC.parse_srt(ja)
        if not raw:
            continue

        cues_out = process_srt(ja, sfx_all, a.maxchars)
        bi = cue_stats([(s, e, t) for s, e, t in raw])
        ao = cue_stats(cues_out)
        total_before += bi["n"]
        total_after += ao["n"]

        label = os.path.basename(ja)
        if a.dry_run:
            print(f"\n  {label}")
            print(f"    before: {bi['n']:4} cues  med {bi['median_sec']}s/{bi['median_chars']}c  "
                  f"max {bi['max_sec']}s")
            print(f"    after:  {ao['n']:4} cues  med {ao['median_sec']}s/{ao['median_chars']}c  "
                  f"max {ao['max_sec']}s")
        else:
            write_srt(cues_out, out_ja)
            n_written += 1
            print(f"  {label[:55]:55}  {bi['n']:4}->{ao['n']:4}  "
                  f"med {ao['median_sec']}s/{ao['median_chars']}c  max {ao['max_sec']}s",
                  flush=True)
            if a.translate:
                cmd = [sys.executable, os.path.join(SUB, "translate_subs.py"),
                       "--path", out_ja, "--force", "--stream", "--model", a.model]
                if a.api:
                    cmd += ["--api", a.api]
                # stream into translate_run.log -> the dashboard auto-pins the freshest *_run.log and
                # tails it, so the live activity stream animates while the guarded translator runs.
                with open(TRANSLATE_LOG, "a", encoding="utf-8") as lf:
                    lf.write(f"START {time.strftime('%Y-%m-%dT%H:%M:%S')}\n")
                    lf.write(f"[file] {os.path.basename(out_ja)}\n")
                    lf.flush()
                    subprocess.run(cmd, stdout=lf, stderr=subprocess.STDOUT, check=False)

    print()
    if a.dry_run:
        print(f"  [dry-run] {len(targets)} files  "
              f"cues: {total_before} -> {total_after} ({total_after - total_before:+d})")
        print(f"  professional target: median 4.6s / 28c  (p90 62c)")
    else:
        print(f"  written: {n_written}  skipped (exists): {n_skip}")
        if total_before:
            print(f"  cues: {total_before} -> {total_after} ({total_after - total_before:+d})")
        rseg = [p for p in (_sidecar_art(ja, "rseg.ja.srt") for ja in targets) if os.path.exists(p)]
        if rseg:
            calibration_report(rseg)


if __name__ == "__main__":
    main()
