#!/usr/bin/env python3
r"""
redo_language.py -- Phase B unattended-lane redo worker (H1.8). Re-transcribes one creator's works
with the CORRECT language/model, with per-work acceptance gates; the old sub is only replaced after
the new one passes, and everything replaced is backed up first.

  --language en  -> large-v3-turbo, language=en   (Creator31: 53 EN works wearing hallucinated-JA subs;
                    the accepted EN transcript also fills the .en.srt slot -- EN audio needs no JA→EN)
  --language ja  -> local anime-whisper-ct2       (a creator --gaps-only: fresh, nothing overwritten)

Acceptance per work (gated BEFORE the old sub counts as replaced):
  (a) composition matches the target language (en -> latin-dominant; ja -> kana-dominant)
  (b) ABSOLUTE coverage floor scaled by the audit's speech-slice count (NOT delta-vs-old --
      the old subs on mismatch works are wall-to-wall hallucination)
  (c) span: cues cover >= 50% of the audio duration (catches early-collapse)
Failures leave the original untouched and park the rejected output as quarantine.redo.srt in the
mirror. Accepted works get a redo_done.json provenance sidecar (model, language, stamp, sha1).

  python redo_language.py --creator "Creator31 クリエイター31" --language en --limit 1     # smoke one work
  python redo_language.py --creator "Creator31 クリエイター31" --language en               # full creator
  python redo_language.py --creator "..." --language ja --gaps-only          # only missing subs
  python redo_language.py --creator "..." --language en --verify-only        # acceptance recheck
  python redo_language.py --selftest
"""
import os, sys, re, json, time, shutil, hashlib, argparse, tempfile, subprocess

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

SUB = os.path.dirname(os.path.abspath(__file__))
AW_MODEL = os.path.join(SUB, "models", "anime-whisper-ct2")
EN_MODEL = "large-v3-turbo"
TS = re.compile(r"(\d\d):(\d\d):(\d\d)[,.](\d+)\s*-->\s*(\d\d):(\d\d):(\d\d)[,.](\d+)")
_KANA = re.compile(r"[぀-ヿ]")
_HAN = re.compile(r"[一-鿿]")


def srt_stats(path):
    """(cues, first_start, last_end, latin, kana, han) of an srt."""
    try:
        raw = open(path, encoding="utf-8", errors="ignore").read()
    except Exception:
        return 0, 0.0, 0.0, 0, 0, 0
    n = 0; first = None; last = 0.0
    for m in TS.finditer(raw):
        g = [int(x) for x in m.groups()]
        st = g[0]*3600 + g[1]*60 + g[2] + g[3]/1000.0
        en = g[4]*3600 + g[5]*60 + g[6] + g[7]/1000.0
        if first is None:
            first = st
        last = max(last, en)
        n += 1
    lat = len(re.findall(r"[A-Za-z]", raw))
    return n, first or 0.0, last, lat, len(_KANA.findall(raw)), len(_HAN.findall(raw))


def accept(new_srt, language, dur_sec, speech_slices):
    """Acceptance gates (a)+(b)+(c). Returns (ok, reason)."""
    cues, first, last, lat, kana, han = srt_stats(new_srt)
    if cues == 0:
        return False, "empty output"
    # (a) composition
    if language == "en":
        if not (lat > (kana + han) * 3):
            return False, f"not latin-dominant (lat={lat} kana={kana} han={han})"
    else:
        if not (kana > 0 and kana >= han):
            return False, f"not kana-dominant (kana={kana} han={han} lat={lat})"
    # (b) absolute coverage floor scaled by audited speech density
    dur_min = max(1.0, (dur_sec or 0) / 60.0)
    slices = speech_slices if speech_slices is not None else 3
    floor = max(10, dur_min * 1.0) if slices >= 3 else max(5, dur_min * 0.3)
    if slices > 0 and cues < floor:
        return False, f"below coverage floor ({cues} cues < {floor:.0f} for {dur_min:.0f}min/{slices}sp)"
    # (c) span
    if dur_sec and (last - first) < 0.5 * dur_sec:
        return False, f"span too short ({last-first:.0f}s of {dur_sec:.0f}s)"
    return True, "ok"


def _dur(f):
    try:
        return float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                     "-of", "csv=p=0", f], capture_output=True, text=True).stdout.strip())
    except Exception:
        return 0.0


def _sidecar(audio, name):
    return paths.art(audio, name)


def _speech_slices(audio):
    p = _sidecar(audio, "work_lang.json")
    try:
        return json.load(open(p, encoding="utf-8")).get("speech_slices")
    except Exception:
        return None


def collect(creator, gaps_only, work=None):
    """[(audio, target_srt_path, had_old)] for the creator. Target = replace-in-place where the old
    sub lives (readers look there); for gaps, a legacy sibling next to the audio. Works whose
    redo_done.json marker already matches the target language are SKIPPED -- so a kill+restart of
    the redo stage resumes at the WORK level (zero duplicate GPU minutes).
    `work`, if given, is a single paths.work_key() -- narrows to exactly that one work (the
    Console's per-work redo button).
    Format twins (the same recording shipped as e.g. .m4a AND .mp3, same work_key -> same target
    sub) are collapsed to the UNCOMPRESSED source, so we transcribe the recording ONCE from the
    best copy instead of burning GPU on both and letting the lossy one overwrite the lossless."""
    by_key = {}
    for audio in paths.iter_works():
        if paths.creator_of(audio) != creator:
            continue
        if work and paths.work_key(audio) != work:
            continue
        marker = _sidecar(audio, "redo_done.json")
        if os.path.exists(marker):
            try:
                if json.load(open(marker, encoding="utf-8")).get("language"):
                    continue               # already redone (verify-only rechecks it separately)
            except Exception:
                pass
        old = paths.find_sub(audio, "ja.srt")
        if gaps_only and old:
            continue
        if not gaps_only and not old:
            continue                      # full-redo mode touches only works that HAVE a sub to fix
        # replace-in-place where an old sub exists (readers look there until the migration sweeps
        # it); NEW subs go to the mirror (2026-07-03 derived-layer: never write into the library)
        target = old or paths.art(audio, "ja.srt")
        # collapse container twins: keep the lossless source for each unique work
        k = paths.work_key(audio)
        if k not in by_key or paths.fmt_rank(audio) < paths.fmt_rank(by_key[k][0]):
            by_key[k] = (audio, target, bool(old))
    return list(by_key.values())


def backup(files, creator, stamp):
    creator_slug = re.sub(r'[^\w]+', '_', creator)[:30]
    bdir = os.path.join(SUB, "_backups", f"redo_{creator_slug}_{stamp}")
    os.makedirs(bdir, exist_ok=True)
    n = 0
    for f in files:
        if f and os.path.exists(f):
            shutil.copy2(f, os.path.join(bdir, os.path.basename(f)))
            n += 1
    return bdir, n


def transcribe_batch(items, language, log=print):
    """One fw_transcribe run for all pending works (model loads once). Writes to .redo.new paths."""
    model = EN_MODEL if language == "en" else AW_MODEL
    cfg = {"model": model, "device": "cuda", "compute_type": "float16",
           "language": language, "tasks": ["transcribe"], "vad": False, "word_timestamps": False,
           "items": [{"input": a, "srt_transcribe": t + ".redo.new"} for a, t, _ in items]}
    cp = os.path.join(tempfile.gettempdir(), f"redo_{os.getpid()}.json")
    json.dump(cfg, open(cp, "w", encoding="utf-8"), ensure_ascii=False)
    log(f"  transcribing {len(items)} work(s) with {os.path.basename(str(model))} language={language} ...")
    r = subprocess.run([sys.executable, os.path.join(SUB, "fw_transcribe.py"), cp])
    return r.returncode == 0


def run(creator, language, gaps_only=False, limit=0, log=print, work=None):
    stamp = time.strftime("%Y%m%d_%H%M%S")
    items = collect(creator, gaps_only, work=work)
    if limit:
        items = items[:limit]
    if not items:
        log(f"nothing to do for {creator} (gaps_only={gaps_only})")
        return True
    log(f"=== redo {creator} -> language={language}  ({len(items)} works, gaps_only={gaps_only}) ===")

    # backup everything we might replace (subs + vtt + en twin), BEFORE any write
    to_back = []
    for a, t, had in items:
        if had:
            base = t[:-7]  # strip .ja.srt
            to_back += [t, base + ".ja.vtt", base + ".en.srt", base + ".en.vtt"]
    if to_back:
        bdir, n = backup(to_back, creator, stamp)
        log(f"  backed up {n} existing sidecar(s) -> {bdir}")

    for _a, t, _h in items:                 # gap targets live in the mirror; ensure dirs exist
        os.makedirs(os.path.dirname(t), exist_ok=True)
    if not transcribe_batch(items, language, log):
        log("  fw_transcribe failed; nothing replaced"); return False

    ok_n = fail_n = 0
    for audio, target, had in items:
        new = target + ".redo.new"
        if not os.path.exists(new):
            log(f"  ! no output for {os.path.basename(audio)[:50]}"); fail_n += 1; continue
        dur = _dur(audio)
        passed, reason = accept(new, language, dur, _speech_slices(audio))
        if passed:
            os.replace(new, target)
            if language == "en":            # EN audio: the transcript IS the English track
                # twin ALWAYS mirror-side (find_sub reads mirror first, so it wins immediately)
                en_t = paths.art(audio, "en.srt", make=True)
                shutil.copy2(target, en_t)
            marker = paths.art(audio, "redo_done.json", make=True)
            json.dump({"language": language,
                       "model": EN_MODEL if language == "en" else "anime-whisper-ct2",
                       "stamp": stamp, "replaced_old": had,
                       "sha1": hashlib.sha1(open(target, "rb").read()).hexdigest()[:16]},
                      open(marker, "w", encoding="utf-8"))
            ok_n += 1
            log(f"  OK   {os.path.basename(audio)[:56]}")
        else:
            q = paths.art(audio, "quarantine.redo.srt", make=True)
            os.replace(new, q)
            fail_n += 1
            log(f"  FAIL ({reason})  {os.path.basename(audio)[:44]} -> quarantined, original untouched")
    log(f"=== {creator}: {ok_n} accepted, {fail_n} quarantined ===")
    return fail_n == 0


def verify(creator, language, gaps_only=False, log=print, work=None):
    """Recheck acceptance on the CURRENT subs of every in-scope work (orchestrator's Accept)."""
    bad = 0; total = 0
    for audio in paths.iter_works():
        if paths.creator_of(audio) != creator:
            continue
        if work and paths.work_key(audio) != work:
            continue
        marker = _sidecar(audio, "redo_done.json")
        cur = paths.find_sub(audio, "ja.srt")
        if gaps_only and not os.path.exists(marker):
            continue                       # gap works without a redo yet are out of verify scope
        total += 1
        if not (cur and os.path.exists(marker)):
            bad += 1; continue
        try:
            m = json.load(open(marker, encoding="utf-8"))
        except Exception:
            bad += 1; continue
        passed, reason = accept(cur, m.get("language", language), _dur(audio), _speech_slices(audio))
        if not passed or m.get("language") != language:
            bad += 1
            log(f"  verify FAIL ({reason})  {os.path.basename(audio)[:50]}")
    log(f"verify: {total - bad}/{total} in-scope works pass")
    return bad == 0 and total > 0


def selftest():
    ok = True
    with tempfile.TemporaryDirectory(prefix="redo_") as d:
        def w(name, body):
            p = os.path.join(d, name)
            open(p, "w", encoding="utf-8").write(body)
            return p
        long_en = "\n\n".join(f"{i}\n00:{i:02d}:00,000 --> 00:{i:02d}:30,000\nHello this is spoken English line {i}"
                              for i in range(1, 31))
        long_ja = "\n\n".join(f"{i}\n00:{i:02d}:00,000 --> 00:{i:02d}:30,000\nこんにちは いい天気ですね {i}"
                              for i in range(1, 31))
        sparse = "1\n00:00:01,000 --> 00:00:03,000\nHello\n"
        cases = [
            (w("en_good.srt", long_en), "en", 1250, 5, True),     # 60 cues over ~21min, latin
            (w("ja_good.srt", long_ja), "ja", 1250, 5, True),
            (w("wrong_lang.srt", long_ja), "en", 1250, 5, False), # JA content under en mode
            (w("sparse.srt", sparse), "en", 1250, 5, False),      # below floor + span
            (w("empty.srt", ""), "en", 1250, 5, False),
        ]
        for p, lang, dur, sp, exp in cases:
            got, reason = accept(p, lang, dur, sp)
            m = got == exp
            ok &= m
            print(f"  {'OK ' if m else 'FAIL'} {os.path.basename(p):16} lang={lang} -> {got} ({reason})")
    print(f"selftest: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--creator", default="")
    ap.add_argument("--language", choices=["en", "ja"], default="en")
    ap.add_argument("--gaps-only", action="store_true")
    ap.add_argument("--verify-only", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--work", default="", help="paths.work_key() of a single work (Console per-work redo)")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        raise SystemExit(selftest())
    if not a.creator:
        ap.error("--creator required")
    if a.verify_only:
        raise SystemExit(0 if verify(a.creator, a.language, a.gaps_only, work=a.work or None) else 1)
    raise SystemExit(0 if run(a.creator, a.language, a.gaps_only, a.limit, work=a.work or None) else 1)


if __name__ == "__main__":
    main()
