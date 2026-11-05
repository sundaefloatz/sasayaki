#!/usr/bin/env python3
r"""
embed_segments.py -- within-work timestamped semantic search index, computed on the zettlab iGPU.

Walks every work's best subtitle (.en.srt preferred, else .ja.srt -- official subs are READ ONLY,
never modified), merges cues into ~280-char timestamped windows, and embeds each window with bge-m3
via nas_embed (-> zettlab :8011 iGPU). This is an embedding-shaped job that keeps the NAS busy while
the 3090 translates -- it never loads a CUDA GPU.

Store (compact, resumable):
  _data/segments/meta.jsonl   one JSON line per segment {id, key, creator, base, lang, t0, t1, text}
  _data/segments/vecs.f32     raw little-endian float32, 1024 per row, row i == meta line i
  _data/segments/done.json    list of work paths already embedded (resume across runs)

Usage:
  python embed_segments.py                       # build/extend the index (resumable)
  python embed_segments.py --limit 50            # just 50 works (smoke test)
  python embed_segments.py --query "the moment she whispers right in your ear" -k 12
  python embed_segments.py --stats
"""
import os, re, sys, json, glob, time, struct, argparse

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths

ROOT = paths.ROOT
OUT = os.path.join(paths.DATA, "segments")
META = os.path.join(OUT, "meta.jsonl")
VECS = os.path.join(OUT, "vecs.f32")
DONE = os.path.join(OUT, "done.json")
DIM = 1024
PROTECT = (".en.srt", ".ass", ".ssa")           # official-sub markers (we only read them)

_TS = re.compile(r"(\d\d):(\d\d):(\d\d)[,.](\d\d\d)\s*-->\s*(\d\d):(\d\d):(\d\d)[,.](\d\d\d)")


def secs(h, m, s, ms):
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def parse_srt(path):
    """-> [(t0, t1, text)] ; tolerant of BOM / stray formatting."""
    try:
        raw = open(path, encoding="utf-8", errors="ignore").read()
    except Exception:
        return []
    out, t0, t1, buf = [], None, None, []
    for ln in raw.splitlines():
        m = _TS.search(ln)
        if m:
            if t0 is not None and buf:
                out.append((t0, t1, " ".join(buf).strip()))
            g = m.groups()
            t0, t1, buf = secs(*g[:4]), secs(*g[4:]), []
        elif ln.strip().isdigit() and len(ln.strip()) <= 6:
            continue                                  # SRT cue-index line -- never subtitle text
        elif ln.strip():
            buf.append(ln.strip())
    if t0 is not None and buf:
        out.append((t0, t1, " ".join(buf).strip()))
    return out


def windows(cues, max_chars=280, max_gap=8.0):
    """Merge consecutive cues into ~max_chars windows; break on long silence gaps."""
    win, ws, we, txt = [], None, None, []
    for (a, b, t) in cues:
        if not t:
            continue
        if ws is None:
            ws, we, txt = a, b, [t]
            continue
        joined = " ".join(txt)
        if len(joined) + len(t) > max_chars or (a - we) > max_gap:
            win.append((ws, we, joined))
            ws, we, txt = a, b, [t]
        else:
            we = b
            txt.append(t)
    if txt:
        win.append((ws, we, " ".join(txt)))
    return win


def discover():
    """Yield (sub_path, lang, creator, base, work_id) for every work's best subtitle -- EN
    preferred, else JA -- resolved via the same serving-tier precedence subs_for.py uses
    (official > claude > rseg > plain, mirror-first-then-legacy). Replaces a bare
    glob('**/*.ja.srt' + '**/*.en.srt'): that pattern only matches filenames ENDING in the
    literal '.ja.srt'/'.en.srt', which happens to catch mirror rseg./official./claude. variants
    (they all end that way) but MISSES the plain mirror 'ja.srt'/'en.srt' (too short to match,
    no leading dot) -- an under-count, and for the variants it caught, stripping just the
    trailing '.ja.srt' left the artifact tag (e.g. 'official') stuck to the stem as if it were
    part of the work's own name. work_id dedups format twins (the same track shipped as both
    .wav and .mp3) onto one entry."""
    seen = set()
    def best(audio):
        wid = paths.work_id_full(audio)
        if wid in seen:
            return None
        seen.add(wid)
        for lang in ("en", "ja"):
            p = paths.resolve_tier(audio, lang)
            if p:
                return p, lang, paths.creator_of(audio), paths.stem_of(audio), wid
        return None
    for a in paths.iter_works():
        r = best(a)
        if r:
            yield r
    dla = os.path.join(ROOT, "DLsite")     # iter_works() skips DLsite; walk it directly
    if os.path.isdir(dla):
        for dp, _, fs in os.walk(dla):
            for f in fs:
                if os.path.splitext(f)[1].lower() in paths.AUD and ".subbed." not in f:
                    r = best(os.path.join(dp, f))
                    if r:
                        yield r


def hh(t):
    t = int(t)
    return f"{t//3600:02d}:{t%3600//60:02d}:{t%60:02d}"


def build(limit=None, batch=48):
    import nas_embed
    os.makedirs(OUT, exist_ok=True)
    # done.json keys switched from raw sub-file paths to work_id (paths._work_id) so a legacy
    # sibling that moved into the mirror still counts as "already embedded" instead of causing a
    # spurious re-embed. Old-style path entries won't match any work_id, so upgrading from a
    # pre-existing done.json triggers exactly one full reindex of previously-embedded works (a
    # compute cost, not a correctness issue -- meta.jsonl/vecs.f32 just gain duplicate rows for
    # anything re-embedded; safe, if you want a byte-clean index, delete meta.jsonl/vecs.f32/
    # done.json together and rebuild from scratch instead of upgrading in place).
    done = set(json.load(open(DONE, encoding="utf-8"))) if os.path.exists(DONE) else set()
    works = [w for w in discover() if w[4] not in done]
    if limit:
        works = works[:limit]
    if not works:
        print("[embed_segments] nothing to do (all works embedded).")
        return
    print(f"[embed_segments] {len(works)} works to embed -> zettlab iGPU (bge-m3). resumable.", flush=True)
    mf = open(META, "a", encoding="utf-8")
    vf = open(VECS, "ab")
    row = sum(1 for _ in open(META, encoding="utf-8")) if os.path.exists(META) else 0
    n_seg = n_work = 0
    t_start = time.time()
    for sub, lang, creator, base, wid in works:
        wins = windows(parse_srt(sub))
        wins = [w for w in wins if w[2]]
        if not wins:
            done.add(wid)
            continue
        texts = [w[2] for w in wins]
        vecs = []
        for i in range(0, len(texts), batch):
            chunk = texts[i:i + batch]
            try:
                v = nas_embed.embed(chunk)
            except Exception as e:
                print(f"  ! embed error on {base[:40]}: {e!r} -- skipping rest of work", flush=True)
                v = None
            if not v or len(v) != len(chunk):
                vecs = None
                break
            vecs.extend(v)
        if vecs is None:
            continue                                   # leave undone -> retried next run
        for (t0, t1, txt), vec in zip(wins, vecs):
            mf.write(json.dumps({"id": row, "key": f"{creator}/{base}", "creator": creator,
                                 "base": base, "lang": lang, "t0": round(t0, 1),
                                 "t1": round(t1, 1), "text": txt}, ensure_ascii=False) + "\n")
            vf.write(struct.pack(f"<{DIM}f", *vec[:DIM]))
            row += 1
            n_seg += 1
        done.add(wid)
        n_work += 1
        if n_work % 10 == 0:
            mf.flush(); vf.flush()
            json.dump(sorted(done), open(DONE, "w", encoding="utf-8"))
            el = time.time() - t_start
            print(f"  {n_work}/{len(works)} works  {n_seg} segs  {n_seg/max(el,1):.1f} seg/s  "
                  f"last: {creator[:18]} / {base[:30]}", flush=True)
    mf.close(); vf.close()
    json.dump(sorted(done), open(DONE, "w", encoding="utf-8"))
    print(f"[embed_segments] done: +{n_work} works, +{n_seg} segments in {time.time()-t_start:.0f}s. "
          f"index rows now {row}.", flush=True)


def _load_meta():
    return [json.loads(l) for l in open(META, encoding="utf-8")] if os.path.exists(META) else []


def query(q, k=10, as_json=False):
    import nas_embed, math
    meta = _load_meta()
    if not meta or not os.path.exists(VECS):
        print("[]" if as_json else "no index yet -- run build first."); return
    qv = nas_embed.embed([q])[0]
    qn = math.sqrt(sum(x * x for x in qv)) or 1.0
    qv = [x / qn for x in qv]
    rec = DIM * 4
    best = []
    with open(VECS, "rb") as f:
        for i in range(len(meta)):
            b = f.read(rec)
            if len(b) < rec:
                break
            v = struct.unpack(f"<{DIM}f", b)
            s = sum(a * c for a, c in zip(qv, v))     # vecs are pre-normalized -> dot == cosine
            if len(best) < k:
                best.append((s, i)); best.sort()
            elif s > best[0][0]:
                best[0] = (s, i); best.sort()
    best.sort(reverse=True)
    if as_json:
        out = [{"creator": meta[i]["creator"], "base": meta[i]["base"], "t0": meta[i]["t0"],
                "t1": meta[i]["t1"], "text": meta[i]["text"][:160], "lang": meta[i]["lang"],
                "score": round(s, 3)} for s, i in best]
        print(json.dumps(out, ensure_ascii=False)); return
    print(f'\n  "{q}"  -> top {k} moments\n')
    for s, i in best:
        m = meta[i]
        print(f"  {s:.3f}  [{hh(m['t0'])}-{hh(m['t1'])}] {m['creator'][:16]:16s} {m['base'][:34]:34s}")
        print(f"          {m['text'][:96]}")


def stats():
    meta = _load_meta()
    works = len(set(m["key"] for m in meta))
    vbytes = os.path.getsize(VECS) if os.path.exists(VECS) else 0
    done = len(json.load(open(DONE, encoding="utf-8"))) if os.path.exists(DONE) else 0
    langs = {}
    for m in meta:
        langs[m["lang"]] = langs.get(m["lang"], 0) + 1
    print(f"segments: {len(meta)}  works: {works}  done-marked: {done}")
    print(f"langs: {langs}")
    print(f"vecs.f32: {vbytes/1e6:.1f} MB  (expect {len(meta)*DIM*4/1e6:.1f})")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--query", default="")
    ap.add_argument("-k", type=int, default=10)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--batch", type=int, default=48)
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    if a.stats:
        stats()
    elif a.query:
        query(a.query, a.k, as_json=a.json)
    else:
        build(limit=a.limit or None, batch=a.batch)


if __name__ == "__main__":
    main()
