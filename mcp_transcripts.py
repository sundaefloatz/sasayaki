#!/usr/bin/env python3
r"""
mcp_transcripts.py -- MCP server that exposes Sasayaki's TRANSCRIPTS (JA/EN subtitle sidecars) to a
local LLM over stdio. Built for LM Studio's MCP support, but any MCP client (Claude Desktop / Code,
Cursor, ...) can use it the same way.

    python mcp_transcripts.py              # serve over stdio (what LM Studio launches)
    python mcp_transcripts.py --reindex    # (re)build the search index, print stats, exit
    python mcp_transcripts.py --search Q   # quick CLI search (no MCP), for smoke tests
    python mcp_transcripts.py --selftest   # parse/align/resolve unit checks on synthetic data
    python mcp_transcripts.py --embed-wiki # one-time: vectorise wiki.db summaries for wiki_semantic_search
                                           # (default backend: local Ollama + bge-m3; env SASAYAKI_EMBED_API/_MODEL)

LM Studio registration (~/.lmstudio/mcp.json, "Edit mcp.json" in the Program tab):
    "sasayaki-transcripts": {
      "command": "C:\\Users\\<you>\\AppData\\Local\\Programs\\Python\\Python313\\python.exe",
      "args":    ["C:\\Users\\owner\\Documents\\dev\\sasayaki\\mcp_transcripts.py"]
    }

WHAT IT SERVES -- (1) the app's primary data: each work's best available subtitle per language,
resolved through paths.resolve_tier() (official > claude > rseg > plain, mirror-first then legacy
sibling), plus the acoustic metadata already in _wiki/audio_index.json; and (2) the local LLM's
OWN research wiki (_wiki/<creator>/_profile.md, _overview.md, <work>.md, INDEX.md, and wiki.db's
per-work summaries + embeddings) via the wiki_* tools. The wiki is behind the local-wiki skill's
privacy contract (the CLOUD assistant must not read it); serving it to the LOCAL model that wrote
it is inside that boundary. If this server is ever wired to a cloud client, run it with
SASAYAKI_MCP_WIKI=0 and the wiki tools are not registered at all.

Tools (kept few and small-output on purpose -- the consumer is a local model, so every result is
bounded and pageable):
    list_creators()                       creators with work / JA / EN counts
    list_works(creator, query, offset, limit)
    get_transcript(work, lang, format, offset, limit_chars, start_sec, end_sec)
    search_transcripts(query, lang, creator, limit)   full-text (FTS5 trigram: JA substrings work)
    get_work_info(work)                   duration, loudness, tags, resolved sub paths/tiers
    reindex_transcripts(full, wait)       refresh the index (auto-refreshes every 10 min anyway)
  wiki (when SASAYAKI_MCP_WIKI != 0):
    wiki_list(creator)                    who has a profile / overview / how many work notes
    wiki_get(creator, note, offset, limit_chars)      read profile | overview | index | <work> note
    wiki_search(query, creator, kind, limit)          full-text over all wiki markdown
    wiki_semantic_search(query, creator, k)           meaning search over wiki.db summaries
                                                      (vectors built once via --embed-wiki)

Index: SQLite + FTS5 at _data/transcript_index.db (app-owned, rebuildable cache; incremental by
sub-file mtime). Built in a background thread at startup so the MCP handshake is instant; the first
tool call that needs it waits for the build. Stdout is the MCP wire -- NEVER print to it here; all
diagnostics go to stderr via logging.
"""
import os, sys, re, json, time, bisect, sqlite3, logging, threading, argparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths  # noqa: E402  (sibling module: the single source of truth for where sidecars live)

log = logging.getLogger("sasayaki-mcp")
logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="[sasayaki-mcp] %(message)s")

# ~280 MB for ~1,900 works / ~880k cues (trigram FTS is fat) and it lives in the synced _data tree by
# convention -- point SASAYAKI_TRANSCRIPT_DB somewhere local-only if the NAS mirror churn bothers you.
DB_PATH = os.environ.get("SASAYAKI_TRANSCRIPT_DB", os.path.join(paths.DATA, "transcript_index.db"))
AUDIO_INDEX = os.path.join(paths.WIKI, "audio_index.json")
# --- wiki (the local LLM's own research: _profile.md / _overview.md / <work>.md + wiki.db) ---
# The consumer here is the LOCAL model, i.e. the author of that research, so serving it is inside
# the local-wiki privacy boundary. If this server is ever pointed at a CLOUD client, start it with
# SASAYAKI_MCP_WIKI=0 to hide the wiki tools and keep that contract intact.
WIKI_DIR = paths.WIKI
WIKI_DB = os.path.join(paths.WIKI, "wiki.db")            # local_wiki.py: per-work summaries + embeddings
WIKI_ENABLED = os.environ.get("SASAYAKI_MCP_WIKI", "1") != "0"
# wiki_semantic_search vectors are BUILT (`--embed-wiki`) and QUERIED through one OpenAI-compatible
# /embeddings endpoint + model; the model name is stored with every vector so a mismatch can't
# silently rank garbage. Default = the local Ollama with bge-m3 (already pulled on this box).
EMBED_API = os.environ.get("SASAYAKI_EMBED_API", "http://localhost:11434/v1")
EMBED_MODEL = os.environ.get("SASAYAKI_EMBED_MODEL", "bge-m3")
REFRESH_S = 600                 # auto-refresh the catalog if older than this (cheap mtime scan)
LANGS = ("ja", "zh", "en")      # source langs first; 'en' is the translation lane
SRC_LANGS = ("ja", "zh")
MAX_CHARS_CAP = 40_000          # hard ceiling on a single get_transcript page
DEFAULT_CHARS = 6_000           # ~1.5k tokens: small-model friendly default page

_refresh_lock = threading.Lock()   # one refresh at a time; reads never take it
_tls = threading.local()           # one sqlite connection per thread (FastMCP may use several)
_bg = None                         # background refresh thread
_progress = {"state": "idle", "done": 0, "total": 0, "started": None, "last": None, "error": None}


# ----------------------------------------------------------------------------------------------
# library enumeration / ids
# ----------------------------------------------------------------------------------------------
def _creator_dirs():
    """Top-level library dirs that hold content. paths.SKIP keeps root-wide BATCH jobs away from
    DLsite (so a transcribe sweep doesn't eat 900 works by accident), but for *reading* transcripts
    DLsite is first-class content -- re-include it explicitly."""
    out = []
    try:
        names = sorted(os.listdir(paths.ROOT))
    except OSError:
        return out
    for d in names:
        p = os.path.join(paths.ROOT, d)
        if not os.path.isdir(p):
            continue
        if d == "DLsite" or not paths._is_skip_root_dir(d):
            out.append(d)
    return out


def _work_id(audio):
    """Stable, unique, human-readable id: the audio's path relative to the library root, minus the
    extension, with forward slashes. e.g. 'Creator31 クリエイター31/2025-04-12-audio/2025-04-12-audio' or
    'DLsite/Audio/Whisp/<work>/mp3/Track01'. (paths.work_key() is creator/stem and collides for
    DLsite's Track01.mp3-style names -- this doesn't.)"""
    rel = os.path.relpath(audio, paths.ROOT).replace("\\", "/")
    return os.path.splitext(rel)[0]


def _tier_of(sub_path, lang):
    if not sub_path:
        return None
    base = os.path.basename(sub_path)
    if base == f"{lang}.srt":
        return "plain"
    suf = f".{lang}.srt"
    if base.endswith(suf):
        pre = base[:-len(suf)]
        return pre if pre in ("official", "claude", "rseg") else "legacy"
    return "other"


def _fmt_time(sec):
    if sec is None:
        return "?"
    sec = int(sec)
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# ----------------------------------------------------------------------------------------------
# srt parsing / alignment
# ----------------------------------------------------------------------------------------------
_TS = re.compile(r"(\d+):(\d\d):(\d\d)[,.](\d{1,3})")


def _ts(s):
    m = _TS.search(s)
    if not m:
        raise ValueError(s)
    h, mi, se, ms = m.groups()
    return int(h) * 3600 + int(mi) * 60 + int(se) + int(ms.ljust(3, "0")) / 1000.0


def parse_srt(path):
    """-> [(start_sec, end_sec, text), ...]. Tolerant: BOM, CRLF, missing index lines, multi-line
    cues (joined with spaces), garbage blocks (skipped)."""
    try:
        raw = open(path, "rb").read().decode("utf-8-sig", errors="replace")
    except OSError:
        return []
    # normalise line endings from BYTES: text-mode reading would turn the Windows-double-translated
    # "\r\r\n" (a real thing in the wild) into "\n\n", splitting every line into its own block.
    raw = raw.replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n")
    cues = []
    for block in re.split(r"\n[ \t]*\n", raw.strip()):
        lines = block.split("\n")
        ti = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if ti is None:
            continue
        try:
            a, b = lines[ti].split("-->", 1)
            start, end = _ts(a), _ts(b)
        except Exception:
            continue
        text = " ".join(l.strip() for l in lines[ti + 1:] if l.strip())
        if text:
            cues.append((start, end, text))
    return cues


def align_cues(src, en):
    """Pair source-language cues with EN cues. Same count -> positional (the translate lane keeps
    timing 1:1); otherwise nearest-start-time match. -> [(start, end, src_text, en_text_or_None)]."""
    if not src:
        return [(s, e, None, t) for s, e, t in en]
    if not en:
        return [(s, e, t, None) for s, e, t in src]
    if len(src) == len(en):
        return [(s, e, t, en[i][2]) for i, (s, e, t) in enumerate(src)]
    starts = [c[0] for c in en]
    out = []
    for s, e, t in src:
        i = bisect.bisect_left(starts, s)
        cand = [j for j in (i - 1, i) if 0 <= j < len(en)]
        j = min(cand, key=lambda k: abs(en[k][0] - s)) if cand else None
        out.append((s, e, t, en[j][2] if j is not None and abs(en[j][0] - s) <= 3.0 else None))
    return out


# ----------------------------------------------------------------------------------------------
# index (SQLite + FTS5 trigram)
# ----------------------------------------------------------------------------------------------
def _db():
    """Per-thread connection. WAL so readers never block the (background) writer and vice versa;
    busy_timeout so the rare lock collision waits instead of erroring."""
    con = getattr(_tls, "con", None)
    if con is None:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        con = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
        con.execute("PRAGMA busy_timeout=30000")
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        _tls.con = con
        con.executescript("""
            CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS works(
                id TEXT PRIMARY KEY, creator TEXT, title TEXT, audio TEXT, duration REAL,
                ja_path TEXT, ja_tier TEXT, ja_mtime REAL, ja_cues INTEGER,
                zh_path TEXT, zh_tier TEXT, zh_mtime REAL, zh_cues INTEGER,
                en_path TEXT, en_tier TEXT, en_mtime REAL, en_cues INTEGER);
            CREATE INDEX IF NOT EXISTS works_creator ON works(creator);
            CREATE VIRTUAL TABLE IF NOT EXISTS cues USING fts5(
                text, work_id UNINDEXED, lang UNINDEXED, idx UNINDEXED, start UNINDEXED, "end" UNINDEXED,
                tokenize='trigram');
            CREATE TABLE IF NOT EXISTS wiki_files(
                path TEXT PRIMARY KEY, creator TEXT, note TEXT, kind TEXT, mtime REAL, size INTEGER);
            CREATE VIRTUAL TABLE IF NOT EXISTS wiki USING fts5(
                text, path UNINDEXED, creator UNINDEXED, note UNINDEXED, kind UNINDEXED,
                tokenize='trigram');
            CREATE TABLE IF NOT EXISTS wiki_vec(
                key TEXT PRIMARY KEY, creator TEXT, work TEXT, date TEXT, wiki_path TEXT,
                model TEXT, dim INTEGER, vec TEXT, summary_hash TEXT, ts REAL);
        """)
    return con


def _meta(k, default=None):
    r = _db().execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r[0] if r else default


def _set_meta(k, v):
    _db().execute("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)", (k, str(v)))


def _load_durations():
    """relpath-with-backslashes (audio_index.json's key) -> durationSec. Best-effort."""
    try:
        d = json.load(open(AUDIO_INDEX, encoding="utf-8"))
        return {k: v.get("durationSec") for k, v in d.items() if isinstance(v, dict)}
    except Exception as e:
        log.warning("audio_index.json unreadable (%r) -- durations will be missing", e)
        return {}


def _wiki_kind(name):
    if name == "_profile.md":
        return "profile"
    if name == "_overview.md":
        return "overview"
    if name == "INDEX.md":
        return "index"
    if name.endswith(".md") and not name.startswith("_"):
        return "work"
    return None                     # .bak-*, .meta.json, _reference.txt, images, ... -> not a note


def _iter_wiki_files():
    """(path, creator, note, kind) for every markdown note in the wiki: INDEX.md at the root plus
    _profile.md / _overview.md / <work>.md per creator dir. Backups (*.md.bak-*), sidecars and
    non-markdown files are skipped by construction (see _wiki_kind)."""
    if not os.path.isdir(WIKI_DIR):
        return
    idx = os.path.join(WIKI_DIR, "INDEX.md")
    if os.path.isfile(idx):
        yield idx, "", "INDEX.md", "index"
    for c in sorted(os.listdir(WIKI_DIR)):
        cdir = os.path.join(WIKI_DIR, c)
        if not os.path.isdir(cdir) or c.startswith((".", "_")) or c == "thumbs":
            continue
        for f in sorted(os.listdir(cdir)):
            k = _wiki_kind(f)
            if k and k != "index":
                yield os.path.join(cdir, f), c, f, k


def _refresh_wiki(con):
    """Incremental FTS index of the wiki markdown (mtime-based, one short txn per note)."""
    old = {r[0]: r[1] for r in con.execute("SELECT path, mtime FROM wiki_files")}
    seen, n_new, n_upd = set(), 0, 0
    for p, c, note, kind in _iter_wiki_files():
        try:
            st = os.stat(p)
        except OSError:
            continue
        seen.add(p)
        if old.get(p) == st.st_mtime:
            continue
        try:
            text = open(p, "rb").read().decode("utf-8-sig", errors="replace")
        except OSError:
            continue
        con.execute("BEGIN")
        con.execute("DELETE FROM wiki WHERE path=?", (p,))
        con.execute("INSERT INTO wiki(text, path, creator, note, kind) VALUES(?,?,?,?,?)", (text, p, c, note, kind))
        con.execute("INSERT OR REPLACE INTO wiki_files(path, creator, note, kind, mtime, size) VALUES(?,?,?,?,?,?)",
                    (p, c, note, kind, st.st_mtime, st.st_size))
        con.commit()
        if p in old:
            n_upd += 1
        else:
            n_new += 1
    gone = [p for p in old if p not in seen]
    for p in gone:
        con.execute("DELETE FROM wiki WHERE path=?", (p,))
        con.execute("DELETE FROM wiki_files WHERE path=?", (p,))
    con.commit()
    return {"notes": con.execute("SELECT COUNT(*) FROM wiki_files").fetchone()[0],
            "new": n_new, "updated": n_upd, "removed": len(gone)}


def refresh_index(force=False, full=False):
    """Incremental catalog refresh: walk the library, (re)parse only subs whose path/mtime changed,
    drop vanished works. Commits PER WORK so concurrent readers see a consistent, growing index and
    never wait more than one work's insert. Returns stats. Cheap when nothing changed. Only one
    refresh runs at a time; a second caller gets {'refreshed': False, 'busy': True}."""
    if not _refresh_lock.acquire(blocking=False):
        return {"refreshed": False, "busy": True, **_status()}
    try:
        con = _db()
        if full:
            con.execute("DELETE FROM cues"); con.execute("DELETE FROM works"); con.commit()
        last = float(_meta("last_refresh", 0) or 0)
        have = con.execute("SELECT COUNT(*) FROM works").fetchone()[0]
        if not force and have and time.time() - last < REFRESH_S:
            return {"refreshed": False, "works": have, "age_s": int(time.time() - last)}
        t0 = time.time()
        _progress.update(state="scanning", done=0, total=0, started=t0, error=None)
        durations = _load_durations()
        old = {r[0]: r[1:] for r in con.execute(
            "SELECT id, ja_path, ja_mtime, zh_path, zh_mtime, en_path, en_mtime FROM works")}
        # enumerate first (fast: it's just a walk) so progress has a denominator
        todo = []
        for c in _creator_dirs():
            groups = {}
            for a in paths.iter_works(os.path.join(paths.ROOT, c)):
                groups.setdefault(_work_id(a), []).append(a)
            for wid, auds in groups.items():
                todo.append((c, wid, paths.prefer_source(auds) if len(auds) > 1 else auds[0]))
        _progress.update(state="indexing", total=len(todo))
        seen, n_new, n_upd, n_cues = set(), 0, 0, 0
        for k, (c, wid, a) in enumerate(todo):
            _progress["done"] = k
            subs = {l: paths.resolve_tier(a, l) for l in LANGS}
            if not any(subs.values()):
                continue                                    # no transcript at all -> not indexed
            seen.add(wid)
            sig = []
            for l in LANGS:
                p = subs[l]
                try:
                    mt = os.path.getmtime(p) if p else None
                except OSError:
                    mt = None
                sig += [p, mt]
            if old.get(wid) == tuple(sig):
                continue                                    # unchanged
            # (re)parse + (re)index this work -- one short transaction per work
            row = {"id": wid, "creator": c, "title": os.path.splitext(os.path.basename(a))[0],
                   "audio": a, "duration": durations.get(os.path.relpath(a, paths.ROOT))}
            parsed = {}
            for l in LANGS:
                p = subs[l]
                parsed[l] = parse_srt(p) if p else []
                row[f"{l}_path"] = p
                row[f"{l}_tier"] = _tier_of(p, l)
                row[f"{l}_mtime"] = sig[LANGS.index(l) * 2 + 1]
                row[f"{l}_cues"] = len(parsed[l]) if p else None
            if row["duration"] is None:                     # fall back to the last cue end we have
                ends = [parsed[l][-1][1] for l in LANGS if parsed[l]]
                row["duration"] = max(ends) if ends else None
            con.execute("BEGIN")
            con.execute("DELETE FROM cues WHERE work_id=?", (wid,))
            for l in LANGS:
                if parsed[l]:
                    con.executemany(
                        "INSERT INTO cues(text, work_id, lang, idx, start, \"end\") VALUES(?,?,?,?,?,?)",
                        [(t, wid, l, i, s, e) for i, (s, e, t) in enumerate(parsed[l])])
                    n_cues += len(parsed[l])
            con.execute("""INSERT OR REPLACE INTO works(id,creator,title,audio,duration,
                ja_path,ja_tier,ja_mtime,ja_cues, zh_path,zh_tier,zh_mtime,zh_cues,
                en_path,en_tier,en_mtime,en_cues) VALUES
                (:id,:creator,:title,:audio,:duration,
                 :ja_path,:ja_tier,:ja_mtime,:ja_cues, :zh_path,:zh_tier,:zh_mtime,:zh_cues,
                 :en_path,:en_tier,:en_mtime,:en_cues)""", row)
            con.commit()
            if wid in old:
                n_upd += 1
            else:
                n_new += 1
        gone = [w for w in old if w not in seen]
        for w in gone:
            con.execute("DELETE FROM cues WHERE work_id=?", (w,))
            con.execute("DELETE FROM works WHERE id=?", (w,))
        con.commit()
        wiki_stats = None
        if WIKI_ENABLED:
            _progress["state"] = "wiki"
            wiki_stats = _refresh_wiki(con)
        _set_meta("last_refresh", time.time())
        con.commit()
        total = con.execute("SELECT COUNT(*) FROM works").fetchone()[0]
        stats = {"refreshed": True, "works": total, "new": n_new, "updated": n_upd,
                 "removed": len(gone), "cues_indexed": n_cues, "wiki": wiki_stats,
                 "seconds": round(time.time() - t0, 1)}
        _progress.update(state="idle", done=len(todo), last=stats)
        log.info("index refresh: %s", stats)
        return stats
    except Exception as e:
        _progress.update(state="error", error=repr(e))
        log.exception("index refresh failed")
        raise
    finally:
        _refresh_lock.release()


def _status():
    p = dict(_progress)
    if p["started"] and p["state"] in ("scanning", "indexing"):
        p["elapsed_s"] = int(time.time() - p["started"])
    p.pop("started", None)
    return p


def _kick_refresh(force=False, full=False):
    """Start a background refresh unless one is already running. Never blocks the caller."""
    global _bg
    if _bg is not None and _bg.is_alive():
        return False
    _bg = threading.Thread(target=lambda: refresh_index(force=force, full=full),
                           name="index-refresh", daemon=True)
    _bg.start()
    return True


def _ensure_index():
    """Non-blocking readiness: serve whatever is indexed, kick a staleness refresh in the background,
    and only refuse when the index is still EMPTY (first-ever build -- tell the model to retry,
    instead of blocking a tool call for minutes until LM Studio times it out)."""
    con = _db()
    have = con.execute("SELECT COUNT(*) FROM works").fetchone()[0]
    if not have:
        if not (_bg is not None and _bg.is_alive()):
            _kick_refresh(force=True)
        st = _status()
        raise ValueError("transcript index is still being built for the first time "
                         f"({st.get('done', 0)}/{st.get('total', '?')} works, state={st['state']}) -- "
                         "retry in a minute, or run `python mcp_transcripts.py --reindex` once.")
    last = float(_meta("last_refresh", 0) or 0)
    if time.time() - last >= REFRESH_S:
        _kick_refresh(force=False)


def _resolve_work(work):
    """Forgiving lookup: exact id -> id suffix ('Creator/stem' or just 'stem') -> exact title ->
    title/id substring. Must be unique; otherwise raise with candidates."""
    w = (work or "").strip().replace("\\", "/")
    if not w:
        raise ValueError("work is required -- pass an id from list_works/search_transcripts")
    con = _db()
    r = con.execute("SELECT id FROM works WHERE id=?", (w,)).fetchone()
    if r:
        return r[0]
    for sql, arg in (("SELECT id FROM works WHERE id LIKE ? ESCAPE '\\'", "%/" + _like(w)),
                     ("SELECT id FROM works WHERE title=?", w),
                     ("SELECT id FROM works WHERE lower(id) LIKE ? ESCAPE '\\'", "%" + _like(w.lower()) + "%")):
        rows = [x[0] for x in con.execute(sql + " LIMIT 11", (arg,))]
        if len(rows) == 1:
            return rows[0]
        if len(rows) > 1:
            raise ValueError(f"ambiguous work {w!r}; candidates: " + " | ".join(rows[:10]))
    raise ValueError(f"no transcribed work matches {w!r} -- use list_works or search_transcripts to find ids")


def _like(s):
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _work_row(wid):
    con = _db()
    con.row_factory = sqlite3.Row
    r = con.execute("SELECT * FROM works WHERE id=?", (wid,)).fetchone()
    con.row_factory = None
    return dict(r) if r else None


# ----------------------------------------------------------------------------------------------
# MCP surface
# ----------------------------------------------------------------------------------------------
from mcp.server.fastmcp import FastMCP  # noqa: E402

mcp = FastMCP(
    "sasayaki-transcripts",
    instructions=(
        "Sasayaki is a private, local ASMR library with machine transcripts (Japanese source) and "
        "English translations, one subtitle file per work. Browse with list_creators / list_works, "
        "find moments with search_transcripts (Japanese substrings and English words both work), "
        "then read with get_transcript (page with offset; lang='both' shows JA and EN side by side). "
        "Work ids look like 'Creator/.../stem' -- pass them exactly as returned, or just the stem if "
        "unique. Results are bounded: raise limit/limit_chars only when you need more. "
        + ("The wiki_* tools expose the local AI's own research notes: wiki_list to see who has a "
           "profile/overview/work notes, wiki_get to read one (paged), wiki_search for exact words, "
           "wiki_semantic_search for meaning-based 'works about X' questions."
           if WIKI_ENABLED else "")
    ),
)


@mcp.tool()
def list_creators() -> dict:
    """List every creator in the library that has at least one transcribed work, with counts:
    works = transcribed works, ja/zh = works with a source-language transcript, en = works with an
    English translation, hours = total audio. Use the 'creator' value verbatim in list_works /
    search_transcripts."""
    _ensure_index()
    rows = _db().execute("""SELECT creator, COUNT(*), SUM(ja_path IS NOT NULL), SUM(zh_path IS NOT NULL),
                                   SUM(en_path IS NOT NULL), ROUND(SUM(COALESCE(duration,0))/3600.0,1)
                            FROM works GROUP BY creator ORDER BY creator""").fetchall()
    items = [{"creator": c, "works": n, "ja": ja, "zh": zh, "en": en, "hours": h}
             for c, n, ja, zh, en, h in rows]
    return {"creators": len(items), "works": sum(i["works"] for i in items), "list": items}


@mcp.tool()
def list_works(creator: str = "", query: str = "", offset: int = 0, limit: int = 30) -> dict:
    """List transcribed works. creator: exact creator name (from list_creators) or a substring;
    query: case-insensitive substring of the work title/id. Paged: offset/limit (limit <= 200).
    Returns id (use with get_transcript/get_work_info), title, duration, and which transcript
    languages exist with their tier (official/claude/rseg/plain/legacy)."""
    _ensure_index()
    limit = max(1, min(int(limit), 200)); offset = max(0, int(offset))
    where, args = [], []
    if creator:
        where.append("(creator = ? OR lower(creator) LIKE ? ESCAPE '\\')"); args += [creator, "%" + _like(creator.lower()) + "%"]
    if query:
        where.append("lower(id) LIKE ? ESCAPE '\\'"); args.append("%" + _like(query.lower()) + "%")
    sql_where = (" WHERE " + " AND ".join(where)) if where else ""
    con = _db()
    total = con.execute("SELECT COUNT(*) FROM works" + sql_where, args).fetchone()[0]
    rows = con.execute("SELECT id, creator, title, duration, ja_tier, zh_tier, en_tier, ja_cues, zh_cues, en_cues "
                       "FROM works" + sql_where + " ORDER BY creator, id LIMIT ? OFFSET ?",
                       args + [limit, offset]).fetchall()
    items = []
    for wid, c, t, dur, jt, zt, et, jc, zc, ec in rows:
        langs = {}
        if jt: langs["ja"] = {"tier": jt, "cues": jc}
        if zt: langs["zh"] = {"tier": zt, "cues": zc}
        if et: langs["en"] = {"tier": et, "cues": ec}
        items.append({"id": wid, "creator": c, "title": t, "duration": _fmt_time(dur), "langs": langs})
    return {"total": total, "offset": offset, "returned": len(items),
            "next_offset": offset + len(items) if offset + len(items) < total else None, "works": items}


@mcp.tool()
def get_transcript(work: str, lang: str = "en", format: str = "text", offset: int = 0,
                   limit_chars: int = DEFAULT_CHARS, start_sec: int = -1, end_sec: int = -1) -> dict:
    """Read a work's transcript. work: id (or unique stem/title) from list_works/search_transcripts.
    lang: 'en' (translation), 'ja' or 'zh' (source), 'source' (whichever source exists), or 'both'
    (source and EN side by side). format: 'text' (one '[m:ss] line' per cue), 'srt' (raw SRT), or
    'cues' (JSON list with start/end seconds). Long transcripts are PAGED: offset is a cue index and
    the reply carries next_offset (null when done); limit_chars caps one page (default 6000, max
    40000). start_sec/end_sec (>=0) restrict to a time window instead."""
    _ensure_index()
    wid = _resolve_work(work)
    row = _work_row(wid)
    lang = (lang or "en").lower(); format = (format or "text").lower()
    limit_chars = max(200, min(int(limit_chars), MAX_CHARS_CAP)); offset = max(0, int(offset))
    src_lang = next((l for l in SRC_LANGS if row.get(f"{l}_path")), None)
    if lang == "source":
        lang = src_lang or "ja"
    if lang not in ("en", "ja", "zh", "both"):
        raise ValueError("lang must be en | ja | zh | source | both")
    if format not in ("text", "srt", "cues"):
        raise ValueError("format must be text | srt | cues")

    if lang == "both":
        if not src_lang and not row.get("en_path"):
            raise ValueError(f"{wid}: no transcript files resolved")
        src = parse_srt(row[f"{src_lang}_path"]) if src_lang else []
        en = parse_srt(row["en_path"]) if row.get("en_path") else []
        pairs = align_cues(src, en)
        cues = [(s, e, (a, b)) for s, e, a, b in pairs]
    else:
        p = row.get(f"{lang}_path")
        if not p:
            have = [l for l in LANGS if row.get(f"{l}_path")]
            raise ValueError(f"{wid}: no '{lang}' transcript (available: {', '.join(have) or 'none'})")
        cues = parse_srt(p)

    # time window (cue-level): keep cues overlapping [start_sec, end_sec]
    if start_sec is not None and start_sec >= 0:
        cues = [c for c in cues if c[1] >= start_sec]
    if end_sec is not None and end_sec >= 0:
        cues = [c for c in cues if c[0] <= end_sec]
    total = len(cues)

    out_lines, used, i = [], 0, offset
    while i < total:
        s, e, t = cues[i]
        if format == "cues":
            if lang == "both":
                item = {"i": i, "start": round(s, 2), "end": round(e, 2), "src": t[0], "en": t[1]}
            else:
                item = {"i": i, "start": round(s, 2), "end": round(e, 2), "text": t}
            piece = json.dumps(item, ensure_ascii=False)
        elif format == "srt":
            tt = (f"{t[0] or ''}\n{t[1] or ''}".strip()) if lang == "both" else t
            piece = f"{i + 1}\n{_srt_ts(s)} --> {_srt_ts(e)}\n{tt}\n"
        else:
            if lang == "both":
                a, b = t
                piece = f"[{_fmt_time(s)}] {a or '—'}  ⟶  {b or '—'}"
            else:
                piece = f"[{_fmt_time(s)}] {t}"
        if used + len(piece) > limit_chars and out_lines:
            break
        out_lines.append(item if format == "cues" else piece)
        used += len(piece) + 1
        i += 1

    res = {"work": wid, "title": row["title"], "creator": row["creator"], "lang": lang, "format": format,
           "cues_total": total, "range": [offset, i], "next_offset": i if i < total else None}
    if format == "cues":
        res["cues"] = out_lines
    else:
        res["text"] = "\n".join(out_lines)
    return res


def _srt_ts(sec):
    ms = int(round((sec - int(sec)) * 1000)); sec = int(sec)
    return f"{sec // 3600:02d}:{(sec % 3600) // 60:02d}:{sec % 60:02d},{ms:03d}"


@mcp.tool()
def search_transcripts(query: str, lang: str = "any", creator: str = "", limit: int = 20) -> dict:
    """Full-text search across ALL transcripts. Japanese substrings (e.g. 'おやすみ') and English
    words/phrases both work; case-insensitive. lang: 'any' | 'en' | 'ja' | 'zh'. creator: restrict
    to one creator (exact name or substring). Returns the best-matching cues with the work id,
    timestamp and a snippet (match marked with « »); use get_transcript(work, start_sec=...) to read
    around a hit. Queries shorter than 3 characters fall back to a slower plain substring scan."""
    _ensure_index()
    q = (query or "").strip()
    if not q:
        raise ValueError("query is required")
    limit = max(1, min(int(limit), 100))
    lang = (lang or "any").lower()
    con = _db()
    where, args = [], []
    if lang != "any":
        if lang not in LANGS:
            raise ValueError("lang must be any | en | ja | zh")
        where.append("c.lang = ?"); args.append(lang)
    if creator:
        where.append("(w.creator = ? OR lower(w.creator) LIKE ? ESCAPE '\\')"); args += [creator, "%" + _like(creator.lower()) + "%"]
    if len(q) >= 3:
        phrase = '"' + q.replace('"', '""') + '"'
        sql = ("SELECT c.work_id, c.lang, c.idx, c.start, snippet(cues, 0, '«', '»', '…', 14), bm25(cues), "
               "w.title, w.creator FROM cues c JOIN works w ON w.id = c.work_id "
               "WHERE cues MATCH ? " + ("AND " + " AND ".join(where) if where else "") +
               " ORDER BY bm25(cues) LIMIT ?")
        rows = con.execute(sql, [phrase] + args + [limit]).fetchall()
        mode = "fts"
    else:
        sql = ("SELECT c.work_id, c.lang, c.idx, c.start, c.text, 0, w.title, w.creator "
               "FROM cues c JOIN works w ON w.id = c.work_id "
               "WHERE c.text LIKE ? ESCAPE '\\' " + ("AND " + " AND ".join(where) if where else "") + " LIMIT ?")
        rows = con.execute(sql, ["%" + _like(q) + "%"] + args + [limit]).fetchall()
        mode = "substring"
    hits, works = [], {}
    for wid, l, idx, start, snip, rank, title, c in rows:
        hits.append({"work": wid, "creator": c, "title": title, "lang": l, "time": _fmt_time(start),
                     "start_sec": int(start), "cue": idx, "snippet": snip})
        works[wid] = works.get(wid, 0) + 1
    return {"query": q, "mode": mode, "hits": len(hits), "works_matched": len(works), "results": hits}


@mcp.tool()
def get_work_info(work: str) -> dict:
    """Metadata for one work: creator, title, duration, audio format/loudness/stereo tags from the
    acoustic index (when analysed), and which transcript files resolved (language, tier, cue count,
    path). work: id or unique stem/title."""
    _ensure_index()
    wid = _resolve_work(work)
    row = _work_row(wid)
    info = {"id": wid, "creator": row["creator"], "title": row["title"], "audio": row["audio"],
            "duration": _fmt_time(row["duration"]), "duration_sec": row["duration"], "transcripts": {}}
    for l in LANGS:
        if row.get(f"{l}_path"):
            info["transcripts"][l] = {"tier": row[f"{l}_tier"], "cues": row[f"{l}_cues"], "path": row[f"{l}_path"]}
    try:
        ai = json.load(open(AUDIO_INDEX, encoding="utf-8")).get(os.path.relpath(row["audio"], paths.ROOT))
    except Exception:
        ai = None
    if ai:
        info["acoustic"] = {k: ai.get(k) for k in ("channels", "sampleRate", "rmsDb", "peakDb", "dynamicRangeDb",
                                                     "silenceRatio", "lrBalanceDb", "stereoWidthDb", "tags") if k in ai}
    return info


# ----------------------------------------------------------------------------------------------
# wiki tools (registered only when WIKI_ENABLED -- see the note at the top)
# ----------------------------------------------------------------------------------------------
def _wiki_creator(creator):
    """Exact or unique-substring match against creators that have wiki notes."""
    names = [r[0] for r in _db().execute("SELECT DISTINCT creator FROM wiki_files WHERE creator != '' ORDER BY creator")]
    if creator in names:
        return creator
    hits = [n for n in names if creator.lower() in n.lower()]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise ValueError(f"no wiki notes for creator {creator!r}; see wiki_list")
    raise ValueError(f"ambiguous creator {creator!r}: " + " | ".join(hits[:10]))


def wiki_list(creator: str = "") -> dict:
    """List the local AI's research wiki: per creator, whether a researched _profile.md and an
    _overview.md exist (with sizes in bytes) and how many per-work research notes there are.
    creator: optional substring filter. Use these names/notes with wiki_get."""
    _ensure_index()
    rows = _db().execute("""SELECT creator,
               MAX(CASE WHEN kind='profile' THEN size END), MAX(CASE WHEN kind='overview' THEN size END),
               SUM(kind='work')
               FROM wiki_files WHERE creator != '' GROUP BY creator ORDER BY creator""").fetchall()
    items = [{"creator": c, "profile_bytes": p, "overview_bytes": o, "work_notes": w}
             for c, p, o, w in rows if not creator or creator.lower() in c.lower()]
    has_index = _db().execute("SELECT COUNT(*) FROM wiki_files WHERE kind='index'").fetchone()[0] > 0
    return {"creators": len(items), "index_md": has_index, "list": items}


def wiki_get(creator: str = "", note: str = "profile", offset: int = 0, limit_chars: int = DEFAULT_CHARS) -> dict:
    """Read a wiki note. note: 'profile' (the researched creator profile), 'overview' (the per-creator
    synthesis of all their works), 'index' (the wiki-wide INDEX.md; creator ignored), or a per-work
    research note by its name/stem (e.g. '2025-04-12-audio' -> '2025-04-12-audio.md'; an
    '.rseg.md' variant is the note written from the resegmented transcript). Paged by characters:
    offset/limit_chars, reply carries next_offset (null when done)."""
    _ensure_index()
    con = _db()
    note = (note or "profile").strip()
    limit_chars = max(200, min(int(limit_chars), MAX_CHARS_CAP)); offset = max(0, int(offset))
    if note.lower() == "index":
        r = con.execute("SELECT path, creator, note, kind FROM wiki_files WHERE kind='index'").fetchone()
        if not r:
            raise ValueError("no INDEX.md in the wiki")
    else:
        if not creator:
            raise ValueError("creator is required (except for note='index'); see wiki_list")
        c = _wiki_creator(creator)
        if note.lower() in ("profile", "_profile", "_profile.md"):
            r = con.execute("SELECT path, creator, note, kind FROM wiki_files WHERE creator=? AND kind='profile'", (c,)).fetchone()
            if not r:
                raise ValueError(f"{c}: no _profile.md yet (not researched)")
        elif note.lower() in ("overview", "_overview", "_overview.md"):
            r = con.execute("SELECT path, creator, note, kind FROM wiki_files WHERE creator=? AND kind='overview'", (c,)).fetchone()
            if not r:
                raise ValueError(f"{c}: no _overview.md")
        else:
            cands = None
            for cand in (note, note + ".md", note + ".rseg.md"):
                rows = con.execute("SELECT path, creator, note, kind FROM wiki_files WHERE creator=? AND kind='work' AND note=?",
                                   (c, cand)).fetchall()
                if rows:
                    cands = rows; break
            if not cands:
                cands = con.execute("SELECT path, creator, note, kind FROM wiki_files WHERE creator=? AND kind='work' "
                                    "AND lower(note) LIKE ? ESCAPE '\\' LIMIT 11", (c, "%" + _like(note.lower()) + "%")).fetchall()
            if not cands:
                raise ValueError(f"{c}: no work note matching {note!r}; see wiki_list / wiki_search")
            if len(cands) > 1:
                raise ValueError(f"{c}: ambiguous note {note!r}: " + " | ".join(x[2] for x in cands[:10]))
            r = cands[0]
    path, c, n, kind = r
    try:
        text = open(path, "rb").read().decode("utf-8-sig", errors="replace")
    except OSError as e:
        raise ValueError(f"cannot read {n}: {e!r}")
    page = text[offset:offset + limit_chars]
    nxt = offset + len(page)
    return {"creator": c, "note": n, "kind": kind, "chars_total": len(text), "range": [offset, nxt],
            "next_offset": nxt if nxt < len(text) else None, "text": page}


def wiki_search(query: str, creator: str = "", kind: str = "any", limit: int = 20) -> dict:
    """Full-text search across the research wiki (profiles, overviews, per-work notes). Japanese
    substrings and English both work. kind: 'any' | 'profile' | 'overview' | 'work' | 'index'.
    Returns snippets (match marked « ») with creator and note name -- read the note with wiki_get."""
    _ensure_index()
    q = (query or "").strip()
    if not q:
        raise ValueError("query is required")
    limit = max(1, min(int(limit), 100)); kind = (kind or "any").lower()
    where, args = [], []
    if creator:
        where.append("lower(creator) LIKE ? ESCAPE '\\'"); args.append("%" + _like(creator.lower()) + "%")
    if kind != "any":
        if kind not in ("profile", "overview", "work", "index"):
            raise ValueError("kind must be any | profile | overview | work | index")
        where.append("kind = ?"); args.append(kind)
    con = _db()
    if len(q) >= 3:
        sql = ("SELECT creator, note, kind, snippet(wiki, 0, '«', '»', '…', 18), bm25(wiki) FROM wiki WHERE wiki MATCH ? "
               + ("AND " + " AND ".join(where) if where else "") + " ORDER BY bm25(wiki) LIMIT ?")
        rows = con.execute(sql, ['"' + q.replace('"', '""') + '"'] + args + [limit]).fetchall(); mode = "fts"
    else:
        sql = ("SELECT creator, note, kind, substr(text, 1, 160), 0 FROM wiki WHERE text LIKE ? ESCAPE '\\' "
               + ("AND " + " AND ".join(where) if where else "") + " LIMIT ?")
        rows = con.execute(sql, ["%" + _like(q) + "%"] + args + [limit]).fetchall(); mode = "substring"
    return {"query": q, "mode": mode, "hits": len(rows),
            "results": [{"creator": c, "note": n, "kind": k, "snippet": s} for c, n, k, s, _ in rows]}


_wiki_vec_cache = {"sig": None, "rows": []}


def _wiki_db_rows():
    """(creator, work, date, wiki_path, summary) from local_wiki.py's wiki.db -- the per-work research
    summaries that get embedded. (wiki.db's own `embedding` column is empty on this library: it was
    built with --no-embed, which is why vectors live in THIS index instead, keyed by model.)"""
    if not os.path.exists(WIKI_DB):
        raise ValueError(f"wiki.db not found at {WIKI_DB} -- run local_wiki.py first")
    c = sqlite3.connect(WIKI_DB)
    try:
        return c.execute("SELECT creator, work, date, wiki_path, summary FROM works "
                         "WHERE summary IS NOT NULL AND summary != ''").fetchall()
    finally:
        c.close()


def _embed_batch(texts):
    """Unit-normalised vectors for a list of texts via the OpenAI-compatible /embeddings endpoint."""
    import urllib.request
    req = urllib.request.Request(EMBED_API.rstrip("/") + "/embeddings",
                                 json.dumps({"model": EMBED_MODEL, "input": [t[:8000] for t in texts]}).encode("utf-8"),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as r:
        d = json.load(r)
    out = [None] * len(texts)
    for k, item in enumerate(d["data"]):
        v = item["embedding"]
        n = sum(x * x for x in v) ** 0.5 or 1.0
        out[item.get("index", k)] = [x / n for x in v]
    return out


def _embed(text):
    return _embed_batch([text])[0]


def embed_wiki(batch=16, force=False):
    """Build/refresh the wiki vector index from wiki.db's summaries via EMBED_API/EMBED_MODEL.
    Idempotent: a summary is re-embedded only if its text hash or the model changed (force=True
    redoes everything). One short transaction per batch, so a crash mid-way loses nothing done."""
    import hashlib
    rows = _wiki_db_rows()
    con = _db()
    have = {r[0]: (r[1], r[2]) for r in con.execute("SELECT key, model, summary_hash FROM wiki_vec")}
    todo = []
    for creator, work, date, wp, summary in rows:
        key = f"{creator}\x1f{work}"
        h = hashlib.sha1(summary.encode("utf-8", "replace")).hexdigest()
        if not force and have.get(key) == (EMBED_MODEL, h):
            continue
        todo.append((key, creator, work, date, wp, summary, h))
    done, t0 = 0, time.time()
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        vecs = _embed_batch([c[5] for c in chunk])
        con.execute("BEGIN")
        for (key, creator, work, date, wp, _summary, h), v in zip(chunk, vecs):
            if v is None:
                continue
            con.execute("INSERT OR REPLACE INTO wiki_vec(key,creator,work,date,wiki_path,model,dim,vec,summary_hash,ts) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (key, creator, work, date, wp, EMBED_MODEL, len(v), json.dumps(v), h, time.time()))
            done += 1
        con.commit()
        log.info("embed_wiki: %d/%d", min(i + batch, len(todo)), len(todo))
    _wiki_vec_cache["sig"] = None
    total = con.execute("SELECT COUNT(*) FROM wiki_vec WHERE model=?", (EMBED_MODEL,)).fetchone()[0]
    return {"model": EMBED_MODEL, "api": EMBED_API, "summaries": len(rows), "embedded_now": done,
            "already_up_to_date": len(rows) - len(todo), "vectors_total": total, "seconds": round(time.time() - t0, 1)}


def _wiki_vectors():
    """[(creator, work, date, wiki_path, summary, unit_vec)] for the CURRENT model; cached by the
    vector table's (count, max ts) and wiki.db's mtime."""
    con = _db()
    cnt = con.execute("SELECT COUNT(*), MAX(ts) FROM wiki_vec WHERE model=?", (EMBED_MODEL,)).fetchone()
    try:
        sig = (tuple(cnt), os.path.getmtime(WIKI_DB))
    except OSError:
        sig = (tuple(cnt), None)
    if _wiki_vec_cache["sig"] != sig:
        summaries = {}
        if os.path.exists(WIKI_DB):
            summaries = {f"{c}\x1f{w}": s for c, w, _d, _wp, s in _wiki_db_rows()}
        rows = []
        for key, creator, work, date, wp, vec in con.execute(
                "SELECT key, creator, work, date, wiki_path, vec FROM wiki_vec WHERE model=?", (EMBED_MODEL,)):
            try:
                v = json.loads(vec)
            except Exception:
                continue
            rows.append((creator, work, date, wp, summaries.get(key, ""), v))
        _wiki_vec_cache.update(sig=sig, rows=rows)
    return _wiki_vec_cache["rows"]


def _fix_wiki_path(p):
    """wiki.db may predate the 2026-08-12 move of _wiki under Sasayaki\\ -- remap onto the live root."""
    if not p or os.path.exists(p):
        return p
    parts = p.replace("/", "\\").split("\\")
    if "_wiki" in parts:
        q = os.path.join(WIKI_DIR, *parts[parts.index("_wiki") + 1:])
        return q if os.path.exists(q) else p
    return p


def wiki_semantic_search(query: str, creator: str = "", k: int = 8) -> dict:
    """Meaning-based search over the wiki's per-work research summaries (a vector index built once
    with `python mcp_transcripts.py --embed-wiki`). Good for 'works about X' / mood / scenario
    questions where exact words don't match. If the local embedding endpoint is down or the vectors
    were never built, this errors with instructions -- use wiki_search or search_transcripts then.
    Returns creator, work, date, similarity score, the note name for wiki_get, and the summary."""
    q = (query or "").strip()
    if not q:
        raise ValueError("query is required")
    rows = _wiki_vectors()
    if not rows:
        raise ValueError(f"no wiki vectors for model {EMBED_MODEL!r} yet -- build them once with "
                         "`python mcp_transcripts.py --embed-wiki` (a few minutes, via the local embedding "
                         f"endpoint {EMBED_API}); until then use wiki_search / search_transcripts")
    try:
        qv = _embed(q)
    except Exception as e:
        raise ValueError(f"embedding endpoint {EMBED_API} / model {EMBED_MODEL} unavailable ({e!r}) -- "
                         "start it (Ollama by default), or use wiki_search / search_transcripts")
    k = max(1, min(int(k), 50))
    scored = []
    for creator_, work, date, wp, summary, v in rows:
        if creator and creator.lower() not in (creator_ or "").lower():
            continue
        if len(v) != len(qv):
            continue
        scored.append((sum(a * b for a, b in zip(qv, v)), creator_, work, date, wp, summary))
    scored.sort(reverse=True)
    out = []
    for s, creator_, work, date, wp, summary in scored[:k]:
        wp = _fix_wiki_path(wp)
        out.append({"score": round(s, 3), "creator": creator_, "work": work, "date": date,
                    "note": os.path.basename(wp) if wp else None, "summary": (summary or "")[:400]})
    return {"query": q, "model": EMBED_MODEL, "candidates": len(scored), "results": out}


if WIKI_ENABLED:
    for _f in (wiki_list, wiki_get, wiki_search, wiki_semantic_search):
        mcp.tool()(_f)


@mcp.tool()
def reindex_transcripts(full: bool = False, wait: bool = False) -> dict:
    """Refresh the transcript search index (it also auto-refreshes every 10 minutes on its own).
    Incremental by default: only subs whose file changed are re-parsed (seconds). full=true
    re-parses everything (several minutes for the whole library). Runs in the BACKGROUND and
    returns immediately with progress (state/done/total) -- call again to poll; wait=true blocks
    until finished instead (only for clients with long tool timeouts)."""
    if wait:
        return refresh_index(force=True, full=full)
    started = _kick_refresh(force=True, full=full)
    return {"started": started, "note": "already running" if not started else "running in background",
            **_status()}


# ----------------------------------------------------------------------------------------------
# selftest / cli
# ----------------------------------------------------------------------------------------------
def _selftest():
    import tempfile
    ok = True
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "x.srt")
        # write BYTES so the CRLF / double-CR cases are real, not text-mode-translated away
        open(p, "wb").write(
            ("1\r\n00:00:01,000 --> 00:00:02,500\r\nこんにちは\r\nせかい\r\n\r\n"
             "garbage block\r\n\r\n"
             "3\r\r\n00:01:00.000 --> 00:01:02.000\r\r\nhello\r\r\n").encode("utf-8-sig"))
        cues = parse_srt(p)
        ok1 = cues == [(1.0, 2.5, "こんにちは せかい"), (60.0, 62.0, "hello")]
        ok &= ok1; print("parse_srt (BOM, CRLF, CRCRLF, garbage block):", "PASS" if ok1 else f"FAIL {cues}")
        ja = [(0, 1, "a"), (5, 6, "b"), (10, 11, "c")]
        en = [(0, 1, "A"), (10.5, 11, "C")]
        al = align_cues(ja, en)
        ok2 = al == [(0, 1, "a", "A"), (5, 6, "b", None), (10, 11, "c", "C")]
        ok &= ok2; print("align_cues (nearest, 3s window):", "PASS" if ok2 else f"FAIL {al}")
        ok3 = align_cues(ja, [(0, 1, "A"), (5, 6, "B"), (10, 11, "C")])[1] == (5, 6, "b", "B")
        ok &= ok3; print("align_cues (positional):", "PASS" if ok3 else "FAIL")
    ok4 = _tier_of(r"D:\x\_data\derived\C\w\rseg.en.srt", "en") == "rseg" and \
          _tier_of(r"D:\x\_data\derived\C\w\en.srt", "en") == "plain" and \
          _tier_of(r"D:\x\C\w\stem.en.srt", "en") == "legacy" and \
          _tier_of(r"D:\x\_data\derived\C\w\official.ja.srt", "ja") == "official"
    ok &= ok4; print("tier_of:", "PASS" if ok4 else "FAIL")
    # FTS5 trigram availability (the whole search story depends on it)
    try:
        c = sqlite3.connect(":memory:"); c.execute("CREATE VIRTUAL TABLE t USING fts5(x, tokenize='trigram')")
        c.execute("INSERT INTO t VALUES('おやすみなさい good night')")
        ok5 = c.execute("SELECT COUNT(*) FROM t WHERE t MATCH '\"やすみ\"'").fetchone()[0] == 1 and \
              c.execute("SELECT COUNT(*) FROM t WHERE t MATCH '\"GOOD NI\"'").fetchone()[0] == 1
    except Exception as e:
        ok5 = False; print("fts5:", e)
    ok &= ok5; print("fts5 trigram (JA substring + case-insens):", "PASS" if ok5 else "FAIL")
    print("selftest:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--reindex", action="store_true")
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--search", default="")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--embed-wiki", action="store_true")
    a, _ = ap.parse_known_args()
    if a.selftest:
        raise SystemExit(_selftest())
    if a.embed_wiki:                                # one-time vector build for wiki_semantic_search
        print(json.dumps(embed_wiki(force=a.full), ensure_ascii=False, indent=1))
        raise SystemExit(0)
    if a.reindex:                                   # CLI: blocking, prints stats (stdout is fine here)
        print(json.dumps(refresh_index(force=True, full=a.full), ensure_ascii=False, indent=1))
        raise SystemExit(0)
    if a.search:
        print(json.dumps(search_transcripts(a.search), ensure_ascii=False, indent=1))
        raise SystemExit(0)
    _kick_refresh(force=False)                      # staleness check in the background; handshake stays instant
    mcp.run(transport="stdio")
