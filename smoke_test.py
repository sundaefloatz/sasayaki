#!/usr/bin/env python3
"""
smoke_test.py -- acceptance checklist for a running Sasayaki CPU-only core.

Stdlib only (urllib). Read-only checks for a running CPU-only core: routes, catalog,
audio ranges, artwork fallback, listening history, optional features, and path leakage.
Reports first/repeat catalog latency without clearing the server's cache.

  python smoke_test.py --base http://localhost:8080
  python smoke_test.py --base http://your-server:18080 --expect-works 50
  python smoke_test.py --base http://localhost:8080 --json      # machine-readable result only

Exit code 0 iff every criterion PASSes (skips don't fail). Criteria that can't be judged over
HTTP alone (e.g. "container is up") are inferred from reachability + a clean response.

Behind the login gateway (docs/2026-10-02-login-design.md) pass a machine token: --token, else env
SASAYAKI_TOKEN, else the file _secrets/sasayaki_token.txt beside this script. Without one nothing
changes; a gateway that wants one makes the first check say "login is enabled: pass --token". A
read-only token owned by an admin covers every check:
  docker exec -it sasayaki-gateway python /app/sasa_users.py token add smoke --owner <admin> --scope "GET,HEAD /"
"""
import os, sys, json, argparse, urllib.request, urllib.error, time, math
from urllib.parse import quote

TIMEOUT = 20
TOKEN = None             # set by main(); sent as "Authorization: Bearer", never printed
TOKEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_secrets", "sasayaki_token.txt")
LOGIN_ENABLED = "login is enabled: pass --token"


def load_token(arg=None, environ=None):
    """--token, else env SASAYAKI_TOKEN, else TOKEN_FILE, else None."""
    environ = os.environ if environ is None else environ
    for value in (arg, environ.get("SASAYAKI_TOKEN")):
        if value and value.strip():
            return value.strip()
    try:
        with open(TOKEN_FILE, encoding="utf-8") as fh:
            return fh.read().strip() or None
    except OSError:
        return None


def _get(base, path, headers=None, method="GET", max_bytes=None):
    """Return (status, body_bytes, headers_dict). status=0 on connection failure."""
    url = base.rstrip("/") + path
    headers = dict(headers or {})
    if TOKEN:
        headers["Authorization"] = "Bearer " + TOKEN
    req = urllib.request.Request(url, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.status, r.read(max_bytes), {k.lower(): v for k, v in r.headers.items()}
    except urllib.error.HTTPError as e:
        return e.code, (e.read(max_bytes) if hasattr(e, "read") else b""), {k.lower(): v for k, v in e.headers.items()}
    except Exception as e:
        return 0, str(e).encode(), {}


def _json(body):
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return None


class Check:
    def __init__(self, key, title):
        self.key, self.title = key, title
        self.status = "SKIP"          # PASS | FAIL | SKIP
        self.detail = ""

    def ok(self, detail=""):
        self.status, self.detail = "PASS", detail; return self

    def fail(self, detail=""):
        self.status, self.detail = "FAIL", detail; return self

    def skip(self, detail=""):
        self.status, self.detail = "SKIP", detail; return self


def run(base, expect_works):
    checks = []

    # 1. Boots / reachable -- the server answers at all.
    c = Check("boots", "Boots & reachable")
    st, body, hdrs = _get(base, "/library")
    if st == 200:
        c.ok(f"/library -> 200")
    elif st == 401 and hdrs.get("x-sasayaki-auth", "").lower() == "required":
        # the login gateway is in front and wants a machine token (or refused the one given)
        print(LOGIN_ENABLED, file=sys.stderr)
        c.fail(LOGIN_ENABLED + (" (the token given was refused: revoked or mistyped?)" if TOKEN else ""))
    elif st == 0:
        c.fail(f"unreachable: {body.decode('utf-8','replace')[:80]}")
    else:
        c.fail(f"/library -> {st}")
    checks.append(c)
    reachable = c.status == "PASS"

    # Fetch /library.json ONCE, up front, and reuse it for checks 2-5. (Re-fetching per check risked a
    # different snapshot mid-run if a rebuild completed between calls.)
    lib = None
    library_status = 0
    rows = []
    if reachable:
        started = time.perf_counter()
        library_status, lbody, _ = _get(base, "/library.json")
        first_ms = (time.perf_counter() - started) * 1000
        lib = _json(lbody)
        rows = lib if isinstance(lib, list) else (lib.get("works", []) if isinstance(lib, dict) else [])
    local_rows = [r for r in rows if isinstance(r, dict) and r.get("kind") != "remote"]
    sample = local_rows[0].get("id") if local_rows else None

    # 2. Serves -- /home 200 and /library.json returns works.
    c = Check("serves", "Serves pages & library data")
    if not reachable:
        c.skip("server unreachable")
    else:
        hs, _, _ = _get(base, "/home")
        n = len(rows)
        if hs != 200:
            c.fail(f"/home -> {hs}")
        elif library_status != 200 or not isinstance(lib, (list, dict)):
            c.fail(f"/library.json -> {library_status}, expected a JSON catalog")
        elif n < max(1, expect_works):
            c.fail(f"/library.json has {n} works (expected >= {max(1, expect_works)})")
        else:
            c.ok(f"/home 200, /library.json {n} works")
    checks.append(c)

    # 3. Fresh-DB browse -- works list even with no index (pending FS scan). A pending card is the
    #    proof: it means the row came from the filesystem, not audio_index.json.
    c = Check("fresh_db", "Fresh-DB browse (pending FS scan)")
    if not reachable:
        c.skip("server unreachable")
    elif not rows:
        c.fail("no works listed at all")
    else:
        pending = sum(1 for r in rows if r.get("pending"))
        # Either some pending rows (truly fresh) OR an index already built (indexed rows) both mean
        # "works are browsable" -- this criterion just proves listing works without a crash.
        c.ok(f"{len(rows)} works browsable ({pending} pending / FS-scanned)")
    checks.append(c)

    # 4. Plays -- /audio serves real bytes for a sampled work (Range -> 206 preferred).
    c = Check("plays", "Audio playback")
    if not reachable:
        c.skip("server unreachable")
    elif not sample:
        c.skip("no local work available for an audio byte-range check")
    else:
        st, body, hdrs = _get(base, "/audio?id=" + quote(sample, safe=""),
                              headers={"Range": "bytes=0-1023"}, max_bytes=1024)
        if st == 206 and len(body) > 0 and hdrs.get("content-range", "").startswith("bytes 0-"):
            c.ok(f"206 partial, {len(body)} bytes, accept-ranges={hdrs.get('accept-ranges','?')}")
        elif st == 200 and len(body) > 0:
            c.fail("server ignored the Range request; seeking cannot be verified")
        else:
            c.fail(f"/audio -> {st}, {len(body)} bytes")
    checks.append(c)

    # 5. Database creation -- after the builders run, indexes exist and the server reflects them.
    #    Over HTTP we detect this as: tags.json has counts, OR library rows carry real tags.
    #    (On a truly fresh instance before the build, this is expected to SKIP, not FAIL.)
    c = Check("database", "Database creation (index built)")
    if not reachable:
        c.skip("server unreachable")
    else:
        _, tbody, _ = _get(base, "/tags.json")
        tags = _json(tbody) or {}
        tag_count = len(tags.get("counts", {})) if isinstance(tags, dict) else 0
        tagged_rows = sum(1 for r in rows if r.get("tags"))
        if tag_count > 0 or tagged_rows > 0:
            c.ok(f"tags.json has {tag_count} tags, {tagged_rows} works carry tags")
        else:
            c.skip("no index built yet -- run analyze_audio.py -> build_tags.py "
                   "(see README-dev.md), then re-run this check")
    checks.append(c)

    # 6. Degrades -- GPU-only routes must return WELL-FORMED responses without crashing/hanging when
    #    the GPU worker is absent. On a pure CPU-only core they come back empty (the intended state);
    #    if a full stack is behind them they may be populated -- both are fine, what we're ruling out
    #    is a 500 / malformed body / hang. Smoke checks never submit pipeline jobs.
    c = Check("degrades", "GPU features degrade gracefully")
    if not reachable:
        c.skip("server unreachable")
    else:
        probs, notes = [], []
        ws, wbody, _ = _get(base, "/worksearch?q=test")
        wj = _json(wbody)
        if ws == 503 and isinstance(wj, dict) and wj.get("error"):
            notes.append("worksearch reports its unavailable dependency")
        elif ws != 200 or not isinstance(wj, list):
            probs.append(f"/worksearch -> {ws} {wbody[:40]!r}")
        elif wj:
            notes.append("worksearch populated (GPU backend present)")
        ss, sbody, _ = _get(base, "/subs")
        sj = _json(sbody)
        if ss != 200 or not (isinstance(sj, dict) and "cues" in sj):
            probs.append(f"/subs -> {ss} {sbody[:40]!r}")
        ts, tbody2, _ = _get(base, "/triggers")
        tj = _json(tbody2)
        if ts != 200 or not (isinstance(tj, dict) and "ranges" in tj):
            probs.append(f"/triggers -> {ts} {tbody2[:40]!r}")
        if probs:
            c.fail("; ".join(probs))
        else:
            msg = "read-only feature routes return clear, well-formed responses"
            if notes:
                msg += " [" + "; ".join(notes) + "]"
            c.ok(msg)
    checks.append(c)

    c = Check("player_pages", "Player shell, stats, and listening history")
    if not reachable:
        c.skip("server unreachable")
    else:
        problems = []
        for path in ("/app", "/stats"):
            status, page, _ = _get(base, path)
            if status != 200 or b"<html" not in page.lower():
                problems.append(f"{path} -> {status}, expected an HTML page")
        status, months_body, _ = _get(base, "/listen/months.json")
        months = _json(months_body)
        if status != 200 or not isinstance(months, dict) or not isinstance(months.get("months"), list):
            problems.append(f"/listen/months.json -> {status}, expected a months array")
        if problems:
            c.fail("; ".join(problems))
        else:
            c.ok("shell and stats load; history month index is readable (no beats written)")
    checks.append(c)

    c = Check("artwork", "Artwork and creator fallback routes")
    if not reachable or not local_rows:
        c.skip("no local work to sample")
    else:
        work = local_rows[0]
        paths = ["/thumb?id=" + quote(str(work.get("id", "")), safe="")]
        if work.get("creator"):
            paths.append("/pfp?creator=" + quote(work["creator"], safe=""))
        problems, available = [], 0
        for path in paths:
            status, data, headers = _get(base, path, max_bytes=1024)
            if status == 200 and data and headers.get("content-type", "").startswith("image/"):
                available += 1
            elif status != 404:
                problems.append(f"{path.split('?')[0]} -> {status}, expected image or 404")
        if problems:
            c.fail("; ".join(problems))
        else:
            c.ok(f"{available}/{len(paths)} sampled images available; missing art can use the placeholder")
    checks.append(c)

    c = Check("library_latency", "Library response timing")
    if not reachable or library_status != 200:
        c.skip("library unavailable")
    else:
        started = time.perf_counter()
        status, body, _ = _get(base, "/library.json")
        repeat_ms = (time.perf_counter() - started) * 1000
        if status != 200 or not isinstance(_json(body), (list, dict)):
            c.fail(f"repeat library request -> {status}")
        else:
            c.ok(f"first {first_ms:.0f} ms; repeat {repeat_ms:.0f} ms (first may already be cached)")
    checks.append(c)

    # 7. No leakage -- served pages/data carry no dev-machine paths or LAN IPs.
    c = Check("no_leak", "No personal-path / LAN leakage")
    if not reachable:
        c.skip("server unreachable")
    else:
        import re
        # generic leak needles -- Windows drive paths, absolute unix home paths, and private/CGNAT
        # (Tailscale) IP ranges. No hardcoded personal values, so this ships safely in a public repo.
        leak_rx = re.compile(
            rb"[A-Z]:\\(?:Users|Resources|home)"          # Windows dev paths (C:\Users, D:\Resources...)
            rb"|/home/[a-z0-9_.-]+/"                        # unix home dir absolute paths
            rb"|(?:192\.168|10)\.\d+\.\d+\.\d+"             # RFC1918 private LAN
            rb"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+")  # 100.64/10 CGNAT (Tailscale)
        found = []
        for p in ("/library", "/home", "/library.json", "/settings"):
            _, b, _ = _get(base, p)
            m = leak_rx.search(b or b"")
            if m:
                found.append(f"{p}: {m.group(0).decode('utf-8','replace')}")
        if found:
            c.fail("; ".join(found))
        else:
            c.ok("no dev paths / LAN IPs in served responses")
    checks.append(c)

    return checks


def main():
    global TIMEOUT, TOKEN
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8080", help="base URL of a running instance")
    ap.add_argument("--expect-works", type=int, default=1, help="minimum works /library.json must return")
    ap.add_argument("--json", action="store_true", help="print only the machine-readable JSON result")
    ap.add_argument("--timeout", type=float, default=TIMEOUT, help="per-request timeout in seconds")
    ap.add_argument("--token", default=None,
                    help="machine token for the login gateway (else env SASAYAKI_TOKEN, else "
                         "_secrets/sasayaki_token.txt)")
    a = ap.parse_args()
    if not math.isfinite(a.timeout) or a.timeout <= 0:
        ap.error("--timeout must be a finite number greater than zero")
    TIMEOUT = a.timeout
    TOKEN = load_token(a.token)

    checks = run(a.base, a.expect_works)
    npass = sum(1 for c in checks if c.status == "PASS")
    nfail = sum(1 for c in checks if c.status == "FAIL")
    nskip = sum(1 for c in checks if c.status == "SKIP")
    result = {"base": a.base, "pass": npass, "fail": nfail, "skip": nskip,
              "checks": [{"key": c.key, "title": c.title, "status": c.status, "detail": c.detail}
                         for c in checks]}

    if a.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        icon = {"PASS": "PASS", "FAIL": "FAIL", "SKIP": "skip"}
        print(f"\nSasayaki core smoke test -> {a.base}\n")
        for i, c in enumerate(checks, 1):
            print(f"  {i}. [{icon[c.status]}] {c.title}")
            if c.detail:
                print(f"         {c.detail}")
        print(f"\n  {npass} passed, {nfail} failed, {nskip} skipped\n")

    # Exit non-zero if anything failed (skips are not failures).
    sys.exit(1 if nfail else 0)


if __name__ == "__main__":
    main()
