#!/usr/bin/env python3
"""
ja_learning.py -- turn a Japanese .ja.srt into a study subtitle track.

Each cue becomes up to four stacked lines (configurable order via cfg['lines']):
  japanese  -> original text
  furigana  -> kanji annotated with kana reading, e.g. 私(わたし)の耳(みみ)
  romaji    -> Hepburn romanization
  english   -> the time-overlapping cue from the sibling .en.srt

Reads a JSON config:
  { "lines": ["furigana","romaji","english"],
    "items": [ { "ja": "...ja.srt", "en": "...en.srt"|null, "out": "...learn.srt" } ] }
Writes <out> (.srt) and a sibling .vtt. Prints "DONE" on success.
"""
import sys, os, re, json
import pykakasi

KKS = pykakasi.kakasi()


def has_kanji(s):
    return any(('一' <= c <= '鿿') or c == '々' for c in s)  # CJK ideographs + 々


def to_furigana(text):
    out = []
    for d in KKS.convert(text):
        o, h = d['orig'], d['hira']
        out.append(f"{o}({h})" if (has_kanji(o) and h and h != o) else o)
    return ''.join(out)


def to_romaji(text):
    return ' '.join(d['hepburn'] for d in KKS.convert(text) if d['hepburn'].strip()).strip()


def _tosec(h, m, s, ms):
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000


def parse_srt(path):
    cues = []
    if not path or not os.path.exists(path):
        return cues
    raw = open(path, encoding='utf-8-sig').read().strip()
    for b in re.split(r'\r?\n\r?\n', raw):
        lines = [x for x in b.strip().split('\n')]
        ti = next((i for i, ln in enumerate(lines) if '-->' in ln), None)
        if ti is None:
            continue
        m = re.match(r'(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)', lines[ti])
        if not m:
            continue
        g = m.groups()
        cues.append({'start': _tosec(*g[0:4]), 'end': _tosec(*g[4:8]),
                     'text': ' '.join(lines[ti + 1:]).strip()})
    return cues


def fmt(t, sep=','):
    ms = int(round(t * 1000)); h, ms = divmod(ms, 3600000); m, ms = divmod(ms, 60000); s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def english_for(cue, en_cues):
    best, best_ov = None, 0.0
    for e in en_cues:
        ov = min(cue['end'], e['end']) - max(cue['start'], e['start'])
        if ov > best_ov:
            best, best_ov = e, ov
    return best['text'] if best else ''


def build_lines(cue, en_cues, order):
    block = []
    for opt in order:
        if opt == 'japanese':
            block.append(cue['text'])
        elif opt == 'furigana':
            block.append(to_furigana(cue['text']))
        elif opt == 'romaji':
            block.append(to_romaji(cue['text']))
        elif opt == 'english':
            e = english_for(cue, en_cues)
            if e:
                block.append(e)
    return [b for b in block if b.strip()]


def main():
    cfg = json.load(open(sys.argv[1], encoding='utf-8'))
    order = cfg.get('lines', ['furigana', 'romaji', 'english'])
    for item in cfg['items']:
        ja = parse_srt(item['ja'])
        en = parse_srt(item.get('en')) if 'english' in order else []
        out_srt = item['out']
        # no .vtt twin (2026-07-03 derived-layer): generated on demand from srt if ever needed
        with open(out_srt, 'w', encoding='utf-8') as fs:
            n = 0
            for c in ja:
                block = build_lines(c, en, order)
                if not block:
                    continue
                n += 1
                txt = '\n'.join(block)
                fs.write(f"{n}\n{fmt(c['start'])} --> {fmt(c['end'])}\n{txt}\n\n")
        print(f"    wrote {os.path.basename(out_srt)} ({n} cues)", file=sys.stderr, flush=True)
    print("DONE")


if __name__ == '__main__':
    main()
