#!/usr/bin/env python3
"""
voiceprint_pilot.py -- per-creator speaker voiceprints for creator-ID (Sasayaki).

Builds a speaker embedding (SpeechBrain ECAPA-TDNN, 192-dim, CPU) per work by sampling
voiced windows with ffmpeg, averages them into a per-creator reference voiceprint, then
evaluates whether voiceprints separate creators (intra- vs inter-creator cosine) and match
held-out works/clips back to the right creator.

Read-only on all audio. Writes ONLY to <Asmr>\\_data\\voiceprints\\ + voiceprint_report.{json,md}.
Resumable: skips creators whose <creator>.works.json already exists (use --force to redo).

  python voiceprint_pilot.py                         # full pilot (6 default creators)
  python voiceprint_pilot.py --creators "Creator29 クリエイター29"
  python voiceprint_pilot.py --report-only           # just rebuild the report from saved vectors
  python voiceprint_pilot.py --embed-only --npz in.npz --out out.json   # Zettlab comparison leg
  python voiceprint_pilot.py --finalize-compare      # fold host-vs-Zettlab cosine into the report

Design notes:
- Audio is decoded by ffmpeg straight to raw f32le mono @16kHz piped to numpy -- no temp wavs,
  no torchaudio loading. Windows are sampled at fixed body offsets (skip head/tail).
- Embedding is forced onto CPU so it never touches the busy 3090.
- Compare-leg clips are stored post-normalization so the Zettlab applies NO additional
  normalization; this eliminates the double-normalization drift found with Resemblyzer.
- Model weights auto-download to _models/ecapa-voxceleb/ on first run (~80 MB).
"""
import os, sys, json, glob, time, argparse, subprocess
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

MODELS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_models")
ROOT = paths.ROOT
DATA = paths.DATA
OUTDIR = os.path.join(DATA, "voiceprints")
REPORT_JSON = os.path.join(DATA, "voiceprint_report.json")
REPORT_MD = os.path.join(DATA, "voiceprint_report.md")
COMPARE_NPZ = os.path.join(OUTDIR, "_compare_clips.npz")
COMPARE_HOST = os.path.join(OUTDIR, "_compare_host.json")
COMPARE_ZETTLAB = os.path.join(OUTDIR, "_compare_zettlab.json")

DEFAULT_CREATORS = [
    "Creator23 クリエイター23",          # REQUIRED benchmark/anchor (whisper-heavy; twin-gyaru stress case)
    "Creator29 クリエイター29",                   # fully-processed baseline (whisper/breath-heavy)
    "Creator31 クリエイター31",
    "Creator30 クリエイター30",
    "Creator11 クリエイター11",   # video -> demux audio
    "Creator10 クリエイター10",
]
WHISPER_HEAVY = {"Creator23 クリエイター23", "Creator29 クリエイター29"}

AUD = (".m4a", ".mp3", ".wav", ".flac", ".opus", ".ogg", ".aac", ".wma")
VID = (".mp4", ".mkv", ".webm", ".mov", ".m4v")
SKIP_DIRS = ("_aw_benchmark", "_ab_base", "_ab_ft", "_covers", "_cien_staging")
SAMPLE_HINTS = ("さんぷる", "ｻﾝﾌﾟﾙ", "サンプル", "sample", "preview", "test_")

SR = 16000
WIN = 60.0          # seconds per window
K = 3               # windows per work
HEAD_SKIP = 20.0    # skip intros/jingles
TAIL_SKIP = 20.0    # skip outros
MIN_DUR = 75.0      # works shorter than this -> single centre window
STRESS_HINTS = ("姉妹", "分身", "両耳同時", "分裂", "ふたり", "二人", "双子", "twin", "sisters")


# ----------------------------------------------------------------------------- audio
def ffprobe_dur(path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", path],
            capture_output=True, text=True, timeout=30).stdout.strip()
        return float(out)
    except Exception:
        return None


def decode_window(path, ss, dur):
    """ffmpeg -> raw f32le mono @16k -> np.float32. Returns None on failure/empty."""
    try:
        r = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
             "-ss", f"{ss:.2f}", "-t", f"{dur:.2f}", "-i", path,
             "-map", "0:a:0", "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"],
            capture_output=True, timeout=180)
        if r.returncode != 0 or not r.stdout:
            return None
        wav = np.frombuffer(r.stdout, dtype=np.float32).copy()
        return wav if wav.size >= SR else None   # need >=1s
    except Exception:
        return None


def normalize_volume(wav, target_dBFS=-30.0, increase_only=True):
    """RMS dBFS normalization. Applied once on the host; compare-leg npz stores post-norm clips."""
    rms = float(np.sqrt(np.mean(wav.astype(np.float64) ** 2))) + 1e-9
    gain_db = target_dBFS - 20.0 * np.log10(rms)
    if increase_only and gain_db < 0:
        return wav
    return (wav * (10.0 ** (gain_db / 20.0))).astype(np.float32)


def window_offsets(dur):
    if dur is None or dur < MIN_DUR:
        return [max(0.0, (dur or WIN) / 2 - WIN / 2)]
    lo, hi = HEAD_SKIP, max(HEAD_SKIP, dur - TAIL_SKIP - WIN)
    if hi <= lo:
        return [max(0.0, dur / 2 - WIN / 2)]
    return [lo + (hi - lo) * f for f in (0.18, 0.5, 0.82)][:K]


def srt_window_offsets(audio_path, dur):
    """Score 60s sliding windows by word-cue density using the .ja.srt sidecar.

    SFX tokens (short cues, onomatopoeia, brackets) get weight 0; actual words get weight 1.
    Returns top-K window start offsets, or None if no .ja.srt found / parseable.
    """
    import re
    srt = paths.find_sub(audio_path, "ja.srt")   # mirror-first, legacy sibling fallback
    if not srt:
        return None
    try:
        text = open(srt, encoding="utf-8", errors="ignore").read()
    except OSError:
        return None

    # Parse cues: collect (start_sec, cue_text) pairs
    cues = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = block.strip().splitlines()
        if len(lines) < 3:
            continue
        m = re.match(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)", lines[1])
        if not m:
            continue
        h, mn, s = int(m[1]), int(m[2]), int(m[3])
        start = h * 3600 + mn * 60 + s + int(m[4]) / 1000
        cue_text = " ".join(lines[2:]).strip()
        cues.append((start, cue_text))

    if not cues:
        return None

    SFX_RE = re.compile(
        r"^[\（\(【\[♪♫～〜\*\-・。、…　\s]+$"   # pure punctuation/SFX frame
        r"|^[ぁ-ん]{1,4}[っ…～♡♥]*$"              # short kana-only onomatopoeia
        r"|^[（\(].+[）\)]$"                        # bracketed stage direction
    )

    def word_score(t):
        t = t.strip()
        if not t or SFX_RE.match(t):
            return 0
        return 1

    # Slide WIN-second windows, step=10s; score = sum of word_score for cues inside
    step = 10.0
    lo = HEAD_SKIP
    hi = max(lo, (dur or WIN * 4) - TAIL_SKIP - WIN)
    candidates = []
    ss = lo
    while ss <= hi + 0.1:
        score = sum(word_score(ct) for (st, ct) in cues if ss <= st < ss + WIN)
        candidates.append((score, ss))
        ss += step

    if not candidates or max(s for s, _ in candidates) == 0:
        return None  # no speech found -> fall back to fixed offsets

    candidates.sort(key=lambda x: -x[0])
    # Pick top-K non-overlapping windows (greedy)
    chosen = []
    for _, ss in candidates:
        if all(abs(ss - c) >= WIN for c in chosen):
            chosen.append(ss)
        if len(chosen) >= K:
            break
    return sorted(chosen) if chosen else None


# ----------------------------------------------------------------------------- works
def is_sample(name):
    n = name.lower()
    return any(h.lower() in n for h in SAMPLE_HINTS)


def is_stress(title):
    t = title.lower()
    return any(h.lower() in t for h in STRESS_HINTS)


def find_works(creator):
    """Audio/video files for a creator, excluding A/B-variant dirs, samples, and *.subbed.*"""
    cdir = os.path.join(ROOT, creator)
    works = []
    for dp, dn, fn in os.walk(cdir):
        dn[:] = [d for d in dn if d not in SKIP_DIRS]
        for f in fn:
            ext = os.path.splitext(f)[1].lower()
            if ext not in AUD and ext not in VID:
                continue
            if ".subbed." in f.lower() or is_sample(f):
                continue
            works.append(os.path.join(dp, f))
    # dedup by basename, prefer audio over video when both exist for the same work
    by_base = {}
    for w in works:
        base = os.path.splitext(os.path.basename(w))[0]
        ext = os.path.splitext(w)[1].lower()
        keep = by_base.get(base)
        if keep is None or (os.path.splitext(keep)[1].lower() in VID and ext in AUD):
            by_base[base] = w
    return sorted(by_base.values())


# ----------------------------------------------------------------------------- embedding
def embed_work(encoder, path):
    import torch
    dur = ffprobe_dur(path)
    vecs, spans = [], []
    clips = []  # (offset, post-norm wav) kept for compare-subset export
    for ss in (srt_window_offsets(path, dur) or window_offsets(dur)):
        wav = decode_window(path, ss, WIN)
        if wav is None:
            continue
        wav = normalize_volume(wav)
        try:
            t = torch.tensor(wav).unsqueeze(0)       # [1, T]
            lens = torch.ones(1)
            with torch.no_grad():
                v = encoder.encode_batch(t, lens)    # [1, 1, 192]
            v = v.squeeze().numpy().astype(np.float32)
        except Exception as e:
            print(f"    embed fail @ {ss:.0f}s: {e}", flush=True)
            continue
        v = v / (np.linalg.norm(v) + 1e-9)
        vecs.append(v)
        spans.append(round(ss, 1))
        clips.append((round(ss, 1), wav))
    if not vecs:
        return None
    m = np.mean(vecs, axis=0)
    m = m / (np.linalg.norm(m) + 1e-9)
    return {"vec": m.astype(np.float32), "spans": spans, "n": len(vecs),
            "durSec": round(dur, 1) if dur else None, "_clips": clips}


def load_encoder():
    from speechbrain.inference.classifiers import EncoderClassifier
    from speechbrain.utils.fetching import LocalStrategy
    savedir = os.path.join(MODELS_DIR, "ecapa-voxceleb")
    enc = EncoderClassifier.from_hparams(
        source="speechbrain/spkrec-ecapa-voxceleb",
        savedir=savedir,
        run_opts={"device": "cpu"},
        local_strategy=LocalStrategy.COPY,
    )
    enc.eval()
    return enc


# ----------------------------------------------------------------------------- per-creator
def creator_json(creator):
    return os.path.join(OUTDIR, f"{safe(creator)}.works.json")


def creator_npy(creator):
    return os.path.join(OUTDIR, f"{safe(creator)}.npy")


def safe(name):
    return "".join(c if (c.isalnum() or c in " -_") else "_" for c in name).strip()


def build_creator(encoder, creator, compare_pool):
    out_j = creator_json(creator)
    if os.path.exists(out_j):
        print(f"[skip] {creator} (already done)", flush=True)
        return json.load(open(out_j, encoding="utf-8"))
    works = find_works(creator)
    print(f"[{creator}] {len(works)} works", flush=True)
    rows = []
    for i, w in enumerate(works, 1):
        title = os.path.splitext(os.path.basename(w))[0]
        t0 = time.time()
        r = embed_work(encoder, w)
        if r is None:
            print(f"  ({i}/{len(works)}) NO AUDIO  {title[:60]}", flush=True)
            continue
        stress = is_stress(title)
        rows.append({"title": title, "path": os.path.relpath(w, ROOT), "vec": r["vec"].tolist(),
                     "spans": r["spans"], "n": r["n"], "durSec": r["durSec"], "stress": stress})
        # contribute a couple of clips to the host<->Zettlab compare subset
        if len(compare_pool) < 36 and r["_clips"]:
            off, wav = r["_clips"][0]
            compare_pool.append((f"{safe(creator)}|{i}|{int(off)}", wav, r["vec"].tolist()))
        print(f"  ({i}/{len(works)}) {r['n']}win {time.time()-t0:4.1f}s "
              f"{'[stress] ' if stress else ''}{title[:55]}", flush=True)
    data = {"creator": creator, "whisperHeavy": creator in WHISPER_HEAVY, "works": rows}
    os.makedirs(OUTDIR, exist_ok=True)
    json.dump(data, open(out_j, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    # per-creator reference = mean of non-stress work vecs, L2-normalized
    clean = [np.asarray(r["vec"], np.float32) for r in rows if not r["stress"]]
    if clean:
        ref = np.mean(clean, axis=0)
        ref = ref / (np.linalg.norm(ref) + 1e-9)
        np.save(creator_npy(creator), ref.astype(np.float32))
    return data


# ----------------------------------------------------------------------------- evaluation
def cos(a, b):
    a = np.asarray(a, np.float32); b = np.asarray(b, np.float32)
    return float(a @ b / ((np.linalg.norm(a) * np.linalg.norm(b)) + 1e-9))


def split_train_holdout(rows):
    """Hold out the most-recent ~20% of (clean, single-speaker) works; >=4 works needed."""
    clean = sorted([r for r in rows if not r["stress"]], key=lambda r: r["title"])
    if len(clean) < 4:
        return clean, []
    k = max(1, round(len(clean) * 0.2))
    return clean[:-k], clean[-k:]


def build_report(creators):
    data = {}
    for c in creators:
        j = creator_json(c)
        if os.path.exists(j):
            data[c] = json.load(open(j, encoding="utf-8"))
    names = [c for c in creators if c in data]
    if not names:
        print("no creator data yet", flush=True)
        return

    # train/holdout split + train-only references
    train_ref, holdout, stress_rows = {}, {}, {}
    for c in names:
        rows = data[c]["works"]
        tr, ho = split_train_holdout(rows)
        if tr:
            ref = np.mean([np.asarray(r["vec"], np.float32) for r in tr], axis=0)
            train_ref[c] = ref / (np.linalg.norm(ref) + 1e-9)
        holdout[c] = ho
        stress_rows[c] = [r for r in rows if r["stress"]]

    ref_names = [c for c in names if c in train_ref]

    # similarity matrix (train references)
    matrix = {a: {b: round(cos(train_ref[a], train_ref[b]), 4) for b in ref_names} for a in ref_names}

    # intra cohesion: mean cos(work, own train ref) over train works
    intra = {}
    for c in ref_names:
        tr, _ = split_train_holdout(data[c]["works"])
        intra[c] = round(float(np.mean([cos(r["vec"], train_ref[c]) for r in tr])), 4) if tr else None
    # inter separation: mean cos(ref_c, ref_other)
    inter = {c: round(float(np.mean([matrix[c][o] for o in ref_names if o != c])), 4)
             for c in ref_names}

    # held-out work matching (top-1)
    ho_total = ho_correct = 0
    ho_detail = []
    for c in ref_names:
        for r in holdout.get(c, []):
            scores = sorted(((cos(r["vec"], train_ref[o]), o) for o in ref_names), reverse=True)
            pred = scores[0][1]
            ok = (pred == c)
            ho_total += 1; ho_correct += int(ok)
            ho_detail.append({"creator": c, "title": r["title"][:60], "pred": pred,
                              "ok": ok, "top": round(scores[0][0], 3),
                              "margin": round(scores[0][0] - scores[1][0], 3) if len(scores) > 1 else None})

    # stress (multi-speaker) works: own-ref cos vs best-other
    stress_detail = []
    for c in ref_names:
        for r in stress_rows.get(c, []):
            own = cos(r["vec"], train_ref[c])
            other = max((cos(r["vec"], train_ref[o]), o) for o in ref_names if o != c)
            stress_detail.append({"creator": c, "title": r["title"][:60],
                                  "ownCos": round(own, 3), "bestOther": other[1],
                                  "bestOtherCos": round(other[0], 3)})

    mean_intra = round(float(np.mean([v for v in intra.values() if v is not None])), 4)
    mean_inter = round(float(np.mean(list(inter.values()))), 4)
    device = json.load(open(REPORT_JSON, encoding="utf-8")).get("device") if os.path.exists(REPORT_JSON) else None

    rep = {
        "generated": time.strftime("%Y-%m-%d %H:%M"),
        "model": "SpeechBrain ECAPA-TDNN (spkrec-ecapa-voxceleb, 192-d, CPU)",
        "creators": {c: {"works": len(data[c]["works"]),
                         "clean": len([r for r in data[c]["works"] if not r["stress"]]),
                         "stress": len(stress_rows[c]), "heldOut": len(holdout.get(c, [])),
                         "whisperHeavy": data[c]["whisperHeavy"], "intraCohesion": intra.get(c)}
                     for c in names},
        "separation": {"meanIntra": mean_intra, "meanInter": mean_inter,
                       "gap": round(mean_intra - mean_inter, 4),
                       "verdict": "SEPARATES" if mean_intra - mean_inter > 0.10 else
                                  "WEAK" if mean_intra - mean_inter > 0.03 else "FAILS"},
        "matrix": matrix,
        "intraCohesion": intra, "interSeparation": inter,
        "heldOut": {"total": ho_total, "correct": ho_correct,
                    "top1Acc": round(ho_correct / ho_total, 3) if ho_total else None,
                    "detail": ho_detail},
        "stress": stress_detail,
        "device": device,
    }
    json.dump(rep, open(REPORT_JSON, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    write_md(rep)
    print(f"\nreport -> {REPORT_JSON}\n  separation: intra {mean_intra} vs inter {mean_inter} "
          f"(gap {rep['separation']['gap']}, {rep['separation']['verdict']})\n"
          f"  held-out top-1: {rep['heldOut']['top1Acc']}", flush=True)


def write_md(rep):
    L = []
    L.append("# Sasayaki — Creator-ID Voiceprint Pilot — Verdict\n")
    L.append(f"*{rep['generated']} · {rep['model']}*\n")
    s = rep["separation"]
    L.append(f"## Headline: **{s['verdict']}**")
    L.append(f"- Mean **intra-creator** cohesion: **{s['meanIntra']}**")
    L.append(f"- Mean **inter-creator** similarity: **{s['meanInter']}**")
    L.append(f"- Separation gap: **{s['gap']}** (>0.10 = clean separation)")
    ho = rep["heldOut"]
    L.append(f"- Held-out work match (top-1): **{ho['top1Acc']}** ({ho['correct']}/{ho['total']})")
    dev = rep.get("device")
    if dev:
        L.append(f"- Host↔Zettlab device agreement: **{dev.get('meanCos')}** "
                 f"({dev.get('n')} clips, {dev.get('note','')})")
    else:
        L.append("- Host↔Zettlab device agreement: *host-only (comparison leg not run)*")
    L.append("\n## Per-creator")
    L.append("| Creator | works | clean | held-out | whisper | intra cohesion |")
    L.append("|---|--:|--:|--:|:--:|--:|")
    for c, v in rep["creators"].items():
        L.append(f"| {c} | {v['works']} | {v['clean']} | {v['heldOut']} | "
                 f"{'yes' if v['whisperHeavy'] else ''} | {v['intraCohesion']} |")
    L.append("\n## Similarity matrix (creator reference vs reference)")
    cs = list(rep["matrix"].keys())
    L.append("| | " + " | ".join(short(c) for c in cs) + " |")
    L.append("|---|" + "---|" * len(cs))
    for a in cs:
        L.append(f"| **{short(a)}** | " + " | ".join(f"{rep['matrix'][a][b]:.2f}" for b in cs) + " |")
    L.append("\n## Whisper / binaural robustness")
    for c, v in rep["creators"].items():
        if v["whisperHeavy"]:
            L.append(f"- **{c}** (whisper-heavy): intra cohesion {v['intraCohesion']} "
                     f"vs inter {rep['interSeparation'].get(c)} — "
                     f"{'holds' if (v['intraCohesion'] or 0) - (rep['interSeparation'].get(c) or 0) > 0.10 else 'degraded'}")
    if rep["stress"]:
        L.append("\n## Multi-speaker stress works (twin-gyaru etc. — expect low cohesion)")
        for d in rep["stress"]:
            L.append(f"- {d['creator']}: own {d['ownCos']} vs best-other {d['bestOther']} "
                     f"{d['bestOtherCos']} — {d['title']}")
    L.append("\n## Held-out matches")
    for d in ho["detail"]:
        L.append(f"- {'✓' if d['ok'] else '✗'} {d['creator']} → **{d['pred']}** "
                 f"(cos {d['top']}, margin {d['margin']}) — {d['title']}")
    open(REPORT_MD, "w", encoding="utf-8").write("\n".join(L) + "\n")


def short(c):
    return c.split()[0].split("-")[0].strip()[:10]


# ----------------------------------------------------------------------------- compare leg
def export_compare(compare_pool):
    if not compare_pool:
        return
    arrays = {cid: wav for cid, wav, _ in compare_pool}
    host = {cid: vec for cid, _, vec in compare_pool}
    np.savez_compressed(COMPARE_NPZ, **arrays)
    json.dump(host, open(COMPARE_HOST, "w"), indent=0)
    print(f"compare subset -> {COMPARE_NPZ} ({len(arrays)} clips) + host vecs", flush=True)


def embed_only(npz_path, out_path):
    import torch
    enc = load_encoder()
    z = np.load(npz_path)
    out = {}
    for cid in z.files:
        # clips are stored post-normalization; don't normalize again
        wav = z[cid].astype(np.float32)
        t = torch.tensor(wav).unsqueeze(0)
        lens = torch.ones(1)
        with torch.no_grad():
            v = enc.encode_batch(t, lens).squeeze().numpy().astype(np.float32)
        v = v / (np.linalg.norm(v) + 1e-9)
        out[cid] = v.tolist()
    json.dump(out, open(out_path, "w"), indent=0)
    print(f"embedded {len(out)} clips -> {out_path}", flush=True)


def finalize_compare():
    if not (os.path.exists(COMPARE_HOST) and os.path.exists(COMPARE_ZETTLAB)):
        print("compare files missing; leaving report host-only", flush=True)
        return
    h = json.load(open(COMPARE_HOST)); z = json.load(open(COMPARE_ZETTLAB))
    ids = [k for k in h if k in z]
    coss = [cos(h[k], z[k]) for k in ids]
    dev = {"meanCos": round(float(np.mean(coss)), 5), "minCos": round(float(np.min(coss)), 5),
           "n": len(ids), "note": "resemblyzer-cpu both sides"}
    rep = json.load(open(REPORT_JSON, encoding="utf-8"))
    rep["device"] = dev
    json.dump(rep, open(REPORT_JSON, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    write_md(rep)
    print(f"device agreement: mean cos {dev['meanCos']} over {dev['n']} clips", flush=True)


# ----------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--creators", nargs="*", default=DEFAULT_CREATORS)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--report-only", action="store_true")
    ap.add_argument("--embed-only", action="store_true")
    ap.add_argument("--finalize-compare", action="store_true")
    ap.add_argument("--npz"); ap.add_argument("--out")
    a = ap.parse_args()

    if a.embed_only:
        return embed_only(a.npz, a.out)
    if a.finalize_compare:
        return finalize_compare()

    os.makedirs(OUTDIR, exist_ok=True)
    creators = a.creators
    if a.report_only:
        return build_report(creators)

    if a.force:
        for c in creators:
            for p in (creator_json(c), creator_npy(c)):
                if os.path.exists(p):
                    os.remove(p)

    enc = load_encoder()
    print("voice encoder ready (cpu)\n", flush=True)
    compare_pool = []
    for c in creators:
        t0 = time.time()
        build_creator(enc, c, compare_pool)
        print(f"  -> {c} done in {time.time()-t0:.0f}s\n", flush=True)
        try:
            build_report(creators)   # rebuild after each creator so partial value survives
        except Exception as e:
            print(f"  [report rebuild deferred: {e}]", flush=True)
    export_compare(compare_pool)
    build_report(creators)
    print("\nPILOT COMPLETE", flush=True)


if __name__ == "__main__":
    main()
