import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import search_service as service

CFG={'enabled':True,'provider':'searxng','endpoint':'http://localhost:8890','limitPerMinute':2}

class SearchTests(unittest.TestCase):
    def test_disabled_never_calls_network(self):
        with patch('urllib.request.urlopen') as network:
            self.assertEqual(service.search('query',config={'enabled':False})['status'],'disabled')
            network.assert_not_called()

    def test_results_are_normalized_and_unsafe_urls_dropped(self):
        captured=[]
        def opener(req,timeout):
            captured.append((req,timeout))
            return io.BytesIO(json.dumps({'results':[{'url':'javascript:bad','title':'bad'}, {'url':'https://example.org/page','title':'<b>Title</b>','content':'A &amp; B'}]}).encode())
        out=service.search('public query',config=CFG,opener=opener,cache=False)
        self.assertEqual(out['status'],'ok');self.assertEqual(out['results'][0]['snippet'],'A & B')
        self.assertEqual(captured[0][0].full_url,'http://localhost:8890/search')
        self.assertNotIn('public',captured[0][0].full_url)
        self.assertIn(b'format=json',captured[0][0].data)

    def test_failure_classes_and_empty_are_distinct(self):
        for code,status in [(401,'auth_failed'),(403,'format_disabled'),(429,'rate_limited'),(503,'unavailable')]:
            def fail(*a,**k):raise urllib.error.HTTPError('private',code,'secret',{},None)
            out=service.search('query',config=CFG,opener=fail,cache=False)
            self.assertEqual(out['status'],status);self.assertNotIn('secret',str(out))
        def timeout(*a,**k):raise TimeoutError('private')
        self.assertEqual(service.search('q',config=CFG,opener=timeout,cache=False)['status'],'unavailable')
        self.assertEqual(service.search('q',config=CFG,opener=lambda *a,**k:io.BytesIO(b'{"results":[]}'),cache=False)['status'],'empty')

    def test_cache_and_process_shared_rate_limit(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(service.paths,'DATA',tmp):
            with patch('urllib.request.urlopen',side_effect=lambda *a,**k:io.BytesIO(b'{"results":[]}')) as network:
                service.search('first',config=CFG)
                self.assertTrue(service.search('first',config=CFG)['cached'])
                service.search('second',config=CFG)
                self.assertEqual(service.search('third',config=CFG)['status'],'rate_limited')
                self.assertEqual(network.call_count,2)

    def test_invalid_query_and_config(self):
        self.assertEqual(service.search('private\ntranscript',config=CFG,cache=False)['status'],'invalid_query')
        for endpoint in ['file:///tmp/a','http://user:password@host','https://host?token=secret']:
            with self.assertRaises(ValueError):service.endpoint_url(endpoint)

    def test_endpoint_default_never_overrides_disabled_setting(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(service.paths,'DATA',tmp),patch.dict('os.environ',{'SASAYAKI_SEARXNG_URL':'http://localhost:8890'}):
            self.assertFalse(service.settings()['enabled'])
            service.configure(dict(CFG,enabled=False))
            self.assertFalse(service.settings()['enabled'])

    def test_corrupt_cache_returns_safe_structured_failure(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(service.paths,'DATA',tmp):
            Path(tmp,'search_cache.sqlite3').write_bytes(b'broken private storage')
            out=service.search('public query',config=CFG)
            self.assertEqual(out['status'],'unavailable');self.assertNotIn(tmp,str(out))

if __name__=='__main__':unittest.main()
