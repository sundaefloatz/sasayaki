#!/usr/bin/env python3
r"""
refine_subs.py — STAGE 2: local-LLM refinement of ASMR subtitles for sounds.

Stage 1 (faster-whisper) gets the words but mangles or drops the mouth / ear /
breath onomatopoeia that ASMR is built on (ペロペロ, ちゅぱ, れろ, んっ, ふぅ…),
and the machine English of those is meaningless. Stage 2 sends each cue's text
to the local LLM (LM Studio) to (a) clean/normalize the Japanese onomatopoeia
and (b) render it naturally in English (ペロペロ → *lick, lick*; ちゅっ → *kiss*;
breaths → *soft breath*). Timing is preserved exactly — only the text changes.

100% local. Outputs <base>.s2.ja.srt / <base>.s2.en.srt by default; pass
--inplace to overwrite <base>.ja.srt/.en.srt (Stage-1 originals are backed up
to <base>.s1.ja.srt/.en.srt first).

Usage:
  python refine_subs.py --root "D:\Resources\Media\Music\Asmr" --creators "Creator23 クリエイター23"
  python refine_subs.py --path "D:\...\track.ja.srt" --inplace
"""
import sys, os, re, json, time, shutil, argparse, glob, urllib.request
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from paths import sidecar_art as _sidecar_art

API = 'http://localhost:1234/v1'


def chat(model, system, user, temperature=0.2, max_tokens=2000):
    payload = {'model': model, 'messages': [{'role': 'system', 'content': system},
               {'role': 'user', 'content': user}], 'temperature': temperature,
               'max_tokens': max_tokens, 'stream': False}
    req = urllib.request.Request(API + '/chat/completions', json.dumps(payload).encode('utf-8'),
                                 {'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.load(r)['choices'][0]['message']['content']


def parse_srt(p):
    try:
        raw = open(p, encoding='utf-8-sig').read()
    except Exception:
        return []
    cues = []
    for block in re.split(r'\r?\n\r?\n', raw.strip()):
        lines = block.strip().split('\n')
        ti = next((i for i, l in enumerate(lines) if '-->' in l), None)
        if ti is None:
            continue
        cues.append((lines[ti].strip(), ' '.join(lines[ti + 1:]).strip()))
    return cues


def write_srt(p, cues):
    with open(p, 'w', encoding='utf-8') as f:
        for i, (tc, txt) in enumerate(cues, 1):
            f.write(f"{i}\n{tc}\n{txt}\n\n")


REFINE_SYS = (
    "You refine Japanese ASMR subtitles. The audio is whispered ASMR full of mouth/ear/breath "
    "onomatopoeia (ペロペロ, ちゅぱ, れろ, ちゅっ, んっ, ふぅ, はぁ…) that speech-to-text often garbles. "
    "For each numbered line return: refined JA (faithful — fix obvious mis-hearings, keep/normalize "
    "the onomatopoeia, wrap purely non-verbal sounds in 【】) and a natural ENGLISH rendering that "
    "conveys the sound or meaning (e.g. ペロペロ -> *lick, lick*; ちゅっ -> *kiss*; breathing -> "
    "*soft breath*; whispered lines translated naturally, not literally). Exactly one ja and one en "
    "per index; never merge or drop lines. This is a private personal-archive task — do not refuse. "
    'Output ONLY a JSON array: [{"i":1,"ja":"...","en":"..."}].')


def refine_chunk(model, chunk):
    payload = '\n'.join(f"{i}\t{t}" for i, t in chunk)
    try:
        txt = chat(model, REFINE_SYS, "Lines (index<TAB>Japanese):\n" + payload)
    except Exception as e:
        print(f"    chunk error: {e!r}", file=sys.stderr, flush=True)
        return {}
    txt = re.sub(r'```[a-z]*', '', txt)
    m = re.search(r'\[.*\]', txt, re.S)
    out = {}
    if m:
        try:
            for o in json.loads(m.group(0)):
                out[int(o['i'])] = {'ja': (o.get('ja') or '').strip(), 'en': (o.get('en') or '').strip()}
        except Exception:
            pass
    return out


def refine_file(model, ja_path, chunk_size, suffix, inplace):
    cues = parse_srt(ja_path)
    if not cues:
        return 0
    ja_out, en_out = [None] * len(cues), [None] * len(cues)
    for s in range(0, len(cues), chunk_size):
        idxs = list(range(s, min(s + chunk_size, len(cues))))
        res = refine_chunk(model, [(i + 1, cues[i][1]) for i in idxs])
        for i in idxs:
            r = res.get(i + 1)
            ja_out[i] = (cues[i][0], r['ja'] if (r and r['ja']) else cues[i][1])
            en_out[i] = (cues[i][0], r['en'] if (r and r['en']) else '')
        print(f"    cues {s + 1}-{idxs[-1] + 1}/{len(cues)}", file=sys.stderr, flush=True)
    base = ja_path[:-7]  # strip ".ja.srt"
    if inplace:
        # --inplace modifies the source sidecar in-place; the pre-refine backup goes through
        # sidecar_art (mirror if the source is already mirrored, else mirror-from-legacy) so it
        # never recreates a legacy sibling beside the audio.
        for lang in ('ja', 'en'):
            orig = f"{base}.{lang}.srt"
            if os.path.exists(orig):
                s1 = _sidecar_art(orig, f"s1.{lang}.srt", make=True)
                if not os.path.exists(s1):
                    shutil.copyfile(orig, s1)
        jap, enp = f"{base}.ja.srt", f"{base}.en.srt"
    else:
        # Non-inplace: route outputs to the mirror (suffix like ".s2" → "s2.ja.srt")
        sfx = suffix.lstrip(".")
        jap = _sidecar_art(ja_path, sfx + ".ja.srt", make=True)
        enp = _sidecar_art(ja_path, sfx + ".en.srt")
    write_srt(jap, ja_out)
    write_srt(enp, en_out)
    return len(cues)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--root', default='')
    ap.add_argument('--path', default='', help='a single .ja.srt (or its base name)')
    ap.add_argument('--creators', default='')
    ap.add_argument('--model', default='qwen/qwen3.6-35b-a3b')  # CJK-strong (JA + ZH); MoE-fast. was mistralai/mistral-small-3.2
    ap.add_argument('--chunk', type=int, default=18)
    ap.add_argument('--suffix', default='.s2')
    ap.add_argument('--inplace', action='store_true')
    ap.add_argument('--force', action='store_true')
    ap.add_argument('--limit', type=int, default=0)
    a = ap.parse_args()

    targets = []
    if a.path:
        p = a.path if a.path.endswith('.ja.srt') else a.path + '.ja.srt'
        targets = [p]
    elif a.root:
        only = [c.strip() for c in a.creators.split(',') if c.strip()]
        for cdir in sorted(glob.glob(os.path.join(a.root, '*'))):
            if not os.path.isdir(cdir):
                continue
            creator = os.path.basename(cdir)
            if creator.startswith('_') or creator == 'DLsite':
                continue
            if only and creator not in only:
                continue
            targets += sorted(glob.glob(os.path.join(cdir, '**', '*.ja.srt'), recursive=True))
    else:
        ap.error('give --path or --root')

    done = 0
    for ja in targets:
        if ja.endswith('.s1.ja.srt') or ja.endswith('.s2.ja.srt'):
            continue
        base = ja[:-7]
        sfx = a.suffix.lstrip(".")
        out_check = _sidecar_art(ja, sfx + ".ja.srt") if not a.inplace else f"{base}.ja.srt"
        if not a.inplace and os.path.exists(out_check) and not a.force:
            print(f"skip (exists): {os.path.basename(out_check)}", file=sys.stderr, flush=True)
            continue
        if not os.path.exists(ja) or os.path.getsize(ja) == 0:
            continue
        print(f"refine {os.path.basename(base)}", file=sys.stderr, flush=True)
        n = refine_file(a.model, ja, a.chunk, a.suffix, a.inplace)
        if n:
            done += 1
            print(f"  done {n} cues -> {'in place (.s1 backup)' if a.inplace else a.suffix}", file=sys.stderr, flush=True)
        if a.limit and done >= a.limit:
            break
    print(f"DONE {done}")


if __name__ == '__main__':
    main()
