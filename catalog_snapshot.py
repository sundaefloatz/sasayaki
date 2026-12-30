"""Read-only, bounded filesystem inputs for the PowerShell catalog assembler."""
import argparse
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
import os
from pathlib import Path
import re
import sys

MEDIA_EXTENSIONS = {'.m4a','.mp3','.wav','.flac','.opus','.ogg','.mp4','.mkv','.webm','.aac','.wma','.mov','.avi','.m4v','.ts'}
DERIVED_SUB = re.compile(r'(?:(?:official|claude|rseg)\.)?(?:ja|en|zh|ko)\.srt', re.I)
SIBLING_SUB = re.compile(r'(.+)\.(?:ja|en|zh|ko)\.srt', re.I)
SKIP = {'sasayaki','the owner 2','covers','models','fonts'}

def allowed_creator(name):
    return bool(name) and not name.startswith(('_','.')) and name.casefold() not in SKIP

def _has_sibling_media(subtitle, stems, root_is_dlsite):
    stem = subtitle.rsplit('.', 2)[0]
    if os.path.normcase(stem) in stems:
        return True  # Plain sidecar, even if the media stem itself ends in a tier.
    base, tier = os.path.splitext(stem)
    tier = os.path.normcase(tier)
    tier_allowed = tier == '.official' or (
        tier in ('.claude', '.rseg') and not root_is_dlsite and 'DLsite' not in base
    )
    return tier_allowed and os.path.normcase(base) in stems

def build_snapshot(root, data, workers=8, scan_derived=True):
    """scan_derived=False lists media only: no walk of <data>/derived, so an unreadable derived
    folder cannot fail a caller that only wants the media list (library_doctor's thumb sweep)."""
    root = Path(root).resolve()
    root_is_dlsite = 'DLsite' in str(root)
    derived = Path(data).resolve() / 'derived' if scan_derived else None
    media = []
    subtitles = []
    profiles = {}
    errors = []
    pending = deque()
    # Discover only actual creator roots. Never inspect source contents or follow links.
    with os.scandir(root) as entries:
        for entry in entries:
            if allowed_creator(entry.name) and entry.is_dir(follow_symlinks=False):
                pending.append(('media', Path(entry.path)))
    if derived is not None and derived.is_dir():
        pending.append(('derived', derived))

    def scan(item):
        kind, directory = item
        directories, files, subs, triggers, failures = [], [], [], {}, []
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name.startswith('.'):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        directories.append((kind, Path(entry.path)))
                    elif entry.is_file(follow_symlinks=False):
                        path = Path(entry.path)
                        if kind == 'media':
                            if path.suffix.lower() in MEDIA_EXTENSIONS and '.subbed.' not in entry.name.lower():
                                files.append(path.relative_to(root).as_posix())
                            elif scan_derived and path.suffix.lower() == '.srt' and SIBLING_SUB.fullmatch(entry.name):
                                subs.append(path.relative_to(root).as_posix())
                        elif DERIVED_SUB.fullmatch(entry.name):
                            subs.append(path.relative_to(derived).as_posix())
                        elif entry.name == 'triggers.json':
                            try:
                                with path.open(encoding='utf-8-sig') as source:
                                    profile = json.load(source).get('profile')
                                if isinstance(profile, dict):
                                    triggers[path.parent.relative_to(derived).as_posix()] = profile
                            except (OSError, ValueError, AttributeError):
                                # A missing/malformed optional profile does not hide playable media.
                                pass
            if kind == 'media' and subs:
                # Only sidecars that the subtitle resolver can serve count.
                stems = {os.path.normcase(os.path.splitext(f)[0]) for f in files}
                subs = [s for s in subs if _has_sibling_media(s, stems, root_is_dlsite)]
        except OSError:
            failures.append(kind)
        return directories, files, subs, triggers, failures

    with ThreadPoolExecutor(max_workers=max(1,min(8,workers))) as pool:
        running = set()
        while pending or running:
            while pending and len(running) < max(1,min(8,workers)):
                running.add(pool.submit(scan, pending.popleft()))
            completed, running = wait(running, return_when=FIRST_COMPLETED)
            for task in completed:
                dirs, files, subs, triggers, failures = task.result()
                pending.extend(dirs); media.extend(files); subtitles.extend(subs)
                profiles.update(triggers); errors.extend(failures)
    if errors:
        raise OSError('catalog snapshot could not read every source directory')
    return {'media':sorted(media), 'subtitles':sorted(subtitles), 'profiles':profiles}

if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True)
    parser.add_argument('--data', required=True)
    args=parser.parse_args()
    try:
        result=build_snapshot(args.root,args.data)
        print(json.dumps(result,ensure_ascii=False,separators=(',',':'),allow_nan=False))
    except (OSError,ValueError) as exc:
        print('catalog snapshot unavailable: '+type(exc).__name__,file=sys.stderr)
        sys.exit(1)