#!/usr/bin/env python3
r"""
build_tags_i18n.py -- assemble the trilingual (EN/JA/ZH) tag table the library UI needs.

Pipeline position:  scrub_tags.py (local LLM: raw tags -> canonical EN)  ->  THIS  ->  tags_i18n.json.
For each canonical English tag:
  - fill JA/ZH from _wiki/asmrone_taxonomy.json (421 entries with en/ja/zh) when it matches;
  - otherwise (acoustic tags + concepts asmr.one lacks) batch-translate EN->JA/ZH via the local LLM.
Writes _wiki/tags_i18n.json = {"canonical": {tag:{en,ja,zh}}, "map": {raw:canonical}, ...} so the
frontend (Item E) resolves ANY raw tag -> canonical -> current-language label (unknown -> raw fallback,
never a blank -- ja/zh fall back to en).

100% local; the cloud assistant builds/runs this but prints COUNTS only, never the frank tag text.

  python build_tags_i18n.py                 # taxonomy match + LLM residual translate (needs Ollama)
  python build_tags_i18n.py --no-llm        # taxonomy match only (residual JA/ZH = EN fallback)
  python build_tags_i18n.py --selftest      # offline logic test
"""
import os, re, sys, json, time, argparse, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

ROOT = paths.ROOT
WIKI = paths.WIKI
TAGS_CLEAN = os.path.join(WIKI, "tags_clean.json")     # scrub_tags.py output (raw->canonical)
TAGS = os.path.join(WIKI, "tags.json")                 # fallback if scrub hasn't run
TAXO = os.path.join(WIKI, "asmrone_taxonomy.json")     # 421 tri-lingual entries
OUT = os.path.join(WIKI, "tags_i18n.json")
API = os.environ.get("SASAYAKI_LLM", "http://localhost:11434/v1")
MODEL = os.environ.get("SASAYAKI_SCRUB_MODEL", "huihui_ai/qwen2.5-abliterate:14b")


def _norm(s):
    return re.sub(r"\s+", " ", (s or "").strip().lower().replace("-", " ").replace("/", " ")).strip()


def load_taxonomy(path=TAXO):
    """normalized label (any of en/ja/zh/name) -> {en, ja, zh}. So a canonical that arrived as JA or
    ZH still resolves to the full triple."""
    try:
        tax = json.load(open(path, encoding="utf-8"))
    except Exception:
        return {}
    tl = tax if isinstance(tax, list) else tax.get("tags", [])
    idx = {}
    for t in tl:
        triple = {"en": (t.get("en") or "").strip(), "ja": (t.get("ja") or "").strip(),
                  "zh": (t.get("zh") or "").strip()}
        for f in (t.get("en"), t.get("ja"), t.get("zh"), t.get("name")):
            if f:
                idx.setdefault(_norm(f), triple)
                for part in str(f).replace("/", " ").split():
                    if part:
                        idx.setdefault(_norm(part), triple)
    return idx


def load_canonicals(clean_path=TAGS_CLEAN, tags_path=TAGS):
    """(sorted canonical list, raw->canonical map). Prefer scrub output; else identity from tags.json."""
    if os.path.exists(clean_path):
        d = json.load(open(clean_path, encoding="utf-8"))
        raw_map = {k: (v or "").strip().lower() for k, v in (d.get("map") or {}).items() if v}
        canon = set(raw_map.values()) | set((d.get("canonicalCounts") or {}).keys())
        return sorted(c for c in canon if c), raw_map
    counts = json.load(open(tags_path, encoding="utf-8")).get("counts", {})
    raw_map = {k: k.strip().lower() for k in counts}
    return sorted(set(raw_map.values())), raw_map


def assemble(taxo, canon, raw_map, translate_fn=None):
    """Pure core: canonical list + taxonomy + optional EN->{ja,zh} translator -> (result, n_taxo, residual).
    result[canonical] = {en, ja, zh} with ja/zh never blank (fall back to en)."""
    result, residual = {}, []
    for c in canon:
        hit = taxo.get(_norm(c))
        if hit and (hit["ja"] or hit["zh"]):
            result[c] = {"en": hit["en"] or c, "ja": hit["ja"], "zh": hit["zh"]}
        else:
            residual.append(c)
            result[c] = {"en": c, "ja": "", "zh": ""}
    n_tax = len(canon) - len(residual)
    if translate_fn and residual:
        tr = translate_fn(residual)
        for c in residual:
            v = tr.get(_norm(c)) or tr.get(c)
            if v:
                result[c] = {"en": c, "ja": (v.get("ja") or "").strip(), "zh": (v.get("zh") or "").strip()}
    for v in result.values():                      # never show a blank label
        v["ja"] = v["ja"] or v["en"]
        v["zh"] = v["zh"] or v["en"]
    return result, n_tax, residual


def llm_translate(tags):
    """EN tag -> {ja, zh} via the local LLM (Ollama), batched. Cloud never inspects the output text."""
    SYS = ("Translate each English ASMR / audio tag into Japanese (ja) and Simplified Chinese (zh). "
           "Output ONLY a JSON object mapping each input tag to {\"ja\":\"...\",\"zh\":\"...\"}. "
           "Keep them short tag-like labels, not sentences.")
    out, B = {}, 40
    for i in range(0, len(tags), B):
        batch = tags[i:i + B]
        payload = {"model": MODEL, "temperature": 0.1, "max_tokens": 2200,
                   "messages": [{"role": "system", "content": SYS},
                                {"role": "user", "content": json.dumps(batch, ensure_ascii=False)}]}
        try:
            req = urllib.request.Request(API + "/chat/completions",
                                         data=json.dumps(payload).encode("utf-8"),
                                         headers={"Content-Type": "application/json"})
            c = json.load(urllib.request.urlopen(req, timeout=300))["choices"][0]["message"]["content"]
            c = re.sub(r"<think>.*?</think>", "", c, flags=re.S)
            m = re.search(r"\{.*\}", c, re.S)
            if m:
                for k, v in json.loads(m.group(0)).items():
                    if isinstance(v, dict):
                        out[k.strip().lower()] = {"ja": (v.get("ja") or "").strip(),
                                                  "zh": (v.get("zh") or "").strip()}
        except Exception as e:
            print(f"  llm batch {i // B}: {e!r}", flush=True)
        print(f"  translated {min(i + B, len(tags))}/{len(tags)} residual tags", flush=True)
        time.sleep(0.3)
    return out


def build(use_llm=True, out_path=OUT):
    taxo = load_taxonomy()
    canon, raw_map = load_canonicals()
    result, n_tax, residual = assemble(taxo, canon, raw_map,
                                       translate_fn=llm_translate if use_llm else None)
    out = {"canonical": result, "map": raw_map,
           "counts": {"canonical": len(result), "from_taxonomy": n_tax, "residual": len(residual)},
           "updated": time.strftime("%Y-%m-%d %H:%M")}
    json.dump(out, open(out_path, "w", encoding="utf-8"), ensure_ascii=False)
    print(f"tags_i18n: {len(result)} canonical tags ({n_tax} from taxonomy, {len(residual)} residual"
          f"{' translated via LLM' if use_llm else ', EN-fallback [--no-llm]'})  ·  wrote {out_path}")
    return out


def selftest():
    taxo = {"ear licking": {"en": "Ear Licking", "ja": "耳舐め", "zh": "舔耳"},
            "whispering": {"en": "Whispering", "ja": "ささやき", "zh": "低语"}}
    canon = ["ear licking", "whispering", "wide binaural"]
    raw_map = {"耳舐め": "ear licking", "ear licking": "ear licking",
               "whispers": "whispering", "wide-binaural": "wide binaural"}
    res, n_tax, resid = assemble(taxo, canon, raw_map, translate_fn=None)
    ok = (res["ear licking"]["ja"] == "耳舐め" and res["whispering"]["zh"] == "低语"
          and res["wide binaural"]["ja"] == "wide binaural"          # EN fallback (no LLM)
          and n_tax == 2 and resid == ["wide binaural"])
    res2, _, _ = assemble(taxo, canon, raw_map,
                          translate_fn=lambda ts: {"wide binaural": {"ja": "バイノーラル", "zh": "双声道"}})
    ok = ok and res2["wide binaural"]["ja"] == "バイノーラル" and res2["wide binaural"]["zh"] == "双声道"
    # any raw tag resolves through the map -> canonical -> triple
    ok = ok and res[raw_map["whispers"]]["ja"] == "ささやき"
    print(f"selftest: taxo_hits={n_tax} residual={len(resid)}  {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-llm", action="store_true", help="taxonomy match only; residual JA/ZH = EN fallback")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        raise SystemExit(selftest())
    build(use_llm=not a.no_llm)


if __name__ == "__main__":
    main()
