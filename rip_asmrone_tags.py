#!/usr/bin/env python3
r"""
rip_asmrone_tags.py -- rip asmr.one's ENTIRE tag taxonomy (the authoritative ASMR vocabulary:
hundreds of tags with JA/EN/ZH names + usage counts) into a canonical reference. This becomes
Sasayaki's master tag system — grounds build_tags.py, the library tag chips, and the cross-lang
tag toggle (#19) in a real taxonomy instead of inferred guesses. Also grabs the tag CATEGORIES if
the API exposes them. Reuses asmr_one.py's open API. Refresh anytime.

  python rip_asmrone_tags.py
"""
import urllib.request, json, os, time
import paths

API = "https://api.asmr-200.com/api"
HDR = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.asmr.one/"}
OUT = os.path.join(paths.WIKI, "asmrone_taxonomy.json")


def get(path):
    return json.loads(urllib.request.urlopen(urllib.request.Request(API + path, headers=HDR), timeout=40).read().decode("utf-8", "ignore"))


def i18n(t, lang):
    try:
        return (t.get("i18n", {}).get(lang, {}) or {}).get("name") or ""
    except Exception:
        return ""


def main():
    raw = get("/tags/")
    tags = raw if isinstance(raw, list) else (raw.get("tags") or raw.get("data") or [])
    out = []
    for t in tags:
        out.append({
            "id": t.get("id"),
            "name": t.get("name"),                 # primary (mirror-dependent; asmr-200 = zh)
            "ja": i18n(t, "ja-jp"),
            "en": i18n(t, "en-us"),
            "zh": i18n(t, "zh-cn") or i18n(t, "zh-tw"),
            "count": t.get("count") or 0,
        })
    out.sort(key=lambda x: -(x["count"] or 0))
    payload = {"source": "asmr.one", "ripped": time.strftime("%Y-%m-%d %H:%M"), "count": len(out), "tags": out}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(payload, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"ripped {len(out)} tags -> {OUT}")
    print("top 20 by usage:")
    for t in out[:20]:
        print(f"  {t['count']:>6}  {t['ja']:<16} | {t['en']}")


if __name__ == "__main__":
    main()
