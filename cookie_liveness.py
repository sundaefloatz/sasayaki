#!/usr/bin/env python3
r"""
cookie_liveness.py -- pre-flight liveness for the Netscape cookie files in _secrets/.
Every cookie line carries an `expires` unix timestamp, but until now nothing read it --
stale cookies failed silently mid-grab (or mid-signed-URL-mint) instead of in 0 seconds
up front. This module surfaces expiry per source; acquire.py refuses dead sources and
console.py renders the health strip from it.

Stdlib only (console.py is deliberately zero-dep). Never exposes cookie VALUES --
names, domains and timestamps only, matching acquire.py's standing rule.

  python cookie_liveness.py             # table for every source in the registry
  python cookie_liveness.py --file p    # check one Netscape file directly
  python cookie_liveness.py --selftest  # synthetic-fixture checks

Registry (additive, backward compatible): a source MAY carry `"critical": ["name", ...]`
naming its login-critical cookies; liveness then keys on those instead of min-over-all.
"""
import os, sys, json, time, argparse, tempfile

SUB = os.path.dirname(os.path.abspath(__file__))
REG = os.path.join(SUB, "_secrets", "cookie_registry.json")

EXPIRING_DAYS = 7      # persistent cookie expiring within this -> "expiring"
SESSION_STALE_DAYS = 30  # session-only file older than this -> warn (age heuristic)

# Infrastructure cookies with minutes-scale TTLs (Cloudflare bot-mgmt, DDoS-guard,
# YouTube GPS, per-visit CSRF). ALWAYS expired in any export -- keying liveness on
# them marks every source dead within the hour. Excluded from the default min-expiry;
# a source's `critical` list overrides all of this.
_EPHEMERAL = {"__cf_bm", "_cfuvid", "GPS", "XSRF-TOKEN"}
_EPHEMERAL_PREFIXES = ("__ddg",)


def _ephemeral(name):
    return name in _EPHEMERAL or name.startswith(_EPHEMERAL_PREFIXES)


def parse_netscape(path):
    """Parse a Netscape cookies.txt into [{domain, name, expires, secure}]. Values are
    parsed past but never returned. Manual parse, not MozillaCookieJar -- the stdlib jar
    silently drops session cookies (expires==0) and we specifically want to REPORT them.
    `#HttpOnly_`-prefixed lines are real cookies, not comments."""
    out = []
    for ln in open(path, encoding="utf-8", errors="ignore"):
        ln = ln.rstrip("\n")
        if ln.startswith("#HttpOnly_"):
            ln = ln[len("#HttpOnly_"):]
        elif not ln.strip() or ln.lstrip().startswith("#"):
            continue
        parts = ln.split("\t")
        if len(parts) < 7:
            continue
        domain, _flag, _path, secure, expires, name = parts[:6]
        try:
            exp = int(float(expires))
        except ValueError:
            continue
        out.append({"domain": domain, "name": name, "expires": exp,
                    "secure": secure.upper() == "TRUE"})
    return out


def check_source(reg, src, now=None):
    """Liveness verdict for one registry source. Returns a dict with:
    status: ok | expiring | dead | session-only | missing
    plus present/file_age_days/cookie_count/session_only_count/min_expiry/min_expiry_name/
    expired (names)/warn (human hint or None)."""
    now = time.time() if now is None else now
    s = reg["sources"][src]
    ck = os.path.join(SUB, reg["vault"].replace("/", os.sep), s["cookie"])
    r = {"source": src, "present": os.path.exists(ck), "file_age_days": None,
         "cookie_count": 0, "session_only_count": 0, "min_expiry": None,
         "min_expiry_name": None, "expired": [], "status": "missing", "warn": None}
    if not r["present"]:
        r["warn"] = f"no cookie file ({s['cookie']}) -- export from browser first"
        return r
    r["file_age_days"] = round((now - os.path.getmtime(ck)) / 86400, 1)
    cookies = parse_netscape(ck)
    r["cookie_count"] = len(cookies)
    persistent = [c for c in cookies if c["expires"] > 0]
    r["session_only_count"] = len(cookies) - len(persistent)

    critical = s.get("critical")
    if critical:
        # ANY-of semantics, matching dlsite_grab's own login check (dlloginjp OR
        # loginchecked): one live critical cookie proves the login. Judge by the
        # BEST-lived critical cookie present.
        found = [c for c in persistent if c["name"] in critical]
        if not found:
            r["status"] = "dead"
            r["warn"] = (f"no critical cookie present ({', '.join(critical)}) -- re-export")
            return r
        best = max(found, key=lambda c: c["expires"])
        r["min_expiry"] = best["expires"]
        r["min_expiry_name"] = best["name"]
        r["expired"] = sorted(c["name"] for c in found if c["expires"] <= now)
        if best["expires"] <= now:
            r["status"] = "dead"
            r["warn"] = f"'{best['name']}' expired {_when(best['expires'])} -- re-export from browser"
        elif best["expires"] <= now + EXPIRING_DAYS * 86400:
            r["status"] = "expiring"
            r["warn"] = f"'{best['name']}' expires {_when(best['expires'])} -- re-export soon"
        else:
            r["status"] = "ok"
        return r

    considered = [c for c in persistent if not _ephemeral(c["name"])]

    if not considered:
        # nothing persistent to judge by -- fall back to file age
        r["status"] = "session-only"
        if r["file_age_days"] > SESSION_STALE_DAYS:
            r["warn"] = (f"session cookies only, file is {r['file_age_days']:.0f}d old "
                         f"(>{SESSION_STALE_DAYS}d) -- likely stale, re-export")
        return r

    worst = min(considered, key=lambda c: c["expires"])
    r["min_expiry"] = worst["expires"]
    r["min_expiry_name"] = worst["name"]
    r["expired"] = sorted(c["name"] for c in considered if c["expires"] <= now)
    if worst["expires"] <= now:
        r["status"] = "dead"
        r["warn"] = f"'{worst['name']}' expired {_when(worst['expires'])} -- re-export from browser"
    elif worst["expires"] <= now + EXPIRING_DAYS * 86400:
        r["status"] = "expiring"
        r["warn"] = f"'{worst['name']}' expires {_when(worst['expires'])} -- re-export soon"
    else:
        r["status"] = "ok"
    return r


def check_all(reg=None, now=None):
    reg = reg or json.load(open(REG, encoding="utf-8"))
    return [check_source(reg, k, now) for k in reg["sources"]]


def _when(epoch):
    return time.strftime("%Y-%m-%d", time.localtime(epoch))


def _table(rows):
    print("cookie liveness (names/dates only -- values never read):")
    for r in rows:
        exp = _when(r["min_expiry"]) if r["min_expiry"] else "--"
        age = f"{r['file_age_days']:.0f}d" if r["file_age_days"] is not None else "--"
        print(f"  [{r['status']:12}] {r['source']:12} file-age {age:>5}  "
              f"min-expiry {exp} ({r['min_expiry_name'] or '-'})"
              + (f"  !! {r['warn']}" if r["warn"] else ""))


def selftest():
    NOW = 1_800_000_000  # fixed fake 'now' -- no wall-clock dependence
    DAY = 86400
    fx = tempfile.mkdtemp(prefix="cookie_selftest_")
    vault = os.path.join(fx, "_secrets")
    os.makedirs(vault)

    def write(name, lines):
        p = os.path.join(vault, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write("# Netscape HTTP Cookie File\n" + "\n".join(lines) + "\n")
        return p

    def line(domain, name, exp):
        return f"{domain}\tTRUE\t/\tTRUE\t{exp}\t{name}\tREDACTEDVALUE"

    write("ok.txt", [line(".a.com", "sess", NOW + 90 * DAY)])
    write("expiring.txt", [line(".b.com", "sess", NOW + 2 * DAY)])
    write("dead.txt", [line(".c.com", "sess", NOW - DAY), line(".c.com", "other", NOW + 90 * DAY)])
    write("sessonly.txt", [line(".d.com", "s1", 0), "#HttpOnly_.d.com\tTRUE\t/\tTRUE\t0\ts2\tV"])
    write("crit.txt", [line(".e.com", "junk", NOW - DAY), line(".e.com", "login", NOW + 90 * DAY)])
    write("critmissing.txt", [line(".f.com", "junk", NOW + 90 * DAY)])
    write("ephem.txt", [line(".g.com", "__cf_bm", NOW - DAY), line(".g.com", "__ddg9_", NOW - DAY),
                        line(".g.com", "real_sess", NOW + 90 * DAY)])
    write("critany.txt", [line(".h.com", "loginchecked", NOW + 90 * DAY)])

    reg = {"vault": vault, "sources": {
        "ok":          {"cookie": "ok.txt"},
        "expiring":    {"cookie": "expiring.txt"},
        "dead":        {"cookie": "dead.txt"},
        "sessonly":    {"cookie": "sessonly.txt"},
        "crit":        {"cookie": "crit.txt", "critical": ["login"]},
        "critmissing": {"cookie": "critmissing.txt", "critical": ["login"]},
        "missing":     {"cookie": "nope.txt"},
        "ephem":       {"cookie": "ephem.txt"},
        "critany":     {"cookie": "critany.txt", "critical": ["dlloginjp", "loginchecked"]},
    }}
    # vault path in check_source joins SUB + vault; use absolute vault by faking reg["vault"]
    # relative to SUB is wrong here -- patch: pass through os.path.join(SUB, abs) == abs on Windows? No.
    # Instead selftest calls check_source with a reg whose vault is absolute; os.path.join(SUB, abs)
    # returns abs (posix/nt: join with an absolute second arg discards the first). Verified semantics.
    checks = [
        ("ok", "ok"), ("expiring", "expiring"), ("dead", "dead"),
        ("sessonly", "session-only"), ("crit", "ok"), ("critmissing", "dead"),
        ("missing", "missing"),
        ("ephem", "ok"),        # expired __cf_bm/__ddg must NOT poison the verdict
        ("critany", "ok"),      # ANY-of: one live critical cookie proves login
    ]
    fails = 0
    for src, want in checks:
        got = check_source(reg, src, now=NOW)["status"]
        tag = "ok" if got == want else "FAIL"
        if got != want:
            fails += 1
        print(f"  [{tag}] {src:12} -> {got} (want {want})")
    # dead file: 'other' is fine but min IS the expired one
    d = check_source(reg, "dead", now=NOW)
    assert d["expired"] == ["sess"], d["expired"]
    # crit file: junk is expired but liveness keys on 'login' only
    c = check_source(reg, "crit", now=NOW)
    assert c["min_expiry_name"] == "login", c
    # session-only stale warning kicks in past 30d (mtime is 'now' at creation, so no warn)
    s = check_source(reg, "sessonly", now=NOW + 40 * DAY)
    assert s["warn"] and "stale" in s["warn"], s
    print("selftest:", "PASS" if fails == 0 else f"{fails} FAILURES")
    return 0 if fails == 0 else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default="", help="check one Netscape cookie file directly")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        sys.exit(selftest())
    if a.file:
        cookies = parse_netscape(a.file)
        persistent = [c for c in cookies if c["expires"] > 0]
        exp = min(persistent, key=lambda c: c["expires"]) if persistent else None
        print(f"{len(cookies)} cookies ({len(cookies)-len(persistent)} session-only); "
              + (f"min expiry {_when(exp['expires'])} ({exp['name']})" if exp else "no persistent cookies"))
        return
    _table(check_all())


if __name__ == "__main__":
    main()
