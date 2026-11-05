import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

APP=Path(__file__).resolve().parents[1]
PWSH=shutil.which('pwsh')
STUB="""from pathlib import Path
import os,sys
name=Path(__file__).name
with open(os.environ['MAINTENANCE_TEST_CALLS'],'a',encoding='utf-8') as out:out.write(name+'\\n')
if name==os.environ.get('MAINTENANCE_TEST_FAIL'):sys.exit(int(os.environ.get('MAINTENANCE_TEST_CODE','1')))
print('synthetic success')
"""

@unittest.skipUnless(PWSH,'PowerShell unavailable')
class MaintenanceSyncHookTests(unittest.TestCase):
 def run_fixture(self,failing=None,code=1,configured=True):
  with tempfile.TemporaryDirectory() as tmp:
   app=Path(tmp);(app/'media').mkdir();(app/'_data').mkdir();(app/'_data/.layout_migrated').touch()
   if configured:(app/'_data/generated_sync.json').write_text('{}')
   (app/'maintain-library.ps1').write_bytes((APP/'maintain-library.ps1').read_bytes())
   for name in ('analyze_audio.py','build_tags.py','process_ledger.py','source_scan.py','library_doctor.py','generated_sync.py'):(app/name).write_text(STUB)
   env=os.environ.copy();env.update(SASAYAKI_PYTHON=sys.executable,SASAYAKI_DATA=str(app/'_data'),MAINTENANCE_TEST_CALLS=str(app/'calls.txt'),MAINTENANCE_TEST_CODE=str(code))
   if failing:env['MAINTENANCE_TEST_FAIL']=failing
   else:env.pop('MAINTENANCE_TEST_FAIL',None)
   process=subprocess.run([PWSH,'-NoProfile','-File',str(app/'maintain-library.ps1'),'-Root',str(app/'media')],env=env,capture_output=True,text=True,timeout=30)
   calls=(app/'calls.txt').read_text().splitlines()
   return process,calls
 def test_sync_runs_only_after_successful_builders_and_doctor(self):
  process,calls=self.run_fixture();self.assertEqual(process.returncode,0,process.stdout+process.stderr)
  self.assertEqual(calls[-2:],['library_doctor.py','generated_sync.py'])
 def test_builder_failure_even_negative_exit_prevents_sync(self):
  process,calls=self.run_fixture('build_tags.py',-3)
  self.assertNotEqual(process.returncode,0);self.assertNotIn('generated_sync.py',calls)
 def test_doctor_failure_prevents_sync(self):
  process,calls=self.run_fixture('library_doctor.py')
  self.assertNotEqual(process.returncode,0);self.assertNotIn('generated_sync.py',calls)
 def test_sync_failure_propagates(self):
  process,calls=self.run_fixture('generated_sync.py')
  self.assertNotEqual(process.returncode,0);self.assertEqual(calls[-1],'generated_sync.py')
 def test_no_config_skips_sync(self):
  process,calls=self.run_fixture(configured=False)
  self.assertEqual(process.returncode,0);self.assertNotIn('generated_sync.py',calls)

if __name__=='__main__':unittest.main()