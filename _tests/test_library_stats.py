"""Invented filesystem fixtures only; no real media, research, model or ffprobe calls."""
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import library_inventory as inventory
import library_stats as stats


class LibraryStatsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root, self.data, self.wiki, self.out = [self.base / name for name in ('media', 'data', 'research', 'published')]
        for path in (self.root, self.data, self.wiki, self.out):
            path.mkdir()
        self.env = patch.dict(os.environ, {'SASAYAKI_ROOT': str(self.base / 'incorrect-root'),
                                          'SASAYAKI_DATA': str(self.data), 'SASAYAKI_WIKI': str(self.wiki)})
        self.env.start(); self.addCleanup(self.env.stop)
        self.audio = self.write(self.root / 'Creator' / 'Track01.wav', b'synthetic audio')
        self.dlsite = self.write(self.root / 'DLsite' / 'Audio' / 'Circle' / 'Product1' / 'CD1' / 'Track01.wav', b'dlsite fixture')

    def write(self, path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        return path

    def build(self, **options):
        with redirect_stdout(io.StringIO()):
            return stats.build(str(self.root), str(self.out), **options)

    def outputs(self):
        names = ('catalog.json', 'stats.json', 'STATS.md', inventory.RECEIPT_NAME)
        return {name: (self.out / name).read_bytes() for name in names}

    def catalog(self):
        return json.loads((self.out / 'catalog.json').read_text(encoding='utf-8'))

    def subtitle(self, media, kind):
        inventory.configure_paths(self.root)
        return self.write(Path(stats.paths.art(str(media), kind)), b'1\n00:00:00,000 --> 00:00:01,000\nInvented\n\n' * 4)

    def test_actual_cli_includes_dlsite_and_binds_cli_root_without_using_out_as_research(self):
        self.subtitle(self.dlsite, 'official.ja.srt')
        self.write(self.wiki / 'DLsite' / 'Track01.md', b'Invented research, never a real work.')
        self.write(self.wiki / 'DLsite' / '_profile.md', b'Invented profile.')
        result = subprocess.run([sys.executable, str(Path(stats.__file__)), '--root', str(self.root), '--out', str(self.out)],
                                capture_output=True, text=True, encoding='utf-8', timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = self.catalog()
        self.assertEqual({row['creator'] for row in rows}, {'Creator', 'DLsite'})
        dlsite = next(row for row in rows if row['creator'] == 'DLsite')
        self.assertTrue(dlsite['ja']); self.assertTrue(dlsite['official']); self.assertTrue(dlsite['wiki'])
        self.assertIn('#AI_written', (self.out / 'STATS.md').read_text(encoding='utf-8'))
        receipt = json.loads((self.out / inventory.RECEIPT_NAME).read_text())
        self.assertEqual(receipt['inventory']['root'], str(self.root))
        self.assertEqual(receipt['inventory']['wiki'], str(self.wiki))
        self.assertEqual(receipt['inventory'], inventory.snapshot(self.root))
        for name, digest in receipt['artifacts'].items():
            self.assertEqual(hashlib.sha256((self.out / name).read_bytes()).hexdigest(), digest)

    def test_filter_parity_and_explicit_dlsite_exclusion(self):
        for rel in ('models/no.wav', 'covers/no.mp3', 'fonts/no.mp4', 'the owner 2/no.wav',
                    '.hidden/no.wav', '_staging/no.wav', 'Creator/_aw_benchmark/no.wav',
                    'Creator/clip.SUBBED.MKV', 'Creator/clip.subbed.mp4', 'loose-root.wav'):
            self.write(self.root / rel, b'not a catalog work')
        before = inventory.snapshot(self.root)
        self.assertEqual(set(before['files']), {'Creator/Track01.wav', 'DLsite/Audio/Circle/Product1/CD1/Track01.wav'})
        self.build()
        self.assertEqual(len(self.catalog()), len(before['files']))
        self.build(include_dlsite=False)
        self.assertEqual([row['creator'] for row in self.catalog()], ['Creator'])

    def test_relevant_metadata_changes_refresh_but_outputs_and_operational_files_do_not(self):
        first = self.build()['inventory']
        self.assertEqual(inventory.snapshot(self.root), first)
        sub = self.subtitle(self.audio, 'rseg.ja.srt')
        self.assertNotEqual(inventory.snapshot(self.root), first)
        self.build()
        self.assertTrue(next(row for row in self.catalog() if row['creator'] == 'Creator')['ja'])
        old = inventory.snapshot(self.root)
        sub.write_bytes(b'one incomplete synthetic subtitle')
        self.assertNotEqual(inventory.snapshot(self.root), old)
        self.build()
        self.assertFalse(next(row for row in self.catalog() if row['creator'] == 'Creator')['ja'])
        sub.unlink()
        legacy = self.write(self.audio.with_suffix('.en.srt'), b'Invented English sidecar')
        self.build()
        self.assertTrue(next(row for row in self.catalog() if row['creator'] == 'Creator')['en'])
        old = inventory.snapshot(self.root); legacy.unlink()
        self.assertNotEqual(inventory.snapshot(self.root), old)
        self.build()
        self.assertFalse(next(row for row in self.catalog() if row['creator'] == 'Creator')['en'])
        old = inventory.snapshot(self.root)
        for rel in ('catalog.json', 'stats.json', 'STATS.md', 'catalog.build.json', 'catalog.build.lock',
                    'Creator/worker.log', 'thumbs/random.png'):
            self.write(self.wiki / rel, b'operational fixture only')
        self.write(self.data / 'derived' / 'Creator' / 'Track01' / 'progress.json', b'{}')
        self.assertEqual(inventory.snapshot(self.root), old)

    def test_cover_profile_and_completed_render_metadata_invalidate(self):
        self.build()
        for path in (self.audio.with_suffix('.png'), self.audio.with_suffix('.subbed.mp4'),
                     self.wiki / 'Creator' / 'Track01.md', self.wiki / 'Creator' / '_overview.md'):
            before = inventory.snapshot(self.root)
            self.write(path, b'invented metadata')
            self.assertNotEqual(inventory.snapshot(self.root), before)
        self.build()
        row = next(row for row in self.catalog() if row['creator'] == 'Creator')
        self.assertTrue(row['cover']); self.assertTrue(row['subbed']); self.assertTrue(row['wiki'])
        self.assertEqual(len(self.catalog()), 2)

    @unittest.skipUnless(os.name == 'posix', 'Linux preserves trailing creator dots and spaces')
    def test_linux_community_creator_preserves_trailing_characters_for_metadata_freshness(self):
        creator = 'Fixture Creator. '
        audio = self.write(self.root / creator / 'Album' / 'Sample.wav', b'invented audio')
        before = self.build()['inventory']
        subtitle = self.subtitle(audio, 'ja.srt')  # Use the real serving resolver's mirror path.
        current = inventory.snapshot(self.root)
        self.assertNotEqual(current, before)
        self.assertIn('data/derived/' + creator + '/Sample/ja.srt', current['artifacts'])
        self.build()
        self.assertTrue(next(row for row in self.catalog() if row['creator'] == creator)['ja'])
        subtitle.write_bytes(b'An incomplete synthetic subtitle')
        self.assertNotEqual(inventory.snapshot(self.root), current)
        self.build()
        self.assertFalse(next(row for row in self.catalog() if row['creator'] == creator)['ja'])
        current = inventory.snapshot(self.root)
        subtitle.unlink()
        self.assertNotEqual(inventory.snapshot(self.root), current)

    def test_missing_or_unreadable_root_retains_every_previous_artifact(self):
        self.build(); before = self.outputs()
        with self.assertRaises(OSError):
            stats.build(str(self.root / 'missing'), str(self.out))
        self.assertEqual(self.outputs(), before)
        real = inventory.os.scandir
        def unreadable(path):
            if Path(path) == self.root / 'Creator':
                raise PermissionError('Synthetic unreadable creator')
            return real(path)
        with patch.object(inventory.os, 'scandir', side_effect=unreadable), self.assertRaises(OSError):
            self.build()
        self.assertEqual(self.outputs(), before)

    def test_source_change_during_build_does_not_publish(self):
        self.subtitle(self.audio, 'ja.srt')
        self.build(); before = self.outputs()
        real = stats.cues
        def changing(path):
            self.write(self.root / 'Creator' / 'late.wav', b'new synthetic audio')
            return real(path)
        with patch.object(stats, 'cues', side_effect=changing), self.assertRaisesRegex(OSError, 'changed during build'):
            self.build()
        self.assertEqual(self.outputs(), before)

    def test_all_serialization_precedes_publication(self):
        self.build(); before = self.outputs()
        self.write(self.root / 'Creator' / 'next.wav', b'new fixture')
        real = stats._json_bytes
        def broken(value):
            if isinstance(value, dict) and 'summary' in value:
                raise ValueError('Synthetic stats serialization failure')
            return real(value)
        with patch.object(stats, '_json_bytes', side_effect=broken), self.assertRaises(ValueError):
            self.build()
        self.assertEqual(self.outputs(), before)

    def test_second_replace_failure_rolls_back_catalog_stats_report_and_receipt(self):
        self.build(); before = self.outputs()
        self.write(self.root / 'Creator' / 'next.wav', b'new fixture')
        real = stats.os.replace
        count = 0
        def fail_once(source, target):
            nonlocal count
            count += 1
            if count == 2:
                raise OSError('Synthetic publication failure')
            return real(source, target)
        with patch.object(stats.os, 'replace', side_effect=fail_once), self.assertRaises(OSError):
            self.build()
        self.assertGreater(count, 2)  # Rollback performed an actual replacement.
        self.assertEqual(self.outputs(), before)
        self.assertEqual(list(self.out.glob('.catalog-publish-*')), [])

    def test_ordinary_refresh_preserves_cached_durations_without_probing(self):
        cache = {f'{self.audio}|{self.audio.stat().st_size}': 600.0}
        path = self.write(self.out / '.durations.json', json.dumps(cache).encode())
        before = path.read_bytes()
        with patch.object(stats, 'ffprobe_dur', side_effect=AssertionError('Must not probe')) as probe:
            self.build()
            probe.assert_not_called()
        self.assertEqual(path.read_bytes(), before)
        result = json.loads((self.out / 'stats.json').read_text())
        self.assertEqual(result['summary']['totalDuration'], 600)
        self.assertEqual(result['buckets']['5–15m'], 1)
        self.assertEqual(result['buckets']['0–5m'], 0)

    def test_duration_cache_reuses_unchanged_and_reprobes_changed_same_size_file(self):
        with patch.object(stats, 'ffprobe_dur', return_value=60.0) as probe:
            self.build(durations=True)
            self.assertEqual(probe.call_count, 2)
            self.build(durations=True)
            self.assertEqual(probe.call_count, 2)
            stamp = self.audio.stat()
            os.utime(self.audio, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))
            self.build(durations=True)
            self.assertEqual(probe.call_count, 3)

    def test_build_lock_contention_keeps_previous_outputs(self):
        self.build(); before = self.outputs()
        with inventory.build_lock(self.out), self.assertRaises(inventory.BuildLocked):
            self.build()
        self.assertEqual(self.outputs(), before)
        self.build()  # OS ownership is released without deleting/recreating the lock file.

    @unittest.skipUnless(os.name == 'posix', 'POSIX ownership/mode contract')
    def test_publication_preserves_existing_permissions_and_never_adds_world_write(self):
        self.build()
        existing = self.out / 'catalog.json'
        existing.chmod(0o640)
        owner = existing.stat()
        self.build()
        self.assertEqual(stat.S_IMODE(existing.stat().st_mode), 0o640)
        self.assertEqual((existing.stat().st_uid, existing.stat().st_gid), (owner.st_uid, owner.st_gid))
        for name in self.outputs():
            self.assertFalse((self.out / name).stat().st_mode & 0o002)

    def test_linked_ancestor_is_rejected_before_scanning_or_writing(self):
        link = self.base / 'alias'
        try:
            link.symlink_to(self.root, target_is_directory=True)
        except OSError:
            self.skipTest('Host does not permit synthetic symlinks')
        with self.assertRaises(OSError):
            inventory.snapshot(link / 'Creator')
        with self.assertRaises(OSError):
            inventory.check_path(link / 'new-output', allow_missing=True)


if __name__ == '__main__':
    unittest.main()
