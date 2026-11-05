#!/usr/bin/env python3
r"""
context_pack.py -- the researcher's brief for one work, written BEFORE transcription/translation.

A human transcriber reads the creator's profile and the work's title before pressing play: they
already know the persona names, how the listener is addressed, the recurring triggers and the
register. This gives the pipeline the same head start. Per work it writes

    <mirror>/<creator>/<stem>/context.json          (paths.art(audio, 'context.json'))

  hotwords   JA keywords the model should expect to HEAR (persona / series / trigger terms). Fed to
             faster-whisper's `hotwords`, which rides every 30 s decode window -- kept short.
  scenario   EN brief: setting, who speaks, what happens, tone           (translator context)
  speakers   [{name, role, addresses_listener_as}]                        (translator context)
  register   politeness level / dialect / mood                           (translator context)
  glossary   [{ja, en}] names + terms that must stay consistent          (translator context)
  source     what it was built from: profile size, sidecars, model -- metadata only

Inputs are all local: _wiki/<creator>/_profile.md + _glossary.txt (if any), the title (+ the cached
EN title from title_translations.json), sibling .description / .info.json / .source.json sidecars,
and for DLsite the product path. The local LLM (same endpoint + model as translate_titles.py) turns
those into the brief. With no LLM reachable, or --no-llm, a deterministic title-only brief is
written so the transcriber still gets the title hint.

PRIVACY: the profile goes to the LOCAL model only. This script prints counts and sizes, never the
brief itself. It never writes into the media library -- only into the derived mirror.

  python context_pack.py --root "D:\...\Asmr" --pending            # works lacking ja OR en subs
  python context_pack.py --root "..." --creators "A,B" --pending
  python context_pack.py --root "..." --paths-file list.txt         # explicit media paths
  python context_pack.py --root "..." --pending --dry-run           # list targets only
"""
import os, re, sys, json, glob, time, argparse, urllib.request, hashlib, base64
from importlib import import_module
from uuid import uuid4

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
class _LazyPaths:
    def __getattr__(self, name):
        return getattr(import_module('paths'), name)


paths = _LazyPaths()  # Importing this utility never probes a runtime data directory.
API = MODEL = None    # Optional caller overrides; settings are read only when needed.


def runtime_settings():
    if API and MODEL:
        return API, MODEL
    try:
        with open(os.path.join(paths.DATA, 'settings.json'), encoding='utf-8') as stream:
            settings = json.load(stream)
        if not isinstance(settings, dict):
            settings = {}
    except Exception:
        settings = {}
    return (API or os.environ.get('SASAYAKI_LLM') or settings.get('llmApi', 'http://localhost:11434/v1'),
            MODEL or settings.get('llmModel', 'huihui_ai/qwen2.5-abliterate:14b'))

AUD = ('.m4a', '.mp3', '.wav', '.flac', '.opus', '.ogg', '.aac', '.wma')
VID = ('.mp4', '.mkv', '.webm', '.mov', '.m4v')
HOTWORDS_MAX = 110          # chars; ~80 tokens, well under the decoder's prompt half-window
_JP = re.compile(r'[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff66-\uff9f]')

# ---------------------------------------------------------------- title hint (deterministic)
_DATE_PFX = re.compile(r'^(\d{4}-\d{2}-\d{2}|\d{2}\.\d{2}\.\d{2}|\d{8})[\s_\-]*')
_TRAIL_TAGS = re.compile(r'(\s*\[(?:TM|BILI|YT|TW|FC|VOD|KU100)\]|\.f\d{3,6}|_\d{3,5}|_part\d+|\s*\(part \d+\))+$', re.I)


def title_hint(basename, limit=60):
    """The title as a human would say it: drop the date prefix, source tags, download ids."""
    t = _DATE_PFX.sub('', basename)
    t = _TRAIL_TAGS.sub('', t)
    t = re.sub(r'[\s_]+', ' ', t).strip(' -_')
    return t[:limit]


def creator_short(creator):
    """The Japanese half of 'Romaji - 日本語' folder names (what the creator calls herself)."""
    parts = re.split(r'\s+-\s+', creator, maxsplit=1)
    jp = parts[1] if len(parts) > 1 else creator
    jp = re.sub(r'[⚜💎♡♥🕯🤍🐏🐺🌱🍬🍨🎃🐾💘💕✨]', '', jp)
    jp = re.sub(r'\s*(Ch#|Ch\.|ASMR|Channel|【.*?】|\(.*?\)|\[.*?\])\s*', ' ', jp)
    return jp.strip()[:20]


def _dedupe_words(words):
    seen, out = set(), []
    for w in words:
        w = w.strip()
        if w and w not in seen:
            seen.add(w); out.append(w)
    return out


def hotwords_for(audio, ctx=None):
    """Combined hint for faster-whisper: title + creator short name + the brief's own hotwords."""
    if ctx is None:
        ctx = load_context(audio)
    words = [title_hint(paths.stem_of(audio)), creator_short(paths.creator_of(audio))]
    if ctx and ctx.get('hotwords'):
        words += str(ctx['hotwords']).replace('、', ' ').replace(',', ' ').split()
    text = ' '.join(_dedupe_words(words))
    return text[:HOTWORDS_MAX].strip() or None


# ---------------------------------------------------------------- read side
def context_path(audio):
    return paths.art(audio, 'context.json')


def load_context(audio):
    p = context_path(audio)
    try:
        return json.load(open(p, encoding='utf-8')) if os.path.exists(p) else None
    except Exception:
        return None


def load_context_for_sub(sub_path):
    """context.json for a subtitle path: beside a mirror-resident ja.srt, else via the sidecar rule."""
    cand = os.path.join(os.path.dirname(sub_path), 'context.json')
    if not os.path.exists(cand):
        try:
            cand = paths.sidecar_art(sub_path, 'context.json')
        except Exception:
            return None
    try:
        return json.load(open(cand, encoding='utf-8')) if os.path.exists(cand) else None
    except Exception:
        return None


def context_prompt_block(ctx, limit=1100):
    """Text appended to the translator's system prompt. Bounded; empty string when no brief."""
    if not ctx:
        return ''
    lines = ["Work context from the local researcher (keep names, roles and register consistent with it):"]
    if ctx.get('title_ja'):
        lines.append(f"Title: {ctx['title_ja']}" + (f"  (EN: {ctx['title_en']})" if ctx.get('title_en') else ''))
    if ctx.get('scenario'):
        lines.append(f"Scenario: {str(ctx['scenario'])[:420]}")
    sp = [s for s in (ctx.get('speakers') or []) if isinstance(s, dict) and s.get('name')]
    if sp:
        lines.append("Speakers: " + "; ".join(
            f"{s.get('name')} ({s.get('role', '')}" + (f", calls the listener {s['addresses_listener_as']}" if s.get('addresses_listener_as') else '') + ")"
            for s in sp[:5]))
    if ctx.get('register'):
        lines.append(f"Register: {str(ctx['register'])[:140]}")
    gl = [g for g in (ctx.get('glossary') or []) if isinstance(g, dict) and g.get('ja') and g.get('en')]
    if gl:
        lines.append("Fixed renderings: " + "; ".join(f"{g['ja']} = {g['en']}" for g in gl[:12]))
    out = "\n".join(lines)
    return out[:limit]


# ---------------------------------------------------------------- write side
SYS = (
    "You are the research assistant of a Japanese ASMR subtitle team. Before a transcriber and a "
    "translator start on ONE work, you write them a short brief from the creator's profile and the "
    "work's title/metadata. Be factual: use only what the material supports; leave a field empty "
    "when unknown. This is a private archive task; adult content is in scope -- describe it plainly, "
    "never refuse.\n"
    "Output ONLY a JSON object with exactly these keys:\n"
    '{"hotwords": "", "scenario": "", "speakers": [{"name": "", "role": "", "addresses_listener_as": ""}], '
    '"register": "", "glossary": [{"ja": "", "en": ""}]}\n'
    "hotwords: Japanese, max 80 characters, space-separated words the speaker is likely to SAY in this "
    "work: her persona/character names, her own name or nickname, what she calls the listener, series "
    "names, and the trigger words in the title (耳かき, 囁き, マウスサウンド, 耳舐め ...). Words only, no sentences.\n"
    "scenario: English, max 400 characters: setting, who speaks, what happens, tone.\n"
    "register: English, max 120 characters: politeness level, dialect, mood (e.g. teasing gal, formal maid).\n"
    "glossary: up to 12 {ja, en} pairs for names/terms that must be rendered the same way every time "
    "(persona names, listener address, catchphrases, sound words)."
)


class BriefError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                      allow_nan=False).encode('utf-8')


def _sha(value):
    return hashlib.sha256(value if isinstance(value, bytes) else value.encode('utf-8')).hexdigest()


def _local_api(endpoint):
    # Preserve the existing localhost default without permitting arbitrary DNS names.
    from urllib.parse import urlsplit, urlunsplit
    from generate_translation_candidate import local_endpoint
    value = urlsplit(endpoint)
    if value.hostname == 'localhost' and value.username is None and value.password is None:
        value = value._replace(netloc='127.0.0.1' + (':' + str(value.port) if value.port else ''))
        endpoint = urlunsplit(value)
    return local_endpoint(endpoint)


def _chat(system, user, timeout=240, *, endpoint=None, model=None, capture=False,
          api_key_env=None, client_factory=None):
    from generate_translation_candidate import LocalClient, strict_json
    if endpoint is None or model is None:
        configured_api, configured_model = runtime_settings()
        endpoint, model = endpoint or configured_api, model or configured_model
    if (not isinstance(model, str) or not model.strip() or len(model) > 256
            or any(ord(c) < 32 for c in model)):
        raise BriefError('MODEL_ID_INVALID')
    endpoint = _local_api(endpoint)
    messages = [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}]
    payload = {'model': model, 'messages': messages,
               'temperature': 0.2, 'max_tokens': 900, 'stream': False}
    factory = client_factory or LocalClient
    reply = factory(endpoint, api_key_env=api_key_env, timeout=timeout).request(_encoded(payload))
    raw = reply.get('raw')
    if (not isinstance(raw, bytes) or len(raw) > 1024 * 1024
            or reply.get('complete') is not True or reply.get('http_status') != 200
            or reply.get('transport_code')):
        raise BriefError('LOCAL_COMPLETION_FAILED')
    result = strict_json(raw)
    if not isinstance(result, dict) or not isinstance(result.get('choices'), list) or len(result['choices']) != 1:
        raise BriefError('COMPLETION_SCHEMA_INVALID')
    choice = result['choices'][0]
    if not isinstance(choice, dict) or choice.get('finish_reason') != 'stop':
        raise BriefError('COMPLETION_UNFINISHED')
    message = choice.get('message')
    if not isinstance(message, dict) or message.get('refusal') or message.get('tool_calls'):
        raise BriefError('COMPLETION_SCHEMA_INVALID')
    content = message.get('content')
    if not isinstance(content, str) or not content.strip():
        raise BriefError('COMPLETION_EMPTY')
    resolved = result.get('model')
    if capture and resolved != model:
        raise BriefError('COMPLETION_MODEL_MISMATCH')
    if not capture:
        return content
    return {'content': content, 'raw': raw, 'requested_model': model, 'resolved_model': resolved,
            'prompt_sha256': _sha(_encoded(messages)), 'temperature': 0.2, 'max_tokens': 900}


def llm_up():
    from generate_translation_candidate import NoRedirect
    try:
        endpoint, _ = runtime_settings()
        endpoint = _local_api(endpoint)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(endpoint + '/models', timeout=5) as response:
            return response.status == 200
    except Exception:
        return False


def _read(p, limit):
    try:
        with open(p, encoding='utf-8', errors='replace') as stream:
            return stream.read(limit)
    except Exception:
        return ''


def _creator_material(creator):
    wdir = os.path.join(paths.WIKI, creator)
    profile = _read(os.path.join(wdir, '_profile.md'), 6000)
    glossary = ''
    for gp in (os.path.join(wdir, '_glossary.txt'), paths.creator_file(creator, '_glossary.txt')):
        if os.path.exists(gp):
            glossary = "\n".join(l.strip() for l in _read(gp, 4000).splitlines()
                                 if l.strip() and not l.startswith('#'))[:2000]
            break
    return profile, glossary


def _work_sidecars(audio):
    d, stem = os.path.dirname(audio), paths.stem_of(audio)
    found, text = [], []
    for ext in ('.description', '.info.json', '.source.json'):
        for p in glob.glob(os.path.join(d, glob.escape(stem) + '*' + ext)):
            found.append(ext)
            raw = _read(p, 4000)
            if ext == '.info.json':
                try:
                    j = json.loads(raw)
                    raw = "\n".join(f"{k}: {j[k]}" for k in ('title', 'uploader', 'description', 'tags', 'categories') if j.get(k))
                except Exception:
                    pass
            text.append(f"[{ext}]\n{raw[:1500]}")
            break
    return found, "\n".join(text)[:3000]


def _titles_cache():
    try:
        return json.load(open(os.path.join(paths.WIKI, 'title_translations.json'), encoding='utf-8'))
    except Exception:
        return {}


def _is_r18(creator_dir):
    try:
        import translate_subs as _ts
        return bool(_ts.is_r18(creator_dir))
    except Exception:
        return False


def _clamp(s, n):
    return str(s or '').strip()[:n]


def _sanitize(obj, title_ja):
    """Coerce the model's JSON into the fixed schema with bounded lengths."""
    out = {'hotwords': '', 'scenario': '', 'speakers': [], 'register': '', 'glossary': []}
    if not isinstance(obj, dict):
        return out
    hw = _clamp(obj.get('hotwords'), 160).replace('\n', ' ')
    hw = ' '.join(w for w in re.split(r'[\s,、/]+', hw) if w)[:80]
    if not _JP.search(hw):
        hw = ''                                   # a non-Japanese hint would only mislead the decoder
    out['hotwords'] = hw
    out['scenario'] = _clamp(obj.get('scenario'), 420)
    out['register'] = _clamp(obj.get('register'), 140)
    for s in (obj.get('speakers') or [])[:6]:
        if isinstance(s, dict) and _clamp(s.get('name'), 40):
            out['speakers'].append({'name': _clamp(s.get('name'), 40), 'role': _clamp(s.get('role'), 80),
                                    'addresses_listener_as': _clamp(s.get('addresses_listener_as'), 40)})
    for g in (obj.get('glossary') or [])[:12]:
        if isinstance(g, dict) and _clamp(g.get('ja'), 40) and _clamp(g.get('en'), 60):
            out['glossary'].append({'ja': _clamp(g['ja'], 40), 'en': _clamp(g['en'], 60)})
    return out


def _parse_brief(text, title_ja):
    from generate_translation_candidate import strict_json
    text = text.strip()
    if text.startswith('```'):
        match = re.fullmatch(r'```(?:json)?\s*\n?(.*?)\n?```', text, re.S)
        if not match:
            raise BriefError('BRIEF_JSON_INVALID')
        text = match[1].strip()
    obj = strict_json(text)
    if not isinstance(obj, dict) or set(obj) != {'hotwords', 'scenario', 'speakers', 'register', 'glossary'}:
        raise BriefError('BRIEF_SCHEMA_INVALID')
    if any(not isinstance(obj[key], str) for key in ('hotwords', 'scenario', 'register')):
        raise BriefError('BRIEF_SCHEMA_INVALID')
    for key, fields in (('speakers', {'name', 'role', 'addresses_listener_as'}), ('glossary', {'ja', 'en'})):
        if not isinstance(obj[key], list) or len(obj[key]) > 100:
            raise BriefError('BRIEF_SCHEMA_INVALID')
        for entry in obj[key]:
            if (not isinstance(entry, dict) or set(entry) != fields
                    or any(not isinstance(value, str) for value in entry.values())):
                raise BriefError('BRIEF_SCHEMA_INVALID')
    normalized = _sanitize(obj, title_ja)
    if not any(normalized.values()):
        raise BriefError('BRIEF_EMPTY')
    return normalized


def _brief_text(brief):
    lines = ['Preprocessing brief — source metadata only',
             'This output was generated from titles, profiles and sidecars; the model did not hear the audio.']
    for heading, key in (('Scenario', 'scenario'), ('Register', 'register'), ('ASR hints', 'hotwords')):
        if brief[key]:
            lines.extend(['', heading, brief[key]])
    if brief['speakers']:
        lines.extend(['', 'Speakers'])
        for speaker in brief['speakers']:
            parts = [speaker['name']]
            if speaker['role']:
                parts.append(speaker['role'])
            if speaker['addresses_listener_as']:
                parts.append('Listener address: ' + speaker['addresses_listener_as'])
            lines.append(' · '.join(parts))
    if brief['glossary']:
        lines.extend(['', 'Terms'])
        lines.extend(entry['ja'] + ' → ' + entry['en'] for entry in brief['glossary'])
    return '\n'.join(lines)


def build_brief(audio, use_llm=True, product_cache=None, *, candidate_outbox=None,
                catalog_root=None, endpoint=None, model=None, endpoint_id='context-local',
                runtime='unknown', model_revision='unknown', api_key_env=None,
                client_factory=None):
    """Return (context dict, info dict). The context is what gets written to context.json."""
    wid = None
    if candidate_outbox:
        from ai_candidate_receipts import catalog_work_id, checked_path, endpoint_label
        if not catalog_root:
            raise BriefError('CATALOG_ROOT_REQUIRED')
        # Refuse invalid/private inputs before reading profile, sidecars or title cache.
        wid = catalog_work_id(audio, catalog_root)
        checked_path(candidate_outbox, missing=True)
        endpoint_label(endpoint_id)
    creator = wid.split('/')[0] if wid else paths.creator_of(audio)
    stem = paths.stem_of(audio)
    is_dlsite = creator == 'DLsite'
    title_ja = title_hint(stem, 120)
    title_en = _titles_cache().get(stem, '')
    profile, glossary = ('', '') if is_dlsite else _creator_material(creator)
    sidecars, sidecar_text = _work_sidecars(audio)
    source_root = catalog_root if candidate_outbox else paths.ROOT
    product = os.path.relpath(os.path.dirname(audio), source_root) if is_dlsite else ''
    creator_dir = os.path.join(source_root, creator)
    r18 = _is_r18(creator_dir)

    ctx = {'title_ja': title_ja, 'title_en': title_en, 'hotwords': '', 'scenario': '', 'speakers': [],
           'register': '', 'glossary': [],
           'source': {'creator': creator, 'stem': stem, 'profile_chars': len(profile),
                      'glossary_chars': len(glossary), 'sidecars': sidecars, 'model': None,
                      'built': time.strftime('%Y-%m-%d %H:%M:%S')}}
    info = {'llm': False, 'cached': False, 'candidate_status': 'not_recorded',
            'candidate_reason': 'title_only' if not use_llm else 'disabled'}
    if not use_llm:
        return ctx, info

    # DLsite: one brief per product folder, shared by all of its tracks (track names alone say
    # nothing; the product title + circle carries the scenario).
    cache_key = os.path.dirname(audio) if is_dlsite else None
    if cache_key and product_cache is not None and cache_key in product_cache:
        c = product_cache[cache_key]
        ctx.update({k: c[k] for k in ('hotwords', 'scenario', 'speakers', 'register', 'glossary')})
        ctx['source']['model'] = c['source']['model']; info['cached'] = True
        info['candidate_reason'] = 'cached_cross_track_brief'
        return ctx, info

    user = [f"Creator folder: {creator}"]
    if is_dlsite:
        user.append(f"DLsite product path: {product}")
        user.append(f"Track file name: {stem}")
    else:
        user.append(f"Creator profile (local research):\n{profile or '(no profile yet)'}")
        if glossary:
            user.append(f"Creator glossary:\n{glossary}")
        user.append(f"Work title (JA): {title_ja}")
        user.append(f"Work title (EN, cached): {title_en or '-'}")
    if sidecar_text:
        user.append(f"Work metadata sidecars:\n{sidecar_text}")
    user.append(f"R18 creator: {'yes' if r18 else 'no'}")
    user_text = "\n\n".join(user)
    try:
        if endpoint is None or model is None:
            configured_api, configured_model = runtime_settings()
            endpoint, model = endpoint or configured_api, model or configured_model
        response = _chat(SYS, user_text, endpoint=endpoint, model=model, capture=bool(candidate_outbox),
                         api_key_env=api_key_env, client_factory=client_factory)
        completion = response if candidate_outbox else {'content': response, 'resolved_model': model}
        brief = _parse_brief(completion['content'], title_ja)
        if candidate_outbox:
            from ai_evidence_receipts import spool_evidence_candidate
            metadata = {'creator': creator, 'title_ja': title_ja, 'title_en': title_en,
                        'product': product, 'r18': r18}
            inputs = [{'kind': 'metadata', 'sha256': _sha(_encoded(metadata))},
                      {'kind': 'text', 'sha256': _sha(user_text)}]
            if profile:
                inputs.append({'kind': 'research', 'sha256': _sha(profile)})
            if glossary:
                inputs.append({'kind': 'text', 'sha256': _sha(glossary)})
            if sidecar_text:
                inputs.append({'kind': 'metadata', 'sha256': _sha(sidecar_text)})
            payload = {
                'run_id': uuid4().hex, 'work_id': wid, 'role': 'research',
                'engine': {'model_id': completion['resolved_model'], 'runtime': runtime,
                           'revision': model_revision, 'endpoint_id': endpoint_id},
                'parameters': {'operation': 'preprocessing_brief',
                               'input_scope': 'title_profile_sidecar_metadata',
                               'requested_model': completion['requested_model'],
                               'resolved_model': completion['resolved_model'],
                               'model_binding': 'same_completion_exact_match',
                               'runtime_claim_source': 'caller_configured_or_unknown',
                               'temperature': completion['temperature'],
                               'max_tokens': completion['max_tokens'],
                               'response_format': 'openai_chat_completion',
                               'completion_sha256': _sha(completion['raw']),
                               'adapter': 'context_pack', 'adapter_version': 1},
                'prompt_sha256': completion['prompt_sha256'], 'inputs': inputs,
                'evidence_kind': 'text_derived', 'language': 'en', 'status': 'completed',
                'output': {'cues': [], 'text': _brief_text(brief)}}
            spool_evidence_candidate(payload, outbox=candidate_outbox,
                raw_output={'http_response_base64': base64.b64encode(completion['raw']).decode('ascii'),
                            'normalized_brief': brief})
            info.update(candidate_status='recorded', candidate_reason='fresh_completion')
        ctx.update(brief)
        ctx['source']['model'] = completion['resolved_model']
        info['llm'] = True
    except Exception as e:  # keep the deterministic brief; report the reason (no content)
        # Foreign exception messages/codes may contain response or filesystem data.
        info['error'] = e.code if isinstance(e, BriefError) else type(e).__name__
        if candidate_outbox:
            info.update(candidate_status='failed', candidate_reason='fresh_completion_failed')
    if cache_key and product_cache is not None and info['llm']:
        product_cache[cache_key] = ctx
    return ctx, info


def _atomic_json(path, obj):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(directory, '.context-' + uuid4().hex + '.tmp')
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(obj, stream, ensure_ascii=False, indent=1)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


# ---------------------------------------------------------------- target discovery
def _walk_media(root, creators=None):
    """Every media file under the library, community creators + DLsite, mirroring
    transcribe_dir.pending()'s pruning (no _-prefixed / dot dirs, no .subbed. renders)."""
    for dp, dns, fs in os.walk(root):
        dns[:] = [d for d in dns if not d.startswith(('.', '_'))]
        for f in sorted(fs):
            if os.path.splitext(f)[1].lower() in AUD + VID and '.subbed.' not in f and 'sync-conflict' not in f:
                full = os.path.join(dp, f)
                if creators and paths.creator_of(full) not in creators:
                    continue
                yield full


def pending_targets(root, creators=None):
    """Works that still need transcription (no ja at any tier) or translation (ja but no en)."""
    out = []
    for f in _walk_media(root, creators):
        try:
            ja = paths.resolve_tier(f, 'ja'); en = paths.resolve_tier(f, 'en')
        except Exception:
            ja = en = None
        if not ja or not en:
            out.append(f)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--root', default=paths.ROOT)
    ap.add_argument('--creators', default='', help='comma-separated creator folder names (default: all)')
    ap.add_argument('--pending', action='store_true', help='works lacking ja OR en subtitles')
    ap.add_argument('--paths-file', default='', help='text file: one media path per line')
    ap.add_argument('--force', action='store_true', help='rebuild briefs that already exist')
    ap.add_argument('--no-llm', action='store_true', help='deterministic title-only briefs')
    ap.add_argument('--limit', type=int, default=0)
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--candidate-outbox', help='Save fresh model briefs as separate local research candidates')
    ap.add_argument('--candidate-only', action='store_true', help='Do not write normal context.json briefs')
    ap.add_argument('--candidate-endpoint', help='Explicit local OpenAI-compatible /v1 endpoint')
    ap.add_argument('--candidate-model', help='Exact model ID expected in the same completion response')
    ap.add_argument('--candidate-endpoint-id', default='context-local', help='Short nonsecret endpoint label')
    ap.add_argument('--candidate-runtime', default='unknown')
    ap.add_argument('--candidate-model-revision', default='unknown')
    ap.add_argument('--candidate-api-key-env', help='Environment variable containing the local endpoint key')
    a = ap.parse_args(argv)
    if a.candidate_only and not a.candidate_outbox:
        ap.error('--candidate-only requires --candidate-outbox')
    if a.candidate_outbox and not a.candidate_only:
        root = os.path.normcase(os.path.realpath(os.path.abspath(a.root)))
        configured_root = os.path.normcase(os.path.realpath(os.path.abspath(paths.ROOT)))
        if root != configured_root:
            ap.error('Candidate capture with canonical writes requires --root to match SASAYAKI_ROOT; use --candidate-only for a separate root')

    creators = {c.strip() for c in a.creators.split(',') if c.strip()} or None
    if a.paths_file:
        with open(a.paths_file, encoding='utf-8') as paths_stream:
            targets = [line.strip() for line in paths_stream if line.strip()]
    elif a.pending:
        targets = pending_targets(a.root, creators)
    else:
        targets = list(_walk_media(a.root, creators))
    if a.limit:
        targets = targets[:a.limit]

    use_llm = not a.no_llm
    if use_llm and not a.dry_run and not a.candidate_outbox and not llm_up():
        print("WARN: local LLM unavailable; using title-only briefs", flush=True)
        use_llm = False
    print(f"targets={len(targets)} llm={'on' if use_llm else 'off'}", flush=True)

    done = skipped = failed = recorded = not_recorded = 0
    hard_failure = False
    product_cache = {}
    for i, f in enumerate(targets, 1):
        cp = context_path(f)
        if not a.candidate_only and os.path.exists(cp) and not a.force:
            skipped += 1
            continue
        if a.dry_run:
            print(f"item={i} status=dry_run", flush=True)
            continue
        t0 = time.time()
        try:
            ctx, info = build_brief(f, use_llm=use_llm, product_cache=product_cache,
                                   candidate_outbox=a.candidate_outbox, catalog_root=a.root,
                                   endpoint=a.candidate_endpoint, model=a.candidate_model,
                                   endpoint_id=a.candidate_endpoint_id, runtime=a.candidate_runtime,
                                   model_revision=a.candidate_model_revision, api_key_env=a.candidate_api_key_env)
        except Exception:
            failed += 1
            hard_failure = True
            print(f'item={i} status=failed candidate=failed reason=input_or_configuration_invalid', flush=True)
            continue
        if use_llm and not info.get('llm') and not info.get('cached'):
            failed += 1
        if a.candidate_outbox:
            recorded += info['candidate_status'] == 'recorded'
            not_recorded += info['candidate_status'] == 'not_recorded'
        if not a.candidate_only and (not a.candidate_outbox or info['candidate_status'] != 'failed'):
            try:
                _atomic_json(cp, ctx)
            except Exception:
                failed += 1
                hard_failure = True
                print(f'item={i} status=failed candidate={info["candidate_status"]} reason=canonical_write_failed', flush=True)
                continue
            done += 1
        print(f"item={i} status={'llm' if info.get('llm') else ('cached' if info.get('cached') else 'title_only')} "
              f"candidate={info['candidate_status']} reason={info['candidate_reason']} "
              f"error={info.get('error', 'none')} seconds={time.time() - t0:.0f}", flush=True)
    print(f"written={done} skipped={skipped} failed={failed} candidates={recorded} not_recorded={not_recorded}", flush=True)
    return 1 if hard_failure or (a.candidate_outbox and failed) else 0


if __name__ == '__main__':
    raise SystemExit(main())
