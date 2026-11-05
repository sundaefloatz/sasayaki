#!/usr/bin/env python3
r"""
dlsite_nest_scan.py -- read-only cross-reference between DLsite Nest's local download-tracking
database and Sasayaki's own DLsite product index, surfacing a gap report: which DLsite Nest work
codes Sasayaki hasn't resolved into a product entry yet. This is the concretely actionable slice of
"DLsite Nest interop" -- an alternate signal for "what have I actually acquired" alongside the
existing dlsite_grab.py scrape path.

Deliberately does NOT parse LiteDB's binary page/BSON format: no maintained LiteDB-v4 Python reader
exists, and hand-rolling one under time pressure risks silently misreading the layout (wrong offsets
read as plausible-looking garbage is worse than not reading at all). RJ/BJ work codes are literal
ASCII substrings inside LiteDB's BSON string values regardless of surrounding structure, so a raw
regex scan over the file's bytes finds every one reliably without needing to understand paging.

  python dlsite_nest_scan.py
"""
import os, re, json
import paths

NEST_DB = os.path.expandvars(r"%APPDATA%\DLsiteNest\dlsite-log.db")
PRODUCTS = os.path.join(paths.WIKI, "DLsite", "_products.json")
CODE_RE = re.compile(rb'[RB]J\d{6,8}')


def nest_codes():
    if not os.path.exists(NEST_DB):
        return set()
    data = open(NEST_DB, "rb").read()
    return {m.decode("ascii") for m in CODE_RE.findall(data)}


def sasayaki_codes():
    try:
        d = json.load(open(PRODUCTS, encoding="utf-8"))
    except Exception:
        return set()
    return {p["rj"] for p in d.get("products", []) if p.get("rj")}


def main():
    nest = nest_codes()
    if not nest:
        print(f"no work codes found in {NEST_DB} (missing, empty, or unreadable) -- nothing to cross-reference yet")
        return
    saya = sasayaki_codes()
    missing = sorted(nest - saya)
    print(f"DLsite Nest tracks {len(nest)} unique work codes; Sasayaki has {len(saya)} RJ-resolved products.")
    print(f"{len(missing)} DLsite Nest code(s) not yet in Sasayaki's product index:")
    for c in missing:
        print(f"  {c}  https://www.dlsite.com/maniax/work/=/product_id/{c}.html")


if __name__ == "__main__":
    main()
