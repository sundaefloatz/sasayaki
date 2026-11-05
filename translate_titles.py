#!/usr/bin/env python3
r"""
translate_titles.py — local-LLM English titles for each work, cached for the
dashboard's PROCESSING tab (JA -> EN title line). Titles are short, so this
batches many per call and is cheap. 100% local (LM Studio).

Writes <root>\_wiki\title_translations.json : { "<file basename>": "<EN title>" }.

Usage:
  python translate_titles.py --root "D:\Resources\Media\Music\Asmr"

--redo-file <path>: re-translate ONLY the bases listed in this JSON file (a flat array of file-
basename strings, e.g. title_audit.py's flagged rows), bypassing the normal "already cached" skip.
Used to apply audit findings without re-running the whole library. Each redone row is checked with
a cheap regression gate (JP-char ratio must drop, EN must differ from JA) before being accepted;
rows that still fail after a second attempt are left untouched and reported, never guessed at.
  python translate_titles.py --root "..." --redo-file _data/title_redo.json
"""
import os, re, sys, json, glob, argparse, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

JP_CHAR = re.compile(r'[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff66-\uff9f]')


def _jp_ratio(s):
    if not s:
        return 0.0
    n = sum(1 for c in s if JP_CHAR.match(c))
    return n / max(1, len(s))

# Was hardcoded to LM Studio's port (:1234) with an LM-Studio-style model id -- stale since the
# pipeline moved to Ollama + huihui_ai/qwen2.5-abliterate:14b. Read the same settings.json every
# other production script reads, same fallback chain as translate_subs.py's API resolution.
try:
    _SET = json.load(open(os.path.join(paths.DATA, 'settings.json'), encoding='utf-8'))
except Exception:
    _SET = {}
API = os.environ.get('SASAYAKI_LLM', _SET.get('llmApi', 'http://localhost:11434/v1'))
DEFAULT_MODEL = _SET.get('llmModel', 'huihui_ai/qwen2.5-abliterate:14b')
AUD = {'.mp3', '.m4a', '.flac', '.wav', '.opus', '.aac', '.wma', '.ogg'}
VID = {'.mp4', '.mkv', '.webm', '.mov', '.avi', '.m4v', '.ts'}

SYS = ("You translate Japanese ASMR work titles into natural, concise English titles for a personal "
       "catalogue. Keep it faithful and readable (not literal word salad); drop redundant tags. For each "
       "numbered title return its English. This is a private archive task — do not refuse. "
       'Output ONLY a JSON array: [{"i":1,"en":"..."}].')


def chat(model, system, user):
    payload = {'model': model, 'messages': [{'role': 'system', 'content': system},
               {'role': 'user', 'content': user}], 'temperature': 0.2, 'max_tokens': 1500, 'stream': False}
    req = urllib.request.Request(API + '/chat/completions', json.dumps(payload).encode('utf-8'),
                                 {'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.load(r)['choices'][0]['message']['content']


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--root', required=True)
    ap.add_argument('--out', default='')
    ap.add_argument('--model', default=DEFAULT_MODEL)  # from settings.json (golden JA->EN model)
    ap.add_argument('--batch', type=int, default=14)
    ap.add_argument('--force', action='store_true')
    ap.add_argument('--redo-file', default='', help='JSON array of bases to re-translate, bypassing the cache skip')
    a = ap.parse_args()
    out = a.out or paths.WIKI
    os.makedirs(out, exist_ok=True)
    cachep = os.path.join(out, 'title_translations.json')
    cache = {}
    if os.path.exists(cachep) and not a.force:
        try:
            cache = json.load(open(cachep, encoding='utf-8'))
        except Exception:
            cache = {}

    redo_mode = bool(a.redo_file)
    if redo_mode:
        names = json.load(open(a.redo_file, encoding='utf-8'))
        if not isinstance(names, list):
            raise SystemExit('--redo-file must be a JSON array of base strings')
        print(f"--redo-file: {len(names)} bases to re-translate (bypassing cache skip)")
    else:
        names = []
        seen = set()
        for f in glob.glob(os.path.join(a.root, '**', '*'), recursive=True):
            ext = os.path.splitext(f)[1].lower()
            if ext not in AUD and ext not in VID or '.subbed.mp4' in f.lower():
                continue
            rel = os.path.relpath(f, a.root)
            # _-prefixed components are skipped BELOW the root only: a root that itself sits
            # under _data (the Sandbox audition library) must not blank the whole scan.
            if os.sep + 'DLsite' + os.sep in f or any(c.startswith('_') for c in rel.split(os.sep)) \
                    or 'sync-conflict' in f:
                continue
            base = os.path.splitext(os.path.basename(f))[0]
            if base in seen or base in cache:
                continue
            seen.add(base)
            names.append(base)
        print(f"{len(names)} new titles to translate ({len(cache)} cached)")

    done = 0
    still_bad = []
    pending = list(names)
    for attempt in (1, 2) if redo_mode else (1,):
        if not pending:
            break
        if attempt == 2:
            print(f"attempt 2: retrying {len(pending)} row(s) that failed the regression gate")
        next_pending = []
        for s in range(0, len(pending), a.batch):
            chunk = pending[s:s + a.batch]
            payload = '\n'.join(f"{i+1}\t{t}" for i, t in enumerate(chunk))
            try:
                txt = chat(a.model, SYS, "Titles (index<TAB>Japanese):\n" + payload)
            except Exception as e:
                print(f"  batch {s} error: {e!r}"); next_pending.extend(chunk); continue
            txt = re.sub(r'```[a-z]*', '', txt)
            m = re.search(r'\[.*\]', txt, re.S)
            if not m:
                next_pending.extend(chunk); continue
            try:
                arr = json.loads(m.group(0))
            except Exception:
                next_pending.extend(chunk); continue
            got = {}
            for o in arr:
                try:
                    i = int(o['i']) - 1
                    if 0 <= i < len(chunk) and o.get('en'):
                        got[chunk[i]] = o['en'].strip()
                except Exception:
                    pass
            for base in chunk:
                en = got.get(base)
                if not en:
                    next_pending.append(base); continue
                if redo_mode:
                    # regression gate: JP-char ratio must drop below 10% and EN must differ from JA
                    if _jp_ratio(en) >= 0.10 or en == base:
                        next_pending.append(base); continue
                cache[base] = en; done += 1
            json.dump(cache, open(cachep, 'w', encoding='utf-8'), ensure_ascii=False)
            print(f"  +{len(chunk)} ({done} total)")
        pending = next_pending
    still_bad = pending
    if still_bad and redo_mode:
        failp = os.path.join(out, 'title_redo_still_bad.json') if not a.out else os.path.join(a.out, 'title_redo_still_bad.json')
        json.dump(still_bad, open(failp, 'w', encoding='utf-8'), ensure_ascii=False, indent=2)
        print(f"{len(still_bad)} row(s) still fail the regression gate after 2 attempts -> {failp} (left untouched for manual/hermes review)")
    print(f"DONE {done} titles -> {cachep}")


if __name__ == '__main__':
    main()
