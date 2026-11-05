#!/usr/bin/env python3
r"""
sandbox_research.py -- the PLAYLIST RESEARCH SANDBOX. the owner's curated playlists are a safe testbed
where the local AI researches autonomously + privately: Claude builds the rail, the local model does
the digging, and Claude only ever sees COUNTS / FILE SIZES of the research output -- never its content.

Two phases:
  --triage  (default): every creator folder that arrived from the playlists is canonicalised against
            the known roster (creator_index.json) by name + embedding. Variants of someone we already
            have ("Creator23 ASMR [Japanese VTuber]" -> Creator23) are MERGED, not re-researched; genuinely
            new creators (a creator, a creator, a creator...) become the research queue. Output is metadata
            (names only) -> _data/sandbox/creator_triage.json, safe for Claude to read.
  --research: hands the NEW creators to discover_sources.py (keyless, fast, GPU-free) gently, writing
            into the creator folders; reports only how many sources were found, never reads them.

  python sandbox_research.py --triage
  python sandbox_research.py --research --limit 8
"""
import os, re, sys, json, time, subprocess, argparse, urllib.request
from collections import defaultdict

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths
from remote_catalog import atomic_json
ROOT = paths.ROOT   # library root via paths.py (app no longer lives inside the library, 2026-09-10)
SANDBOX = os.path.join(paths.DATA, "sandbox")
WIKI_SKILL = paths.WIKI_SKILL
LLM_API = os.environ.get("SASAYAKI_WIKI_LLM", "http://localhost:1234/v1")
INDEX = os.path.join(paths.DATA, "creator_index.json")
MEDIA_EXT = (".mp3", ".m4a", ".opus", ".wav", ".flac", ".mp4", ".mkv", ".webm")
SYS_DIRS = {"_wiki", "_data", "_tools", "_cien_staging", "dlsite", "sasayaki", "other",
             "other (unidentified)", "_remote", "_secrets"}
SYS_DIRS.update(name.lower() for name in paths.SKIP)
CJK = r"぀-ヿ㐀-鿿ｦ-ﾝ々ー"
DECOR = re.compile(r"[⚜💎♡☆★🐾🎃🍬🍨🍦🎀✨💕🌙#＃☀-➿\U0001f000-\U0001faff]")
STOP = {"asmr", "ch", "channel", "vtuber", "vtube", "japanese", "vods", "vod", "official",
        "sub", "subbed", "voice", "the", "music", "live", "stream", "ru", "jp", "en"}

# Known duplicate folders — the same creator filed under two names. The second name
# in each pair is treated as an alias of the first (canonical) and merged, not
# re-researched as a separate creator.
KNOWN_DUPLICATES = {
    "Creator01": "Creator01 クリエイター01",
}


def tokens(name):
    """Distinctive tokens from a folder/alias name: longest-ish CJK runs + latin words >=3, minus stopwords."""
    base = DECOR.sub(" ", name)
    base = re.sub(r"[\[\]【】（）()/⧸|,]", " ", base)
    cjk = re.findall(r"[" + CJK + r"]{2,}", base)
    lat = [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z'.]{2,}", base)]
    lat = [w.strip(".'") for w in lat if w not in STOP and w.strip(".'") not in STOP]
    return set(cjk), set(lat)


def cjk_hit(a, b):
    return any(x in y or y in x for x in a for y in b if len(x) >= 2 and len(y) >= 2)


def creator_dirs():
    out = []
    for d in os.listdir(ROOT):
        p = os.path.join(ROOT, d)
        if (not os.path.isdir(p) or d.lower() in SYS_DIRS or d.startswith((".", "_"))
                or os.path.commonpath((os.path.realpath(ROOT), os.path.realpath(p))) != os.path.realpath(ROOT)):
            continue
        # only count it as a creator folder if it actually holds media (directly or one level down)
        has = any(f.lower().endswith(MEDIA_EXT) for f in os.listdir(p)) if _safe(p) else False
        if not has:
            for sub in (os.listdir(p) if _safe(p) else []):
                sp = os.path.join(p, sub)
                if os.path.isdir(sp) and _safe(sp) and any(f.lower().endswith(MEDIA_EXT) for f in os.listdir(sp)):
                    has = True; break
        if has:
            out.append(d)
    return out


def _safe(p):
    try:
        os.listdir(p); return True
    except Exception:
        return False


def _work_count(creator_dir):
    """Count of media files directly in a creator's raw folder -- compared against research_agent.py's
    recorded work_count_at_research to decide skip vs. merge-refresh (see --deep resume logic)."""
    if not _safe(creator_dir):
        return 0
    return sum(1 for f in os.listdir(creator_dir) if f.lower().endswith(MEDIA_EXT))


def sample_titles(folder, k=4):
    p = os.path.join(ROOT, folder); out = []
    try:
        for f in sorted(os.listdir(p)):
            if f.lower().endswith(MEDIA_EXT):
                out.append(os.path.splitext(f)[0])
            elif os.path.isdir(os.path.join(p, f)):
                out.append(f)
            if len(out) >= k:
                break
    except Exception:
        pass
    return out


def load_roster():
    from build_creator_index import valid_creator_id
    with open(INDEX, encoding="utf-8") as source:
        idx = json.load(source)
    if not isinstance(idx, dict) or not isinstance(idx.get("creators"), list):
        raise ValueError("Creator index is invalid; rebuild it before triage.")
    ros = []
    for c in idx["creators"]:
        if (not isinstance(c, dict) or not valid_creator_id(c.get("id"))
                or not isinstance(c.get("aliases"), list)
                or not all(isinstance(alias, str) for alias in c["aliases"])):
            raise ValueError("Creator index has an invalid profile; triage was not replaced.")
        ct = (set(), set())
        for a in c["aliases"]:
            cj, la = tokens(a)
            ct[0].update(cj); ct[1].update(la)
        ros.append({"id": c["id"], "cjk": ct[0], "lat": ct[1], "vec": (c.get("vectors") or {}).get("text")})
    return idx, ros


def name_match(cj, la, ros):
    for r in ros:
        if cjk_hit(cj, r["cjk"]) or (la & r["lat"]):
            return r["id"]
    return None


def llm_up():
    """Is a local LLM backend reachable with a model loaded? Returns (ok, [model ids])."""
    try:
        r = urllib.request.urlopen(LLM_API.rstrip("/") + "/models", timeout=3)
        ids = [m.get("id") for m in (json.loads(r.read().decode()).get("data") or [])]
        return (bool(ids), ids)
    except Exception:
        return (False, [])


def run_private(command, cwd, timeout):
    """Return a safe result without exposing a research subprocess's output."""
    try:
        result = subprocess.run(command, cwd=cwd, capture_output=True, timeout=timeout)
        return None if result.returncode == 0 else f"exit {result.returncode}"
    except subprocess.TimeoutExpired:
        return "timed out"
    except OSError:
        return "could not start"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--triage", action="store_true")
    ap.add_argument("--research", action="store_true", help="fast socials sweep (discover_sources, no LLM)")
    ap.add_argument("--deep", action="store_true", help="deep agentic dossiers (research_agent, needs a local LLM)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--thresh", type=float, default=0.62)
    ap.add_argument("--timeout", type=int, default=900, help="maximum seconds per research subprocess")
    a = ap.parse_args()
    if a.timeout <= 0 or a.limit < 0 or a.rounds < 1:
        ap.error("timeout and rounds must be positive; limit cannot be negative")
    failed = 0
    os.makedirs(SANDBOX, exist_ok=True)

    idx, ros = load_roster()
    canon_ids = {r["id"] for r in ros}
    dirs = creator_dirs()
    merges, new, unresolved = defaultdict(list), [], []

    # resolve known duplicates: map alt-folder -> canonical folder before research queue
    resolved = []
    for d in dirs:
        canon = KNOWN_DUPLICATES.get(d)
        if canon:
            merges[canon].append(d)
        else:
            resolved.append(d)
    dirs = resolved

    for d in dirs:
        if d in canon_ids:
            continue
        cj, la = tokens(d)
        hit = name_match(cj, la, ros)
        if hit:
            merges[hit].append(d)
        else:
            unresolved.append({"folder": d, "cjk": list(cj), "lat": list(la), "titles": sample_titles(d)})

    # embedding fallback for the name-unresolved ones (one batched call)
    if unresolved:
        try:
            from build_creator_index import embed, cos
            qtexts = [u["folder"] + " " + " ".join(u["titles"]) for u in unresolved]
            qvecs = embed(qtexts)
            if not isinstance(qvecs, list) or len(qvecs) != len(unresolved):
                raise RuntimeError("embedding result count mismatch")
            for u, qv in zip(unresolved, qvecs):
                best, bs = None, 0.0
                if qv:
                    for r in ros:
                        if r["vec"]:
                            s = cos(qv, r["vec"])
                            if s > bs: bs, best = s, r["id"]
                # only auto-merge on embedding if it also shares a token (avoid the "all whisper" trap)
                if best and bs >= a.thresh and (set(u["cjk"]) & next((rr["cjk"] for rr in ros if rr["id"] == best), set())
                                                or set(u["lat"]) & next((rr["lat"] for rr in ros if rr["id"] == best), set())):
                    merges[best].append(u["folder"])
                else:
                    new.append({"folder": u["folder"], "guess": best, "score": round(bs, 3), "titles": u["titles"][:3]})
        except Exception as e:
            print(f"[embed fallback skipped: {e}]", file=sys.stderr)
            new = [{"folder": u["folder"], "guess": None, "score": 0, "titles": u["titles"][:3]} for u in unresolved]

    triage = {"updated": time.strftime("%Y-%m-%d %H:%M"),
              "roster": sorted(canon_ids), "merges": {k: sorted(v) for k, v in merges.items()},
              "new": sorted(new, key=lambda x: x["folder"])}
    atomic_json(os.path.join(SANDBOX, "creator_triage.json"), triage)

    nmerge = sum(len(v) for v in merges.values())
    print(f"=== sandbox triage: {len(dirs)} creator folders ===")
    print(f"  known roster: {len(canon_ids)}   variant folders merged: {nmerge}   NEW creators: {len(new)}")
    if merges:
        print("\n  alias merges (variant -> canonical):")
        for c, vs in sorted(merges.items()):
            for v in vs:
                print(f"    {v[:46]:46} -> {c}")
    if new:
        print("\n  NEW creators (research queue):")
        for n in new:
            g = f"  (closest {n['guess']} {n['score']})" if n.get("guess") else ""
            print(f"    {n['folder'][:50]:50}{g}")
    print(f"\n  -> {os.path.join(SANDBOX, 'creator_triage.json')}")

    if a.research:
        queue = [n["folder"] for n in new]
        if a.limit:
            queue = queue[:a.limit]
        print(f"\n=== handing {len(queue)} new creators to discover_sources (gentle, private) ===")
        done = 0
        for c in queue:
            before = _sources_size(c)
            # capture_output so the search's findings stay PRIVATE -- Claude only ever sees the byte delta
            error = run_private([sys.executable, os.path.join(SUB, "discover_sources.py"),
                                 "--root", ROOT, "--creators", c], SUB, a.timeout)
            if error:
                failed += 1
                print(f"  [failed] {c[:44]:44} {error}")
                continue
            after = _sources_size(c)
            done += 1
            print(f"  [{done}/{len(queue)}] {c[:44]:44} sources file: {after} bytes ({'+' if after>before else '='}{after-before})")
            time.sleep(3)
        # log only sizes -- never the content (the research stays private to the local AI)
        with open(os.path.join(SANDBOX, "research_log.txt"), "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M')} researched {done} new creators; failed {failed} (sizes only)\n")

    if a.deep:
        paths.require_wiki_skill("research_agent.py")
        ok, ids = llm_up()
        if not ok:
            print(f"\n=== deep research SKIPPED: no local LLM at {LLM_API} ===")
            print("    load a fast model in LM Studio (:1234) or set SASAYAKI_WIKI_LLM to your Ollama, then rerun --deep")
            return 1
        print(f"\n=== deep agentic dossiers via local LLM ({', '.join(ids[:2])}) — private, profile sizes only ===")
        out = paths.WIKI
        queue = [n["folder"] for n in new]
        if a.limit:
            queue = queue[:a.limit]
        done = 0
        for c in queue:
            prof = os.path.join(out, c, "_profile.md")
            meta_p = os.path.join(out, c, "_profile.meta.json")
            exists = os.path.exists(prof) and os.path.getsize(prof) > 400
            if exists:
                # three-way resume: skip (no new works since last research) / merge-refresh (new
                # works landed -> research_agent.py's own merge logic accumulates, doesn't overwrite)
                # / (the old binary behavior was skip-only, which never refreshed a stale profile)
                prior_count = None
                if os.path.exists(meta_p):
                    try:
                        prior_count = json.load(open(meta_p, encoding="utf-8")).get("work_count_at_research")
                    except Exception:
                        prior_count = None
                cur_count = _work_count(os.path.join(ROOT, c))
                if isinstance(prior_count, int) and not isinstance(prior_count, bool) and cur_count <= prior_count:
                    print(f"  [skip] {c[:44]:44} _profile.md {os.path.getsize(prof)} bytes "
                          f"(already researched, no new works)"); continue
                print(f"  [refresh] {c[:44]:44} {prior_count}->{cur_count} works since last research "
                      f"-> re-researching (will merge, not overwrite)")
            # research_agent emits metadata-only, but capture anyway so nothing of the dossier reaches Claude
            error = run_private([sys.executable, os.path.join(WIKI_SKILL, "research_agent.py"),
                                 "--root", ROOT, "--out", out, "--creators", c, "--rounds", str(a.rounds)],
                                WIKI_SKILL, a.timeout)
            sz = os.path.getsize(prof) if os.path.exists(prof) else 0
            if error or not sz:
                failed += 1
                print(f"  [failed] {c[:44]:44} {error or 'no profile produced'}")
                continue
            done += 1
            print(f"  [{done}/{len(queue)}] {c[:44]:44} _profile.md: {sz} bytes")
            time.sleep(2)
        with open(os.path.join(SANDBOX, "research_log.txt"), "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M')} deep-researched {done} creators; failed {failed} (sizes only)\n")
    return 1 if failed else 0


def _sources_size(creator):
    p = paths.creator_file(creator, "_sources.txt")
    try:
        return os.path.getsize(p)
    except Exception:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
