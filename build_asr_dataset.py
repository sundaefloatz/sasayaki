#!/usr/bin/env python3
r"""
build_asr_dataset.py -- prep (audio_segment, text) pairs for adapting the ASR model to this
archive's breathy/whispered JA styles. REWRITTEN 2026-07-02 (A2/H1.5):

  - MIRROR-AWARE: walks paths.iter_works() + find_sub() (the old version globbed a hardcoded
    8-creator list's flat _aw_benchmark/, missing every per-work-folder creator).
  - PROVENANCE MANDATORY: every row carries {provenance: pseudo|aligned|official, source_path,
    model, language_verdict, quality_tier, transcript_sha1}. Rows with missing provenance are
    REFUSED (counted, never silently emitted).
  - LANGUAGE-GATED: only works whose work_lang.json verdict is 'ok' with audio_lang == ja enter
    the JA training pool (the Creator31/Creator04 wrong-language pollution becomes structurally impossible).
  - DENY-LIST IN CODE: golden-set works, eval works, and fingerprint-duplicate partners are
    excluded here, not by convention. Loaded from _data/golden.json, _data/eval.jsonl (if present),
    _data/fingerprint_dups.json (same-recording pairs).
  - EMISSION LAST: default is a DRY-RUN report (per-tier counts). --emit writes the dataset to the
    NEW path _data/asr_dataset.v2.jsonl (schema_version 2) and archives any legacy
    _wiki/asr_dataset.jsonl to .pre-v2.bak so nothing trains on pre-redo pseudo-labels by accident.

CAVEAT unchanged from v1: machine .ja.srt rows are PSEUDO-LABELS (self-training). The gold tier is
'aligned' (台本 force-aligned to audio, H2) and 'official'; downstream can filter with one field.

  python build_asr_dataset.py                 # dry-run: counts + refusals, writes nothing
  python build_asr_dataset.py --emit          # actually write (post Phase-B acceptance ONLY)
  python build_asr_dataset.py --selftest
"""
import os, sys, re, json, glob, time, hashlib, argparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

SCHEMA_VERSION = 2
OUT_V2 = os.path.join(paths.DATA, "asr_dataset.v2.jsonl")
LEGACY = os.path.join(paths.WIKI, "asr_dataset.jsonl")
ASR_MODEL_ID = os.environ.get("SASAYAKI_ASR_MODEL_ID", "anime-whisper-ct2")  # stamped into pseudo rows
TS = re.compile(r"(\d\d):(\d\d):(\d\d)[,.](\d+)\s*-->\s*(\d\d):(\d\d):(\d\d)[,.](\d+)")


def cues(path):
    out = []
    try:
        raw = open(path, encoding="utf-8", errors="ignore").read()
    except Exception:
        return out
    for b in re.split(r"\n\s*\n", raw.strip()):
        m = TS.search(b)
        if not m:
            continue
        g = [int(x) for x in m.groups()]
        st = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000.0
        en = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000.0
        text = b[m.end():].strip().replace("\n", " ")
        out.append((st, en, text))
    return out


def sha1_file(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def load_deny(log=print):
    """Deny-listed work keys: golden works + eval works + fingerprint same-recording partners +
    every 台本-resolvable work (official_pairs.json). The last one is an INTERIM conservative
    widening (roadmap do-now item): golden.json only reflects works already curated into the
    eval set, but official_pairs.json's full script-resolved pool is the eventual eval-anchor
    candidate list -- letting any of it leak into training now risks eval contamination once
    H1.10's curation session finalizes golden.json. No curation judgment needed for this exclusion,
    only the eval metric itself needs curation, so it's safe to apply immediately.
    Tolerates missing files but REPORTS exactly what it loaded (a silent empty deny-list on a
    typo'd path would poison the eval)."""
    deny, srcs = set(), []
    gp = os.path.join(paths.DATA, "golden.json")
    if os.path.exists(gp):
        try:
            g = json.load(open(gp, encoding="utf-8"))
            works = {w["work"] for w in g.get("works", [])}
            deny |= works
            srcs.append(f"golden.json:{len(works)}")
        except Exception as e:
            log(f"  ! golden.json unreadable: {e!r}")
    ep = os.path.join(paths.DATA, "eval.jsonl")
    if os.path.exists(ep):
        n = 0
        for ln in open(ep, encoding="utf-8"):
            try:
                w = json.loads(ln).get("work")
                if w:
                    deny.add(w); n += 1
            except Exception:
                pass
        srcs.append(f"eval.jsonl:{n}")
    fp = os.path.join(paths.DATA, "fingerprint_dups.json")
    if os.path.exists(fp):
        try:
            d = json.load(open(fp, encoding="utf-8"))
            n = 0
            for p in d.get("pairs", []):
                if p.get("verdict") == "same-recording":
                    for side in ("a", "b"):
                        k = p[side]
                        creator = k.split(os.sep)[0].split("/")[0]
                        stem = os.path.splitext(os.path.basename(k.replace(os.sep, "/")))[0]
                        deny.add(f"{creator}/{stem}"); n += 1
            srcs.append(f"fingerprint_dups:{n}")
        except Exception as e:
            log(f"  ! fingerprint_dups.json unreadable: {e!r}")
    op = os.path.join(paths.DATA, "official_pairs.json")
    if os.path.exists(op):
        try:
            o = json.load(open(op, encoding="utf-8"))
            n = dl = 0
            for p in o.get("pairs", []):
                if p.get("scope") == "creator":       # already "Creator/stem" -- matches work_key()
                    deny.add(p["work"]); n += 1
                else:                                   # dlsite scope: iter_works() already skips
                    dl += 1                             # DLsite/ at the root, so these can't leak in
            srcs.append(f"official_pairs.json:{n}" + (f" (+{dl} dlsite, structurally excluded)" if dl else ""))
        except Exception as e:
            log(f"  ! official_pairs.json unreadable: {e!r}")
    log(f"  deny-list: {len(deny)} work(s) [{' + '.join(srcs) if srcs else 'NO SOURCES FOUND'}]")
    return deny


def work_language(audio):
    """The durable verdict from the work_lang.json sidecar (H1.2). None if never audited."""
    p = paths.art(audio, "work_lang.json")
    if not os.path.exists(p):
        return None
    try:
        return json.load(open(p, encoding="utf-8"))
    except Exception:
        return None


def quality_tier(work_key, qcache={}):
    """Per-work tier from _data/quality.json if present; 'ungraded' is an honest value."""
    if not qcache:
        for cand in (os.path.join(paths.DATA, "quality.json"),
                     os.path.join(paths.WIKI, "quality.json")):
            if os.path.exists(cand):
                try:
                    qcache.update(json.load(open(cand, encoding="utf-8")).get("works", {}))
                except Exception:
                    pass
                break
        qcache.setdefault("__loaded__", True)
    v = qcache.get(work_key)
    return (v or {}).get("tier", "ungraded") if isinstance(v, dict) else "ungraded"


def build(min_chars=2, max_secs=30.0, emit=False, log=print):
    deny = load_deny(log)
    rows, refused, denied, wrong_lang, unaudited = [], 0, 0, 0, 0
    per_tier, per_creator = {}, {}

    for audio in paths.iter_works():
        key = paths.work_key(audio)
        if key in deny:
            denied += 1
            continue
        wl = work_language(audio)
        if wl is None:
            unaudited += 1            # never audited -> refuse (no language verdict = no provenance)
            continue
        if not (wl.get("status") == "ok" and wl.get("audio_lang") == "ja"):
            wrong_lang += 1           # non-JA / mismatch / no-speech / uncertain -> not JA training data
            continue
        srt = paths.find_sub(audio, "ja.srt")
        if not srt:
            continue
        provenance = "pseudo"          # machine transcript; 'aligned'/'official' land in H2
        tsha = sha1_file(srt)
        for st, en, text in cues(srt):
            t = text.strip()
            if len(t.replace(" ", "")) < min_chars or en - st > max_secs or en <= st:
                continue
            row = {"schema_version": SCHEMA_VERSION,
                   "audio": audio, "start": round(st, 2), "end": round(en, 2),
                   "secs": round(en - st, 2), "text": t,
                   "creator": paths.creator_of(audio), "work": key,
                   "provenance": provenance, "source_path": srt,
                   "model": ASR_MODEL_ID, "language_verdict": wl.get("audio_lang"),
                   "quality_tier": quality_tier(key), "transcript_sha1": tsha}
            # REFUSAL gate: a row missing any provenance field never ships
            if any(row.get(k) in (None, "") for k in
                   ("provenance", "source_path", "model", "language_verdict", "quality_tier",
                    "transcript_sha1")):
                refused += 1
                continue
            rows.append(row)
            per_tier[provenance] = per_tier.get(provenance, 0) + 1
            per_creator[row["creator"]] = per_creator.get(row["creator"], 0) + 1

    secs = sum(r["secs"] for r in rows)
    log(f"\n=== ASR dataset v{SCHEMA_VERSION} {'EMIT' if emit else 'DRY-RUN'} ===")
    log(f"  rows: {len(rows)} ({secs/3600:.1f}h)  ·  per-tier: {per_tier}")
    log(f"  excluded -- deny-listed works: {denied} · wrong/non-ja language: {wrong_lang} · "
        f"unaudited works: {unaudited} · refused rows (incomplete provenance): {refused}")
    for c, n in sorted(per_creator.items(), key=lambda x: -x[1]):
        log(f"    {n:6}  {c}")

    if emit:
        os.makedirs(os.path.dirname(OUT_V2), exist_ok=True)
        with open(OUT_V2, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        log(f"  wrote {OUT_V2}")
        if os.path.exists(LEGACY):
            bak = LEGACY + ".pre-v2.bak"
            if not os.path.exists(bak):
                os.replace(LEGACY, bak)
                log(f"  legacy dataset archived: {bak} (nothing trains on pre-redo pseudo-labels)")
    else:
        log("  (dry-run: nothing written -- emission is the LAST H1 step; use --emit after "
            "Phase-B acceptance + dedup dispositions)")
    return {"rows": len(rows), "hours": secs / 3600, "per_tier": per_tier,
            "denied": denied, "wrong_lang": wrong_lang, "unaudited": unaudited, "refused": refused}


def selftest():
    """Synthetic mirror: one clean-ja work (emits), one wrong-language work (excluded), one
    deny-listed work (excluded), one unaudited work (excluded). No library access."""
    import tempfile, shutil
    d = tempfile.mkdtemp(prefix="asrds_")
    try:
        root = os.path.join(d, "Asmr")
        data = os.path.join(root, "_data")
        os.makedirs(data)
        # patch paths module scope
        old = (paths.ROOT, paths.DATA, paths.DERIVED)
        paths.ROOT, paths.DATA = root, data
        paths.DERIVED = os.path.join(data, "derived")
        g = globals()
        old_out = g["OUT_V2"]
        g["OUT_V2"] = os.path.join(data, "asr_dataset.v2.jsonl")

        def mk(creator, stem, lang_status, lang, srt=True, sidecar=True):
            cdir = os.path.join(root, creator)
            os.makedirs(cdir, exist_ok=True)
            audio = os.path.join(cdir, stem + ".mp3")
            open(audio, "w").close()
            if srt:
                sp = paths.art(audio, "ja.srt", make=True)
                open(sp, "w", encoding="utf-8").write(
                    "1\n00:00:01,000 --> 00:00:03,000\nこんにちは\n\n2\n00:00:03,000 --> 00:00:06,000\nいい天気ですね\n\n")
            if sidecar:
                wp = paths.art(audio, "work_lang.json", make=True)
                json.dump({"status": lang_status, "audio_lang": lang, "audio_conf": 1.0,
                           "speech_slices": 3, "sub_lang": "ja", "audited": "t"},
                          open(wp, "w", encoding="utf-8"))
            return audio

        mk("CreatorA", "good_work", "ok", "ja")                       # -> emits 2 rows
        mk("CreatorB", "english_work", "mismatch", "en")              # -> wrong_lang
        mk("CreatorC", "denied_work", "ok", "ja")                     # -> deny-listed
        mk("CreatorD", "unaudited_work", "ok", "ja", sidecar=False)   # -> unaudited
        json.dump({"works": [{"work": "CreatorC/denied_work"}]},
                  open(os.path.join(data, "golden.json"), "w", encoding="utf-8"))

        r = build(emit=True, log=lambda *_: None)
        emitted = sum(1 for _ in open(g["OUT_V2"], encoding="utf-8"))
        row0 = json.loads(open(g["OUT_V2"], encoding="utf-8").readline())
        ok = (r["rows"] == 2 and emitted == 2 and r["wrong_lang"] == 1 and r["denied"] == 1
              and r["unaudited"] == 1 and r["refused"] == 0
              and row0["provenance"] == "pseudo" and row0["schema_version"] == 2
              and len(row0["transcript_sha1"]) == 16 and row0["language_verdict"] == "ja")
        print(f"selftest: rows={r['rows']} wrong_lang={r['wrong_lang']} denied={r['denied']} "
              f"unaudited={r['unaudited']} refused={r['refused']} emitted={emitted}  "
              f"{'PASS' if ok else 'FAIL'}")
        paths.ROOT, paths.DATA, paths.DERIVED = old
        g["OUT_V2"] = old_out
        return 0 if ok else 1
    finally:
        shutil.rmtree(d, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-chars", type=int, default=2)
    ap.add_argument("--max-secs", type=float, default=30.0)
    ap.add_argument("--emit", action="store_true",
                    help="write the dataset (default dry-run; emission is the LAST H1 step)")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        raise SystemExit(selftest())
    build(a.min_chars, a.max_secs, emit=a.emit)


if __name__ == "__main__":
    main()
