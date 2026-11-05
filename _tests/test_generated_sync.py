import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import shlex
import base64
import zlib
import re
import unittest
from unittest.mock import patch

import generated_sync as sync

REL='_data/derived/Creator/track/ja.srt'
REL2='_wiki/tags.json'

class GeneratedSyncTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.base=Path(self.temp.name)
  self.pc=self.base/'pc';self.nas=self.base/'nas'
  for app in (self.pc,self.nas):
   (app/'_data').mkdir(parents=True);(app/'Show-SubtitlerLog.ps1').touch()
 def tearDown(self):self.temp.cleanup()
 def put(self,app,rel,data):
  p=app/rel;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(data if isinstance(data,bytes) else data.encode());return p
 def bundle(self):
  entries=sync.inventory(self.pc);proposal=sync.plan(self.nas,'pc',entries);data=io.BytesIO()
  sync.create_bundle(self.pc,entries,proposal['needed'],data);data.seek(0);return data
 def apply(self):return sync.apply_bundle(self.nas,'pc',self.bundle())
 def receipt(self):return sync.read_receipt(sync.sync_state(self.nas,'pc'))
 def raw_bundle(self,entries,payload,members):
  data=io.BytesIO()
  with tarfile.open(fileobj=data,mode='w:gz') as tar:
   raw=json.dumps({'entries':entries,'payload':payload}).encode();info=tarfile.TarInfo('manifest.json');info.size=len(raw);tar.addfile(info,io.BytesIO(raw))
   for name,content in members:
    info=tarfile.TarInfo(name);info.size=len(content);tar.addfile(info,io.BytesIO(content))
  data.seek(0);return data
 def test_transport_source_is_compressed_and_under_windows_command_limit(self):
  command=sync.remote_command({'host':'fixture-host','app':'/fixture/app','sourceId':'pc'},'plan')
  self.assertLess(sum(len(arg) for arg in command),16000)
  remote=shlex.split(command[-1]);bootstrap=remote[2]
  encoded=re.search(r"b64decode\('([^']+)'\)",bootstrap).group(1)
  self.assertEqual(zlib.decompress(base64.b64decode(encoded)),Path(sync.__file__).read_bytes())
 def test_manifest_file_directory_collision_rejected(self):
  sha='0'*64
  entries=[{'path':'_wiki/Creator/a.md','bytes':0,'sha256':sha},{'path':'_wiki/Creator/a.md/child.md','bytes':0,'sha256':sha}]
  with self.assertRaises(ValueError):sync.validate_entries(entries)
 def test_missing_identical_and_receipt_guarded_future_update(self):
  self.put(self.pc,REL,'original');self.put(self.nas,'_data/derived/NAS/only/en.srt','NAS only')
  self.assertEqual(self.apply()['copied'],1)
  self.assertEqual(self.apply()['same'],1)
  self.put(self.pc,REL,'new PC version');self.assertEqual(self.apply()['updated'],1)
  self.assertEqual((self.nas/REL).read_text(),'new PC version')
  self.assertEqual((self.nas/'_data/derived/NAS/only/en.srt').read_text(),'NAS only')
  self.assertEqual(self.receipt()[REL],sync.digest(self.pc/REL))
 def test_unknown_existing_file_preserved_and_conflict_staged(self):
  self.put(self.pc,REL,'PC');self.put(self.nas,REL,'NAS')
  self.assertEqual(self.apply()['conflicts'],1)
  self.assertEqual((self.nas/REL).read_text(),'NAS');self.assertNotIn(REL,self.receipt())
  conflict=sync.sync_state(self.nas,'pc')/'conflicts'/sync.digest(self.pc/REL)/REL
  self.assertEqual(conflict.read_text(),'PC')
 def test_nas_change_between_plan_and_apply_preserved(self):
  self.put(self.pc,REL,'baseline');self.apply();self.put(self.pc,REL,'new PC')
  bundle=self.bundle();self.put(self.nas,REL,'new NAS')
  self.assertEqual(sync.apply_bundle(self.nas,'pc',bundle)['conflicts'],1)
  self.assertEqual((self.nas/REL).read_text(),'new NAS')
 def test_missing_payload_after_plan_same_is_deferred(self):
  self.put(self.pc,REL,'same');self.apply();bundle=self.bundle();self.put(self.nas,REL,'NAS edit')
  result=sync.apply_bundle(self.nas,'pc',bundle)
  self.assertEqual(result['deferred'],1);self.assertFalse(result['complete']);self.assertEqual(result['state'],'partial');self.assertEqual((self.nas/REL).read_text(),'NAS edit')
 def test_target_appears_at_atomic_creation_is_not_overwritten(self):
  self.put(self.pc,REL,'PC');real_link=sync.os.link
  def race(source,target,*args,**kwargs):
   self.put(self.nas,REL,'NAS race');return real_link(source,target,*args,**kwargs)
  with patch.object(sync.os,'link',side_effect=race):result=self.apply()
  self.assertEqual(result['conflicts'],1);self.assertEqual((self.nas/REL).read_text(),'NAS race')
 def test_allowlist_excludes_user_state_and_traversal(self):
  for path in ('_data/progress.json','_data/playlists.json','_data/quality.json','_wiki/_private/note.md','_wiki/Creator/../x.md','_wiki/Creator/./x.md','/root/_wiki/tags.json','_wiki\\tags.json','_data/derived/Creator/work/redo_done.json'):
   self.assertFalse(sync.allowed(path),path)
  self.put(self.pc,REL,'allowed');self.put(self.pc,'_data/progress.json','private');self.put(self.pc,'_wiki/_private/note.md','private')
  self.assertEqual([e['path'] for e in sync.inventory(self.pc)],[REL])
 def test_statistics_each_host_builds_are_not_pushed(self):
  # The NAS rebuilds these from its own media every 15 minutes; the PC's copies could only collide
  # (three conflicts and a "partial" result on every nightly push, 2026-10-07 to 10-10).
  for path in ('_wiki/STATS.md','_wiki/catalog.json','_wiki/stats.json'):
   self.assertFalse(sync.allowed(path),path)
  for path in ('_wiki/audio_index.json','_wiki/tags.json','_wiki/title_translations.json','_wiki/INDEX.md'):
   self.assertTrue(sync.allowed(path),path)
  self.put(self.pc,'_wiki/stats.json','{}');self.put(self.pc,'_wiki/catalog.json','{}');self.put(self.pc,'_wiki/tags.json','{}')
  self.assertEqual([e['path'] for e in sync.inventory(self.pc)],['_wiki/tags.json'])
 def test_receipt_entries_that_left_the_list_are_dropped_not_fatal(self):
  # the NAS receipt still names the statistics files from earlier pushes; that must not block every later push
  import json as _json, tempfile as _tempfile
  from pathlib import Path as _Path
  with _tempfile.TemporaryDirectory() as folder:
   state=_Path(folder)
   (state/'receipt.json').write_text(_json.dumps({'files':{'_wiki/stats.json':'a'*64,'_wiki/STATS.md':'b'*64,'_wiki/tags.json':'c'*64}}),encoding='utf-8')
   self.assertEqual(sync.read_receipt(state),{'_wiki/tags.json':'c'*64})
   (state/'receipt.json').write_text(_json.dumps({'files':{'_wiki/tags.json':'not-a-hash'}}),encoding='utf-8')
   with self.assertRaises(ValueError): sync.read_receipt(state)
   (state/'receipt.json').write_text(_json.dumps({'files':['_wiki/tags.json']}),encoding='utf-8')
   with self.assertRaises(ValueError): sync.read_receipt(state)
 def test_symlink_artifact_and_state_rejected(self):
  external=self.put(self.base,'outside/ja.srt','outside')
  link=self.pc/REL;link.parent.mkdir(parents=True)
  try:link.symlink_to(external)
  except OSError:self.skipTest('symlinks unavailable')
  with self.assertRaises(ValueError):sync.inventory(self.pc)
  state=sync.sync_state(self.nas,'pc');state.mkdir(parents=True)
  (state/'receipt.json').symlink_to(external)
  with self.assertRaises(ValueError):sync.read_receipt(state)
 def test_conflict_directory_symlink_is_rejected(self):
  self.put(self.pc,REL,'PC');self.put(self.nas,REL,'NAS');state=sync.sync_state(self.nas,'pc');state.mkdir(parents=True)
  outside=self.base/'outside';outside.mkdir()
  try:(state/'conflicts').symlink_to(outside,target_is_directory=True)
  except OSError:self.skipTest('symlinks unavailable')
  with self.assertRaises(ValueError):self.apply()
  self.assertEqual((self.nas/REL).read_text(),'NAS');self.assertEqual(list(outside.iterdir()),[])
 def test_archive_checksum_and_late_member_validation_precedes_all_writes(self):
  self.put(self.pc,REL,'one');self.put(self.pc,REL2,'two');entries=sync.inventory(self.pc)
  payload=[e['path'] for e in entries]
  members=[('payload/'+e['path'],(self.pc/e['path']).read_bytes()) for e in entries]
  members[-1]=(members[-1][0],b'BAD')
  with self.assertRaises(ValueError):sync.apply_bundle(self.nas,'pc',self.raw_bundle(entries,payload,members))
  self.assertFalse((self.nas/REL).exists());self.assertFalse((self.nas/REL2).exists())
 def test_archive_traversal_rejected_before_writes(self):
  self.put(self.pc,REL,'one');entries=sync.inventory(self.pc)
  bundle=self.raw_bundle(entries,[REL],[('payload/'+REL,b'one'),('payload/_wiki/../escape',b'bad')])
  with self.assertRaises(ValueError):sync.apply_bundle(self.nas,'pc',bundle)
  self.assertFalse((self.nas/REL).exists())
 def test_gzip_corruption_rejected_before_writes(self):
  self.put(self.pc,REL,'data');body=bytearray(self.bundle().getvalue());body[-8]^=255
  with self.assertRaises((ValueError,OSError,EOFError)):sync.apply_bundle(self.nas,'pc',io.BytesIO(body))
  self.assertFalse((self.nas/REL).exists())
 def test_truncated_gzip_rejected_before_writes(self):
  self.put(self.pc,REL,'data');body=self.bundle().getvalue()[:-5]
  with self.assertRaises((ValueError,OSError,EOFError)):sync.apply_bundle(self.nas,'pc',io.BytesIO(body))
  self.assertFalse((self.nas/REL).exists())
 def test_source_changes_during_packaging_rejected(self):
  self.put(self.pc,REL,'old');entries=sync.inventory(self.pc);self.put(self.pc,REL,'new')
  with self.assertRaises(RuntimeError):sync.create_bundle(self.pc,entries,[REL],io.BytesIO())
 def test_receipt_failure_keeps_valid_old_receipt_and_retry_recovers(self):
  self.put(self.pc,REL,'old');self.apply();old_receipt=self.receipt().copy();self.put(self.pc,REL,'new')
  real_replace=sync.os.replace
  def fail_receipt(source,target):
   if Path(target).name=='receipt.json':raise OSError('fixture receipt failure')
   return real_replace(source,target)
  with patch.object(sync.os,'replace',side_effect=fail_receipt):
   with self.assertRaises(OSError):self.apply()
  self.assertEqual(self.receipt(),old_receipt)
  status=json.loads((sync.sync_state(self.nas,'pc')/'last-result.json').read_text())
  self.assertFalse(status['complete']);self.assertEqual(status['error'],'OSError')
  self.assertEqual(self.apply()['same'],1);self.assertEqual(self.receipt()[REL],sync.digest(self.pc/REL))
 def test_publication_failure_is_reported_without_advancing_receipt(self):
  self.put(self.pc,REL,'old');self.apply();self.put(self.pc,REL,'new');old=self.receipt().copy()
  real_replace=sync.os.replace
  def fail_target(source,target):
   if Path(target).resolve()==(self.nas/REL).resolve():raise OSError('fixture write failure')
   return real_replace(source,target)
  with patch.object(sync.os,'replace',side_effect=fail_target):
   with self.assertRaises(OSError):self.apply()
  self.assertEqual(self.receipt(),old);self.assertEqual((self.nas/REL).read_text(),'old')
  self.assertFalse(json.loads((sync.sync_state(self.nas,'pc')/'last-result.json').read_text())['complete'])

if __name__=='__main__':unittest.main()