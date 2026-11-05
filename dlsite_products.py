#!/usr/bin/env python3
"""
dlsite_products.py -- enumerate the DLsite collection as PRODUCTS (albums) and resolve each to its
DLsite RJ code + product URL by searching DLsite. Records the local jacket image (from the イラスト folder)
and a readme excerpt of what's included. Writes _wiki/DLsite/_products.json which the wiki's DLsite page renders.

Layout it understands:  DLsite/Audio/<circle>/<product>/{tracks, WAV/, mp3/, イラスト/, 台本/, 効果音なし/, はじめに.txt}
A product = the descriptive folder under a circle (NOT the WAV/mp3/音声/イラスト/台本 variant subfolders).

  python dlsite_products.py            # enumerate + resolve RJ
  python dlsite_products.py --no-net   # enumerate only
"""
import os, re, json, sys, time, glob, urllib.request, urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

ROOT = paths.ROOT
DL = os.path.join(ROOT, "DLsite", "Audio")
OUT = os.path.join(paths.WIKI, "DLsite", "_products.json")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
AUD = (".mp3", ".m4a", ".wav", ".flac", ".opus", ".ogg")
IMG = (".png", ".jpg", ".jpeg", ".webp")
# folder names that are variant/extra buckets inside a product, never products themselves
VARIANT = re.compile(r'^(wav|mp3|m4a|flac|音声|効果音なし|se ?無し|seなし|イラスト|台本|omake|おまけ|ex.?データ|特典|'
                     r'購入特典|ボーナス.*|ハイレゾ.*|\d+[._\s].*|.*なし)$', re.I)
RDME = re.compile(r'read.?me|お読み|はじめに|最初|説明|テキスト|tracklist|description|\binfo\b|\btext\b', re.I)


def _read(p):
    for enc in ('utf-8', 'utf-8-sig', 'cp932', 'shift_jis', 'euc-jp'):
        try:
            return open(p, encoding=enc).read()
        except (UnicodeDecodeError, UnicodeError):
            continue
        except Exception:
            return ''
    return open(p, encoding='utf-8', errors='ignore').read()


def jacket(pdir):
    for cand in (os.path.join(pdir, 'イラスト'), pdir, os.path.join(pdir, 'jacket')):
        if not os.path.isdir(cand):
            continue
        imgs = [f for f in os.listdir(cand) if f.lower().endswith(IMG)]
        for f in imgs:                                    # prefer an obvious cover
            if re.search(r'ジャケット|jacket|cover|main|001|01|表紙', f, re.I):
                return os.path.join(cand, f)
        if imgs:
            return os.path.join(cand, sorted(imgs)[0])
    return None


def readme_text(pdir):
    chunks = []
    for dp, _, files in os.walk(pdir):
        for f in sorted(files):
            if f.lower().endswith(('.txt', '.md')) and RDME.search(f):
                chunks.append(_read(os.path.join(dp, f)))
        if chunks:
            break
    return "\n\n".join(chunks)


def companion_assets(pdir):
    """Every non-audio companion file worth showing in the app's gallery: character/cover art (ALL
    of it, not just the one image `jacket()` picks as representative) and scenario/script text
    (deliberately excluding whatever readme_text() already captured, so the gallery doesn't just
    duplicate the about-box). Image paths are ROOT-relative with forward slashes (same convention as
    `jacket`, served via /dlimg); script TEXT is read and embedded directly here -- these files are
    routinely Shift-JIS/CP932 (see _read()'s encoding fallback chain), and decoding once in Python
    avoids making the PowerShell server guess an encoding when it serves the JSON. Capped -- a
    handful of products ship 100+ CG stills, and the gallery doesn't need every one in this JSON."""
    images, scripts = [], []
    for dp, _, files in os.walk(pdir):
        for f in sorted(files):
            ext = os.path.splitext(f)[1].lower()
            rel = os.path.relpath(os.path.join(dp, f), ROOT).replace("\\", "/")
            if ext in IMG:
                images.append(rel)
            elif ext in ('.txt', '.md') and not RDME.search(f):
                scripts.append({"name": f, "text": _read(os.path.join(dp, f)).strip()[:4000]})
    return images[:40], scripts[:12]


def find_products():
    prods = []
    if not os.path.isdir(DL):
        return prods
    for circle in sorted(os.listdir(DL)):
        cdir = os.path.join(DL, circle)
        if not os.path.isdir(cdir):
            continue
        children = [d for d in sorted(os.listdir(cdir)) if os.path.isdir(os.path.join(cdir, d))]
        prod_children = [d for d in children if not VARIANT.match(d)]
        if prod_children:
            for p in prod_children:
                prods.append((circle, p, os.path.join(cdir, p)))
        else:                                              # the circle folder IS the product
            prods.append(('', circle, cdir))
    return prods


def clean_kw(title):
    t = re.sub(r'【[^】]*】|\[[^\]]*\]|（[^）]*）|\([^)]*\)|~[^~]*~', ' ', title)
    t = re.sub(r'[♡♥💘🍬🍨_/／\\]+', ' ', t)
    return re.sub(r'\s+', ' ', t).strip()[:40]


def resolve_rj(title, readme):
    # sometimes the readme has the RJ outright -- the most reliable auto-resolution. DLsite's
    # /maniax/fsr/=/keyword/ search endpoint 403s on ANY multi-word query but single-word queries
    # still 200 (re-verified 2026-07-12), so search_dlsite_rj below exploits that: one distinctive
    # token per query + a STRICT title-similarity gate before attaching (past lesson 2026-07-04: a
    # loose first-hit auto-attach returned an unrelated RJ for a real title -- never do that).
    m = re.search(r'(RJ\d{6,})', readme)
    return m.group(1) if m else None


def _norm_title(s):
    # lower + strip whitespace/symbols so containment survives punctuation/spacing drift
    return re.sub(r'[\s\W_]+', '', s or '').lower()


def _sim(a, b):
    # char-bigram Dice similarity over normalized titles (CJK-safe: bigrams work per-char)
    A = {a[i:i + 2] for i in range(len(a) - 1)}
    B = {b[i:i + 2] for i in range(len(b) - 1)}
    if not A or not B:
        return 0.0
    return 2 * len(A & B) / (len(A) + len(B))


def _kw_candidates(title):
    # distinctive single tokens: longest CJK runs first, then longest latin words (EN display titles)
    t = clean_kw(title)
    cjk = re.findall(r'[぀-ヿ一-鿿ー]{3,}', t)
    lat = re.findall(r'[A-Za-z]{4,}', t)
    return (sorted(cjk, key=len, reverse=True)[:2] + sorted(lat, key=len, reverse=True)[:2])[:3]


def search_dlsite_rj(title):
    """DLsite's own search, one keyword at a time. Auto-attaches ONLY on a confident title match
    (bigram-Dice >= 0.62 or normalized containment) -- anything weaker stays unresolved and keeps
    the human search_url fallback. Returns an RJ code or None."""
    want = _norm_title(clean_kw(title))
    if len(want) < 6:
        return None
    for kw in _kw_candidates(title):
        url = "https://www.dlsite.com/maniax/fsr/=/language/jp/keyword/" + urllib.parse.quote(kw)
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
                html = r.read().decode("utf-8", "ignore")
        except Exception:
            continue
        best_s, best_rj = 0.0, None
        cands = []                                     # unique RJs in page order, for API fallback
        for m in re.finditer(r'product_id/(RJ\d{6,})\.html"[^>]*title="([^"]+)"', html):
            rj, rt = m.group(1), _norm_title(m.group(2))
            if rj not in cands:
                cands.append(rj)
            s = _sim(want, rt)
            if want and rt and (want in rt or rt in want):
                s = max(s, 0.9)
            if s > best_s:
                best_s, best_rj = s, rj
        if best_s >= 0.62:
            return best_rj
        # latin-heavy local titles (DLsite official-EN releases) never bigram-match the JA titles the
        # search page shows -- verify top candidates via the product API's en_US locale instead, which
        # returns the OFFICIAL English work_name (verified 2026-07-12: RJ329940 -> "The Soother ...").
        if re.match(r'^[\x00-\x7f]+$', clean_kw(title) or 'x') and cands:
            for rj in cands[:6]:
                try:
                    u = "https://www.dlsite.com/maniax/api/=/product.json?workno=" + rj + "&locale=en_US"
                    with urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=15) as r:
                        d = json.loads(r.read().decode("utf-8", "ignore"))
                    d = d[0] if isinstance(d, list) and d else d
                    en = _norm_title((d or {}).get("work_name", ""))
                    s = _sim(want, en)
                    if want and en and (want in en or en in want):
                        s = max(s, 0.9)
                    if s >= 0.62:
                        return rj
                except Exception:
                    pass
                time.sleep(0.6)
        time.sleep(0.8)
    return None


def search_url(title):
    # fallback when no RJ is known: a genuine, always-resolving search-results page the human picks
    # from, NOT a guessed product link. DLsite's own keyword search 403s on multi-word queries (see
    # resolve_rj), so this uses DuckDuckGo's html endpoint scoped to site:dlsite.com instead.
    return "https://duckduckgo.com/html/?q=" + urllib.parse.quote(f"site:dlsite.com {clean_kw(title)}")


def _load_prior():
    # circle+title -> already-resolved rj, so a re-run NEVER regresses a previously-correct RJ code
    # (e.g. one found back when DLsite's search endpoint still worked, before it started 403ing
    # multi-word queries -- see resolve_rj). RJ codes are permanent identifiers; once right, forever right.
    # Also carry forward prior rating/dlCount keyed by rj, so a failed metrics fetch keeps the last-good
    # numbers instead of blanking them.
    try:
        d = json.load(open(OUT, encoding="utf-8"))
    except Exception:
        return {}, {}
    rj_map = {(p.get("circle"), p.get("title")): p["rj"] for p in d.get("products", []) if p.get("rj")}
    metric_map = {p["rj"]: {"rating": p.get("rating"), "dlCount": p.get("dlCount")}
                  for p in d.get("products", [])
                  if p.get("rj") and (p.get("rating") is not None or p.get("dlCount") is not None)}
    return rj_map, metric_map


def fetch_metrics(rjs):
    # DLsite's product-info AJAX endpoint returns rating + download count as JSON keyed by RJ. This is
    # a DIFFERENT endpoint from the 403ing keyword search (see resolve_rj) -- it takes explicit product
    # ids, batched comma-joined. Best-effort: any failure -> skip that batch, prior values are kept.
    out = {}
    if not rjs:
        return out
    for i in range(0, len(rjs), 50):
        batch = rjs[i:i + 50]
        u = "https://www.dlsite.com/maniax/product/info/ajax?product_id=" + ",".join(batch)
        try:
            with urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=20) as r:
                d = json.load(r)
        except Exception as e:
            print(f"  metrics fetch failed (batch {i // 50}): {e}", flush=True)
            continue
        for rj in batch:
            info = d.get(rj) if isinstance(d, dict) else None
            if not isinstance(info, dict):
                continue
            rating, dlc = info.get("rate_average_2dp") or info.get("rate_average"), info.get("dl_count")
            try:
                rating = round(float(rating), 2) if rating not in (None, "") else None
            except Exception:
                rating = None
            try:
                dlc = int(str(dlc).replace(",", "")) if dlc not in (None, "") else None
            except Exception:
                dlc = None
            if rating is not None or dlc is not None:
                out[rj] = {"rating": rating, "dlCount": dlc}
        time.sleep(0.6)
    return out


def main():
    net = "--no-net" not in sys.argv
    prior_rj, prior_metrics = _load_prior()
    out_prods = []
    for circle, title, pdir in find_products():
        jak = jacket(pdir)
        rdme = readme_text(pdir)
        imgs, scripts = companion_assets(pdir)
        ntracks = sum(1 for f in glob.glob(os.path.join(pdir, "**", "*"), recursive=True) if f.lower().endswith(AUD))
        rj = prior_rj.get((circle, title)) or (resolve_rj(title, rdme) if net else None) or (search_dlsite_rj(title) if net else None)
        url = (f"https://www.dlsite.com/maniax/work/=/product_id/{rj}.html" if rj else search_url(title))
        out_prods.append({
            "circle": circle, "title": title,
            "jacket": os.path.relpath(jak, ROOT).replace("\\", "/") if jak else None,
            "tracks": ntracks, "rj": rj, "url": url,
            "about": re.sub(r'\n{3,}', '\n\n', rdme).strip()[:1400],
            "images": imgs, "scripts": scripts,
        })
        if net:
            print(f"  {(rj or 'search'):11} {circle[:16]:16} {title[:44]}  ({ntracks}tr, jacket={'Y' if jak else 'n'})", flush=True)
            time.sleep(0.6)
    # rating / dlCount: fetch fresh for resolved RJs, fall back to prior (never regress), else null.
    fresh = fetch_metrics(sorted({p["rj"] for p in out_prods if p["rj"]})) if net else {}
    for p in out_prods:
        m = fresh.get(p["rj"]) or prior_metrics.get(p["rj"]) or {}
        p["rating"] = m.get("rating")
        p["dlCount"] = m.get("dlCount")
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump({"products": out_prods, "updated": time.strftime("%Y-%m-%d %H:%M")}, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    rjn = sum(1 for p in out_prods if p["rj"])
    print(f"\nwrote {OUT}  ({len(out_prods)} products, {rjn} RJ-resolved, "
          f"{sum(1 for p in out_prods if p['jacket'])} with jacket, "
          f"{sum(1 for p in out_prods if p.get('rating') is not None or p.get('dlCount') is not None)} with metrics)", flush=True)


if __name__ == "__main__":
    main()
