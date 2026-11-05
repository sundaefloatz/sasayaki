#!/usr/bin/env python3
r"""
audit_streams.py -- audit every grabbed stream for the failure modes that produce garbage in the
library, especially Twitcasting grabs that captured the AGE-GATE page (logged out) instead of the
stream. Two independent signals:

  1. AUDIO: dead-silent / near-silent or mostly-silence audio (a gate page has no real audio).
     Read from _wiki/audio_index.json (rmsDb, silenceRatio, durationSec).
  2. THUMBNAIL: the age-gate placeholder is the SAME image across many works -- so any thumbnail
     hash that repeats across >=3 works is a shared placeholder (the gate), not real cover art.
     Hashes whatever /thumb serves for each work.

Writes _wiki/stream_audit.json {flagged:[...], placeholderHashes:[...]} and prints a report. Read-only.

  python audit_streams.py                 # audit all
  python audit_streams.py --host http://localhost:8787
"""
import os, sys, json, argparse, hashlib, urllib.request, collections

SUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUB)
import paths

WIKI = paths.WIKI


def load_index():
    p = os.path.join(WIKI, "audio_index.json")
    raw = open(p, encoding="utf-8").read().replace("-Infinity", "null").replace("Infinity", "null").replace("NaN", "null")
    return json.loads(raw)


def thumb_hash(host, wid):
    try:
        u = host.rstrip("/") + "/thumb?id=" + urllib.request.quote(wid)
        b = urllib.request.urlopen(u, timeout=20).read()
        if len(b) < 100:
            return None
        return hashlib.sha1(b).hexdigest()[:16]
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="http://localhost:8787")
    ap.add_argument("--rms-floor", type=float, default=-55.0, help="rmsDb below this = likely silent/gate")
    ap.add_argument("--silence-max", type=float, default=0.80, help="silenceRatio above this = mostly silence")
    a = ap.parse_args()

    ai = load_index()
    works = [(k, v) for k, v in ai.items() if isinstance(v, dict) and v.get("creator")]
    print(f"auditing {len(works)} works...")

    # pass 1: audio signal
    flagged = {}
    for wid, v in works:
        rms = v.get("rmsDb"); sil = v.get("silenceRatio"); dur = v.get("durationSec")
        reasons = []
        if rms is not None and rms < a.rms_floor:
            reasons.append(f"near-silent ({rms:.0f}dB)")
        if sil is not None and sil > a.silence_max:
            reasons.append(f"mostly silence ({sil:.0%})")
        if dur is not None and dur < 5:
            reasons.append(f"tiny ({dur:.0f}s)")
        if reasons:
            flagged[wid] = {"id": wid, "creator": v.get("creator"), "reasons": reasons,
                            "rmsDb": rms, "silenceRatio": sil, "durationSec": dur}

    # pass 2: thumbnail-placeholder signal (shared age-gate image across many works)
    hashes = {}
    for wid, v in works:
        h = thumb_hash(a.host, wid)
        if h:
            hashes[wid] = h
    counts = collections.Counter(hashes.values())
    placeholders = {h for h, n in counts.items() if n >= 3}   # same image on 3+ works = a placeholder
    for wid, h in hashes.items():
        if h in placeholders:
            f = flagged.setdefault(wid, {"id": wid, "creator": ai[wid].get("creator"), "reasons": [],
                                         "rmsDb": ai[wid].get("rmsDb"), "silenceRatio": ai[wid].get("silenceRatio"),
                                         "durationSec": ai[wid].get("durationSec")})
            f["reasons"].append(f"shared placeholder thumbnail ({counts[h]} works)")
            f["thumbHash"] = h

    out = {"flagged": sorted(flagged.values(), key=lambda x: x["creator"]),
           "placeholderHashes": sorted(placeholders),
           "totalWorks": len(works), "flaggedCount": len(flagged)}
    json.dump(out, open(os.path.join(WIKI, "stream_audit.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    print(f"\n=== FLAGGED: {len(flagged)} / {len(works)} works ===")
    by_creator = collections.Counter(f["creator"] for f in flagged.values())
    for c, n in by_creator.most_common():
        print(f"  {c[:34]:34} {n}")
    print(f"\nshared-placeholder thumbnails: {len(placeholders)} distinct gate image(s)")
    for f in sorted(flagged.values(), key=lambda x: x["creator"])[:12]:
        print(f"  [{f['creator'][:16]:16}] {f['id'].split(chr(92))[-1][:42]:42} :: {', '.join(f['reasons'])}")
    print(f"\nwrote _wiki/stream_audit.json")


if __name__ == "__main__":
    main()
