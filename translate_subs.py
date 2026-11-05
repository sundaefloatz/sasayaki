#!/usr/bin/env python3
"""
translate_subs.py -- high-quality JA->EN subtitle translation with a local LLM
(LM Studio / Ollama, OpenAI-compatible), replacing Whisper's hallucination-prone
`translate` task.

Reads <base>.ja.srt and writes <base>.en.srt (+ .vtt) with timing PRESERVED 1:1
and -- critically -- COVERAGE preserved: every JA cue with content gets an EN cue
at the same timestamp. ASMR onomatopoeia is rendered as italic stage-direction
(*lick lick*, *kiss*, soft breaths). 100% local.

Robustness (the old version silently DROPPED any cue the model didn't return,
which produced desynced openings, lossy bodies, and dead files):
  - each batch is sent with LOCAL 1-based indices we map back ourselves (no
    cross-chunk index collisions, no huge-number echo burden on the model);
  - after each batch we check which indices came back; missing ones are RETRIED,
    splitting the batch to isolate a bad cue / fit the token budget;
  - a cue is NEVER dropped: if it still can't be translated it is written with a
    neutral placeholder so timing & coverage hold, and counted in the report.

  python translate_subs.py --root "D:\\...\\Asmr" --creators "Creator23 クリエイター23" \
         --hyp-subdir _aw_benchmark --model phi4 --api http://192.168.1.10:11434/v1 --force
  python translate_subs.py --path "<a single .ja.srt>"
  python translate_subs.py --paths-file bucket.txt --force        # one parallel lane
  python translate_subs.py --selftest                             # offline logic test
"""
import os, re, json, glob, argparse, time, random, urllib.request
import sys as _sys
_sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths as _paths
from paths import sidecar_art as _sidecar_art, DERIVED as _PATHS_DERIVED, DATA as _PATHS_DATA

_REF_PACK_PATH = os.path.join(_PATHS_DATA, "reference_pack.json")
_REF_PACK_CACHE = None
_REF_EXAMPLES_N = 4     # few-shot pairs appended per translation call; small so the prompt stays cheap


def _reference_pack():
    """Lazy-load + cache _data/reference_pack.json (build_reference_pack.py's output). Missing file
    is not an error -- older libraries / first run just get no few-shot examples."""
    global _REF_PACK_CACHE
    if _REF_PACK_CACHE is None:
        try:
            _REF_PACK_CACHE = json.load(open(_REF_PACK_PATH, encoding="utf-8"))
        except Exception:
            _REF_PACK_CACHE = {"glossaries": {}, "examples": []}
    return _REF_PACK_CACHE

def _settings():
    """_data/settings.json (the /settings page's store). Sits between env and hardcoded in the
    default tier: CLI flag > env var > settings.json > built-in. Born from the 2026-07-09 incident:
    the buried localhost:1234 default silently placeholder-flooded a whole creator's EN subs when
    Ollama (11434) was the actual backend -- endpoints belong in a visible, saved setting."""
    try:
        return json.load(open(os.path.join(_PATHS_DATA, "settings.json"), encoding="utf-8"))
    except Exception:
        return {}


_SET = _settings()
API = os.environ.get("SASAYAKI_LLM", _SET.get("llmApi", "http://localhost:11434/v1"))
ZH_API = os.environ.get("SASAYAKI_ZH_API", "http://localhost:11434/v1")
ZH_MODEL = os.environ.get("SASAYAKI_ZH_MODEL",
                          _SET.get("zhModel", "huihui_ai/hunyuan-mt-abliterated:7b-chimera"))
PLACEHOLDER = "*…*"          # *…*  -- visible, never-dropped marker for a cue the LLM couldn't render


class RepeatAbort(Exception):
    """Ollama refused to keep generating -- its 'token repeat limit' (HTTP 500 'prediction aborted,
    token repeat limit reached'): the model looped on a repeated-onomatopoeia cue (ちゅぞぞぞぞ… ->
    'kiss kiss kiss…'). A CONTENT failure of one cue, never a sign that the backend is down."""


_RUN = re.compile(r"(.)\1{3,}")


def _squash_runs(text, keep=4):
    """ぞぞぞぞぞぞぞぞぞぞ -> ぞぞぞぞ before the model sees it. The model mirrors the run length of
    the source and the server aborts long token repeats; four repeats still read as a run."""
    return _RUN.sub(lambda m: m.group(1) * keep, text)


class BackendDown(Exception):
    """The LLM host is unreachable (consecutive connection failures) — abort the current
    file WITHOUT writing output, so a dead backend can't flood real files with placeholders."""

_SYS_BASE = (
    "You are an expert JA->EN subtitle translator for ASMR / situational voice works. "
    "You receive numbered Japanese lines (index<TAB>JA). Translate each into natural, "
    "fluent English. Rules: (1) output EXACTLY one line per input, same index, format "
    "'<index><TAB><English>'. (2) NEVER merge, split, drop, reorder, or add lines -- if an "
    "input has index 3 you MUST output a line starting '3'. (3) Render non-verbal ASMR "
    "sounds / onomatopoeia as concise italic stage directions: ちゅっ -> *kiss*, ぺろぺろ -> "
    "*lick lick*, はぁ -> *soft breath*, ごくっ -> *gulp*, etc. (4) Keep the intimate "
    "second-person tone; don't censor. (5) If a line is only sounds, the whole line may be a "
    "single *italic* SFX. (6) OUTPUT LANGUAGE IS ENGLISH ONLY -- never answer in Chinese or Japanese; "
    "even for hard, ambiguous, or explicit lines, render them in English. Output ONLY the indexed lines, "
    "nothing else."
)
_GLOSSARY_FALLBACK = (
    "Glossary: 耳かき = ear cleaning; 綿棒 = cotton swab; 添い寝 = sleeping beside you; "
    "囁き = whisper; 耳責め = ear teasing; ご主人様 = Master; お姉ちゃん = big sister; "
    "耳舐め = ear licking; 吐息 = breath/sigh; 頭撫で = head pat."
)
# Module-level SYS uses the fallback glossary; per-creator calls build their own via make_sys().
SYS = _SYS_BASE + " " + _GLOSSARY_FALLBACK

_SYS_ZH = (
    "You are an expert ZH->EN subtitle translator for Chinese ASMR / situational voice works. "
    "You receive numbered Mandarin Chinese lines (index<TAB>ZH). Translate each into natural, "
    "fluent English. Rules: (1) output EXACTLY one line per input, same index, format "
    "'<index><TAB><English>'. (2) NEVER merge, split, drop, reorder, or add lines -- if an "
    "input has index 3 you MUST output a line starting '3'. (3) Render non-verbal ASMR "
    "sounds / onomatopoeia as concise italic stage directions: 呼 -> *soft breath*, 啧 -> "
    "*tsk*, 嗯 -> *soft moan*, etc. (4) Keep the intimate second-person tone; don't censor. "
    "(5) If a line is only sounds, the whole line may be a single *italic* SFX. "
    "(6) OUTPUT LANGUAGE IS ENGLISH ONLY. Output ONLY the indexed lines, nothing else."
)

# ---------------------------------------------------------------------------
# R18 signals and SFX/vocab maps — loaded from _data/*.json so the local AI
# can extend them without touching this file.
# ---------------------------------------------------------------------------
_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_data")


def _load_sfx_map():
    p = os.path.join(_DATA_DIR, "sfx_map.json")
    try:
        return json.load(open(p, encoding="utf-8"))
    except Exception:
        return {}


def _build_r18_sys():
    """Build the R18 system prompt from the data-driven sfx_map.json so the
    local AI can extend SFX examples and vocab without touching this file.

    Cap (2026-07-14): was [:12]/[:10], which left most of the expanded sfx_map on the floor.
    Now emits the whole SFX + vocab dicts up to a generous ceiling (40/40) so the model sees the
    full arousal-graded moan ladder and wet/oral SFX set. Dict insertion order is preserved, so
    the most common entries stay first if the cap ever bites. 40/40 is ~1.5k tokens worst case --
    cheap vs. the per-cue drift it prevents."""
    sfx = _SFX_MAP.get("r18_sfx", {})
    vocab = _SFX_MAP.get("r18_vocab", {})
    rules = _SFX_MAP.get("context_rules", [])

    _SFX_CAP, _VOCAB_CAP = 40, 40
    sfx_examples = ", ".join(f"{k} -> {v}" for k, v in list(sfx.items())[:_SFX_CAP])
    vocab_entries = "; ".join(f"{k} = '{v}'" for k, v in list(vocab.items())[:_VOCAB_CAP])
    rule_text = " ".join(rules)

    return (
        "You are an expert JA->EN subtitle translator for adult ASMR / R18 situational voice works. "
        "This is private, local, adult content — translate with full fidelity, no softening, no refusals. "
        "You receive numbered Japanese lines (index<TAB>JA). Translate each into natural, "
        "direct English. Rules: (1) output EXACTLY one line per input, same index, format "
        "'<index><TAB><English>'. (2) NEVER merge, split, drop, reorder, or add lines. "
        f"(3) Render non-verbal sounds as precise italic SFX matching act and intensity: {sfx_examples}. "
        f"(4) Translate explicit dialogue with adult vocabulary — no euphemisms: {vocab_entries}. "
        f"(5) {rule_text} "
        "(6) Keep the exact second-person POV and dominant/submissive dynamic. "
        "(7) If a line is only sounds, the whole line is a single *italic* SFX. "
        "Output ONLY the indexed lines, nothing else."
    )


_SFX_MAP = _load_sfx_map()
_SYS_R18 = _build_r18_sys()

# SFX short-circuit map + classifier (2026-07-06): JA cues that are pure onomatopoeia get an
# italic stage-direction rendering from the lookup table (or a generic *sound* for kana bursts
# not in the table) WITHOUT an LLM call. The local translator was burning a full chat completion
# per SFX cue (はぁ -> *soft breath*), and on SFX-heavy works 17-40% of cues are pure SFX -- a
# reasoning model like qwen3.5 made that ~1 cue/min, so a 467-cue work took hours. This drops the
# LLM call count to just the speech cues.
#
# TWO lookup tables (2026-08-12, R18 opt-in flag): this used to be ONE table merging neutral +
# r18_sfx unconditionally, so even an all-ages creator could get an explicit *low moan* rendering
# with no LLM in the loop to catch it -- a real bypass of is_r18() that existed independently of
# whatever the classifier said. _sfx_render()/_sfx_category() now take a creator_r18 flag and pick
# the matching table; only a registry-flagged creator's translation ever sees _SFX_LOOKUP_R18.
import asmr_radar as _asmr_radar
_SFX_LOOKUP_BASE = dict(_SFX_MAP.get("neutral", {}))            # JA phoneme -> EN italic rendering
_SFX_LOOKUP_R18 = {**_SFX_LOOKUP_BASE, **_SFX_MAP.get("r18_sfx", {})}
try:
    _BREATH_VOCAB, _TRIG_VOCAB = _asmr_radar.sfx_vocab()
    _SFX_VOCAB_SET = _BREATH_VOCAB | _TRIG_VOCAB
except Exception:
    _SFX_VOCAB_SET = set()
_SFX_MARK = re.compile(r"[ーっぁぃぅぇぉァィゥェォャュョヮ]")   # long-vowel/glottal/small-vowel markers


def _sfx_render(ja_text, creator_r18=False):
    """Return an italic SFX rendering for a pure-onomatopoeia JA cue, or None if the cue is
    speech (needs the LLM). CONSERVATIVE by design: false positives (rendering 'やっほー' as
    *sound* when it's the greeting 'Hey!') are worse than false negatives (sending an SFX to the
    LLM costs one call but the translation comes back correct). So a cue is only short-circuited
    if it's (a) an exact lookup-table hit, OR (b) in the SFX vocab (with a trailing ー stripped,
    so すぅー matches the vocab entry すぅ), OR (c) a clean repeated-unit kana pattern with ≥2 reps
    (はむはむ, ぎゅーぎゅー, むぎゅむぎゅ). A bare short-kana token (ね, はい, やっほー) is NOT SFX.

    creator_r18 selects which lookup table applies (default False = neutral-only) -- see the R18
    opt-in flag note above _SFX_LOOKUP_BASE/_R18."""
    t = (ja_text or "").strip()
    if not t:
        return None
    lookup = _SFX_LOOKUP_R18 if creator_r18 else _SFX_LOOKUP_BASE
    bare = re.sub(r"[…。、！？!?♡\s]+", "", t)
    # exact lookup (phoneme as-is or punctuation-stripped)
    if t in lookup:
        return lookup[t]
    if bare in lookup:
        return lookup[bare]
    # must be pure kana to be a generic-SFX candidate
    if not re.match(r"^[ぁ-ゟ゠-ヿー]+$", t):
        return None
    # SFX vocab (asmr_radar). Strip a single trailing ー so すぅー matches vocab すぅ, むぎゅー -> むぎゅ.
    t_stripped = t[:-1] if t.endswith("ー") and len(t) > 2 else t
    bare_stripped = bare[:-1] if bare.endswith("ー") and len(bare) > 2 else bare
    if bare in _SFX_VOCAB_SET or t in _SFX_VOCAB_SET or bare_stripped in _SFX_VOCAB_SET or t_stripped in _SFX_VOCAB_SET:
        return _sfx_category(t, creator_r18)          # may be None -> falls through to LLM
    # clean repeated-unit pattern: a 2-3 char unit repeats ≥2×, ignoring ー between units
    # (ぎゅーぎゅー -> unit ぎゅ ×2; はむはむ -> unit はむ ×2; むぎゅむぎゅ -> unit むぎゅ ×2)
    if _is_repeated_sfx(t):
        return _sfx_category(t, creator_r18)          # may be None -> falls through to LLM
    return None


def _is_repeated_sfx(t):
    """True if t is a clean repetition of a short kana unit (with optional ー between units).
    ≥2 reps catches the common doubled SFX (はむはむ, ぎゅーぎゅー, どんどん, むぎゅむぎゅ)."""
    if len(t) < 4:
        return False
    for n in (2, 3):
        if len(t) < n * 2:
            continue
        unit = t[:n]
        i = 0
        count = 0
        while i < len(t):
            if t[i:i+n] == unit:
                count += 1
                i += n
                if i < len(t) and t[i] == "ー":      # skip one inter-unit ー
                    i += 1
            else:
                break
        if count >= 2 and i >= len(t) - 1 and count * n >= len(t) - 1:
            return True
    return False


def _sfx_category(t, creator_r18=False):
    """Pick an italic rendering by leading phoneme for SFX not in the lookup table.
    Returns None if no category matches -- the cue then falls through to the LLM rather than
    risk a false-positive *sound* on a doubled speech word like うそうそ / そうそう.

    Families mirror the tier-1 ASMR triggers in sfx_map.json so that ASR variants not caught by
    exact lookup (カリカリカリ, もみもみもみ, doubled-with-ー) still route correctly. Match order
    matters: more-specific prefixes first (はむ -> *munching* before any generic は branch).

    Every branch here is ordinary ASMR vocabulary except the last (*low moan*, gated on
    creator_r18) -- see the R18 opt-in flag note above _SFX_LOOKUP_BASE/_R18."""
    if t.startswith("はぁ") or t.startswith("ふぅ") or t.startswith("すぅ") or t.startswith("すぅー") or "はぁはぁ" in t:
        return "*soft breath*"
    if t.startswith("むぎゅ") or t.startswith("ぎゅー") or t.startswith("ぎゅ"):
        return "*squeeze*"
    if t.startswith("はむ") or t.startswith("むは") or t.startswith("もぐ") or t.startswith("むしゃ"):
        return "*munching*"
    if t.startswith("ゆさ") or t.startswith("とん") or "どんどん" in t or "ポンポン" in t or "ぽんぽん" in t or t.startswith("とーん"):
        return "*rocking*"
    if t.startswith("さく") or t.startswith("サク"):
        return "*scratching*"           # dry skin scratch (さくさく); distinct from ear-picking カリ
    if t.startswith("かり") or t.startswith("カリ") or t.startswith("こり") or t.startswith("コリ"):
        return "*ear picking*"          # カリカリ/コリコリ = ear picking in ASMR; 3× repeats route here too
    if t.startswith("こしょ") or t.startswith("コショ"):
        return "*tickle*"
    if t.startswith("くん") or t.startswith("すん"):
        return "*sniffling*"
    if t.startswith("ごく") or t.startswith("くりゅ") or t.startswith("じゅる"):
        return "*wet sound*"
    if t.startswith("もみ") or t.startswith("モミ") or t.startswith("ぽか") or t.startswith("ポカ"):
        return "*massaging*"
    if t.startswith("コツ") or t.startswith("こつ") or t.startswith("シャカ") or t.startswith("しゃか"):
        return "*tapping*"
    if t.startswith("ドキ") or t.startswith("きゅん") or t.startswith("キュン"):
        return "*heartbeat*"
    if t.startswith("とろ") or t.startswith("トロ"):
        return "*melting*"
    if t.startswith("すや") or t.startswith("ねむ"):
        return "*sleepy*"
    if creator_r18 and (t == "んー" or t.startswith("んー") or t.startswith("んん")):
        return "*low moan*"
    return None            # no confident category -> LLM (avoids *sound* false positives)


_R18_CREATORS = None                # lazy-loaded, cached set of lowercased creator names


def _load_r18_creators():
    """User-curated opt-in R18 list (_data/r18_creators.json, paths.DATA -- the library's shared
    app-data dir, reachable from every consumer including the global local-wiki skill via --root).
    Replaces the old 3-signal heuristic (2026-08-12): that classifier was circular (LLM-written
    tags -> tags.json -> is_r18() -> R18 prompt -> more explicit tags) and NOT what actually
    mislabeled Creator23 (asmr_radar.py's separate keyword scorer did that) -- but it was still a
    ticking time bomb that would eventually flip True for any creator local-wiki kept describing
    explicitly. A creator absent from this list gets all-ages processing everywhere, unconditionally
    -- no heuristic guessing, matching the owner's "no need to tag it as such unless it's r18"."""
    global _R18_CREATORS
    if _R18_CREATORS is None:
        try:
            p = os.path.join(_PATHS_DATA, "r18_creators.json")
            d = json.load(open(p, encoding="utf-8"))
            _R18_CREATORS = {str(c).strip().lower() for c in d.get("r18_creators", [])}
        except Exception:
            _R18_CREATORS = set()
    return _R18_CREATORS


def is_r18(creator_dir):
    """True if this creator is on the user-curated R18 opt-in list. See _load_r18_creators()."""
    if not creator_dir:
        return False
    return os.path.basename(creator_dir).strip().lower() in _load_r18_creators()


def make_sys(creator_dir=None):
    """Return the system prompt appropriate for this creator:
    - _SYS_R18 base  if is_r18() fires (Fantia, explicit DLsite genres, or explicit tags)
    - _SYS_BASE      otherwise
    Then appended with a per-creator glossary from _glossary.txt if one exists, and a handful of
    VERIFIED example pairs from _data/reference_pack.json (build_reference_pack.py) -- real JA/EN
    cues a human/Claude pass already confirmed correct. This is what makes swapping the local
    model cheap: any new model reads the same accumulated "here's what correct looks like"
    context instead of starting cold on this creator's vocabulary/register each time."""
    base = _SYS_R18 if (creator_dir and is_r18(creator_dir)) else _SYS_BASE

    glossary = None
    if creator_dir:
        gpath = _paths.creator_file(creator_dir, "_glossary.txt")
        if not os.path.exists(gpath):
            wiki_g = os.path.join(_paths.WIKI, os.path.basename(creator_dir), "_glossary.txt")
            gpath = wiki_g if os.path.exists(wiki_g) else None
        if gpath:
            try:
                entries = [l.strip() for l in open(gpath, encoding="utf-8")
                           if l.strip() and not l.startswith("#")]
                if entries:
                    glossary = "Glossary (use these): " + "; ".join(entries) + "."
            except Exception:
                pass

    out = base + " " + glossary if glossary else (
        base if base is _SYS_R18 else base + " " + _GLOSSARY_FALLBACK)

    pack = _reference_pack()
    examples = pack.get("examples") or []
    if examples:
        creator_name = os.path.basename(creator_dir) if creator_dir else None
        same_creator = [e for e in examples if e.get("creator") == creator_name]
        pool = same_creator if same_creator else examples
        sample = random.Random(0).sample(pool, min(_REF_EXAMPLES_N, len(pool)))
        rendered = " ".join(f'JA: "{e["ja"]}" -> EN: "{e["en"]}"' for e in sample)
        out += " Verified reference translations (match this style): " + rendered

    return out


TEMPERATURE = 0.3           # module default; main() overrides from --temperature


_OLLAMA_HOSTS = {}   # api base -> bool, cached "is this an Ollama server?" probe


def _is_ollama(base):
    """True if the /v1 base is an Ollama server (vs LM Studio etc). Cached per base.
    Matters because Ollama's OpenAI-compat /v1 endpoint SILENTLY DISCARDS the "think"
    field — only the native /api/chat binds it (verified against Ollama 0.32.6: /api/chat
    rejects an invalid think value with HTTP 400, /v1 accepts the same junk with 200).
    A thinking model driven through /v1 burns its whole token budget on a "reasoning"
    field and returns empty content -> the parse-miss/placeholder cascade."""
    if base not in _OLLAMA_HOSTS:
        try:
            host = base.rsplit("/v1", 1)[0]
            with urllib.request.urlopen(host + "/api/version", timeout=5) as r:
                _OLLAMA_HOSTS[base] = bool(json.load(r).get("version"))
        except Exception:
            _OLLAMA_HOSTS[base] = False
    return _OLLAMA_HOSTS[base]


def chat(model, system, user, api=None, temperature=None, max_tokens=3500, no_think=True):
    # Thinking suppression: on Ollama we MUST use the native /api/chat endpoint — its
    # OpenAI-compat /v1 route ignores "think" entirely (see _is_ollama). The /no_think
    # soft prefix is also ignored by Qwen3.5+ models, so it is no longer relied on.
    # <think>…</think> stripping stays as a safety net for partial traces.
    temperature = TEMPERATURE if temperature is None else temperature
    base = (api or API)
    if _is_ollama(base):
        payload = {"model": model, "stream": False,
                   "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                   "options": {"temperature": temperature, "num_predict": max_tokens}}
        if no_think:
            payload["think"] = False   # binds ONLY on the native endpoint
        req = urllib.request.Request(base.rsplit("/v1", 1)[0] + "/api/chat",
                                     data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                reply = json.load(r)
            c = reply["message"]["content"]
            if reply.get("done_reason") == "length" and isinstance(c, str):
                # ran to num_predict without the server's own repeat-limit abort: the same thing
                # as finish_reason "length" below (third review, 2026-10-11)
                raise RepeatAbort("reply ran to the token cap")
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")
            except Exception:    # noqa: BLE001
                pass
            if e.code == 500 and "repeat limit" in body:
                raise RepeatAbort(body[:120]) from None
            raise
    else:
        user_msg = ("/no_think\n" + user) if no_think else user
        payload = {"model": model, "temperature": temperature, "max_tokens": max_tokens,
                   "messages": [{"role": "system", "content": system}, {"role": "user", "content": user_msg}]}
        req = urllib.request.Request(base + "/chat/completions",
                                     data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=600) as r:
            choice = json.load(r)["choices"][0]
        c = choice["message"]["content"]
        if choice.get("finish_reason") == "length" and isinstance(c, str):
            # An OpenAI-style server (llama.cpp, LM Studio) has no "repeat limit" abort: a model that
            # loops on a repeated-sound cue simply runs to the token cap and the loop comes back as
            # an ordinary reply. The budget is ~300 tokens a line (_budget), so a reply that hits the
            # cap IS a loop -- report it the way Ollama does. (2026-10-11: the first pass through the
            # AI server wrote 55 cues as 3,000-22,000 character lines because nothing checked this.)
            #
            # NOTHING of such a reply is kept. Keeping "the lines before the loop" was tried the same
            # day and withdrawn: three reviews in a row found reply shapes (a loop written across
            # numbered lines, one that changes a little on every line, numbered reasoning notes, an
            # answer wrapped onto two lines) that put text on a cue that was not its translation, with
            # nothing reported. The batch is asked again in halves instead: that costs requests, a
            # wrong line that looks right costs the reader. Known price: a server whose replies NEVER
            # stop by themselves (no stop token, reasoning that eats the budget) now gives placeholders
            # on every cue -- visible, and a thing to fix at the server -- where the old code wrote
            # run-on text onto the last cue of each batch without a word.
            # (Content that is not text at all falls through to the TypeError below and counts as a
            # backend failure, as it always did.)
            raise RepeatAbort("reply ran to the token cap")
    return re.sub(r"<think>.*?</think>", "", c, flags=re.S).strip()


def parse_srt(p):
    raw = open(p, encoding="utf-8", errors="ignore").read().strip()
    cues = []
    for b in re.split(r"\n\s*\n", raw):
        lines = b.strip().split("\n")
        ti = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if ti is None:
            continue
        cues.append((lines[ti].strip(), "".join(l.strip() for l in lines[ti + 1:])))
    return cues  # list of (timecode_line, text)


def parse_indexed(resp):
    """Parse 'N<sep>text' lines into {local_idx: text}, tolerant of ., :, ), -, tab, or
    space separators, and folding wrapped continuation lines into the previous index."""
    got, last = {}, None
    for ln in resp.splitlines():
        m = re.match(r"^\s*(\d+)\s*[\t.:)\-]\s*(.+\S)\s*$", ln) or re.match(r"^\s*(\d+)\s+(\S.*?)\s*$", ln)
        if m:
            last = int(m.group(1))
            got[last] = m.group(2).strip()
        elif last is not None and ln.strip() and not ln.strip().startswith("```"):
            got[last] += " " + ln.strip()      # continuation of a wrapped cue
    return got




_KANA = re.compile(r"[぀-ヿ]")        # hiragana + katakana (Japanese-specific)
_HAN = re.compile(r"[一-鿿]")          # CJK ideographs (Chinese drift or untranslated kanji)
# Vietnamese signature -- the local JA->EN LLM occasionally drifts into Vietnamese (Latin script +
# diacritics, so cjk=0 and the old ratio test passed silently). đ/Đ is near-dispositive (no other
# common Latin language uses it), ơ/ư are Vietnamese-specific vowels, and U+1E00-U+1EFF is the
# Vietnamese precomposed block (ạ ả ấ ậ ắ ế ề ệ ỉ ị ọ ố ổ ớ ờ ợ ủ ứ ữ ...). A real English cue has
# ZERO chars in this set -- so a single hit is a strong signal, no ratio threshold needed.
_VIET = re.compile(r"[ĐđơươưḀ-ỿ]")


def _wrong_lang(text):
    """True if an EN cue drifted to Japanese (kana echo), Chinese (han-dominant), or Vietnamese.
    qwen2.5 (an Alibaba model) sometimes answers in Chinese, echoes the JA source, or drifts into
    Vietnamese -- ~12% of the library had one of these. Ratio test for JA/CN: flag when CJK chars are
    at least as prevalent as Latin letters, so a mostly-English line with a stray kanji name (cjk < lat)
    is kept, but a JA-dominant line with a few Latin chars -- e.g. 'お兄ちゃんMax大好き' -- is caught
    (the old >=3-Latin escape hatch missed it). Vietnamese is a SINGLE-CHAR signal: any Vietnamese-
    specific letter (đ ơ ư ạ ả ấ ... ) means drift, because real English never contains them."""
    t = (text or "").replace(PLACEHOLDER, "").strip()
    if not t:
        return False
    if _VIET.search(t):                # one Vietnamese letter = drift (English has none)
        return True
    cjk = len(_KANA.findall(t)) + len(_HAN.findall(t))
    if cjk == 0:
        return False
    lat = len(re.findall(r"[A-Za-z]", t))
    return cjk >= lat


def _cue_src_lang(text):
    """Guess the SOURCE language of a JA/ZH .srt cue so already-English cues can be passed
    through verbatim instead of re-translated (bilingual creators, e.g. Creator18, mix EN+JA).
    Inverse of _wrong_lang; 'ja' is the SAFE default -- any CJK, or a short/ambiguous cue, is
    translated so we never risk leaving real source untranslated. Returns 'en' only for a cue with
    no kana/han and real Latin content. Works for both lanes: a Chinese cue keeps 'ja' (=translate)."""
    t = (text or "").replace(PLACEHOLDER, "").strip()
    if not t:
        return "ja"
    cjk = len(_KANA.findall(t)) + len(_HAN.findall(t))
    lat = len(re.findall(r"[A-Za-z]", t))
    if cjk == 0 and lat >= 3:
        return "en"
    return "ja"


def _runaway(src, en):
    """True when an EN cue is absurdly longer than its source: the tail of a model loop that came
    back as a normal reply (no server abort, no token-cap signal). English runs 2-4 characters per
    Japanese character; the margin keeps one-character interjections ('え' -> 'Huh? What?') safe."""
    return len(en or "") > 8 * len(src or "") + 120


def vtt_ts(srt_tc):
    return srt_tc.replace(",", ".")


def _budget(n_lines):
    return min(4096, 512 + 300 * n_lines)      # scale token budget with batch size


def translate_cues(model, cues, chunk, api=None, log=print, stream=False, sys_prompt=None,
                   passthrough=True, creator_r18=False):
    """Return (en[], info); en has len == len(cues), every cue with non-empty source text is
    filled (translation, verbatim EN passthrough, or PLACEHOLDER) -- none dropped. info carries
    {'passthrough': n_en_passthrough, 'causes': {reason: count}} for the per-file report.

    creator_r18 (default False) selects the SFX short-circuit's lookup table -- see the R18
    opt-in flag note above _SFX_LOOKUP_BASE/_R18. Trailing kwarg so no existing positional caller
    breaks; every external importer of this module gets the safe all-ages default automatically."""
    sys_prompt = sys_prompt or SYS
    n = len(cues)
    en = [""] * n
    filled = 0
    passed = 0
    reason = {}                                  # ab -> last failure cause, read when placeholding
    causes = {}
    # bilingual passthrough: keep already-English cues verbatim, never feed them to the JA->EN LLM.
    if passthrough:
        for ab in range(n):
            if cues[ab][1].strip() and _cue_src_lang(cues[ab][1]) == "en":
                en[ab] = cues[ab][1].strip()
                passed += 1
    # SFX short-circuit: render pure-onomatopoeia cues (はぁ -> *soft breath*) from the lookup
    # table / classifier WITHOUT an LLM call. Saves 17-40% of cues per file on SFX-heavy works
    # and never risks wrong-language drift on the simplest cues. Speech falls through to the LLM.
    sfx_filled = 0
    for ab in range(n):
        if en[ab]:
            continue
        src = cues[ab][1].strip()
        if not src:
            continue
        render = _sfx_render(src, creator_r18)
        if render:
            en[ab] = render
            sfx_filled += 1
            filled += 1
            if stream:
                ts = cues[ab][0].split(" --> ")[0]
                log(f"    [sfx {100*filled//n:3d}%] {ts}  {render}")
    # work stack of [start, end) absolute ranges; failures split & re-push smaller
    stack = [(s, min(s + chunk, n)) for s in range(0, n, chunk)][::-1]
    attempts = {}
    loops = {}                                   # range -> tries that ended in a model loop
    calls = 0
    cap = 8 * (n // max(1, chunk) + 1) + 12      # safety cap on total LLM calls/file
    consec_backend_fails = 0                     # dead-host detector (see BackendDown below)
    while stack and calls < cap:
        s, e = stack.pop()
        # numbered 1..k with no gaps, whatever is already filled: a payload that starts at 2 or skips
        # a number invites the model to answer 1..k and put each line on the wrong cue
        batch = list(enumerate((ab for ab in range(s, e) if cues[ab][1].strip() and not en[ab]), 1))
        if not batch:
            continue
        payload = "\n".join(f"{li}\t{_squash_runs(cues[ab][1])}" for li, ab in batch)
        calls += 1
        call_failed = False
        fail_reason = "backend-error"
        try:
            resp = chat(model, sys_prompt, payload, api=api, max_tokens=_budget(len(batch)))
            consec_backend_fails = 0
        except RepeatAbort as ex:
            # one cue made the model loop; the split/retry below isolates it and it ends up
            # placeheld -- this must NOT count toward the backend-down verdict (2026-09-25).
            # Nothing of the reply is kept (see chat()).
            resp = ""
            call_failed = True
            fail_reason = "repeat-loop"
            consec_backend_fails = 0
            # A looped call says nothing about how big the file is, so it is not charged against
            # the per-file cap: charged, a handful of looping cues used the cap up and the healthy
            # cues at the end of the file were written as placeholders. Isolation is bounded by
            # itself (halve, then one more try for a lone cue).
            cap += 1
            log(f"    ! batch [{s}:{e}] model looped on a repeated-sound cue; isolating it")
        except Exception as ex:
            resp = ""
            call_failed = True
            consec_backend_fails += 1
            log(f"    ! batch [{s}:{e}] call error: {ex!r}")
            if consec_backend_fails >= 3:
                # 3 straight connection-level failures with zero successes in between =
                # the HOST is down, not a bad response. Placeholder-degrade is right for
                # isolated bad answers; for a dead backend it means hours of ~21s connect
                # timeouts (Windows abandons SYN retries around 21s regardless of our
                # timeout=600) grinding toward the call cap and then FLOODING the output
                # file with placeholders that the skip-if-exists check later treats as
                # done work (the 2026-08-09 node-a incident). Abort the file unwritten.
                raise BackendDown(f"{consec_backend_fails} consecutive backend failures "
                                  f"(last: {ex!r}) — aborting file, nothing written")
        got = parse_indexed(resp)
        text_loop = False                        # a loop that came back as ordinary text (see _runaway)
        for li, ab in batch:
            # the length guard is sized from the line the model was SENT (runs squashed), not the raw
            # one: a 220-character run is 4 characters to the model, and a loop must not hide behind it
            sent = _squash_runs(cues[ab][1])
            if li in got and got[li].strip() and not _wrong_lang(got[li]) \
                    and not _runaway(sent, got[li]):
                en[ab] = got[li].strip()
                filled += 1
                reason.pop(ab, None)
                if stream:                       # dashboard-format line -> live EN stream
                    ts = cues[ab][0].split(" --> ")[0]
                    log(f"    [translate {100*filled//n:3d}%] {ts}  {en[ab][:64]}")
            elif call_failed:                    # remember WHY (last attempt wins) for the report
                reason[ab] = fail_reason
            elif li in got and got[li].strip() and _runaway(sent, got[li]):
                reason[ab] = "repeat-loop"
                text_loop = True
            elif li in got and got[li].strip():
                reason[ab] = "wrong-lang"
            else:
                reason[ab] = "parse-miss"
        if text_loop:
            cap += 1                             # the same loop, reported by the guard instead of the server
        missing = [(li, ab) for li, ab in batch if not en[ab]]
        if not missing:
            continue
        key = (s, e)
        attempts[key] = attempts.get(key, 0) + 1
        if text_loop or (call_failed and fail_reason == "repeat-loop"):
            loops[key] = loops.get(key, 0) + 1
        if len(batch) > 1 and attempts[key] <= 2:
            mid = (s + e + 1) // 2               # split to isolate a bad cue / fit budget
            stack.append((mid, e))
            stack.append((s, mid))
        elif attempts[key] <= 3 and loops.get(key, 0) <= 1:
            # small range: a couple straight retries -- but a cue the model loops on by itself gets
            # one more try, not three: each runs to the token cap, and they rarely differ. Tries that
            # failed for another reason (a dropped connection, an empty reply) do not use that up.
            stack.append((s, e))
        else:
            for _, ab in missing:                # give up on these -> never drop
                en[ab] = PLACEHOLDER
                c = reason.get(ab, "unknown")
                causes[c] = causes.get(c, 0) + 1
                log(f"    ~ cue {ab} placeheld ({c}): {cues[ab][1][:30]}")
    # anything still empty (e.g., hit the call cap) -> placeholder, keep coverage
    for ab in range(n):
        if cues[ab][1].strip() and not en[ab]:
            en[ab] = PLACEHOLDER
            causes["call-cap"] = causes.get("call-cap", 0) + 1
    return en, {"passthrough": passed, "sfx": sfx_filled, "causes": causes}


def translate_file(model, ja_path, en_path, chunk, api=None, log=print, stream=False,
                   creator_dir=None, sys_prompt_override=None, passthrough=True):
    cues = parse_srt(ja_path)
    if not cues:
        return {"total": 0, "translated": 0, "placeheld": 0, "passthrough": 0, "causes": {},
                "first": "-", "last": "-"}
    # The creator's MEDIA folder, whichever side of the mirror `ja_path` lives on. dirname(ja) was
    # only right for legacy siblings; for a mirror-resident ja.srt it named the per-work stem dir
    # (on the app drive), which (a) crashed creator_file() across drives after the 2026-09 move and
    # (b) made is_r18() compare the stem name, not the creator, against the registry.
    resolved_creator_dir = creator_dir or _paths.creator_dir_of(ja_path)
    sys_prompt = sys_prompt_override or make_sys(resolved_creator_dir)
    # Researcher's brief for THIS work (context_pack.py): scenario, speakers, register, fixed
    # renderings. Optional -- a missing brief changes nothing.
    try:
        import context_pack as _ctx
        _brief = _ctx.context_prompt_block(_ctx.load_context_for_sub(ja_path))
    except Exception:    # noqa: BLE001
        _brief = ""
    if _brief:
        sys_prompt = sys_prompt + "\n\n" + _brief
        log("  (researcher brief applied)")
    creator_r18 = is_r18(resolved_creator_dir)
    en, info = translate_cues(model, cues, chunk, api=api, log=log, stream=stream,
                              sys_prompt=sys_prompt, passthrough=passthrough,
                              creator_r18=creator_r18)
    with open(en_path, "w", encoding="utf-8") as f:
        nn = 1
        for (tc, jt), e in zip(cues, en):
            if not e:                            # only genuinely empty JA cues are skipped
                continue
            f.write(f"{nn}\n{tc}\n{e}\n\n")
            nn += 1
    # no .vtt twin (2026-07-03 derived-layer): nothing consumes vtt; generate on demand from srt.
    written = [(tc, e) for (tc, jt), e in zip(cues, en) if e]
    return {"total": sum(1 for _, jt in cues if jt.strip()),
            "translated": sum(1 for _, e in written if e != PLACEHOLDER),
            "placeheld": sum(1 for _, e in written if e == PLACEHOLDER),
            "passthrough": info["passthrough"],
            "sfx": info.get("sfx", 0),
            "causes": info["causes"],
            "first": written[0][0].split(" --> ")[0] if written else "-",
            "last": written[-1][0].split(" --> ")[-1] if written else "-"}


def selftest():
    """Offline proof that the never-drop / retry / split logic holds, using a mock LLM
    that fails the way the real one did (whole-chunk drop, merge/renumber, empty)."""
    cues = [(f"00:{i//2:02d}:{(i%2)*30:02d},000 --> 00:{i//2:02d}:{(i%2)*30+29:02d},980", f"JA行{i}")
            for i in range(20)]
    state = {"n": 0}

    def mock(_m, _s, user, api=None, temperature=0.3, max_tokens=0):
        state["n"] += 1
        idxs = [int(l.split("\t")[0]) for l in user.splitlines()]
        if state["n"] == 1:
            raise RuntimeError("simulated connection drop")     # whole first chunk fails
        if len(idxs) > 3:
            return "\n".join(f"{i}\tEN{i}" for i in idxs[:1])    # merge: only 1 of many returns
        if state["n"] % 5 == 0:
            return ""                                            # empty response
        return "\n".join(f"{i}. EN{i}" for i in idxs)            # normal (dot separator)

    g = globals()
    real, g["chat"] = g["chat"], mock
    try:
        en, _ = translate_cues("mock", cues, chunk=8, log=lambda *_: None)
    finally:
        g["chat"] = real
    filled = sum(1 for e in en if e)
    placeheld = sum(1 for e in en if e == PLACEHOLDER)
    ok = filled == len(cues)
    print(f"selftest: {filled}/{len(cues)} cues filled, {placeheld} placeheld, "
          f"{'PASS (no cue dropped)' if ok else 'FAIL'}")

    # R18 opt-in gate (2026-08-12) regression guard: んー/んん must render differently under
    # creator_r18 -- catches a repeat of the SFX leak this feature fixed (every creator, opted
    # in or not, used to get the explicit *low moan* rendering unconditionally).
    sfx_all_ages = _sfx_render("んー", creator_r18=False)
    sfx_r18 = _sfx_render("んー", creator_r18=True)
    sfx_ok = sfx_r18 == "*low moan*" and sfx_all_ages != "*low moan*"
    print(f"selftest: sfx r18-gate all_ages={sfx_all_ages!r} r18={sfx_r18!r} "
          f"{'PASS' if sfx_ok else 'FAIL'}")
    ok = ok and sfx_ok
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="")
    ap.add_argument("--path", default="", help="a single .ja.srt (or .zh.srt) to translate")
    ap.add_argument("--paths-file", default="", help="text file of source .srt paths, one per line (a lane bucket)")
    ap.add_argument("--creators", default="")
    ap.add_argument("--hyp-subdir", default="", help="where the source .srt files live (e.g. _aw_benchmark)")
    ap.add_argument("--source-lang", default="ja", choices=["ja", "zh"],
                    help="source language: ja (default, reads .ja.srt) or zh (reads .zh.srt, uses hunyuan-mt)")
    ap.add_argument("--model", default=_SET.get("llmModel", "qwen2.5:14b"))
    ap.add_argument("--api", default="", help="OpenAI-compatible base URL (overrides $SASAYAKI_LLM)")
    ap.add_argument("--chunk", type=int, default=8)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--temperature", type=float, default=0.3, help="LLM sampling temperature")
    ap.add_argument("--no-passthrough", action="store_true",
                    help="disable verbatim EN-cue passthrough (re-translate every cue, pre-bilingual behavior)")
    ap.add_argument("--stream", action="store_true", help="emit [translate NN%%] lines for the live dashboard")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        raise SystemExit(selftest())

    global TEMPERATURE
    TEMPERATURE = a.temperature

    zh_mode = a.source_lang == "zh"
    src_ext = ".zh.srt" if zh_mode else ".ja.srt"
    api = a.api or (ZH_API if zh_mode else None)
    eff_api = api or API
    # Preflight: fail FAST (and loudly, and with a nonzero exit) if the backend is down,
    # instead of grinding ~21s connect-timeouts per call for hours and then flooding real
    # output files with placeholders that later runs skip as "done" (2026-08-09 node-a
    # incident: the configured default pointed at a borrowed PC that had gone offline).
    try:
        _host = eff_api.rsplit("/v1", 1)[0]
        urllib.request.urlopen(_host + "/api/version", timeout=5)
    except Exception:
        try:
            urllib.request.urlopen(eff_api + "/models", timeout=5)
        except Exception as ex:
            print(f"FATAL: LLM endpoint {eff_api} unreachable ({ex!r}) — nothing translated, "
                  f"nothing written. Fix llmApi in _data/settings.json or pass --api.", flush=True)
            raise SystemExit(2)
    _LMSTUDIO_DEFAULT = "qwen/qwen3.6-35b-a3b"
    if a.model != _LMSTUDIO_DEFAULT:
        model = a.model                          # user was explicit
    elif zh_mode:
        model = ZH_MODEL
    elif ":11434" in eff_api:                    # Ollama endpoint: the LM Studio id 404s / breaks the parser
        model = "qwen2.5:32b"                     # working Ollama JA->EN model (see INTENT bug note)
    else:
        model = a.model                          # LM Studio default

    targets = []
    if a.path:
        targets = [a.path]
    elif a.paths_file:
        targets = [l.strip() for l in open(a.paths_file, encoding="utf-8") if l.strip()]
    else:
        want = [c.strip() for c in a.creators.split(",") if c.strip()]
        creators = want or [d for d in os.listdir(a.root)
                            if os.path.isdir(os.path.join(a.root, d)) and not d.startswith(("_", "."))]
        for c in creators:
            if a.hyp_subdir:
                # explicit flat benchmark-hypothesis override -- raw glob, unchanged.
                hdir = os.path.join(a.root, c, a.hyp_subdir)
                srts = sorted(p for p in glob.glob(os.path.join(hdir, f"*{src_ext}"))
                              if ".subbed." not in os.path.basename(p))
            else:
                # Production discovery: resolve each work's best available source-language sub
                # via the mirror (paths.iter_works + resolve_tier), not a bare glob of the
                # creator folder -- that glob is also non-recursive, so it only ever saw
                # top-level siblings even before the app-data-mirror cleanup moved almost
                # everything into _data\derived\<creator>\<stem>\.
                # Tier-aware skip: a work whose EN already resolves at ANY tier is done --
                # without this, works with creator-authored official.ja/en pairs (Creator12's
                # 266) would be queued for machine translation they don't need.
                cdir = os.path.join(a.root, c)
                lang = "zh" if zh_mode else "ja"
                found = set()
                for audio in _paths.iter_works(cdir):
                    src = _paths.resolve_tier(audio, lang)
                    if not src:
                        continue
                    if not a.force and _paths.resolve_tier(audio, "en"):
                        continue
                    found.add(src)
                srts = sorted(p for p in found if ".subbed." not in os.path.basename(p))
            if a.limit:
                srts = srts[:a.limit]
            targets += srts

    print(f"translating {len(targets)} file(s) [{a.source_lang}->en] with {model} @ {api or API}", flush=True)
    done = 0
    total_placeheld = 0
    for ja in targets:
        base = ja[:-len(src_ext)] if ja.endswith(src_ext) else os.path.splitext(ja)[0]
        # Route output to the mirror.
        if os.path.normcase(os.path.abspath(ja)).startswith(
                os.path.normcase(_PATHS_DERIVED) + os.sep):
            # Already in mirror: swap the lang tag in the filename.
            # ja.srt → en.srt   |   rseg.ja.srt → rseg.en.srt
            bn = os.path.basename(ja)
            if bn == "ja.srt" or bn == "zh.srt":
                en_bn = "en.srt"
            elif bn.endswith(".ja.srt") or bn.endswith(".zh.srt"):
                en_bn = bn[:-7] + ".en.srt"
            else:
                en_bn = os.path.splitext(bn)[0] + ".en.srt"
            # PROTECTED TIERS: official.* is creator-authored ground truth and claude.* is the
            # hand-reviewed tier -- both outrank everything in serving (subs_for/resolve_tier), so
            # machine output must NEVER be minted under those names. official.ja.srt is still the
            # best SOURCE to translate FROM, but the result lands in the app-writable plain tier.
            # (Without this, the 2026-08-09 overnight run wrote qwen placeholders into
            # official.en.srt, which then shadowed the clean en.srt sitting in the same folder.)
            for _prot in ("official.", "claude."):
                if en_bn.startswith(_prot):
                    en_bn = en_bn[len(_prot):]
                    break
            en = os.path.join(os.path.dirname(ja), en_bn)
        else:
            en = _sidecar_art(ja, "en.srt")
        # For a mirror-resident `ja`, there IS no legacy sibling to speak of -- `en` above is
        # already the correct, fully-resolved mirror destination. The old fallback here computed
        # this via splitext(basename(ja))[0] + ".en.srt", which for a bare mirror "ja.srt" yields
        # "ja.en.srt" -- a junk name nothing else resolves (this is where the ja.en.* / ja.srt.en.*
        # files found in the mirror during the 2026-08 cleanup came from). Setting it to None kills
        # both the junk-name generation and the false-positive "already exists" skip it caused
        # whenever a stale junk file with that exact name happened to be lying around.
        en_legacy = None if os.path.normcase(os.path.abspath(ja)).startswith(
            os.path.normcase(_PATHS_DERIVED) + os.sep) else base + ".en.srt"
        if (os.path.exists(en) or (en_legacy and os.path.exists(en_legacy))) and not a.force:
            print(f"  skip (exists): {os.path.basename(en)}", flush=True)
            continue
        os.makedirs(os.path.dirname(en), exist_ok=True)
        t0 = time.time()
        if a.stream:
            print(f"\n[1/1] {os.path.basename(os.path.dirname(os.path.dirname(ja)))} :: {os.path.basename(ja)}", flush=True)
        sys_override = _SYS_ZH if zh_mode else None
        try:
            r = translate_file(model, ja, en, a.chunk, api=api, stream=a.stream,
                               sys_prompt_override=sys_override, passthrough=not a.no_passthrough)
        except BackendDown as bd:
            # Host died mid-run: this file was aborted UNWRITTEN, and every remaining file
            # would fail the same way -- stop the whole run with a hard error instead of
            # marching on and burning hours.
            print(f"  !! {os.path.basename(ja)[:60]}: {bd}", flush=True)
            print(f"BACKEND DOWN mid-run after {done} completed file(s) — aborting.", flush=True)
            raise SystemExit(2)
        ph = f" +{r['placeheld']}ph" if r["placeheld"] else ""
        pt = f" +{r['passthrough']}en" if r.get("passthrough") else ""
        sx = f" +{r.get('sfx', 0)}sf" if r.get("sfx") else ""
        cz = ("  {" + ", ".join(f"{k}:{v}" for k, v in r["causes"].items()) + "}") if r.get("causes") else ""
        print(f"  {os.path.basename(ja)[:46]:46} -> {r['translated']}/{r['total']} EN{ph}{pt}{sx}  "
              f"[{r['first']}..{r['last']}]  ({time.time()-t0:.0f}s){cz}", flush=True)
        total_placeheld += r["placeheld"]
        done += 1
    print(f"done: {done} file(s)", flush=True)
    if total_placeheld:
        # Nonzero exit so callers (repair loops, drivers, retrigger_pipeline) can tell a clean
        # run from a degraded one -- previously every run exited 0 and "N fixed, 0 failed"
        # accounting built on that was structurally meaningless.
        print(f"exit 1: {total_placeheld} cue(s) placeheld across the run", flush=True)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
