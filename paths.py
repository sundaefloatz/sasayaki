#!/usr/bin/env python3
r"""
paths.py -- the single source of truth for WHERE every artifact lives.

The keystone of the app-data split: original creator folders stay (near) audio-only;
ALL derived artifacts live under one app-data root, mirrored per work. Everything
should import this instead of hardcoding ROOT or globbing **/*.ja.srt.

  work_key(audio)         -> "Creator/stem"   (stable id; matches quality.json / radar.json keys)
  art(audio, ext, make=)  -> <DATA>/derived/Creator/stem/<ext>     (where to WRITE an artifact)
  find_sub(audio, kind)   -> mirror path if present, else legacy sibling next to audio, else None
  iter_works(root=ROOT)   -> yield every audio file (audio-first discovery; skips junk dirs)
  work_count(root=ROOT)   -> count of iter_works (for the >5%-drop migration guard)

Config via env (defaults preserve today's behavior):
  SASAYAKI_ROOT  -> library root   (default: D:\Resources\Media\Music\Asmr)
  SASAYAKI_DATA  -> app-data root  (default: <APP>\_data after the layout marker is present;
                     otherwise the legacy <ROOT>\_data location)
  SASAYAKI_WIKI  -> app-wiki root  (same default/marker behavior as SASAYAKI_DATA)
  SASAYAKI_WIKI_SKILL -> optional local research tools directory

Read-only sanity report:  python paths.py
"""
import json
import os
import re

ROOT = os.environ.get("SASAYAKI_ROOT", r"D:\Resources\Media\Music\Asmr")

# 2026-09-10: the app moved OUT of the library (was <ROOT>\Sasayaki, now Documents\dev\sasayaki).
# App-owned data (_data/_wiki) lives beside this file, wherever this file is. The library (ROOT)
# is the *input*; it no longer contains any app folder. The 2026-08-12 .layout_migrated marker is
# kept as the gate so a checkout that predates the consolidation still falls back to the legacy
# <ROOT>\_data layout instead of silently pointing at an empty dir (same reasoning as before: an
# existence check on _data alone would be fooled by stray per-script files).
APP = os.path.dirname(os.path.abspath(__file__))
_LAYOUT_MARKER = os.path.join(APP, "_data", ".layout_migrated")
_NEW_ROOT = APP if os.path.exists(_LAYOUT_MARKER) else ROOT

DATA = os.environ.get("SASAYAKI_DATA", os.path.join(_NEW_ROOT, "_data"))
WIKI = os.environ.get("SASAYAKI_WIKI", os.path.join(_NEW_ROOT, "_wiki"))
DERIVED = os.path.join(DATA, "derived")

# The research tools were archived in August 2026. Keep their location configurable for
# other machines/containers; resolving this path must not import tools or read their secrets.
WIKI_SKILL = os.path.abspath(os.path.expanduser(os.environ.get(
    "SASAYAKI_WIKI_SKILL", "~/.claude/skills/_archive/local-wiki")))


def require_wiki_skill(filename=None):
    """Locate optional research code, with an actionable error if it isn't installed."""
    target = os.path.join(WIKI_SKILL, filename) if filename else WIKI_SKILL
    if not (os.path.isfile(target) if filename else os.path.isdir(target)):
        raise RuntimeError("Local research tools are unavailable. Set SASAYAKI_WIKI_SKILL "
                           "to the directory containing wiki_refs.py and local_wiki.py.")
    return WIKI_SKILL

AUD = (".m4a", ".mp3", ".wav", ".flac", ".opus", ".ogg", ".mp4", ".mkv", ".webm")
# non-creator dirs at the library root (mirrors quality_scan.py SKIP); plus any _-prefixed / dot dir
# "the owner 2" = the owner's personal music-rip folder (468 non-ASMR files) -- iter_works has no way
# to tell it from a creator dir, and unexcluded it polluted ~30% of catalog.json and would queue
# hundreds of songs into any root-wide transcribe/translate batch. NOTE: SKIP applies only to
# CHILDREN of the walk root, so per-creator calls like iter_works(<root>\the owner 2) bypass it --
# callers that enumerate creators themselves (os.listdir) must also exclude it.
SKIP = {"_data", "_wiki", "Sasayaki", "_secrets", "_remote", "covers", "models",
        "DLsite", "_font_backup", "fonts", "_backups", "_jobs", "_test", "the owner 2"}

# ASR source-quality preference (lower = better source to transcribe from). Uncompressed first --
# the same recording shipped as both .wav and .mp3 (DLsite standard packaging) should be SCANNED
# from the lossless copy, and its lossy twin skipped so we don't burn GPU making a redundant sub.
_FMT_RANK = {".wav": 0, ".flac": 0, ".m4a": 1, ".aac": 1, ".mp4": 1, ".mkv": 1,
             ".webm": 2, ".ogg": 2, ".opus": 2, ".mp3": 3}


def fmt_rank(path):
    """Transcription-source preference for a path's container: lossless (wav/flac) < m4a/mp4 < mp3.
    Use to pick which of several identical-recording containers to actually feed the ASR."""
    return _FMT_RANK.get(os.path.splitext(path)[1].lower(), 5)


def prefer_source(paths_list):
    """Given several files that are the SAME recording in different containers, return the one best
    to transcribe (lossless preferred); ties broken deterministically by name so runs are stable."""
    return min(paths_list, key=lambda p: (fmt_rank(p), p))


def _is_skip_root_dir(name):
    return name in SKIP or name.startswith((".", "_"))


def make_host_writable(path):
    """Call right after writing a shared _data/_wiki state file (audio_index.json, tags.json,
    doctor_report.json, ...). The Docker image runs as root with no USER directive, so a file it
    writes lands root-owned 0600 -- a non-root host process (a sync tool, a backup job, the user's
    own shell) can't even OPEN it to read/hash it, let alone overwrite it. That's silent: no error
    surfaces anywhere but the sync tool's own log, and a receive-only replica just drifts forever
    (confirmed 2026-07-30: a NAS's _wiki/audio_index.json sat stale for a week because Syncthing,
    running as an unprivileged user, could not touch the container's root-owned copy). These files
    are non-secret app state inside a LAN-only library mount, never credentials, so world-read/write
    is a fair trade for "the mirror stays a mirror." No-op on Windows; best-effort everywhere (a
    permission quirk here should never fail a pipeline run)."""
    if os.name != "posix":
        return
    try:
        os.chmod(path, 0o666)
    except OSError:
        pass


def creator_of(audio):
    """Top-level folder under ROOT == the creator. Also accepts a path inside the derived mirror
    (<DERIVED>/<creator>/... -- same first component, incl. DLsite), so a caller holding only a
    mirror-resident sidecar (e.g. _data/derived/<creator>/<stem>/ja.srt) gets the right creator.
    2026-09-25: this matters since the app moved to C: while the library stayed on D: --
    os.path.relpath() raises across drives, which crashed translate_subs on every mirror sub."""
    a = os.path.abspath(audio)
    for base in (DERIVED, ROOT):
        b = os.path.abspath(base)
        if os.path.normcase(a).startswith(os.path.normcase(b) + os.sep):
            return os.path.relpath(a, b).split(os.sep, 1)[0]
    return os.path.relpath(a, ROOT).split(os.sep, 1)[0]


def stem_of(audio):
    return os.path.splitext(os.path.basename(audio))[0]


# --- container ("scratch") folder resolution (LIB-6) ------------------------------------------
# A top-level folder listed in _data/settings.json's `containers` array is a collection, NOT a
# creator (the real shape: "<Root>/Sample Collection/<Archive>/<Creator>/<yy-mm-dd> <Creator> <title>").
# Before this, creator_of()/the catalog attributed every work inside it to the one fake creator
# "Sample Collection". resolve_creator() surfaces the real creator from the folder that holds the audio
# (filename-corroborated), the filename itself, or embedded tags; else an honest "Unsorted (<c>)".
# It changes ONLY the displayed/grouped creator -- ids, derived paths (art/find_sub) and subs stay
# keyed to the real folder path (creator_of() above), so nothing is renamed, moved or re-ingested.

_CONTAINER_MEDIA = tuple(set(AUD) | {".aac", ".wma", ".mov", ".avi", ".m4v", ".ts"})

_CONTAINER_DATE = re.compile(r"^\s*(?:\d{2,4}[-./]){2}\d{2,4}\s*")
_CONTAINER_BRACKET = re.compile(r"[【\[〔]([^】\]〕]+)[】\]〕]")
_CONTAINER_CV = re.compile(r"(?i)\bCV\s*[:：.・]\s*([0-9A-Za-z㐀-鿿぀-ヿ]+)")
_CONTAINER_ASCII_NAME = re.compile(r"^[A-Z][a-z]+$")
_CONTAINER_CJK = re.compile(r"[぀-ヿ㐀-鿿]")


def _container_mentions(filename, name):
    """True when `name` appears in `filename` as a delimited token (case-insensitive; CJK/kana,
    letters and digits are name characters, so a boundary is any non-name char). A folder counts as
    a creator only when the filename corroborates it -- 'Aki Test' must not match folder
    'Aki Test2', nor 'whisper' match folder 'Whisperbox'."""
    if not name or not filename:
        return False
    fn, nm = filename.casefold(), name.casefold()
    start = fn.find(nm)
    while start != -1:
        before = fn[start - 1] if start else " "
        after = fn[start + len(nm)] if start + len(nm) < len(fn) else " "
        if not (before.isalnum() or before in "_-") and not (after.isalnum() or after in "_-"):
            return True
        start = fn.find(nm, start + 1)
    return False


def _parse_container_filename(filename):
    """Best-effort creator from a filename alone: a 【名前】/[名前]/〔名前〕 bracket, then a
    CV:/CV:/CV. credit, then a date-prefixed name token (CJK/kana whole token, else leading
    Capitalized ASCII words). None when nothing names a real creator."""
    if not filename:
        return None
    m = _CONTAINER_BRACKET.search(filename)
    if m:
        return m.group(1).strip()
    m = _CONTAINER_CV.search(filename)
    if m:
        return m.group(1).strip()
    rest = _CONTAINER_DATE.sub("", filename).strip()
    if not rest:
        return None
    words = rest.split()
    if _CONTAINER_CJK.search(words[0]):
        return words[0]
    tokens = []
    for word in words:
        if _CONTAINER_ASCII_NAME.match(word):
            tokens.append(word)
        else:
            break
    return " ".join(tokens) if tokens else None


def load_containers(data_dir=None):
    """The configured container folder names from <data>/settings.json (`containers` array),
    case-normalized for matching. Empty until Add entries in Settings (seeded empty)."""
    path = os.path.join(data_dir or DATA, "settings.json")
    try:
        with open(path, encoding="utf-8") as source:
            raw = json.load(source)
    except (FileNotFoundError, ValueError, OSError):
        return ()
    value = raw.get("containers") if isinstance(raw, dict) else None
    if not isinstance(value, list):
        return ()
    return tuple(str(item).strip().casefold() for item in value if str(item).strip())


def resolve_creator(rel, containers=None, filename=None, meta=None):
    """Resolve the DISPLAYED creator for one ROOT-relative work path (either separator).

    containers -- iterable of top-level folder names treated as collections (settings.json);
    filename -- the work stem when a caller already holds it separately; meta -- optional audio
    tags dict ({'artist':..., 'albumArtist':...}) for the embedded-tags fallback (inert today: the
    audio index records no artist/albumArtist fields).

    Returns (creator, creatorSrc) where creatorSrc records which rule fired:
      top      -- the top-level folder IS the creator (not a container): unchanged behavior.
      folder   -- the folder that directly holds the audio, its name confirmed by the filename.
      filename -- parsed from the filename (bracket / CV credit / date-prefixed name).
      tags     -- embedded artist / album-artist tags.
      unsorted -- nothing found: "Unsorted (<container>)" so it stays honest, not a fake creator.
    """
    parts = [p for p in str(rel).replace("\\", "/").split("/") if p]
    if not parts:
        return (os.path.basename(str(rel)) or "Unsorted", "unsorted")
    top = parts[0]
    if top.casefold() not in {str(c).strip().casefold() for c in (containers or ())}:
        return (top, "top")
    name = filename or stem_of(parts[-1])
    # (a)+(b): the folder that directly holds the audio is the file's immediate parent (every
    # folder between the container and that parent only holds folders); it counts when the
    # filename corroborates its name.
    if len(parts) >= 3 and _container_mentions(name, parts[-2]):
        return (parts[-2], "folder")
    # (c): audio directly in the container, or an unconfirmed folder -> parse the filename.
    parsed = _parse_container_filename(name)
    if parsed:
        return (parsed, "filename")
    if isinstance(meta, dict):
        tag = meta.get("artist") or meta.get("albumArtist")
        if tag and str(tag).strip():
            return (str(tag).strip(), "tags")
    return (f"Unsorted ({top})", "unsorted")


def _holds_container_media(directory, depth=0):
    if depth > 8:
        return False
    try:
        entries = os.scandir(directory)
    except OSError:
        return False
    with entries:
        for entry in entries:
            if entry.name.startswith("."):
                continue
            try:
                if entry.is_file(follow_symlinks=False) and \
                        os.path.splitext(entry.name)[1].lower() in _CONTAINER_MEDIA:
                    return True
                if entry.is_dir(follow_symlinks=False) and \
                        _holds_container_media(entry.path, depth + 1):
                    return True
            except OSError:
                continue
    return False


def suggest_containers(root=None, data_dir=None):
    """Top-level folders that LOOK like collections but are NOT configured containers: no media
    directly inside AND >= 5 direct subfolders each holding media somewhere below. Advisory only --
    the settings page shows these ("looks like a collection folder -- treat as container?"), it
    never applies them silently."""
    root = root or ROOT
    configured = set(load_containers(data_dir))
    try:
        tops = os.scandir(root)
    except OSError:
        return []
    candidates = []
    with tops:
        for entry in tops:
            if _is_skip_root_dir(entry.name) or entry.name.casefold() in configured:
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    candidates.append(entry.name)
            except OSError:
                continue
    out = []
    for name in candidates:
        directory = os.path.join(root, name)
        subdirs, direct = [], False
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name.startswith("."):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            subdirs.append(entry.name)
                        elif entry.is_file(follow_symlinks=False) and \
                                os.path.splitext(entry.name)[1].lower() in _CONTAINER_MEDIA:
                            direct = True
                    except OSError:
                        continue
        except OSError:
            continue
        if direct or len(subdirs) < 5:
            continue
        holders = sum(1 for sub in subdirs
                      if _holds_container_media(os.path.join(directory, sub)))
        if holders >= 5:
            out.append(name)
    return sorted(out)


# Per-CREATOR app-generated sidecars (2026-09-10 library cleanup). These used to be written straight
# into the creator's media folder (_sources.txt, _links_found.json, _glossary.txt, yt-dlp .archive.txt,
# .SILENT.txt markers ...) which is exactly the clutter the owner wants gone. They now live at
# <DATA>\creators\<creator>\<name>. Readers call creator_file() -- mirror first, legacy sibling as
# fallback so nothing breaks for a creator that hasn't been migrated yet. Writers pass make=True.
CREATORS_DIR = os.path.join(DATA, "creators")


def creator_dir_of(creator_or_path):
    """Accepts a creator name OR any path under ROOT; returns the creator's media folder."""
    if os.sep in creator_or_path or "/" in creator_or_path:
        return os.path.join(ROOT, creator_of(creator_or_path))
    return os.path.join(ROOT, creator_or_path)


def creator_file(creator_or_path, name, make=False):
    """Path of a per-creator app sidecar. Mirror (<DATA>\\creators\\<creator>\\<name>) if it exists
    there, else the legacy sibling (<ROOT>\\<creator>\\<name>) if THAT exists, else the mirror path
    (the place a writer should create it). make=True creates the mirror dir."""
    creator = os.path.basename(creator_dir_of(creator_or_path))
    mirror = os.path.join(CREATORS_DIR, _win_safe(creator), name)
    if os.path.exists(mirror):
        return mirror
    legacy = os.path.join(ROOT, creator, name)
    if os.path.exists(legacy):
        return legacy
    if make:
        os.makedirs(os.path.dirname(mirror), exist_ok=True)
    return mirror


def work_key(audio):
    """Stable per-work id 'Creator/stem' -- matches the keys used in quality.json / radar.json.
    (Note: keys on creator+stem, so two same-named files in different subfolders of one creator
    would collide -- same assumption the existing index already makes.)"""
    return f"{creator_of(audio)}/{stem_of(audio)}"


def _win_safe(component):
    """A single path component, safe to create as a Windows dir/file name. Windows silently
    strips TRAILING SPACES AND DOTS from path components (CreateDirectory/CreateFile disagree
    on when, which is how '...お願いがあるんだけど...' -- a DLsite title ending in an ellipsis --
    broke the migration: os.makedirs() normalized it away, then open() on the same nominal path
    raised FileNotFoundError). Strip both so the path we compute is the path that actually exists."""
    return component.rstrip(" .")


def art(audio, ext, make=False):
    """Path for a derived artifact in the app-data mirror.
    `ext` is the bare artifact name, e.g. 'ja.srt', 'en.srt', 'rseg.ja.srt', 'quality.json'.
    Pass make=True to create the per-work folder first (for writers).

    Two keying schemes (2026-07-03, derived-layer design):
    - Community works: <DERIVED>/Creator/stem/<ext> -- creator+stem IS the work_key identity
      used across every JSON (audit, quality, markers); unchanged.
    - DLsite: <DERIVED>/DLsite/Audio/circle/product/variant/stem/<ext> -- full relpath keying,
      because DLsite track stems ('Track01') collide across every product, and its shipped
      structure is preserved exactly (the mirror mirrors its real tree shape)."""
    if creator_of(audio) == "DLsite":
        rel_dir = os.path.relpath(os.path.dirname(audio), ROOT)
        parts = [_win_safe(p) for p in rel_dir.split(os.sep)] + [_win_safe(stem_of(audio))]
        d = os.path.join(DERIVED, *parts)
    else:
        d = os.path.join(DERIVED, creator_of(audio), _win_safe(stem_of(audio)))
    if make:
        os.makedirs(d, exist_ok=True)
    return os.path.join(d, ext)


def legacy_sibling(audio, kind):
    """The OLD location: <stem>.<kind> right next to the audio (e.g. X.ja.srt)."""
    return os.path.join(os.path.dirname(audio), stem_of(audio) + "." + kind)


# Ordered longest-first so the greedy match picks the most specific suffix.
_SIDECAR_SFXS = (
    ".rseg.ja.srt", ".rseg.en.srt", ".rseg.ja.vtt", ".rseg.en.vtt",
    ".ja.srt", ".en.srt", ".zh.srt", ".ko.srt", ".ja.vtt", ".en.vtt", ".zh.vtt", ".ko.vtt",
    ".quality.json",
)


def sidecar_art(sidecar, out_ext, make=False):
    """Mirror path for a new artifact, given an existing sidecar path (not the audio file).

    Two modes:
    - *Legacy sibling* (sidecar sits next to the audio under ROOT): strips the known
      language suffix to recover the work stem, then routes to DERIVED/creator/stem/out_ext.
    - *Already in mirror* (sidecar is already under DERIVED): output lands in the **same
      per-work folder** so derived-of-derived files (e.g. rseg.ja.srt → rseg.en.srt) stay
      together.  Pass out_ext with the right prefix (e.g. 'rseg.en.srt').

    Pass make=True to create the per-work folder (for writers).
    """
    abs_sid = os.path.abspath(sidecar)
    if os.path.normcase(abs_sid).startswith(os.path.normcase(DERIVED) + os.sep):
        d = os.path.dirname(abs_sid)
    else:
        bn = os.path.basename(abs_sid)
        stem = None
        for sfx in _SIDECAR_SFXS:
            if bn.lower().endswith(sfx.lower()):
                stem = bn[: -len(sfx)]
                break
        if stem is None:
            stem = os.path.splitext(bn)[0]
        stem = _win_safe(stem)                      # match art(): no trailing-space/dot dir names on Windows
        try:
            rel = os.path.relpath(os.path.dirname(abs_sid), ROOT)
            creator = rel.split(os.sep)[0]
        except ValueError:
            creator = os.path.basename(os.path.dirname(abs_sid))
        d = os.path.join(DERIVED, creator, stem)
    if make:
        os.makedirs(d, exist_ok=True)
    return os.path.join(d, out_ext)


def resolve_tier(audio, lang):
    """Serving-tier resolution matching subs_for.py's precedence: official > claude > rseg > plain
    (claude/rseg are non-DLsite only -- DLsite's shipped subs are the 'official' ground truth
    tier already). Each tier is itself mirror-first-then-legacy via find_sub. Returns the resolved
    path or None. Readers that need "is this work servable" (not just "does the bare <lang>.srt
    kind exist") should use this instead of a raw find_sub(audio, f"{lang}.srt") call -- otherwise
    a work whose sub lives at e.g. official.en.srt reads as unsubbed."""
    is_dlsite = creator_of(audio) == "DLsite"
    tiers = [f"official.{lang}.srt"]
    if not is_dlsite:
        tiers += [f"claude.{lang}.srt", f"rseg.{lang}.srt"]
    tiers.append(f"{lang}.srt")
    for kind in tiers:
        p = find_sub(audio, kind)
        if p:
            return p
    return None


def tier_of(sub_path, lang, audio):
    """Classify a resolved mirror or legacy subtitle, not tier-like words in the work's stem."""
    if not sub_path:
        return None
    base = os.path.basename(sub_path)
    legacy = os.path.dirname(sub_path) == os.path.dirname(audio)
    if legacy:
        base = base.removeprefix(stem_of(audio) + ".")
    if base == f"{lang}.srt":
        return "legacy" if legacy else "plain"
    suffix = f".{lang}.srt"
    if base.endswith(suffix):
        prefix = base[:-len(suffix)]
        return prefix if prefix in ("official", "claude", "rseg") else "legacy"
    return "other"


def find_sub(audio, kind):
    """Resolve an existing sidecar mirror-first, then legacy sibling; None if neither exists.
    `kind` e.g. 'ja.srt', 'en.srt', 'rseg.ja.srt', 'txt'."""
    m = art(audio, kind)
    if os.path.exists(m):
        return m
    leg = legacy_sibling(audio, kind)
    if os.path.exists(leg):
        return leg
    return None


def bench_dir(creator, kind="aw", make=False):
    """App-owned home for benchmark output: <DATA>/bench/<creator>/<kind>. Replaces the old
    convention of a creator-folder-local `_aw_benchmark`/`_ab_base`/`_ab_ft` dir -- benchmarks
    are app-generated test artifacts, not part of the hand-curated library."""
    d = os.path.join(DATA, "bench", _win_safe(creator), kind)
    if make:
        os.makedirs(d, exist_ok=True)
    return d


def hyp_dir(creator, kind="aw"):
    """Where to READ benchmark hypotheses for a creator: the new bench_dir if it exists,
    else the legacy in-library `_aw_benchmark`-style dir (transition fallback, mirrors the
    mirror-first-then-legacy shape of find_sub). `kind` is 'aw' for the anime-whisper ASR
    bench, or 'ab_base'/'ab_ft' for the abliteration base/fine-tune benches."""
    new = bench_dir(creator, kind)
    if os.path.isdir(new):
        return new
    legacy_name = {"aw": "_aw_benchmark", "ab_base": "_ab_base", "ab_ft": "_ab_ft"}.get(kind, f"_{kind}")
    return os.path.join(ROOT, creator, legacy_name)


def official_sub_dest(audio, lang, make=False):
    """Mirror destination for a downloaded CREATOR-authored subtitle (e.g. yt-dlp --write-subs),
    as opposed to an app-generated translation/transcript. Lands in the 'official' serving tier
    (see subs_for.py) -- ground truth, served ahead of anything the app itself produced."""
    return art(audio, f"official.{lang}.srt", make)


def iter_works(root=None):
    """Audio-first discovery: yield every real audio file under the library, skipping
    non-creator dirs (at root), _aw_benchmark (anywhere), and *.subbed.* renders.
    Replaces the scattered glob(**/*.ja.srt) scans across the codebase."""
    root = root or ROOT
    for dp, dns, fs in os.walk(root):
        if dp == root:
            dns[:] = [d for d in dns if not _is_skip_root_dir(d)]
        dns[:] = [d for d in dns if d != "_aw_benchmark"]
        for f in fs:
            if os.path.splitext(f)[1].lower() in AUD and ".subbed." not in f:
                yield os.path.join(dp, f)


def work_count(root=None):
    return sum(1 for _ in iter_works(root))


def _report():
    print(f"SASAYAKI_ROOT = {ROOT}")
    print(f"SASAYAKI_DATA = {DATA}")
    print(f"DERIVED       = {DERIVED}")
    print(f"root exists   : {os.path.isdir(ROOT)}")
    works = list(iter_works())
    print(f"\nworks discovered: {len(works)}")
    mir = leg = none = 0
    sample = []
    for a in works:
        p = find_sub(a, "ja.srt")
        if p is None:
            none += 1
        elif p.startswith(DERIVED):
            mir += 1
        else:
            leg += 1
        if p and len(sample) < 3:
            sample.append(a)
    print(f"ja.srt resolved -> mirror:{mir}  legacy-sibling:{leg}  missing:{none}")
    if sample:
        print("\nsample (work_key | current read | future write):")
        for a in sample:
            print(f"  {work_key(a)}")
            print(f"     read : {find_sub(a, 'ja.srt')}")
            print(f"     write: {art(a, 'ja.srt')}")


def work_id_full(audio):
    """Extension-stripped relpath -- a dedup key for 'the same work' across format twins
    (track.wav / track.mp3 sharing one sub). Community works: creator+stem. DLsite: the full
    circle/product/variant/stem path (DLsite stems alone collide across products)."""
    return os.path.splitext(os.path.relpath(audio, ROOT))[0].lower()


def _rollup():
    """Per-creator JA/EN resolved-WORK counts (serving-tier, mirror-first-then-legacy, twin-format
    deduped). Backs Show-SubtitlerLog.ps1's Get-LibraryRollup -- one python launch computes what
    would otherwise need the same tier-precedence logic re-implemented in PowerShell."""
    from collections import defaultdict
    seen = set()
    counts = defaultdict(lambda: {"ja": 0, "en": 0})
    def count_one(a):
        wid = work_id_full(a)
        if wid in seen:
            return
        seen.add(wid)
        c = creator_of(a)
        if resolve_tier(a, "ja"):
            counts[c]["ja"] += 1
        if resolve_tier(a, "en"):
            counts[c]["en"] += 1
    for a in iter_works():
        count_one(a)
    dla = os.path.join(ROOT, "DLsite")     # iter_works() skips DLsite (see SKIP); walk it directly
    if os.path.isdir(dla):
        for dp, _, fs in os.walk(dla):
            for f in fs:
                if os.path.splitext(f)[1].lower() in AUD and ".subbed." not in f:
                    count_one(os.path.join(dp, f))
    for c in sorted(counts.keys()):
        v = counts[c]
        print(f"{c}\t{v['ja']}\t{v['en']}")


def _cli():
    """PowerShell-callable subcommands (bare `python paths.py` keeps the read-only report):

      python paths.py art <audio> <ext> [--make]
          -> prints the single mirror path for one audio+ext pair.

      python paths.py art-batch <ext> [<ext2> ...] [--make]
          -> reads audio paths on stdin (one per line), prints '<audio>\\t<ext>\\t<mirror-path>'
             per (audio, ext) pair. One process launch handles a whole plan instead of one
             `python paths.py art ...` per file -- the PowerShell writers use this.

      python paths.py rollup
          -> prints '<creator>\\t<ja-count>\\t<en-count>' per creator, serving-tier resolved."""
    import sys
    argv = sys.argv[1:]
    if not argv:
        _report()
        return
    cmd = argv[0]
    make = "--make" in argv
    rest = [a for a in argv[1:] if a != "--make"]
    if cmd == "config":
        import json
        print(json.dumps({"root": ROOT, "app": APP, "data": DATA, "wiki": WIKI,
                          "wiki_skill": WIKI_SKILL}, ensure_ascii=False))
    elif cmd == "wiki-skill":
        try:
            print(require_wiki_skill())
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            raise SystemExit(2)
    elif cmd == "art":
        if len(rest) != 2:
            print("usage: python paths.py art <audio> <ext> [--make]", file=sys.stderr)
            raise SystemExit(2)
        audio, ext = rest
        print(art(audio, ext, make=make))
    elif cmd == "art-batch":
        exts = rest
        if not exts:
            print("usage: python paths.py art-batch <ext> [<ext2> ...] [--make]", file=sys.stderr)
            raise SystemExit(2)
        for line in sys.stdin:
            audio = line.rstrip("\r\n")
            if not audio:
                continue
            for ext in exts:
                print(f"{audio}\t{ext}\t{art(audio, ext, make=make)}")
    elif cmd == "rollup":
        _rollup()
    else:
        print(f"unknown subcommand: {cmd!r} (expected 'art', 'art-batch', 'rollup', 'config', 'wiki-skill', "
              "or no args for the report)", file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    _cli()
