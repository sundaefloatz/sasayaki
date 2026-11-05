#!/usr/bin/env python3
r"""
translate_note.py -- translate ONE research-note markdown file into a target language (en/ja/zh) via
the local LLM, preserving markdown structure. Powers the wiki's EN/JA/ZH toggle and repairs notes that
drifted out of English. 100% local; prints status only, never the note content.

  python translate_note.py <source.md> <lang> <out.md>
"""
import sys, os, re, json, urllib.request

API = os.environ.get("SASAYAKI_LLM", "http://localhost:11434/v1")
MODEL = os.environ.get("SASAYAKI_TR_MODEL", "huihui_ai/qwen2.5-abliterate:14b")
NAMES = {'en': 'English', 'ja': 'Japanese (日本語)', 'zh': 'Simplified Chinese (简体中文)'}


def chat(system, user):
    payload = {"model": MODEL, "temperature": 0.2, "max_tokens": 4000,
               "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    req = urllib.request.Request(API + "/chat/completions", data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    c = json.load(urllib.request.urlopen(req, timeout=600))["choices"][0]["message"]["content"]
    return re.sub(r"<think>.*?</think>", "", c, flags=re.S).strip()


def main():
    if len(sys.argv) < 4:
        print("usage: translate_note.py <src.md> <lang> <out.md>"); sys.exit(2)
    src, lang, out = sys.argv[1], sys.argv[2], sys.argv[3]
    name = NAMES.get(lang, 'English')
    md = open(src, encoding="utf-8").read()
    system = (f"You are a precise markdown translator for an adult ASMR research wiki. Translate the note "
              f"into {name}. Keep ALL markdown structure intact (## headings, tables, bullet lists, bold). "
              f"Translate prose, headings and descriptions into {name}. In a 'Lines' or vocabulary TABLE, keep "
              f"the original Japanese term/quote column as-is and translate only its reading/meaning into {name}. "
              f"Keep frank adult wording (do not sanitise). Do not add or remove sections, no commentary. "
              f"Output ONLY the translated markdown.")
    tr = chat(system, md[:14000])
    if not tr or len(tr) < 20:
        print("FAIL: empty translation"); sys.exit(1)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    tmp = out + ".tmp"
    open(tmp, "w", encoding="utf-8").write(tr)
    os.replace(tmp, out)
    print(f"ok {lang} {len(tr)}c -> {os.path.basename(out)}")


if __name__ == "__main__":
    main()
