"""LIB-6 container ("scratch") folder creator resolution. Invented filesystem fixtures only --
no real media, research, model or ffprobe calls.

A top-level folder named in settings.json `containers` is a collection, not a creator. The shared
resolver surfaces the real creator inside it; ids/derived paths/subs stay keyed to the folder path.
Every assertion here fails with paths.resolve_creator reverted to the old first-folder rule."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import library_inventory as inventory
import library_stats as stats
import paths


class CreatorResolverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root, self.data, self.wiki, self.out = [self.base / name for name in ('media', 'data', 'research', 'published')]
        for path in (self.root, self.data, self.wiki, self.out):
            path.mkdir()
        self.env = patch.dict(os.environ, {'SASAYAKI_ROOT': str(self.base / 'incorrect-root'),
                                          'SASAYAKI_DATA': str(self.data), 'SASAYAKI_WIKI': str(self.wiki)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.container = 'Sample Collection'
        c = self.container
        self.ascii_work = self.write(self.root / c / 'Archive A' / 'Aki Test' / '2024-01-05 Aki Test Whisper.m4a')
        self.cjk_work = self.write(self.root / c / 'Archive A' / '例音あお' / '2024-02-01 例音あお 耳かき.m4a')
        self.bracket_work = self.write(self.root / c / '2024-03-01 【Vtuber名前】 囁き.m4a')
        self.unsorted_work = self.write(self.root / c / 'Batch 12' / '000001.m4a')
        self.normal_work = self.write(self.root / 'Normal Creator' / '2024-01-01 Normal Creator x.m4a')

    def write(self, path, body=b'synthetic media'):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        return path

    def rel(self, path):
        return str(Path(path).relative_to(self.root)).replace(os.sep, '/')

    def test_resolve_creator_rules(self):
        c = [self.container]
        self.assertEqual(paths.resolve_creator(self.rel(self.normal_work), c), ('Normal Creator', 'top'))
        self.assertEqual(paths.resolve_creator(self.rel(self.ascii_work), c), ('Aki Test', 'folder'))
        self.assertEqual(paths.resolve_creator(self.rel(self.cjk_work), c), ('例音あお', 'folder'))
        self.assertEqual(paths.resolve_creator(self.rel(self.bracket_work), c), ('Vtuber名前', 'filename'))
        self.assertEqual(paths.resolve_creator(self.rel(self.unsorted_work), c),
                         ('Unsorted (Sample Collection)', 'unsorted'))

    def test_resolve_creator_container_gate_and_separator(self):
        # A non-container top folder keeps the old first-folder rule even with the new helper.
        self.assertEqual(paths.resolve_creator(self.rel(self.ascii_work), []), (self.container, 'top'))
        # Either path separator resolves identically (Windows id vs Linux container).
        self.assertEqual(paths.resolve_creator(self.rel(self.ascii_work).replace('/', os.sep), [self.container]),
                         ('Aki Test', 'folder'))
        # Container match is case-insensitive, like the filesystem it describes.
        self.assertEqual(paths.resolve_creator(self.rel(self.ascii_work), ['sample collection']), ('Aki Test', 'folder'))

    def test_resolve_creator_filename_and_tags_fallbacks(self):
        c = [self.container]
        # CV:/CV. credit inside a container filename.
        self.assertEqual(paths.resolve_creator(f'{self.container}/2024-01-05 CV: みどりれい 囁き.m4a', c),
                         ('みどりれい', 'filename'))
        # CV credit preceded by a name char is not a credit: the regex requires a word boundary
        # before CV (QA differential: 'ABCV:foo bar.m4a' diverged when the PS mirror lacked \b).
        self.assertEqual(paths.resolve_creator(f'{self.container}/ABCV:foo bar.m4a', c),
                         ('Unsorted (Sample Collection)', 'unsorted'))
        # date-prefixed ASCII name token directly in the container (no folder clue).
        self.assertEqual(paths.resolve_creator(f'{self.container}/2024-01-05 Aki Test whisper.m4a', c),
                         ('Aki Test', 'filename'))
        # Embedded artist/album-artist tags win over Unsorted when nothing else names a creator.
        self.assertEqual(paths.resolve_creator(self.rel(self.unsorted_work), c, meta={'artist': 'Tag Creator'}),
                         ('Tag Creator', 'tags'))
        self.assertEqual(paths.resolve_creator(self.rel(self.unsorted_work), c, meta={'albumArtist': 'Tag Album'}),
                         ('Tag Album', 'tags'))

    def test_resolve_creator_folder_must_be_confirmed_by_filename(self):
        # A folder name is NOT trusted unless the filename corroborates it: 'Whisper' must not match
        # the longer filename token 'Whisperbox', so it falls through to the filename rule instead.
        got = paths.resolve_creator(f'{self.container}/Archive/Whisper/2024-01-05 Whisperbox x.m4a', [self.container])
        self.assertNotEqual(got, ('Whisper', 'folder'))
        self.assertEqual(got, ('Whisperbox', 'filename'))
        # A real confirmation still wins (folder name appears as a delimited token).
        self.assertEqual(paths.resolve_creator(f'{self.container}/Archive/Whisper/2024-01-05 Whisper x.m4a', [self.container]),
                         ('Whisper', 'folder'))

    def test_container_suggestion_advisory_only(self):
        # 5 subfolders each holding media, no direct audio -> suggested as a collection folder.
        for i in range(1, 6):
            self.write(self.root / 'CollectionZ' / f'Sub{i}' / 'work.m4a')
        # not suggested: direct audio present
        self.write(self.root / 'DirectMedia' / 'work.m4a')
        # not suggested: fewer than 5 subfolders holding media
        for i in range(1, 3):
            self.write(self.root / 'FewSubs' / f'S{i}' / 'work.m4a')
        # configured containers are confirmed, never re-suggested
        for i in range(1, 6):
            self.write(self.root / 'Configured Coll' / f'S{i}' / 'work.m4a')
        (self.data / 'settings.json').write_text(json.dumps({'containers': ['Configured Coll']}), encoding='utf-8')
        self.assertEqual(paths.suggest_containers(root=self.root, data_dir=self.data), ['CollectionZ'])

    def test_library_catalog_resolves_creators_and_keeps_derived_paths(self):
        # Configure the container, then build the catalog; only the displayed creator changes.
        (self.data / 'settings.json').write_text(json.dumps({'containers': [self.container]}), encoding='utf-8')
        inventory.configure_paths(self.root)   # binds paths.DATA/DERIVED to the fixture
        # A sub keyed by the CONTAINER in the derived mirror (the unchanged location).
        sub = self.write(Path(stats.paths.art(str(self.ascii_work), 'ja.srt')),
                         b'1\n00:00:00,000 --> 00:00:01,000\nInvented\n\n' * 4)
        # find_sub/art still resolve for a work inside a container (ids/derived paths/subs unchanged).
        self.assertEqual(stats.paths.find_sub(str(self.ascii_work), 'ja.srt'), str(sub))
        with redirect_stdout(io.StringIO()):
            stats.build(str(self.root), str(self.out))
        rows = {row['creator']: row for row in
                json.loads((self.out / 'catalog.json').read_text(encoding='utf-8'))}
        self.assertEqual(set(rows), {'Aki Test', '例音あお', 'Vtuber名前', 'Unsorted (Sample Collection)', 'Normal Creator'})
        self.assertEqual(rows['Aki Test']['creatorSrc'], 'folder')
        self.assertTrue(rows['Aki Test']['ja'])   # subs still resolve for the container work
        self.assertEqual(rows['Vtuber名前']['creatorSrc'], 'filename')
        self.assertEqual(rows['Unsorted (Sample Collection)']['creatorSrc'], 'unsorted')
        self.assertEqual(rows['Normal Creator']['creatorSrc'], 'top')


if __name__ == '__main__':
    unittest.main()
