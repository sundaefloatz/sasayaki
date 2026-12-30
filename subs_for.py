#!/usr/bin/env python3
r"""
subs_for.py -- resolve a library work id to its subtitle track and emit synced bilingual cues as JSON,
for the dashboard's subtitle player. Resolves via paths.find_sub (mirror-first, 2026-07-03
derived-layer migration -- subs now live in _data/derived/, not as library siblings). For non-DLsite
works, preference is claude.* (hand-authored Claude passes) > rseg.* (machine resegmentation) >
plain ja/en. DLsite official subs are READ ONLY / ground truth here (no claude/rseg override).

  python subs_for.py --id "Some Creator\2024-07-14 example work.m4a" --json
"""
import os, re, sys, json, argparse, unicodedata

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

ROOT = paths.ROOT
_TS = re.compile(r"(\d\d):(\d\d):(\d\d)[,.](\d\d\d)\s*-->\s*(\d\d):(\d\d):(\d\d)[,.](\d\d\d)")
MAX_CUE_S = 20  # guards against giant ASR cues (one held its line for 39 minutes)


def secs(h, m, s, ms):
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def parse_srt(path):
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
            continue
        elif ln.strip():
            buf.append(ln.strip())
    if t0 is not None and buf:
        out.append((t0, t1, " ".join(buf).strip()))
    return out


def find_sub(audio, ext):
    """Resolve subtitle path via paths.find_sub (mirror-first, then legacy sibling). Preference:
    official.* (ground truth aligned from the shipped 台本, applies everywhere) > claude.* (hand
    Claude passes, non-DLsite) > rseg.* (machine resegmentation, non-DLsite) > plain ASR. Shipped
    DLsite .srt sidecars are still served untouched by the claude/rseg carve-out. `ext` is the old
    '.ja.srt'-style suffix; paths wants the bare 'ja.srt'."""
    kind = ext.lstrip(".")
    # official.* is the very top tier and applies EVERYWHERE, DLsite included: it is a ground-truth
    # subtitle built by align_official.py from the writer's own shipped 台本 (which has no timing) laid
    # onto our ASR cue timeline. It is derived-and-correct, not an override of a shipped .srt, so the
    # DLsite read-only rule below doesn't apply to it.
    official = paths.find_sub(audio, "official." + kind)
    if official:
        return official
    if "DLsite" not in audio:
        claude = paths.find_sub(audio, "claude." + kind)
        if claude:
            return claude
        rseg = paths.find_sub(audio, "rseg." + kind)
        if rseg:
            return rseg
    return paths.find_sub(audio, kind)


def resolve(work_id):
    # ids come from audio_index.json, built on Windows -> backslash-separated. On Linux (e.g. the
    # container) os.sep is "/", so replacing ONLY "/" left every backslash literal -- the whole id
    # became one bogus filename and every /subs lookup silently resolved to nothing. Normalize BOTH
    # separators to os.sep (matches the same fix already applied to Resolve-AudioPath in the PS server).
    rel = work_id.replace("\\", "/").replace("/", os.sep).lstrip(os.sep)
    full = os.path.normpath(os.path.join(ROOT, rel))
    if os.path.commonpath([os.path.normcase(full), os.path.normcase(ROOT)]) != os.path.normcase(ROOT):
        return None                                    # sandbox: stay under the archive root
    return full


def merge(ja, en, ko=None, zh=None):
    """Use JA, ZH, EN, then KO for row times. Zip aligned translations; otherwise
    match each cue by greatest positive overlap, preferring the earlier row on ties.
    Join multiple matches in time order and keep unmatched cues as separate rows."""
    from bisect import bisect_left
    from operator import itemgetter

    start = itemgetter(0)

    def chronological(cues):
        if any(cues[i][0] < cues[i - 1][0] for i in range(1, len(cues))):
            return sorted(cues, key=start)
        return cues

    def row(cue, lang):
        t0, t1, text = cue
        result = {"t0": round(t0, 2), "t1": round(t1, 2), "ja": "", "zh": "", "en": "", "ko": ""}
        result[lang] = text
        return result

    primary = "ja" if ja else "zh" if zh else "en" if en else "ko"
    source = chronological(ja or zh or en or ko or ())
    rows = [row(cue, primary) for cue in source]
    if not rows:
        return rows

    # An earlier source that contains a later one always wins their tie. Omitting
    # the latter from the search (not the output!) leaves both starts and ends ordered.
    spans = []

    def matches(lane):
        if not spans:
            for i, (s, e, _) in enumerate(source):
                if not spans or e > spans[-1][1]:
                    spans.append((s, e, i))

        # Sweep by end time. On ordinary tracks both edges move forward, including
        # when adjacent cues overlap. Nested secondary cues need a separate end order.
        nested = any(lane[i][1] < lane[i - 1][1] for i in range(1, len(lane)))
        order = range(len(lane))
        if nested:
            order = sorted(order, key=lambda i: lane[i][1])
        targets = [None] * len(lane)
        left = right = head = 0
        longest = []  # indices of fully covered candidates, longest first
        for i in order:
            s, e, _ = lane[i]
            if nested:
                left = bisect_left(spans, s, key=start)
            else:
                while left < len(spans) and spans[left][0] < s:
                    left += 1
            while right < len(spans) and spans[right][1] < e:
                a, b, _ = spans[right]
                while len(longest) > head:
                    x, y, _ = spans[longest[-1]]
                    if y - x >= b - a:
                        break
                    longest.pop()
                longest.append(right)
                right += 1
            if nested:
                first = bisect_left(longest, left)
            else:
                while head < len(longest) and longest[head] < left:
                    head += 1
                first = head

            # Only three spans can win: the last starting before s, the longest
            # wholly inside [s,e], or the first ending at/after e. When right < left
            # it is the earliest containing span, so must be considered first.
            best = 0
            for j in (min(left - 1, right), longest[first] if first < len(longest) else -1, right):
                if 0 <= j < len(spans):
                    a, b, index = spans[j]
                    overlap = min(e, b) - max(s, a)
                    if overlap > best:
                        best, targets[i] = overlap, index
        return targets

    for lang, cues in (("en", en if primary != "en" else None),
                       ("ko", ko if primary != "ko" else None),
                       ("zh", zh if primary != "zh" else None)):
        if not cues:
            continue
        lane = chronological(cues)
        if lang == "en" and len(source) == len(lane) and all(
            a[0] <= b[0] + 0.3 and b[0] <= a[0] + 0.3 for a, b in zip(source, lane)
        ):
            for r, cue in zip(rows, lane):
                r[lang] = cue[2]
            continue

        grouped = {}
        for cue, target in zip(lane, matches(lane)):
            if target is None:
                rows.append(row(cue, lang))
            elif target in grouped:
                grouped[target].append(cue[2])
            else:
                grouped[target] = [cue[2]]
        for target, texts in grouped.items():
            rows[target][lang] = " ".join(texts)

    if len(rows) > len(source):
        rows.sort(key=itemgetter("t0"))  # stable merge of the source and orphan runs
    return rows


def cap_durations(cues):
    """Clamp each row's t1 to at most t0 + MAX_CUE_S."""
    for row in cues:
        row["t1"] = min(row["t1"], row["t0"] + MAX_CUE_S)
    return cues


def lane_source(audio, path, lang):
    tier = paths.tier_of(path, lang, audio)
    if lang == "ko" or tier == "official":
        return "creator"
    if tier == "claude":
        return "revised"
    if tier in ("plain", "legacy") and paths.creator_of(audio) == "DLsite":
        return "shipped"
    return "machine"


def empty_reason(audio):
    if audio:
        try:
            with open(paths.art(audio, "work_lang.json"), encoding="utf-8") as f:
                audit = json.load(f)
        except (OSError, ValueError):
            audit = None
        if isinstance(audit, dict):
            if audit.get("status") == "no-speech":
                return "No talking in this work"
            if audit.get("status") == "mismatch":
                return "Held back: audio language did not match"
    return "Not subtitled yet"


# Served cues only. Archive SRT files stay verbatim. Netflix Timed Text caps
# (JA 13 full-width / 4 CPS, ZH 16, KO 16, EN 42). Half-width counts as 0.5
# in JA and KO; ZH and EN count every code point as 1.
LINE_CAP = {"ja": 13, "zh": 16, "ko": 16, "en": 42}
BARE_REPEATS = 4  # unmarked words are condensed only when one repeats this often
_SOUND = re.compile(r"\*[^*\n]{1,80}\*|（[^）\n]{1,40}）|\[[^\]\n]{1,40}\]")
_SPLIT = re.compile(r"[\s,，、。．.・·…~〜\-–—!！?？♡♥「」『』]+")
_GAP = re.compile(r"^[\s,，、。．.・·…~〜\-–—「」『』]+$")
_EDGE = re.compile(r"^(?:[\s,，、。．.・·…~〜\-–—])+|(?:[\s,，、。．.・·…~〜\-–—])+$")
_KANJI = re.compile(r"[一-龯]")
_KANA = re.compile(r"^[ぁ-んァ-ヶーっ]+$")
_SFX = re.compile(r"^(?:a+h+|h+a+|m+|n+|o+h+|hm+|ngh|hn|hah|mmm|ahh|haa|nnn)$", re.I)
_ELLIPSIS = re.compile(r"^\*(?:…|\.{2,}|⋯)\*$")
_UNSPLIT = re.compile(r"\*[^*]+\*(?: ×\d+)?|(?:[ぁ-んァ-ヶーっ]{1,6}) ×\d+|(?:a+h+|h+a+|m+|n+|o+h+|hm+) ×\d+", re.I)


def text_width(text, lang):
    if lang in ("en", "zh"):
        return float(len(text))
    total = 0.0
    for ch in text:
        total += 1.0 if unicodedata.east_asian_width(ch) in ("F", "W") else 0.5
    return total


def _format_count(label, count):
    return label if count == 1 else f"{label} ×{count}"


def _normalize_star(token):
    """Collapse a repeated label inside one star token. A single phrase stays."""
    if not (token.startswith("*") and token.endswith("*") and len(token) > 2):
        return [(token, 1)]
    words = token[1:-1].split()
    if not words:
        return [(token, 1)]
    for size in range(1, len(words)):
        if len(words) % size:
            continue
        unit = words[:size]
        times = len(words) // size
        if times >= 2 and unit * times == words:
            return [(f"*{' '.join(unit)}*", times)]
    groups, i, repeated = [], 0, False
    while i < len(words):
        j = i + 1
        while j < len(words) and words[j] == words[i]:
            j += 1
        if j - i > 1:
            repeated = True
        groups.append((f"*{words[i]}*", j - i))
        i = j
    return groups if repeated else [(token, 1)]


def _is_sound_token(token):
    if _ELLIPSIS.fullmatch(token):
        return True
    if token.startswith("*") and token.endswith("*") and len(token) > 2:
        return True
    if token.startswith("（") and token.endswith("）") and len(token) > 2:
        return True
    if token.startswith("[") and token.endswith("]") and 2 < len(token) <= 42:
        return True
    if _KANJI.search(token) or re.search(r"[A-Za-z]", token):
        return bool(_SFX.fullmatch(token))
    return bool(_KANA.fullmatch(token) and len(token) <= 6)


def _counts_line(tokens):
    groups = []
    for tok in tokens:
        parts = _normalize_star(tok) if tok.startswith("*") else [(tok, 1)]
        for label, count in parts:
            if groups and groups[-1][0] == label:
                groups[-1] = (label, groups[-1][1] + count)
            else:
                groups.append((label, count))
    return " · ".join(_format_count(label, count) for label, count in groups)


def _repeat_line(text):
    flat = _SPLIT.sub("", text)
    if len(flat) < 8:
        return None
    for size in range(1, 5):
        if len(flat) % size:
            continue
        unit, times = flat[:size], len(flat) // size
        if times < 4 or unit * times != flat or _KANJI.search(unit):
            continue
        if re.search(r"[A-Za-z]", unit) and not _SFX.fullmatch(unit):
            continue
        return f"{unit} ×{times}"
    return None


def _sound_line(text):
    """One line when the cue is only sound, otherwise None."""
    repeated = _repeat_line(text)
    if repeated:
        return repeated
    tokens = [tok for tok in _SPLIT.split(text) if tok]
    if not tokens or not all(_is_sound_token(tok) for tok in tokens):
        return None
    # Bare short kana is as likely to be speech (うん、うん、そう) as sound.
    if not all(tok.startswith(("*", "（", "[")) for tok in tokens):
        if len(tokens) >= BARE_REPEATS and len(set(tokens)) == 1:
            return _counts_line(tokens)
        return None
    repeats = 0
    for tok in tokens:
        parts = _normalize_star(tok) if tok.startswith("*") else [(tok, 1)]
        repeats += sum(count for _, count in parts)
    if len(tokens) >= 2 or repeats >= 3:
        return _counts_line(tokens)
    return None


def _collapse_bare_runs(text):
    bits = re.split(r"([\s,，、。．.・·…~〜\-–—!！?？♡♥「」『』]+)", text)
    out, i = [], 0
    while i < len(bits):
        tok = bits[i]
        if i % 2 or not tok or not _is_sound_token(tok):
            out.append(tok)
            i += 1
            continue
        count, j = 0, i
        while j < len(bits):
            if j % 2 == 0:
                if bits[j] != tok:
                    break
                count += 1
                j += 1
            elif j + 1 < len(bits) and bits[j + 1] == tok:
                j += 1
            else:
                break
        if count >= BARE_REPEATS:
            out.append(_format_count(tok, count))
            i = j
        else:
            out.append(tok)
            i += 1
    return "".join(out)


def _speech(gap):
    return _EDGE.sub("", gap).strip()


def _condense_mixed(text):
    pieces, buf, saw_speech, pos = [], [], False, 0

    def flush():
        nonlocal buf
        if not buf:
            return
        merged = []
        for label, count in buf:
            if merged and merged[-1][0] == label:
                merged[-1] = (label, merged[-1][1] + count)
            else:
                merged.append((label, count))
        pieces.append(" · ".join(_format_count(label, count) for label, count in merged))
        buf = []

    for match in _SOUND.finditer(text):
        speech = "" if _GAP.fullmatch(text[pos:match.start()] or "") else _collapse_bare_runs(_speech(text[pos:match.start()]))
        if speech:
            flush()
            pieces.append(speech)
            saw_speech = True
        buf.extend(_normalize_star(match.group()))
        pos = match.end()
    tail = text[pos:]
    speech = "" if _GAP.fullmatch(tail or "") else _collapse_bare_runs(_speech(tail))
    if speech:
        flush()
        pieces.append(speech)
        saw_speech = True
    else:
        flush()
    return " · ".join(piece for piece in pieces if piece), not saw_speech and bool(pieces)


def _atoms(text, lang):
    atoms, i = [], 0
    while i < len(text):
        match = _UNSPLIT.match(text, i)
        if match:
            atoms.append(match.group())
            i = match.end()
            continue
        if lang == "en":
            match = re.match(r"\s+|\S+", text[i:])
            atoms.append(match.group())
            i += len(match.group())
        else:
            atoms.append(text[i])
            i += 1
    return atoms


def _chunks(atom, lang, cap):
    if atom.startswith("*") or " ×" in atom or text_width(atom, lang) <= cap:
        return [atom]
    out, buf, width = [], "", 0.0
    for ch in atom:
        step = text_width(ch, lang)
        if buf and width + step > cap:
            out.append(buf)
            buf, width = ch, step
        else:
            buf += ch
            width += step
    if buf:
        out.append(buf)
    return out


_BREAK_AFTER = set("、。！？!?…・, ")


def _break_after(line, lang, cap):
    """Last punctuation that still leaves the line at least 40% full."""
    if lang == "en":
        return None
    best, width, floor = None, 0.0, cap * 0.4
    for i, ch in enumerate(line):
        width += text_width(ch, lang)
        if ch in _BREAK_AFTER and width >= floor:
            best = i + 1
    return best


def wrap_lines(text, lang):
    cap = LINE_CAP.get(lang, 42)
    if text_width(text, lang) <= cap:
        return text
    lines, line, width = [], "", 0.0

    def commit(raw):
        cleaned = raw.rstrip().rstrip("·").rstrip()
        if cleaned:
            lines.append(cleaned)

    for atom in _atoms(text, lang):
        for piece in _chunks(atom, lang, cap):
            step = text_width(piece, lang)
            if line and width + step > cap + 1e-9:
                cut = _break_after(line, lang, cap)
                if cut and cut < len(line):
                    commit(line[:cut])
                    rest = line[cut:].lstrip(" ")
                    line, width = rest, text_width(rest, lang)
                else:
                    commit(line)
                    line, width = "", 0.0
                if line and width + step > cap + 1e-9:
                    commit(line)
                    line, width = "", 0.0
            if not line and not piece.strip(" ·"):
                continue
            line += piece
            width += step
    commit(line)
    return "\n".join(lines)


def present_text(text, lang):
    raw = (text or "").strip()
    if not raw or _ELLIPSIS.fullmatch(raw):
        return raw
    line = _sound_line(raw)
    if line is not None:
        return line
    if _SOUND.search(raw):
        shown, sound_only = _condense_mixed(raw)
    else:
        shown, sound_only = _collapse_bare_runs(raw), False
    shown = shown.strip(" ·")
    if not shown:
        return raw
    if sound_only:
        return shown
    return wrap_lines(shown, lang)


def present(rows):
    """Display form of merged rows. Timings stay; archive text is not written back."""
    shown = []
    for row in rows:
        copy = dict(row)
        for lang in ("ja", "zh", "en", "ko"):
            copy[lang] = present_text(row.get(lang) or "", lang)
        shown.append(copy)
    return shown


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--id", required=True)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    audio = resolve(a.id)
    src, tracks = {}, {}
    for lane in ("ja", "en", "ko", "zh"):
        path = find_sub(audio, lane + ".srt") if audio else None
        tracks[lane] = parse_srt(path) if path else []
        if tracks[lane]:
            src[lane] = lane_source(audio, path, lane)
    ja, en, ko, zh = tracks["ja"], tracks["en"], tracks["ko"], tracks["zh"]
    cues = cap_durations(present(merge(ja, en, ko, zh)))
    base = "both" if ja and en else "+".join(lane for lane in ("ja", "zh", "en") if tracks[lane])
    lang = (base + "+ko") if (base and ko) else (base or ("ko" if ko else None))
    payload = {"lang": lang, "src": src, "n": len(cues), "cues": cues,
               "untranslated": sum(row["en"] == "*…*" for row in cues)}
    if not cues:
        payload["why"] = empty_reason(audio)
    print(json.dumps(payload, ensure_ascii=False))


if __name__ == "__main__":
    main()
