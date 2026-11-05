#!/usr/bin/env python3
r"""
lang_audit_audio.py -- detect each work's ACTUAL SPOKEN-AUDIO language and compare it to the language
of its existing subtitle. The forced-`language=ja` pipeline produced kana-dominant subs even for
non-Japanese creators (Creator31=English, Creator04=Chinese), so subtitle character-composition is NOT a
reliable language signal -- only detecting the audio is. This finds those wrong-language subs.

Distinct from lang_audit.py / lang_audit_subs.py, which only inspect sub/note TEXT.

Per work: detect audio language (large-v3-turbo, 2 mid-file slices, keep the higher-confidence one),
read the existing sub's script composition, and classify:
  no-sub    -- no .ja.srt yet
  no-speech -- audio detection low-confidence AND sub is SFX-only (pure "no-talking" works; benign)
  mismatch  -- audio language != sub language, confidently (the real wrong-language backlog)
  ok        -- audio language matches sub language
Writes _data/language_audit.json (per-work records + per-creator summary). Read-only w.r.t. the
library (no sub/audio writes).

  python lang_audit_audio.py --selftest
  python lang_audit_audio.py --creators "Creator31 クリエイター31|Creator04 クリエイター04|Creator23 クリエイター23"   # smoke test
  python lang_audit_audio.py                                                              # full library
"""
import os, sys, re, json, time, glob, argparse, subprocess, tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

MODEL = os.environ.get("SASAYAKI_LANGID_MODEL", "large-v3-turbo")
OUT = os.path.join(paths.DATA, "language_audit.json")
_KANA = re.compile(r"[぀-ヿ]")
_HAN = re.compile(r"[一-鿿]")
CONF_FRAC = 0.65    # modal language must hold >= this fraction of total prob-mass to be trusted
SFX_MAXWORDS = 6    # a sub with <= this many "real" tokens is treated as SFX-only (no-talking)


def sub_lang(srt_path):
    """Script category of an existing sub: 'ja'|'zh'|'en'|'empty', + whether it's SFX-only."""
    if not srt_path or not os.path.exists(srt_path):
        return None, False
    t = open(srt_path, encoding="utf-8", errors="ignore").read()
    kana = len(_KANA.findall(t)); han = len(_HAN.findall(t)); lat = len(re.findall(r"[A-Za-z]", t))
    # "real" tokens: cue text lines with actual language content (not just SFX punctuation/onomatopoeia)
    body = [l.strip() for l in t.splitlines() if l.strip() and "-->" not in l and not l.strip().isdigit()]
    realwords = sum(1 for l in body if len(re.sub(r"[^\wぁ-んァ-ン一-鿿A-Za-z]", "", l)) >= 2)
    sfx_only = realwords <= SFX_MAXWORDS
    if kana == 0 and han == 0 and lat < 3:
        return "empty", True
    # Latin-overwhelming guard (must precede the ja/zh checks, which otherwise fire on ANY CJK):
    # an EN transcript that faithfully captures one embedded JP word (妹, です) or a single kana in
    # a long moan is still English. Without this, 2 han chars out of 12,000 latin misclassified 3
    # redone Creator31 works as 'zh' and broke audit-post. 20x threshold only catches >95%-latin subs;
    # genuinely bilingual subs (CJK a real fraction) fall through to the normal script checks.
    if lat >= 3 and lat > 20 * (kana + han):
        return "en", sfx_only
    if kana >= han and kana > 0:
        return "ja", sfx_only
    if han > kana and han > 0:
        return "zh", sfx_only
    if lat > kana + han:
        return "en", sfx_only
    return "?", sfx_only


def detect_audio_lang(model, audio, dur):
    """Detect spoken language by PROBABILITY-WEIGHTED VOTING across several mid-file slices. Per-slice
    detection is noisy on whispery ASMR (a stray slice mishears JA as 'en'), so we sum each language's
    probability mass over all speech-bearing slices and take the argmax; a lone noisy slice can't flip
    a genuinely-monolingual work. Slices with no real speech are ignored (no-talking audio returns
    high-confidence NOISE otherwise). Returns (modal_lang, confidence_fraction, n_speech_slices)."""
    dur = dur or 0
    n = 5 if dur > 300 else 3 if dur > 120 else 2
    offsets = [dur * (i + 1) / (n + 1) for i in range(n)] if dur else [30.0]
    scr = tempfile.gettempdir()
    from collections import defaultdict
    mass = defaultdict(float)
    nspeech = 0
    for i, off in enumerate(offsets):
        clip = os.path.join(scr, f"_langid_{os.getpid()}_{i}.wav")
        try:
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(int(off)), "-t", "45",
                            "-i", audio, "-ar", "16000", "-ac", "1", clip], capture_output=True)
            segs, info = model.transcribe(clip, language=None, vad_filter=False, beam_size=1)
            texts, nsp = [], []
            for s in segs:                       # consume: need real text + no_speech to gate noise
                texts.append(s.text); nsp.append(s.no_speech_prob)
            txt = "".join(texts).strip()
            mean_nsp = (sum(nsp) / len(nsp)) if nsp else 1.0
            if len(txt) >= 15 and mean_nsp < 0.6:            # genuine speech in this slice
                nspeech += 1
                mass[info.language] += float(info.language_probability)
        except Exception as e:
            print(f"    ! detect slice failed ({e!r})", file=sys.stderr)
        finally:
            try: os.remove(clip)
            except OSError: pass
    if nspeech == 0 or not mass:
        return (None, 0.0, 0)                     # no speech anywhere -> no-talking work
    total = sum(mass.values())
    modal = max(mass, key=mass.get)
    return (modal, mass[modal] / total if total else 0.0, nspeech)


def classify(audio_lang, conf, n_speech, slang, sfx_only, has_sub):
    """Pure classification -- testable offline. conf = modal language's fraction of total prob-mass.

    Key guard: a work whose existing sub is SFX-ONLY is a no-talking work -- it has no real speech to
    be in the wrong language, and Whisper HALLUCINATES generic English filler on such audio (verified:
    Creator04 'No Talking' works detect as en 0.56 saying "so let's go"). So SFX-only subs are excluded up
    front, before any audio-language call. Creator31-type works (hallucinated FULL-sentence JA subs) are
    not SFX-only, so they still flag. Missing/empty subs are a coverage problem (verify_translations),
    not a language problem, so they're out of scope here too."""
    if not has_sub:
        return "no-sub"
    if sfx_only or slang in (None, "empty"):
        return "no-speech"                       # no-talking / pure-SFX work -> nothing to mis-language
    if n_speech == 0:
        return "no-speech"                       # no speech-bearing slice found
    if conf < CONF_FRAC:
        return "uncertain"                        # mixed/noisy across slices -> needs a human ear (no redo)
    return "ok" if audio_lang == slang else "mismatch"


def _dur(f):
    try:
        return float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                     "-of", "csv=p=0", f], capture_output=True, text=True).stdout.strip())
    except Exception:
        return 0.0


def audit(creators=None, limit=0, log=print, redo_audio=False):
    from faster_whisper import WhisperModel
    log(f"loading {MODEL} for language detection ...")
    try:
        model = WhisperModel(MODEL, device="cuda", compute_type="float16")
    except Exception as e:
        log(f"CUDA load failed ({e!r}); CPU/int8 fallback")
        model = WhisperModel(MODEL, device="cpu", compute_type="int8")

    want = set(creators or [])
    # MERGE-not-overwrite: load the existing table so verdicts are durable across runs (the
    # original code dumped `rows` wholesale -- each run erased every other creator's verdicts).
    existing = {}
    if os.path.exists(OUT):
        try:
            existing = {r["work"]: r for r in json.load(open(OUT, encoding="utf-8")).get("works", [])}
        except Exception:
            existing = {}

    n = detected = reused = 0
    audio_paths = {}
    for audio in paths.iter_works():
        c = paths.creator_of(audio)
        if want and c not in want:
            continue
        key = paths.work_key(audio)
        srt = paths.find_sub(audio, "ja.srt")
        slang, sfx_only = sub_lang(srt)
        prev = existing.get(key)
        if prev and prev.get("speech_slices") is not None and not redo_audio:
            # GPU-frugal resume: reuse the stored AUDIO detection (audio doesn't change), but
            # re-classify against the CURRENT sub -- so a redone sub updates the verdict cheaply.
            alang, aconf, nsp = prev.get("audio_lang"), prev.get("audio_conf", 0.0), prev.get("speech_slices", 0)
            reused += 1
        else:
            alang, aconf, nsp = detect_audio_lang(model, audio, _dur(audio))
            detected += 1
        status = classify(alang, aconf, nsp, slang, sfx_only, bool(srt))
        row = {"work": key, "creator": c, "audio_lang": alang,
               "audio_conf": round(aconf or 0.0, 2), "speech_slices": nsp,
               "sub_lang": slang, "status": status,
               "audited": time.strftime("%Y-%m-%d %H:%M")}
        existing[key] = row
        audio_paths[key] = audio               # sidecars written AFTER refine (post-refine status)
        n += 1
        if status in ("mismatch", "uncertain") or n % 25 == 0:
            log(f"  [{n}] {status:9} audio={alang}({(aconf or 0):.2f},{nsp}sp) sub={slang}  {c[:30]}")
        if limit and n >= limit:
            break

    refine_suspects(existing, log)
    for key, audio in audio_paths.items():     # sidecars carry the POST-refine status
        write_work_lang_sidecar(audio, existing[key])

    # summary rebuilt from the FULL merged table, not just this run's slice
    from collections import defaultdict
    summ = defaultdict(lambda: defaultdict(int))
    for r in existing.values():
        summ[r["creator"]][r["status"]] += 1
    rows = sorted(existing.values(), key=lambda r: r["work"])
    out = {"updated": time.strftime("%Y-%m-%d %H:%M"), "model": MODEL, "count": len(rows),
           "by_creator": {c: dict(s) for c, s in sorted(summ.items())}, "works": rows}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    update_creators_languages(rows, log)
    log(f"\n=== audio-language audit: {n} works this run ({detected} detected, {reused} reused) · "
        f"{len(rows)} total in table -> {OUT} ===")
    for c, s in out["by_creator"].items():
        mm = s.get("mismatch", 0)
        flag = "  <-- WRONG-LANGUAGE" if mm else ""
        log(f"  {c[:38]:38} {dict(s)}{flag}")
    return out


MIN_PRIOR_OK = 3   # a creator needs >= this many confirmed-ok works to establish a language prior


def refine_suspects(table, log=print):
    """Demote hallucination false-positives: on no-talking/minimal-voice works BOTH models
    hallucinate (anime-whisper fakes full-JA subs -- so the SFX-only guard doesn't fire -- and
    large-v3-turbo fakes English filler on the same breath audio), producing a fake en-vs-ja
    'mismatch' (verified: 29 such works, titles literally saying ボイスなし/無人声, e.g. Creator27
    'Track1_ボイスなし耳舐め' detecting en(1.00)). Rule: each creator's CONFIRMED-OK majority
    language is a prior; a minority-language 'mismatch' against a strong prior (>= MIN_PRIOR_OK ok
    works, all agreeing) becomes 'suspect-hallucination' -> triage lane, never unattended redo.
    Creators with no prior (e.g. Creator31: ALL works mismatch, zero ok) are untouched -- a uniform
    verdict across a whole catalog is signal, not noise."""
    from collections import defaultdict, Counter
    ok_langs = defaultdict(Counter)
    for r in table.values():
        if r["status"] == "ok" and r.get("audio_lang"):
            ok_langs[r["creator"]][r["audio_lang"]] += 1
    demoted = 0
    for r in table.values():
        if r["status"] != "mismatch":
            continue
        prior = ok_langs.get(r["creator"])
        if not prior or sum(prior.values()) < MIN_PRIOR_OK:
            continue
        modal, cnt = prior.most_common(1)[0]
        if cnt == sum(prior.values()) and r.get("audio_lang") != modal:
            r["status"] = "suspect-hallucination"
            r["suspect_reason"] = (f"detected {r.get('audio_lang')} but creator's {cnt} confirmed-ok "
                                   f"works are all {modal}; likely no-talking hallucination")
            demoted += 1
    if demoted:
        log(f"  refine: {demoted} mismatch verdict(s) demoted to suspect-hallucination (creator-prior rule)")


def write_work_lang_sidecar(audio, row):
    """C1a: durable per-work language sidecar in the derived mirror (paths.art). The pipeline's
    other stages (redo queue, QC, dataset builders) read THIS, not the aggregate table."""
    try:
        p = paths.art(audio, "work_lang.json", make=True)
        keys = ("audio_lang", "audio_conf", "speech_slices", "sub_lang", "status", "audited", "suspect_reason")
        json.dump({k: row[k] for k in keys if k in row},
                  open(p, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception as e:
        print(f"    ! sidecar write failed for {row.get('work','?')[:40]}: {e!r}", file=sys.stderr)


def update_creators_languages(rows, log=print):
    """C1a: per-creator `languages` field in _data/creators.json -- the sorted set of confident
    audio languages seen across that creator's works (ok/mismatch verdicts only; no-speech and
    uncertain contribute nothing). Merges into the curated file: ONLY the languages key is touched."""
    cpath = os.path.join(paths.DATA, "creators.json")
    try:
        creators = json.load(open(cpath, encoding="utf-8"))
    except Exception:
        creators = {}
    from collections import defaultdict
    langs = defaultdict(set)
    for r in rows:
        if r["status"] in ("ok", "mismatch") and r.get("audio_lang"):
            langs[r["creator"]].add(r["audio_lang"])
    changed = 0
    for c, ls in langs.items():
        entry = creators.setdefault(c, {})
        new = sorted(ls)
        if entry.get("languages") != new:
            entry["languages"] = new
            changed += 1
    if changed:
        json.dump(creators, open(cpath, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        log(f"  creators.json: languages updated for {changed} creator(s)")


def selftest():
    cases = [
        # audio_lang, conf_fraction, n_speech, sub_lang, sfx_only, has_sub -> expected
        ("en", 1.00, 5, "ja", False, True, "mismatch"),    # Creator31: English audio, full-sentence JA sub
        ("zh", 0.90, 3, "ja", False, True, "mismatch"),    # Creator04 speech: Chinese audio, JA sub
        ("ja", 0.82, 5, "ja", False, True, "ok"),          # Creator23: mostly-JA vote (1 noisy slice) -> ok
        ("en", 1.00, 3, "zh", True,  True, "no-speech"),   # Creator04 no-talking: SFX-only sub -> excluded (hallucination guard)
        ("en", 0.00, 0, "ja", False, True, "no-speech"),   # no speech-bearing slice found
        ("ja", 1.00, 3, "empty", False, True, "no-speech"),# empty sub = coverage problem, not language
        ("en", 0.50, 4, "ja", False, True, "uncertain"),   # split vote (<0.65) -> unclear, don't flag
        ("ja", 1.00, 3, None, False, False, "no-sub"),     # no sub at all
    ]
    ok = True
    for al, cf, nsp, sl, sfx, has, exp in cases:
        got = classify(al, cf, nsp, sl, sfx, has)
        m = got == exp
        ok &= m
        print(f"  {'OK ' if m else 'FAIL'} audio={al}(conf {cf},{nsp}sp) sub={sl} -> {got} (exp {exp})")
    # sub_lang composition sanity on tiny synthetic srt strings
    import tempfile
    for text, exp in [("1\n00:00:01,0 --> 00:00:02,0\nおはよう\n", "ja"),
                      ("1\n00:00:01,0 --> 00:00:02,0\n你好世界朋友\n", "zh"),
                      ("1\n00:00:01,0 --> 00:00:02,0\nHello there friend\n", "en")]:
        fp = os.path.join(tempfile.gettempdir(), "_slt.srt")
        open(fp, "w", encoding="utf-8").write(text)
        g, _ = sub_lang(fp); os.remove(fp)
        mm = g == exp; ok &= mm
        print(f"  {'OK ' if mm else 'FAIL'} sub_lang -> {g} (exp {exp})")
    print(f"selftest: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--creators", default="", help="'|'-separated filter (smoke test); default = all")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--redo-audio", action="store_true",
                    help="force fresh audio detection even for works with a stored verdict "
                         "(default reuses stored detection and only re-classifies vs the current sub)")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        raise SystemExit(selftest())
    creators = [c.strip() for c in a.creators.split("|") if c.strip()]
    audit(creators or None, a.limit, redo_audio=a.redo_audio)


if __name__ == "__main__":
    main()
