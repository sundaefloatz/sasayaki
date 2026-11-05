#!/usr/bin/env python3
r"""
cps_guard.py -- final readability pass: cap subtitle reading speed (chars-per-second).

The pipeline distributes cue timings proportionally by character count with only a small
minimum-duration floor, and EN cues inherit JA timing 1:1 -- but English is longer than the
Japanese it renders, so a short JA cue can leave an EN line demanding 30-40+ CPS, far above the
~17 CPS an English reader can follow. This pass EXTENDS each too-fast cue's END time into the
idle gap before the next cue (never overlapping it, never shrinking a cue, never changing the cue
COUNT -- so verify_translations' coverage oracle still holds). Cues with no gap room to grow into
are reported as residual violations for calibration, not merged.

Non-destructive by default (prints stats). Pass --apply to rewrite the .en.srt (+ sibling .vtt).

  python cps_guard.py --path "<file>.en.srt"                 # dry-run one file
  python cps_guard.py --creators "Creator23 クリエイター23" --apply
  python cps_guard.py --root "D:\...\Asmr" --hyp-subdir _aw_benchmark   # dry-run all
  python cps_guard.py --selftest
"""
import os, re, sys, glob, argparse, statistics

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths
import split_cues as SC          # parse_srt, fmt

MAX_CPS = 17.0                   # english readable ceiling (chars/second)
MIN_DUR = 0.8                    # hard minimum cue duration (s); matches split_cues.MIN_CUE_SEC
GAP_PAD = 0.05                   # leave this much idle before the next cue when extending


def visible_len(text):
    """Char count that matters for reading speed: collapse whitespace, drop the italic '*'
    stage-direction markers so '*lick lick*' isn't penalized for markup."""
    t = re.sub(r"\s+", " ", (text or "").replace("*", "")).strip()
    return len(t)


def enforce_cps(cues, max_cps=MAX_CPS, min_dur=MIN_DUR, gap_pad=GAP_PAD):
    """cues: [(start, end, text)] sorted by start. Returns (new_cues, stats).
    Only extends end times into the following gap; never overlaps the next cue, shrinks a cue,
    or changes the cue count."""
    cues = [(float(s), float(e), t) for s, e, t in cues]
    n = len(cues)
    out = []
    adjusted = residual = 0
    cps_before, cps_after = [], []
    for i, (s, e, t) in enumerate(cues):
        chars = visible_len(t)
        dur0 = max(1e-6, e - s)
        cps_before.append(chars / dur0)
        next_start = cues[i + 1][0] if i + 1 < n else float("inf")
        room_end = next_start - gap_pad if next_start != float("inf") else float("inf")
        needed = max(min_dur, chars / max_cps) if chars else min_dur
        target_end = s + needed
        new_end = e
        if target_end > e:                       # cue is too fast / too short for its text
            new_end = min(target_end, room_end) if room_end > e else e
            new_end = max(new_end, e)             # never shrink
            if new_end > e + 1e-6:
                adjusted += 1
        durf = max(1e-6, new_end - s)
        cpsf = chars / durf
        cps_after.append(cpsf)
        if chars and cpsf > max_cps + 0.5:        # still too fast: no gap room to grow into
            residual += 1
        out.append((s, new_end, t))
    stats = {
        "cues": n,
        "adjusted": adjusted,
        "residual_over_cps": residual,
        "median_cps_before": round(statistics.median(cps_before), 1) if cps_before else 0,
        "median_cps_after": round(statistics.median(cps_after), 1) if cps_after else 0,
        "p90_cps_before": round(_p90(cps_before), 1) if cps_before else 0,
        "p90_cps_after": round(_p90(cps_after), 1) if cps_after else 0,
    }
    return out, stats


def _p90(xs):
    if not xs:
        return 0.0
    s = sorted(xs)
    return s[min(len(s) - 1, int(round(0.9 * (len(s) - 1))))]


def _write_srt(cues, dst):
    with open(dst, "w", encoding="utf-8") as f:
        for i, (s, e, t) in enumerate(cues, 1):
            f.write(f"{i}\n{SC.fmt(s)} --> {SC.fmt(e)}\n{t}\n\n")


def _write_vtt(cues, dst):
    with open(dst, "w", encoding="utf-8") as f:
        f.write("WEBVTT\n\n")
        for s, e, t in cues:
            f.write(f"{SC.fmt(s).replace(',', '.')} --> {SC.fmt(e).replace(',', '.')}\n{t}\n\n")


def process_file(path, apply=False, max_cps=MAX_CPS, min_dur=MIN_DUR, log=print):
    cues = SC.parse_srt(path)
    if not cues:
        return None
    new, stats = enforce_cps(cues, max_cps=max_cps, min_dur=min_dur)
    if apply and stats["adjusted"]:
        _write_srt(new, path)
        vtt = os.path.splitext(path)[0] + ".vtt"
        if path.endswith(".srt"):
            vtt = path[:-4] + ".vtt"
        if os.path.exists(vtt):
            _write_vtt(new, vtt)
    return stats


def selftest():
    # cue0: 40 chars in 1.0s -> 40 CPS; a 5s gap follows -> should extend to ~2.35s (40/17)
    # cue1: short, plenty long already -> untouched
    # cue2: 34 chars in 0.5s -> 68 CPS but next cue starts 0.3s later -> little room -> residual
    cues = [
        (0.0, 1.0, "A" * 40),
        (10.0, 12.0, "ok"),
        (12.0, 12.5, "B" * 34),
        (12.8, 15.0, "tail"),
    ]
    new, stats = enforce_cps(cues, max_cps=17.0, min_dur=0.8)
    ok = True
    # cue0 extended and now within CPS
    d0 = new[0][1] - new[0][0]
    ok &= abs(d0 - 40 / 17.0) < 0.05 and new[0][1] <= 10.0
    # monotonic, no overlap
    for i in range(len(new) - 1):
        ok &= new[i][1] <= new[i + 1][0] + 1e-9
    # cue count preserved
    ok &= len(new) == len(cues)
    # cue2 has almost no room (0.3s gap) -> stays a residual violation
    ok &= stats["residual_over_cps"] >= 1
    print(f"selftest: cues={stats['cues']} adjusted={stats['adjusted']} "
          f"residual={stats['residual_over_cps']} "
          f"med_cps {stats['median_cps_before']}->{stats['median_cps_after']}  "
          f"{'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=paths.ROOT)
    ap.add_argument("--path", default="", help="a single .en.srt to process")
    ap.add_argument("--creators", default="")
    ap.add_argument("--hyp-subdir", default="", help="where the .en.srt files live (e.g. _aw_benchmark)")
    ap.add_argument("--max-cps", type=float, default=MAX_CPS)
    ap.add_argument("--min-dur", type=float, default=MIN_DUR)
    ap.add_argument("--apply", action="store_true", help="rewrite files (default: dry-run stats only)")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        raise SystemExit(selftest())

    if a.path:
        targets = [a.path]
    else:
        want = [c.strip() for c in a.creators.split(",") if c.strip()]
        creators = want or [d for d in os.listdir(a.root)
                            if os.path.isdir(os.path.join(a.root, d)) and not d.startswith(("_", "."))]
        targets = []
        for c in creators:
            if a.hyp_subdir:
                # explicit flat benchmark-hypothesis override -- raw recursive glob, unchanged.
                hdir = os.path.join(a.root, c, a.hyp_subdir)
                if not os.path.isdir(hdir):
                    continue
                targets += [p for p in glob.glob(os.path.join(hdir, "**", "*.en.srt"), recursive=True)
                            if ".subbed." not in os.path.basename(p)]
            else:
                # production subs: mirror-first via find_sub(). A recursive glob under the creator
                # dir can never see _data/derived/... (it's a sibling of the creator dirs, not
                # nested under them) so it went blind the moment a work's subs migrated.
                cdir = os.path.join(a.root, c)
                if not os.path.isdir(cdir):
                    continue
                for audio in paths.iter_works(cdir):
                    p = paths.find_sub(audio, "en.srt")
                    if p and ".subbed." not in os.path.basename(p):
                        targets.append(p)

    print(f"cps_guard: {len(targets)} file(s)  max_cps={a.max_cps} min_dur={a.min_dur}"
          + ("" if a.apply else "  [DRY RUN]"))
    tot_adj = tot_res = files = 0
    for p in sorted(targets):
        st = process_file(p, apply=a.apply, max_cps=a.max_cps, min_dur=a.min_dur)
        if not st:
            continue
        files += 1
        tot_adj += st["adjusted"]
        tot_res += st["residual_over_cps"]
        if st["adjusted"] or st["residual_over_cps"]:
            print(f"  {os.path.basename(p)[:52]:52} adj {st['adjusted']:4} resid {st['residual_over_cps']:3}  "
                  f"med_cps {st['median_cps_before']}->{st['median_cps_after']}  "
                  f"p90 {st['p90_cps_before']}->{st['p90_cps_after']}")
    print(f"\n{files} files  extended {tot_adj} cues  {tot_res} residual over {a.max_cps} CPS"
          + ("" if a.apply else "  (dry-run; rerun with --apply to write)"))


if __name__ == "__main__":
    main()
