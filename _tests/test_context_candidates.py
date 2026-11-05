"""Invented context briefs only: fake paths, fake local completions, no inference."""
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))


def load():
    spec = importlib.util.spec_from_file_location('context_candidate_fixture', APP / 'context_pack.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ContextCandidates(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='sasayaki-context-synthetic-')
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.media, self.data, self.wiki = (self.base / name for name in ('media', 'data', 'wiki'))
        for directory in (self.media, self.data, self.wiki):
            directory.mkdir()
        self.audio = self.media / 'Creator' / 'Nested' / 'Track.MP3'
        self.audio.parent.mkdir(parents=True)
        self.audio.write_bytes(b'invented nondecodable media fixture')
        self.outbox = self.base / 'outbox'
        self.ctx = load()
        self.ctx.paths = types.SimpleNamespace(
            ROOT=str(self.media), DATA=str(self.data), WIKI=str(self.wiki),
            creator_of=lambda path: Path(path).relative_to(self.media).parts[0],
            stem_of=lambda path: Path(path).stem,
            creator_file=lambda creator, name: str(self.data / creator / name),
            art=lambda path, kind: str(self.data / 'derived' / Path(path).stem / kind))
        self.ctx._is_r18 = lambda _: False
        self.ctx.API, self.ctx.MODEL = 'http://localhost:11434/v1', 'synthetic-qwen'
        self.brief = {'hotwords': '試験', 'scenario': 'An invented quiet room.', 'speakers': [
            {'name': 'Fixture', 'role': 'Narrator', 'addresses_listener_as': 'Guest'}],
            'register': 'Soft and polite.', 'glossary': [{'ja': '試験', 'en': 'test'}]}
        self.requests = []
        self.reply = self.completion()

    def completion(self, content=None, model='synthetic-qwen', finish='stop'):
        return {'raw': json.dumps({'model': model, 'choices': [{'finish_reason': finish,
                'message': {'content': json.dumps(self.brief) if content is None else content}}]}).encode(),
                'complete': True, 'http_status': 200, 'transport_code': None}

    def factory(self, endpoint, **options):
        self.requests.append({'endpoint': endpoint, 'options': options})
        def request(body):
            self.requests[-1]['body'] = json.loads(body)
            return self.reply
        return types.SimpleNamespace(request=request)

    def build(self, audio=None, **options):
        args = dict(candidate_outbox=str(self.outbox), catalog_root=str(self.media),
                    client_factory=self.factory)
        args.update(options)
        return self.ctx.build_brief(str(audio or self.audio), **args)

    def envelope(self):
        files = list(self.outbox.glob('*.candidate.json'))
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text(encoding='utf-8'))

    def run_main(self, *arguments):
        paths_file = self.base / 'selected.txt'
        paths_file.write_text(str(self.audio), encoding='utf-8')
        chat = self.ctx._chat
        def fake_chat(*args, **kwargs):
            kwargs['client_factory'] = self.factory
            return chat(*args, **kwargs)
        output = io.StringIO()
        with patch.object(self.ctx, '_chat', side_effect=fake_chat), contextlib.redirect_stdout(output):
            code = self.ctx.main(['--root', str(self.media), '--paths-file', str(paths_file),
                                 '--candidate-outbox', str(self.outbox), *arguments])
        return code, output.getvalue()

    def test_import_does_not_read_settings_or_import_paths(self):
        with patch('builtins.open', side_effect=AssertionError('unexpected runtime read')), \
                patch.dict(sys.modules, {'paths': None}):
            module = load()
        self.assertIsNone(module.API)
        self.assertIsNone(module.MODEL)

    def test_settings_are_lazy_and_honor_overrides(self):
        self.ctx.API = self.ctx.MODEL = None
        (self.data / 'settings.json').write_text(json.dumps({'llmApi': 'http://10.0.0.10/v1', 'llmModel': 'fixture'}))
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(self.ctx.runtime_settings(), ('http://10.0.0.10/v1', 'fixture'))

    def test_fresh_candidate_identity_provenance_and_readable_output(self):
        profile = self.wiki / 'Creator'; profile.mkdir()
        (profile / '_profile.md').write_text('An invented creator profile.', encoding='utf-8')
        self.audio.with_suffix('.description').write_text('An invented description.', encoding='utf-8')
        context, info = self.build()
        self.assertTrue(info['llm'])
        self.assertEqual(info['candidate_status'], 'recorded')
        payload = self.envelope()['payload']
        self.assertEqual(payload['work_id'], 'Creator/Nested/Track.MP3')
        self.assertEqual((payload['role'], payload['evidence_kind']), ('research', 'text_derived'))
        self.assertEqual(payload['parameters']['operation'], 'preprocessing_brief')
        self.assertEqual(payload['parameters']['input_scope'], 'title_profile_sidecar_metadata')
        self.assertEqual(payload['engine']['model_id'], 'synthetic-qwen')
        self.assertEqual(payload['engine']['runtime'], 'unknown')
        self.assertEqual(payload['parameters']['requested_model'], 'synthetic-qwen')
        self.assertNotIn('audio', {item['kind'] for item in payload['inputs']})
        self.assertIn('research', {item['kind'] for item in payload['inputs']})
        self.assertEqual(payload['output']['cues'], [])
        self.assertIn('\nScenario\nAn invented quiet room.', payload['output']['text'])
        self.assertIn('model did not hear the audio', payload['output']['text'])
        messages = self.requests[0]['body']['messages']
        self.assertEqual(payload['prompt_sha256'], hashlib.sha256(self.ctx._encoded(messages)).hexdigest())
        self.assertEqual(context['scenario'], self.brief['scenario'])
        self.assertFalse(Path(self.ctx.context_path(str(self.audio))).exists())

    def test_raw_response_and_normalized_json_preserved_losslessly(self):
        self.build()
        payload = self.envelope()['payload']
        raw = self.envelope()['receipt']['raw_output']['data']
        self.assertEqual(base64.b64decode(raw['http_response_base64']), self.reply['raw'])
        self.assertEqual(raw['normalized_brief'], self.brief)
        self.assertEqual(payload['parameters']['completion_sha256'], hashlib.sha256(self.reply['raw']).hexdigest())

    def test_model_mismatch_cannot_be_fresh_research(self):
        self.reply = self.completion(model='wrong-model')
        _, info = self.build()
        self.assertEqual(info['error'], 'COMPLETION_MODEL_MISMATCH')
        self.assertFalse(info['llm'])
        self.assertEqual(info['candidate_status'], 'failed')
        self.assertFalse(self.outbox.exists())

    def test_missing_response_model_is_not_bound(self):
        body = json.loads(self.reply['raw']); del body['model']
        self.reply['raw'] = json.dumps(body).encode()
        self.assertFalse(self.build()[1]['llm'])

    def test_invalid_empty_and_nonobject_model_json_are_failures(self):
        for content in ('not JSON', '{}', '[]', '{broken', json.dumps({**self.brief, 'speakers': 'wrong'})):
            with self.subTest(content=content):
                self.reply = self.completion(content=content)
                _, info = self.build()
                self.assertFalse(info['llm'])
                self.assertEqual(info['candidate_status'], 'failed')
        self.assertFalse(self.outbox.exists())

    def test_all_empty_schema_is_not_success(self):
        self.reply = self.completion(content=json.dumps({'hotwords': '', 'scenario': '', 'speakers': [],
                                                        'register': '', 'glossary': []}))
        self.assertEqual(self.build()[1]['error'], 'BRIEF_EMPTY')

    def test_truncated_incomplete_or_oversized_response_is_failure(self):
        for reply in (self.completion(finish='length'), {**self.completion(), 'complete': False},
                      {**self.completion(), 'raw': b'x' * (1024 * 1024 + 1)}):
            self.reply = reply
            self.assertEqual(self.build()[1]['candidate_status'], 'failed')
        self.assertFalse(self.outbox.exists())

    def test_cached_cross_track_brief_not_recorded_as_fresh(self):
        first = self.media / 'DLsite' / 'Product' / 'One.wav'
        second = first.with_name('Two.wav')
        first.parent.mkdir(parents=True)
        first.write_bytes(b'fixture one'); second.write_bytes(b'fixture two')
        cache = {}
        self.assertEqual(self.build(first, product_cache=cache)[1]['candidate_status'], 'recorded')
        _, info = self.build(second, product_cache=cache)
        self.assertEqual(info['candidate_status'], 'not_recorded')
        self.assertEqual(info['candidate_reason'], 'cached_cross_track_brief')
        self.assertFalse(info['llm'])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(list(self.outbox.glob('*.candidate.json'))), 1)

    def test_title_only_never_calls_model_or_spools(self):
        _, info = self.build(use_llm=False)
        self.assertEqual(info['candidate_reason'], 'title_only')
        self.assertEqual(info['candidate_status'], 'not_recorded')
        self.assertFalse(self.requests)
        self.assertFalse(self.outbox.exists())

    def test_public_and_nonlocal_endpoint_refused_before_request(self):
        for endpoint in ('https://example.com/v1', 'http://8.8.8.8/v1', 'http://169.254.169.254/v1',
                         'http://u:p@127.0.0.1/v1', 'http://:@localhost/v1', 'http://127.0.0.1/v1?key=secret'):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.build(endpoint=endpoint)[1]['candidate_status'], 'failed')
        self.assertFalse(self.requests)

    def test_localhost_resolves_without_dns_and_proxy_redirects_disabled(self):
        self.build()
        self.assertEqual(self.requests[0]['endpoint'], 'http://127.0.0.1:11434/v1')
        from generate_translation_candidate import LocalClient, NoRedirect
        observed = []
        with patch('urllib.request.build_opener', side_effect=lambda *handlers: observed.extend(handlers)):
            LocalClient('http://127.0.0.1/v1')
        self.assertEqual(observed[0].proxies, {})
        self.assertIsInstance(observed[1], NoRedirect)

    def test_invalid_input_is_refused_before_metadata_reads(self):
        with patch.object(self.ctx, '_creator_material', side_effect=AssertionError('must not read')):
            with self.assertRaises(ValueError):
                self.build(self.base / 'elsewhere.wav')

    def test_candidate_only_leaves_existing_canonical_unchanged(self):
        target = Path(self.ctx.context_path(str(self.audio)))
        target.parent.mkdir(parents=True)
        target.write_bytes(b'existing canonical fixture')
        code, console = self.run_main('--candidate-only')
        self.assertEqual(code, 0)
        self.assertEqual(target.read_bytes(), b'existing canonical fixture')
        self.assertEqual(len(list(self.outbox.glob('*.candidate.json'))), 1)
        self.assertNotIn('Creator', console)
        self.assertNotIn(self.brief['scenario'], console)

    def test_candidate_failure_does_not_write_canonical(self):
        self.reply = self.completion(content='broken response')
        code, _ = self.run_main()
        self.assertEqual(code, 1)
        self.assertFalse(Path(self.ctx.context_path(str(self.audio))).exists())

    def test_spool_failure_does_not_write_canonical(self):
        with patch('ai_evidence_receipts.spool_evidence_candidate', side_effect=OSError('private fixture error')):
            code, console = self.run_main()
        self.assertEqual(code, 1)
        self.assertNotIn('private fixture error', console)
        self.assertFalse(Path(self.ctx.context_path(str(self.audio))).exists())

    def test_spool_precedes_normal_canonical_write(self):
        original = self.ctx._atomic_json
        seen = []
        def write(path, value):
            seen.append(len(list(self.outbox.glob('*.candidate.json'))))
            original(path, value)
        with patch.object(self.ctx, '_atomic_json', side_effect=write):
            code, _ = self.run_main()
        self.assertEqual((code, seen), (0, [1]))

    def test_candidate_only_requires_outbox(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            self.ctx.main(['--candidate-only'])
        self.assertEqual(error.exception.code, 2)

    def test_canonical_root_mismatch_stops_before_discovery_or_model(self):
        with patch.object(self.ctx, '_walk_media', side_effect=AssertionError('must not enumerate')), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            self.ctx.main(['--root', str(self.base / 'another-library'),
                           '--candidate-outbox', str(self.outbox)])
        self.assertEqual(error.exception.code, 2)
        self.assertFalse(self.requests)

    def test_interrupted_canonical_publication_keeps_receipt_and_previous_file(self):
        target = Path(self.ctx.context_path(str(self.audio)))
        target.parent.mkdir(parents=True)
        target.write_bytes(b'previous canonical fixture')
        with patch.object(self.ctx.os, 'replace', side_effect=OSError('invented interruption')):
            code, console = self.run_main('--force')
        self.assertEqual(code, 1)
        self.assertEqual(target.read_bytes(), b'previous canonical fixture')
        self.assertEqual(len(list(self.outbox.glob('*.candidate.json'))), 1)
        self.assertEqual(list(target.parent.glob('.context-*.tmp')), [])
        self.assertIn('canonical_write_failed', console)
        self.assertNotIn('invented interruption', console)

    def test_dry_run_never_probes_model_or_writes(self):
        with patch.object(self.ctx, 'llm_up', side_effect=AssertionError('must not probe')):
            code, _ = self.run_main('--dry-run')
        self.assertEqual(code, 0)
        self.assertFalse(self.requests)
        self.assertFalse(self.outbox.exists())


if __name__ == '__main__':
    unittest.main()
