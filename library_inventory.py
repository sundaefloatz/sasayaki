"""Strict, metadata-only inputs shared by archive stats and its watchdog."""
from contextlib import contextmanager
import os
from pathlib import Path
import stat

import paths

AUD = {'.mp3', '.m4a', '.flac', '.wav', '.opus', '.aac', '.wma', '.ogg'}
VID = {'.mp4', '.mkv', '.webm', '.mov', '.avi', '.m4v', '.ts'}
IMG = {'.jpg', '.jpeg', '.png', '.webp'}
MEDIA = AUD | VID
RECEIPT_NAME = 'catalog.build.json'
PRIVATE = {'owner_private', 'family_private', 'private_tier'}
ROOT_SKIP = {name.casefold() for name in paths.SKIP} - {'dlsite'}


def check_path(path, allow_missing=False, directory=True):
    """Reject private paths and link/reparse ancestors before accessing content."""
    path = Path(os.path.abspath(path))
    if any(part.casefold() in PRIVATE for part in path.parts):
        raise OSError('Private-vault paths are not library inputs or outputs')
    for current in (*reversed(path.parents), path):
        try:
            info = current.lstat()
        except FileNotFoundError:
            if allow_missing:
                continue
            raise
        if _linked(info):
            raise OSError('Linked library input or output paths are not supported')
        if (current != path or directory) and not stat.S_ISDIR(info.st_mode):
            raise OSError('Library path ancestors must be ordinary directories')
        if current == path and not directory and not stat.S_ISREG(info.st_mode):
            raise OSError('Library artifact must be an ordinary file')
    return path


def config(root, data=None, wiki=None):
    root = os.path.abspath(os.fspath(root))
    base = paths.APP if os.path.isfile(paths._LAYOUT_MARKER) else root
    value = {'root': root,
             'data': os.path.abspath(os.fspath(data or os.environ.get('SASAYAKI_DATA') or os.path.join(base, '_data'))),
             'wiki': os.path.abspath(os.fspath(wiki or os.environ.get('SASAYAKI_WIKI') or os.path.join(base, '_wiki')))}
    for folder in value.values():
        check_path(folder, allow_missing=True)
    return value


def configure_paths(root, data=None, wiki=None):
    """Bind the CLI's effective library, keeping data and research roots independent."""
    value = config(root, data, wiki)
    paths.ROOT, paths.DATA, paths.WIKI = value['root'], value['data'], value['wiki']
    paths.DERIVED = os.path.join(paths.DATA, 'derived')
    paths.CREATORS_DIR = os.path.join(paths.DATA, 'creators')
    return value


def _linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 0x400)


def media_files(root, include_dlsite=True):
    """Yield regular media under creator folders; fail on incomplete traversal.

    No following links, private folders, operation directories, benchmark audio,
    loose root files or generated subbed renders. DLsite is a normal creator root.
    """
    root = check_path(root)
    pending = []
    with os.scandir(root) as entries:
        for entry in entries:
            name = entry.name.casefold()
            if name in ROOT_SKIP | PRIVATE or entry.name.startswith(('_', '.')) or (name == 'dlsite' and not include_dlsite):
                continue
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode) and not _linked(info):
                pending.append(Path(entry.path))
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name.casefold() in PRIVATE or entry.name.startswith('.') or entry.name == '_aw_benchmark':
                    continue
                info = entry.stat(follow_symlinks=False)
                if _linked(info):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(entry.path))
                elif stat.S_ISREG(info.st_mode) and Path(entry.name).suffix.lower() in MEDIA and '.subbed.' not in entry.name.lower():
                    yield Path(entry.path), info


def snapshot(root, data=None, wiki=None, include_dlsite=True):
    """Versioned input inventory; only exact completion inputs are inspected.

    Derived and research trees are not recursively scanned. Generated catalogs,
    receipts, reports, logs and duration caches cannot invalidate this snapshot.
    """
    cfg = config(root, data, wiki)
    root, data, wiki = (Path(cfg[key]) for key in ('root', 'data', 'wiki'))
    records, artifacts, candidates, creators = {}, {}, set(), set()
    for media, info in media_files(root, include_dlsite):
        rel = media.relative_to(root)
        creator, stem = rel.parts[0], media.stem
        creators.add(creator)
        records[rel.as_posix()] = [info.st_size, info.st_mtime_ns]
        # Match paths.art exactly: community creator names are preserved;
        # DLsite sanitizes every mirrored directory component as well as stem.
        mirror_parts = [paths._win_safe(part) for part in rel.parts[:-1]] if creator == 'DLsite' else [creator]
        mirror = Path('derived', *mirror_parts, paths._win_safe(stem))
        kinds = {'ja.srt', 'en.srt', 'learn.srt', 'official.ja.srt', 'official.en.srt', 'official.ko.srt', 'script.srt'}
        if creator != 'DLsite':
            kinds.update({'claude.ja.srt', 'claude.en.srt', 'rseg.ja.srt', 'rseg.en.srt'})
        for kind in kinds:
            candidates.add(('data', mirror / kind))
            candidates.add(('media', rel.with_name(stem + '.' + kind)))
        for suffix in IMG | {'.srt', '.subbed.mp4'}:
            candidates.add(('media', rel.with_name(stem + suffix)))
        candidates.add(('wiki', Path(creator, stem + '.md')))
    for creator in creators:
        for name in ('_profile.md', '_overview.md'):
            candidates.add(('wiki', Path(creator, name)))
    bases = {'media': root, 'data': data, 'wiki': wiki}
    checked = set()
    for namespace, rel in sorted(candidates, key=lambda item: (item[0], item[1].as_posix())):
        if any(part.casefold() in PRIVATE for part in rel.parts):
            raise OSError('Private-vault paths are not completion metadata inputs')
        base = bases[namespace]
        target = base / rel
        # Resolving an expected artifact must not follow a linked parent that
        # the media enumerator itself would refuse to follow.
        for parent in (base, *reversed(target.parent.relative_to(base).parents), target.parent):
            # Relative ancestors above are converted below; deduplicate cheaply.
            parent = parent if parent.is_absolute() else base / parent
            if parent in checked:
                continue
            try:
                info = parent.lstat()
            except FileNotFoundError:
                continue
            if _linked(info) or not stat.S_ISDIR(info.st_mode):
                raise OSError('Completion metadata parent must be an ordinary directory')
            checked.add(parent)
        try:
            info = target.lstat()
        except FileNotFoundError:
            continue
        if _linked(info) or not stat.S_ISREG(info.st_mode):
            raise OSError('Completion metadata must be an ordinary file')
        artifacts[namespace + '/' + rel.as_posix()] = [info.st_size, info.st_mtime_ns]
    return {'version': 2, **cfg, 'include_dlsite': bool(include_dlsite),
            'files': dict(sorted(records.items())), 'artifacts': artifacts}


class BuildLocked(OSError):
    pass


@contextmanager
def build_lock(out):
    """Nonblocking OS-held lock; leave its inode in place across invocations."""
    check_path(out, allow_missing=True)
    os.makedirs(out, exist_ok=True)
    lock_path = check_path(os.path.join(out, 'catalog.build.lock'), allow_missing=True, directory=False)
    with open(lock_path, 'a+b') as lock:
        lock.seek(0, os.SEEK_END)
        if lock.tell() == 0:
            lock.write(b'0'); lock.flush()
        lock.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise BuildLocked('Another catalog builder is active') from error
        try:
            yield
        finally:
            lock.seek(0)
            if os.name == 'nt':
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
