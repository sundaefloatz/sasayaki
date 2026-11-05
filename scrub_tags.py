#!/usr/bin/env python3
r"""
scrub_tags.py -- the LOCAL AI privately cleans the collection's tag vocabulary. It takes the raw
multilingual tag set (English acoustic tags + the AI's frank per-work tags + asmr.one's JA/ZH tags),
asks the local LLM (Ollama) to map each raw tag to a single canonical ENGLISH tag (clustering
synonyms and translations together), then writes tags_clean.json (a raw->canonical map + canonical
counts). 100% local; the cloud assistant builds/runs this but never reads the tags -- it prints
COUNTS only.

  python scrub_tags.py
"""
import os, re, sys, json, time, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

ROOT = paths.ROOT
WIKI = paths.WIKI
TAGS = os.path.join(WIKI, "tags.json")
AONE = os.path.join(WIKI, "DLsite", "_asmrone.json")
OUT = os.path.join(WIKI, "tags_clean.json")
API = os.environ.get("SASAYAKI_LLM", "http://localhost:11434/v1")
MODEL = os.environ.get("SASAYAKI_SCRUB_MODEL", "huihui_ai/qwen2.5-abliterate:14b")

SYS = ("You normalise a messy multilingual tag vocabulary for an adult Japanese ASMR catalogue. "
       "Given a JSON array of raw tags (mixed English / Japanese / Chinese), output a JSON object "
       "mapping EACH raw tag to ONE canonical lowercase ENGLISH tag. Three rules, in order:\n"
       "1) CLUSTER synonyms and translations onto the SAME canonical (耳舐め / 舔耳 / ear licking -> "
       "\"ear licking\"; 癒し / 治愈 / healing -> \"healing\"; バイノーラル / binaural -> \"binaural\").\n"
       "2) GENERALISE over-specific descriptive tags to a SHORT broad category (prefer 1-2 words). "
       "The tag should read like a browse filter, not a sentence. Examples: \"frozen apple candy "
       "sucking\" / \"ice cream licking\" / \"chocolate bar biting\" -> \"candy\"; \"ear washing with "
       "clean water\" -> \"ear cleaning\"; \"ear massage on thigh\" -> \"ear massage\"; \"wet tissue "
       "wiping\" -> \"wiping\"; \"finger scraping in ears\" -> \"ear cleaning\"; \"prolonged oral "
       "stimulation\" -> \"oral\".\n"
       "3) DROP incidental noise, technical/meta chatter, and one-off narrative details to \"\": "
       "\"preparation for recording\", \"audio interface issues\", \"red light green light game\", "
       "\"expressions of affection\", \"blue archive doujin\", lone punctuation, \"n/a\".\n"
       "Keep frank adult terms, in English. Output ONLY the JSON object, nothing else.")


def chat(user):
    payload = {"model": MODEL, "temperature": 0.1, "max_tokens": 2200,
               "messages": [{"role": "system", "content": SYS}, {"role": "user", "content": user}]}
    req = urllib.request.Request(API + "/chat/completions", data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    c = json.load(urllib.request.urlopen(req, timeout=300))["choices"][0]["message"]["content"]
    return re.sub(r"<think>.*?</think>", "", c, flags=re.S).strip()


def main():
    t = json.load(open(TAGS, encoding="utf-8"))
    counts = t.get("counts", {})
    # scrub the RAW vocabulary: build_tags now applies the map to tags.json["works"], so "counts"
    # can already be canonical. Prefer the preserved raw union (tags.json["raw"]) so re-scrubs keep
    # seeing the original raw tags (idempotent), falling back to counts for pre-"raw" tags.json.
    tags = set(counts.keys())
    for ts in (t.get("raw") or {}).values():
        for x in ts:
            if x:
                tags.add(str(x).strip().lower())
    if os.path.exists(AONE):
        for w in json.load(open(AONE, encoding="utf-8")).get("works", {}).values():
            for x in w.get("tags", []):
                if x:
                    tags.add(str(x).strip().lower())
    tags = sorted(t for t in tags if t)
    mapping, B = {}, 60
    for i in range(0, len(tags), B):
        batch = tags[i:i + B]
        try:
            raw = chat(json.dumps(batch, ensure_ascii=False))
            m = re.search(r'\{.*\}', raw, re.S)
            if m:
                mapping.update({k: v for k, v in json.loads(m.group(0)).items() if isinstance(v, str)})
        except Exception as e:
            print(f"  batch {i // B}: {e!r}", flush=True)
        print(f"  scrubbed {min(i + B, len(tags))}/{len(tags)} raw tags ({len(mapping)} mapped)", flush=True)
        time.sleep(0.3)

    canon = {}
    for raw_tag, cnt in counts.items():
        c = (mapping.get(raw_tag) or raw_tag).strip().lower()
        if c:
            canon[c] = canon.get(c, 0) + cnt
    json.dump({"map": mapping, "canonicalCounts": canon, "updated": time.strftime("%Y-%m-%d %H:%M")},
              open(OUT, "w", encoding="utf-8"), ensure_ascii=False)
    print(f"\nscrubbed {len(tags)} raw tags -> {len(set(v for v in mapping.values() if v))} canonical "
          f"({len(canon)} after applying to library counts) · wrote {OUT}", flush=True)


if __name__ == "__main__":
    main()
