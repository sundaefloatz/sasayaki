import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import catalog_snapshot

class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.base=Path(self.temp.name)
        self.root=self.base/'media';self.root.mkdir()
        self.data=self.base/'data';self.data.mkdir()
    def tearDown(self): self.temp.cleanup()
    def file(self, relative, content='fixture'):
        p=self.base/relative;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(content,encoding='utf-8');return p
    def test_filters_and_nested_media(self):
        self.file('media/Creator/nested/old.M4A')
        self.file('media/DLsite/Audio/Circle/Work/track.wav')
        for name in ('_cien_staging','the owner 2','sasayaki','.private'):
            self.file(f'media/{name}/ignored.mp3')
        self.file('media/Creator/.private/hidden.mp3')
        self.file('media/Creator/track.SUBBED.MP4')
        result=catalog_snapshot.build_snapshot(self.root,self.data)
        self.assertEqual(result['media'],['Creator/nested/old.M4A','DLsite/Audio/Circle/Work/track.wav'])
    def test_optional_profiles_subtitles_and_malformed_profile(self):
        self.file('data/derived/Creator/track/ja.srt')
        self.file('data/derived/Creator/track/triggers.json','{"profile":{"rain":12}}')
        self.file('data/derived/Creator/broken/triggers.json','not-json')
        result=catalog_snapshot.build_snapshot(self.root,self.data)
        self.assertEqual(result['subtitles'],['Creator/track/ja.srt'])
        self.assertEqual(result['profiles'],{'Creator/track':{'rain':12}})
    def test_fresh_process_has_no_stale_disk_cache(self):
        media=self.file('media/Creator/track.m4a')
        self.assertIn('Creator/track.m4a',catalog_snapshot.build_snapshot(self.root,self.data)['media'])
        media.unlink();self.file('media/Creator/replacement.m4a')
        self.assertEqual(catalog_snapshot.build_snapshot(self.root,self.data)['media'],['Creator/replacement.m4a'])
    def test_unreadable_tree_fails_instead_of_publishing_incomplete_inventory(self):
        self.file('media/Creator/track.m4a')
        real_scandir=catalog_snapshot.os.scandir
        def scan(path):
            if Path(path).name=='Creator': raise PermissionError('fixture')
            return real_scandir(path)
        with patch.object(catalog_snapshot.os,'scandir',side_effect=scan):
            with self.assertRaises(OSError): catalog_snapshot.build_snapshot(self.root,self.data)
    def test_concurrency_is_capped(self):
        real_pool=catalog_snapshot.ThreadPoolExecutor
        with patch.object(catalog_snapshot,'ThreadPoolExecutor',wraps=real_pool) as pool:
            catalog_snapshot.build_snapshot(self.root,self.data,workers=500)
            pool.assert_called_once_with(max_workers=8)

if __name__=='__main__': unittest.main()