#!/usr/bin/env python3
r"""
library_stats.py — build a catalog + asmrchive-style stats for the local archive.

Scans the whole library and records, per work: creator, date, kind (audio/video),
size, and pipeline state (ja / en / learn / cover / subbed / wiki). Then rolls up
the same metrics asmrchive.moe/stats tracks: totals, storage, duration, length
distribution, publication-year distribution, per-creator leaderboard, and
pipeline completion %s. Durations are optional (ffprobe) and cached.

Outputs under --out, or the configured SASAYAKI_WIKI/layout default:
  catalog.json   per-work records (the backbone for stats / export / Jellyfin)
  STATS.md       human-readable report
  .durations.json  ffprobe cache (only with --durations)

Usage:
  python library_stats.py --root "D:\Resources\Media\Music\Asmr"
  python library_stats.py --root "D:\...\Asmr" --durations      # add length stats (slower)
"""
import os, re, json, time, argparse, subprocess, shutil, sys, hashlib, tempfile, stat
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths
import library_inventory as inventory

AUD, VID, IMG = inventory.AUD, inventory.VID, inventory.IMG
DUR_BUCKETS = [('0–5m', 0, 300), ('5–15m', 300, 900), ('15–30m', 900, 1800),
               ('30–60m', 1800, 3600), ('1–2h', 3600, 7200), ('2–4h', 7200, 14400),
               ('4h+', 14400, 1e12)]


def ffprobe_dur(path, ffprobe):
    try:
        out = subprocess.run([ffprobe, '-v', 'error', '-show_entries', 'format=duration',
                              '-of', 'default=nk=1:nw=1', path], capture_output=True, text=True, timeout=60)
        return float(out.stdout.strip())
    except Exception:
        return 0.0


def cues(p):
    with open(p, encoding='utf-8-sig') as source:
        return source.read().count('-->')


def fmt_bytes(n):
    for u in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or u == 'TB':
            return f"{n:.1f}{u}"
        n /= 1024


def fmt_hours(sec):
    return f"{sec/3600:,.1f} h"


def _build(root, out, data, wiki, durations, include_dlsite, before):
    wiki_dir = wiki
    ffprobe = shutil.which('ffprobe') or r'C:\ffmpeg\ffprobe.exe'
    dur_cache = {}
    dcp = inventory.check_path(os.path.join(out, '.durations.json'), allow_missing=True, directory=False)
    try:
        with open(dcp, encoding='utf-8') as source:
            value = json.load(source)
            if isinstance(value, dict):
                dur_cache = value
    except (FileNotFoundError, ValueError):
        pass
    versioned_keys = {key.rsplit('|', 1)[0] for key in dur_cache
                      if isinstance(key, str) and len(key.rsplit('|', 2)) == 3}
    works = []
    # LIB-6: top-level folders named in settings.json `containers` are collections, not creators;
    # resolve the real creator inside them (folder/filename/tags, else "Unsorted (<container>)").
    # Only the displayed/grouped creator changes -- ids and derived paths stay keyed to the folder.
    containers = paths.load_containers(data)
    for rel, stamp in before['files'].items():
        f = os.path.join(root, *rel.split('/'))
        creator, creator_src = paths.resolve_creator(rel, containers)
        ext = os.path.splitext(f)[1].lower()
        base = os.path.splitext(f)[0]
        name = os.path.basename(base)
        m = re.search(r'(20\d{2})[-.](\d{2})[-.](\d{2})|(\d{2})\.(\d{2})\.(\d{2})', name)
        year = ''
        if m:
            year = m.group(1) or ('20' + m.group(6))
        sz = stamp[0]
        key = f"{f}|{sz}|{stamp[1]}"
        legacy = f"{f}|{sz}"
        cached = dur_cache.get(key)
        if cached is None and legacy not in versioned_keys:
            cached = dur_cache.get(legacy)
        dur = cached if isinstance(cached, (int, float)) and cached > 0 else 0.0
        if durations and not dur:
            dur = ffprobe_dur(f, ffprobe)
        if durations:
            dur_cache[key] = dur
            dur_cache.pop(legacy, None)
        # Serving-tier resolution (official > claude > rseg > plain, mirror-first-then-legacy)
        # -- most works now have their ja/en sidecars in the _data mirror, not beside media;
        # a bare sibling-path check under-counts everything the 2026-07/08 migrations moved.
        ja_p = paths.resolve_tier(f, 'ja')
        en_p = paths.resolve_tier(f, 'en')
        learn_p = paths.find_sub(f, 'learn.srt')
        # a real subtitle track shipped WITH the work (creator's own, or a bundled/DLsite
        # script) -- the official.<lang>.srt tier, the mirror's untagged script.srt (from an
        # early script->srt conversion), or (transition) a legacy bare <name>.srt sibling.
        official = bool(
            paths.find_sub(f, 'official.ja.srt') or paths.find_sub(f, 'official.en.srt') or
            paths.find_sub(f, 'official.ko.srt') or paths.find_sub(f, 'script.srt') or
            os.path.exists(os.path.join(os.path.dirname(f), name + '.srt'))
        )
        works.append({
            'creator': creator, 'creatorSrc': creator_src, 'name': name, 'year': year,
            'kind': 'video' if ext in VID else 'audio', 'bytes': sz, 'dur': dur,
            'ja': bool(ja_p) and os.path.getsize(ja_p) > 0 and cues(ja_p) > 3,
            'en': bool(en_p) and os.path.getsize(en_p) > 0,
            'learn': bool(learn_p),
            'cover': any(os.path.exists(os.path.join(os.path.dirname(f), name + e)) for e in IMG),
            'subbed': os.path.exists(base + '.subbed.mp4'),
            'wiki': os.path.exists(os.path.join(wiki_dir, creator, name + '.md')),
            'official': official,
        })

    # ---- rollups ----
    n = len(works)
    creators = sorted({w['creator'] for w in works})
    tot_bytes = sum(w['bytes'] for w in works)
    tot_dur = sum(w['dur'] for w in works)

    def pct(key):
        return (100 * sum(1 for w in works if w[key]) / n) if n else 0
    years = {}
    for w in works:
        if w['year']:
            years[w['year']] = years.get(w['year'], 0) + 1
    buckets = {lbl: 0 for lbl, _, _ in DUR_BUCKETS}
    have_durations = durations or tot_dur > 0
    if have_durations:
        for w in works:
            if w['dur'] <= 0:
                continue  # Unknown durations are not known sub-five-minute works.
            for lbl, lo, hi in DUR_BUCKETS:
                if lo <= w['dur'] < hi:
                    buckets[lbl] += 1; break
    per_creator = []
    for c in creators:
        cw = [w for w in works if w['creator'] == c]
        per_creator.append({'creator': c, 'works': len(cw),
                            'ja': sum(1 for w in cw if w['ja']), 'subbed': sum(1 for w in cw if w['subbed']),
                            'wiki': sum(1 for w in cw if w['wiki']), 'bytes': sum(w['bytes'] for w in cw),
                            'dur': sum(w['dur'] for w in cw)})
    per_creator.sort(key=lambda r: -r['works'])

    # creators that have a profile/overview written by the local AI
    creators_with_wiki = sum(1 for c in creators
                             if os.path.exists(os.path.join(wiki_dir, c, '_profile.md'))
                             or os.path.exists(os.path.join(wiki_dir, c, '_overview.md')))
    pct_creator_wiki = round(100 * creators_with_wiki / len(creators), 1) if creators else 0
    summary = {'totalWorks': n, 'totalCreators': len(creators), 'totalStorage': tot_bytes,
               'totalDuration': tot_dur, 'audio': sum(1 for w in works if w['kind'] == 'audio'),
               'video': sum(1 for w in works if w['kind'] == 'video'),
               'pctJa': round(pct('ja'), 1), 'pctEn': round(pct('en'), 1),
               'pctSubbed': round(pct('subbed'), 1), 'pctWiki': round(pct('wiki'), 1),
               'pctCover': round(pct('cover'), 1),
               'pctOfficial': round(pct('official'), 1), 'officialSubs': sum(1 for w in works if w['official']),
               'creatorsWithWiki': creators_with_wiki, 'pctCreatorWiki': pct_creator_wiki}
    stats = {'summary': summary, 'perCreator': per_creator, 'years': years, 'buckets': buckets}

    # ---- STATS.md ----
    L = [f"# ASMR archive — stats\n\n#AI_written\n\n*generated {time.strftime('%Y-%m-%d %H:%M')} · local catalog of {n} works*\n",
         "## Summary\n",
         f"- **Works:** {n}  ({summary['audio']} audio · {summary['video']} video)",
         f"- **Creators (sources):** {len(creators)}",
         f"- **Storage:** {fmt_bytes(tot_bytes)}"]
    if have_durations:
        L.append(f"- **Duration:** {fmt_hours(tot_dur)}")
    L += [f"- **Transcribed (JA):** {summary['pctJa']}%   ·   **EN:** {summary['pctEn']}%",
          f"- **Subtitled video built:** {summary['pctSubbed']}%   ·   **Cover art:** {summary['pctCover']}%",
          f"- **Researched (wiki):** {summary['pctWiki']}%\n",
          "## By creator\n", "| creator | works | JA | subbed | wiki | size |", "|---|--:|--:|--:|--:|--:|"]
    for r in per_creator:
        L.append(f"| {r['creator']} | {r['works']} | {r['ja']} | {r['subbed']} | {r['wiki']} | {fmt_bytes(r['bytes'])} |")
    if years:
        L += ["\n## By publication year\n"]
        for y in sorted(years):
            L.append(f"- {y}: {years[y]}")
    if have_durations:
        L += ["\n## By length\n"]
        for lbl, _, _ in DUR_BUCKETS:
            L.append(f"- {lbl}: {buckets[lbl]}")
    artifacts = {'catalog.json': _json_bytes(works), 'stats.json': _json_bytes(stats),
                 'STATS.md': ('\n'.join(L) + '\n').encode('utf-8')}
    receipt = {'version': 1, 'inventory': before,
               'artifacts': {name: hashlib.sha256(body).hexdigest() for name, body in artifacts.items()},
               'options': {'durations': bool(durations), 'include_dlsite': bool(include_dlsite)}}
    if durations:
        artifacts['.durations.json'] = _json_bytes(dur_cache)
    artifacts[inventory.RECEIPT_NAME] = _json_bytes(receipt)
    if inventory.snapshot(root, data, wiki, include_dlsite) != before:
        raise OSError('Library inputs changed during build; previous outputs retained')
    publish(out, artifacts)

    print(f"catalog: {n} works, {len(creators)} creators, {fmt_bytes(tot_bytes)}"
          + (f", {fmt_hours(tot_dur)}" if have_durations else ''))
    print(f"  JA {summary['pctJa']}% · EN {summary['pctEn']}% · subbed {summary['pctSubbed']}%"
          f" · cover {summary['pctCover']}% · wiki {summary['pctWiki']}%")
    print(f"  wrote catalog.json, stats.json, STATS.md under {out}")

    return receipt


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8')


def _set_permissions(name, owner, mode):
    if os.name != 'posix':
        return
    try:
        os.chown(name, owner.st_uid, owner.st_gid)
    except PermissionError:
        pass  # Non-root writers may not be allowed to restore an earlier owner.
    os.chmod(name, mode)


def _sync_directory(out):
    if os.name != 'posix':
        return
    descriptor = os.open(out, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def publish(out, artifacts):
    """Stage all bytes, replace individual files atomically, roll back on error.

    Readers can briefly see different generations across files. The receipt is
    replaced last; this is not a multi-file filesystem transaction.
    """
    out = inventory.check_path(out)
    prepared, backups, replaced, keep_backups = {}, {}, [], set()
    def temporary(body, owner, mode):
        fd, name = tempfile.mkstemp(prefix='.catalog-publish-', dir=out)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            _set_permissions(name, owner, mode)
            return name
        except BaseException:
            if os.path.exists(name):
                os.unlink(name)
            raise
    try:
        for name, body in artifacts.items():
            if Path(name).name != name:
                raise ValueError('Catalog artifacts require simple file names')
            target = inventory.check_path(out / name, allow_missing=True, directory=False)
            try:
                owner = target.stat()
                previous = target.read_bytes()
            except FileNotFoundError:
                owner = out.stat()
                previous = None
            mode = stat.S_IMODE(owner.st_mode) if previous is not None else 0o644
            backups[name] = temporary(previous, owner, mode) if previous is not None else None
            prepared[name] = temporary(body, owner, mode & ~0o002)
        try:
            for name, staged in prepared.items():
                os.replace(staged, out / name)
                replaced.append(name)
            _sync_directory(out)
        except BaseException as failure:
            errors = []
            for name in reversed(replaced):
                try:
                    if backups[name] is None:
                        (out / name).unlink()
                    else:
                        os.replace(backups[name], out / name)
                except OSError as error:
                    errors.append(error)
                    if backups[name]:
                        keep_backups.add(backups[name])
            try:
                _sync_directory(out)
            except OSError as error:
                errors.append(error)
            if errors:
                raise OSError('Catalog publication and rollback failed; verify outputs before retry') from failure
            raise
    finally:
        for name in (*prepared.values(), *backups.values()):
            if name and name not in keep_backups and os.path.exists(name):
                os.unlink(name)


def build(root, out=None, durations=False, data=None, wiki=None, include_dlsite=True):
    cfg = inventory.configure_paths(root, data, wiki)
    # Validate inputs before creating output directories or taking the build lock.
    before = inventory.snapshot(**cfg, include_dlsite=include_dlsite)
    out = os.path.abspath(out or cfg['wiki'])
    with inventory.build_lock(out):
        return _build(cfg['root'], out, cfg['data'], cfg['wiki'], durations, include_dlsite, before)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--root', required=True)
    ap.add_argument('--out', default='', help='Publication directory; research input stays at SASAYAKI_WIKI')
    ap.add_argument('--durations', action='store_true', help='Probe missing durations; ordinary refresh reuses cached values')
    include = ap.add_mutually_exclusive_group()
    include.add_argument('--include-dlsite', dest='include_dlsite', action='store_true', default=True)
    include.add_argument('--exclude-dlsite', dest='include_dlsite', action='store_false')
    args = ap.parse_args()
    try:
        build(args.root, args.out, args.durations, include_dlsite=args.include_dlsite)
    except (OSError, ValueError) as error:
        print('Catalog build failed: ' + str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
