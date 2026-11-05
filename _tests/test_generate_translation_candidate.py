"""Synthetic SRTs and mocked local responses only. Never opens a model connection."""
import argparse
import base64
import contextlib
import copy
import io
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import generate_translation_candidate as generator
from ai_outputs import OutputStore

SRT = """1
00:00:00,001 --> 00:00:01,250
窓を閉めます。

3
00:00:01,250 --> 00:00:02,500
ゆっくり休んでください。
明日は晴れるでしょう。

7
00:00:03,000 --> 00:00:04,500
おやすみなさい。
"""
WID = "Synthetic Creator/Album/Track.wav"


def response(body, *, change=None, finish="stop", model=None):
    body = json.loads(body)
    incoming = json.loads(body['messages'][1]['content'])['cues']
    cues = [{"cue_id": cue['cue_id'], "start_ms": cue['start_ms'], "end_ms": cue['end_ms'],
             "text": "Synthetic English " + cue['cue_id']} for cue in incoming]
    if change:
        change(cues)
    envelope = {"model": model or body['model'], "choices": [{"finish_reason": finish,
                "message": {"role": "assistant", "content": json.dumps({"cues": cues}, ensure_ascii=False)}}]}
    return {"raw": generator.encoded(envelope), "complete": True, "http_status": 200, "transport_code": None}


class FakeClient:
    def __init__(self, callback=None):
        self.calls = []
        self.callback = callback or response

    def request(self, body):
        self.calls.append(body)
        return self.callback(body)


class GeneratorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='synthetic-srt-generator-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'synthetic.ja.srt'
        self.source.write_text(SRT, encoding='utf-8', newline='')
        self.data = self.root / 'app-data'
        self.data.mkdir()
        self.args = generator.parser().parse_args([
            '--srt', str(self.source), '--data-root', str(self.data),
            '--job-dir', str(self.data / 'ai_output_jobs' / 'direct'), '--work-id', WID,
            '--endpoint', 'http://127.0.0.1:8080/v1', '--endpoint-id', 'synthetic-local',
            '--model', 'synthetic-qwen', '--runtime-version', 'synthetic-vllm', '--batch-cues', '1',
        ])
        self.store = OutputStore(self.data)
        self.client = FakeClient()

    def run_job(self, args=None, client=None, **kwargs):
        used = client or self.client
        return generator.run(args or self.args, client_factory=lambda *a: used, **kwargs)

    def state(self, args=None):
        return json.loads((Path((args or self.args).job_dir) / 'state.json').read_text())

    def test_direct_translation_preserves_source_ids_times_provenance_and_no_acceptance(self):
        original = self.source.read_bytes()
        result = self.run_job()
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(result['requests_this_run'], 3)
        self.assertFalse(result['canonical_changed'])
        self.assertFalse(result['meaning_verified'])
        self.assertEqual(self.source.read_bytes(), original)
        state = self.state()
        saved = self.store.get_run(WID, state['run_id'])
        cues = self.store.get_cues(WID, state['run_id'])['cues']
        self.assertEqual([c['cue_id'] for c in cues], ['1', '3', '7'])
        self.assertEqual(cues[0]['start_ms'], 1)
        self.assertEqual(cues[1]['source_text'], 'ゆっくり休んでください。\n明日は晴れるでしょう。')
        self.assertEqual(saved['inputs'][0]['sha256'], generator.sha(original))
        self.assertEqual(saved['role'], 'translation')
        self.assertEqual(saved['evidence_kind'], 'text_derived')
        self.assertEqual(saved['parameters']['prompt_digest_mode'], 'ordered_request_message_sha256_v1')
        self.assertEqual(self.store.status(WID)['counts'], {'completed': 1, 'failed': 0, 'reviews': 0, 'acceptances': 0})
        resume = (Path(self.args.job_dir) / 'RESUME.md').read_text(encoding='utf-8')
        resume_argv = json.loads(resume.split('```json\n', 1)[1].split('\n```', 1)[0])
        self.assertEqual(resume_argv[:2], [sys.executable, str(Path(generator.__file__).resolve())])
        self.assertIn('--resume', resume_argv)
        for index, descriptor in enumerate(state['completed']):
            raw = json.loads(generator.receipt_file(Path(self.args.job_dir), descriptor['token']).read_text())
            self.assertEqual(base64.b64decode(raw['request_base64']), self.client.calls[index])
            self.assertEqual(generator.sha(base64.b64decode(raw['raw_base64'])), raw['raw_sha256'])

    def test_pause_and_resume_skip_completed_requests_and_verify_terminal_receipt(self):
        self.args.max_batches = 1
        first = self.run_job()
        self.assertEqual(first['state'], 'paused')
        self.assertEqual(first['completed_batches'], 1)
        self.assertEqual(self.store.status(WID)['counts']['completed'], 0)
        self.args.resume = True
        self.args.max_batches = 8  # Invocation budget is not generation identity.
        second = self.run_job()
        self.assertEqual(second['state'], 'completed')
        self.assertEqual(second['requests_this_run'], 2)
        self.assertEqual(len(self.client.calls), 3)
        final = self.run_job()
        self.assertEqual(final['requests_this_run'], 0)
        self.assertEqual(self.store.status(WID)['counts']['completed'], 1)

    def test_resume_rejects_changed_source_model_endpoint_or_prompt_settings(self):
        self.args.max_batches = 1
        self.run_job()
        original = self.source.read_bytes()
        self.args.resume = True
        for field, value in [('model', 'another'), ('endpoint', 'http://10.0.0.10:8080/v1'), ('target_language', 'zh'), ('max_output_tokens', 4096)]:
            changed = copy.copy(self.args)
            setattr(changed, field, value)
            with self.subTest(field=field), self.assertRaisesRegex(generator.GenerationError, '^RESUME_INPUT_OR_SETTINGS_CHANGED$'):
                self.run_job(changed)
        self.source.write_bytes(original + b'\n')
        with self.assertRaisesRegex(generator.GenerationError, '^RESUME_INPUT_OR_SETTINGS_CHANGED$'):
            self.run_job()
        self.assertEqual(len(self.client.calls), 1)

    def test_completed_resume_rejects_checkpoint_rebound_to_another_sample(self):
        self.args.cue_count = 1
        first = self.run_job()
        first_state = self.state()
        other = copy.copy(self.args)
        other.job_dir = str(self.data / 'ai_output_jobs' / 'other-sample')
        other.cue_start = 2
        second = self.run_job(other)
        second_state = self.state(other)
        self.assertEqual(first_state['identity']['runtime_sha256'], second_state['identity']['runtime_sha256'])
        self.assertNotEqual(first['selection'], second['selection'])
        # A stale or wrongly copied terminal pointer must not prove this job finished.
        first_state.update(run_id=second_state['run_id'], artifact_sha256=second_state['artifact_sha256'])
        generator.atomic_json(Path(self.args.job_dir) / 'state.json', first_state)
        self.args.resume = True
        with self.assertRaisesRegex(generator.GenerationError, '^COMPLETION_RECEIPT_MISMATCH$'):
            self.run_job()
        self.assertEqual(len(self.client.calls), 2)

    def test_completed_resume_rejects_incoherent_immutable_receipt_metadata(self):
        self.run_job()
        state = self.state()
        original = json.loads((Path(self.args.job_dir) / ('final-' + state['run_id'] + '.json')).read_text(encoding='utf-8'))
        changes = {
            'selection': lambda p: p['parameters']['selection'].update(selected_cues_sha256='a' * 64),
            'request_plan': lambda p: p['parameters'].update(request_plan_sha256='b' * 64),
            'model': lambda p: p['engine'].update(model_id='different-model'),
            'language': lambda p: p.update(language='zh'),
            'prompt': lambda p: p.update(prompt_sha256='c' * 64),
            'extra_source': lambda p: p['inputs'].append({'kind': 'metadata', 'sha256': 'd' * 64}),
        }
        self.args.resume = True
        for index, (name, change) in enumerate(changes.items(), 1):
            payload = copy.deepcopy(original)
            payload['run_id'] = format(index, '032x')
            change(payload)
            saved = self.store.create_run(payload)
            rebound = copy.deepcopy(state)
            rebound.update(run_id=saved['run_id'], artifact_sha256=saved['artifact_sha256'])
            generator.atomic_json(Path(self.args.job_dir) / 'state.json', rebound)
            with self.subTest(field=name), self.assertRaisesRegex(generator.GenerationError, '^COMPLETION_RECEIPT_MISMATCH$'):
                self.run_job()
        self.assertEqual(len(self.client.calls), 3)

    def test_bad_structure_is_retained_locally_but_never_published_as_cues(self):
        fake = FakeClient(lambda body: response(body, change=lambda cues: cues[0].update(start_ms=9)))
        result = self.run_job(client=fake)
        self.assertEqual(result['error'], 'CUE_TIMING_CHANGED')
        self.assertEqual(result['state'], 'failed')
        state = self.state()
        saved = self.store.get_run(WID, state['run_id'])
        self.assertEqual(saved['status'], 'failed')
        self.assertEqual(self.store.get_cues(WID, state['run_id'])['cues'], [])
        self.assertEqual(self.store.get_text(WID, state['run_id'])['text'], '')
        self.assertIn('failed_response_receipt_sha256', saved['parameters'])
        receipt_path = generator.receipt_file(Path(self.args.job_dir), state['inflight']['token'])
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual(base64.b64decode(receipt['raw_base64']), fake.callback(fake.calls[0])['raw'])
        self.assertEqual(self.source.read_text(encoding='utf-8'), SRT)

    def test_explicit_retry_keeps_failed_variant_and_prior_successful_batches(self):
        count = 0
        def callback(body):
            nonlocal count
            count += 1
            if count == 2:
                return response(body, finish='length')
            return response(body)
        fake = FakeClient(callback)
        first = self.run_job(client=fake)
        self.assertEqual(first['error'], 'MODEL_OUTPUT_NOT_COMPLETE')
        old = self.state()['run_id']
        self.args.resume = True
        unchanged = self.run_job(client=fake)
        self.assertEqual(unchanged['requests_this_run'], 0)
        self.args.retry_failed = True
        retried = self.run_job(client=fake)
        self.assertEqual(retried['state'], 'completed')
        self.assertEqual(retried['requests_this_run'], 2)
        self.assertNotEqual(old, self.state()['run_id'])
        self.assertEqual(self.store.status(WID)['counts'], {'completed': 1, 'failed': 1, 'reviews': 0, 'acceptances': 0})
        with self.assertRaisesRegex(generator.GenerationError, '^COMPLETED_VARIANT_IMMUTABLE$'):
            self.run_job(client=fake)

    def test_revision_links_exact_saved_parent_and_original_source_text(self):
        self.run_job()
        original = self.state()['run_id']
        revision = copy.copy(self.args)
        revision.job_dir = str(self.data / 'ai_output_jobs' / 'revision')
        revision.revise_run = original
        fake = FakeClient()
        result = self.run_job(revision, fake)
        self.assertEqual(result['state'], 'completed')
        state = self.state(revision)
        saved = self.store.get_run(WID, state['run_id'])
        self.assertEqual(saved['parameters']['operation'], 'revision')
        self.assertEqual(saved['inputs'][1]['source_run_id'], original)
        cues = self.store.get_cues(WID, state['run_id'])['cues']
        self.assertEqual(cues[0]['source_cues'], [{'run_id': original, 'cue_id': '1'}])
        first_prompt = json.loads(json.loads(fake.calls[0])['messages'][1]['content'])
        self.assertEqual(first_prompt['cues'][0]['draft_text'], 'Synthetic English 1')
        self.assertEqual(first_prompt['cues'][0]['source_text'], '窓を閉めます。')
        self.assertEqual(self.store.status(WID)['counts']['acceptances'], 0)

    def test_revision_rejects_an_unrelated_or_edited_source(self):
        self.run_job()
        revision = copy.copy(self.args)
        revision.job_dir = str(self.data / 'ai_output_jobs' / 'revision')
        revision.revise_run = self.state()['run_id']
        self.source.write_text(SRT.replace('窓', '扉'), encoding='utf-8')
        with self.assertRaisesRegex(generator.GenerationError, '^REVISION_SOURCE_MISMATCH$'):
            self.run_job(revision)
        self.assertFalse(Path(revision.job_dir).exists())

    def test_completed_revision_resume_requires_exact_parent_input_receipt(self):
        self.run_job()
        revision = copy.copy(self.args)
        revision.job_dir = str(self.data / 'ai_output_jobs' / 'revision-receipt')
        revision.revise_run = self.state()['run_id']
        self.run_job(revision)
        revision.resume = True
        self.assertEqual(self.run_job(revision)['requests_this_run'], 0)
        state = self.state(revision)
        payload = json.loads((Path(revision.job_dir) / ('final-' + state['run_id'] + '.json')).read_text(encoding='utf-8'))
        payload['run_id'] = 'e' * 32
        payload['inputs'] = payload['inputs'][:1]
        for cue in payload['output']['cues']:
            cue.pop('source_cues', None)
        saved = self.store.create_run(payload)
        state.update(run_id=saved['run_id'], artifact_sha256=saved['artifact_sha256'])
        generator.atomic_json(Path(revision.job_dir) / 'state.json', state)
        with self.assertRaisesRegex(generator.GenerationError, '^COMPLETION_RECEIPT_MISMATCH$'):
            self.run_job(revision)
        self.assertEqual(len(self.client.calls), 6)

    def test_interruption_after_receipt_write_recovers_without_repeating_request(self):
        original = generator.write_receipt
        count = 0
        def interrupted(*args):
            nonlocal count
            value = original(*args)
            count += 1
            if count == 1:
                raise KeyboardInterrupt()
            return value
        with mock.patch.object(generator, 'write_receipt', side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.run_job()
        self.args.resume = True
        result = self.run_job()
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(result['requests_this_run'], 2)
        self.assertEqual(len(self.client.calls), 3)

    def test_uncertain_request_requires_explicit_retry_and_keeps_journal(self):
        fake = FakeClient(lambda body: (_ for _ in ()).throw(KeyboardInterrupt()))
        with self.assertRaises(KeyboardInterrupt):
            self.run_job(client=fake)
        self.assertIsNotNone(self.state()['inflight'])
        self.args.resume = True
        with self.assertRaisesRegex(generator.GenerationError, '^UNCERTAIN_REQUEST_REQUIRES_EXPLICIT_RETRY$'):
            self.run_job()
        self.assertEqual(len(self.client.calls), 0)
        self.args.retry_failed = True
        self.assertEqual(self.run_job()['state'], 'completed')
        self.assertEqual(len(self.state()['uncertain_requests']), 1)

    def test_changed_checkpoint_hash_is_refused_before_any_new_request(self):
        self.args.max_batches = 1
        self.run_job()
        descriptor = self.state()['completed'][0]
        path = generator.receipt_file(Path(self.args.job_dir), descriptor['token'])
        value = json.loads(path.read_text())
        value['http_status'] = 201
        path.write_text(json.dumps(value), encoding='utf-8')
        self.args.resume = True
        with self.assertRaisesRegex(generator.GenerationError, '^CHECKPOINT_HASH_MISMATCH$'):
            self.run_job()
        self.assertEqual(len(self.client.calls), 1)

    def test_source_change_during_call_prevents_final_candidate(self):
        def callback(body):
            self.source.write_text(SRT.replace('窓', '扉'), encoding='utf-8')
            return response(body)
        result = self.run_job(client=FakeClient(callback))
        self.assertEqual(result['error'], 'SOURCE_CHANGED_DURING_RUN')
        self.assertEqual(self.store.status(WID)['counts']['completed'], 0)
        self.assertEqual(self.store.status(WID)['counts']['failed'], 1)

    def test_new_job_never_overwrites_existing_job_or_input(self):
        self.args.max_batches = 1
        self.run_job()
        with self.assertRaisesRegex(generator.GenerationError, '^NEW_JOB_DIRECTORY_REQUIRED$'):
            self.run_job()
        changed = copy.copy(self.args)
        changed.job_dir = str(self.root / 'outside-app-data')
        with self.assertRaisesRegex(generator.GenerationError, '^JOB_MUST_BE_IN_APP_DATA_JOBS$'):
            self.run_job(changed)
        self.assertFalse(Path(changed.job_dir).exists())

    def test_model_mismatch_and_truncation_are_failed_variants(self):
        for number, fake in enumerate((FakeClient(lambda body: response(body, model='different-model')), FakeClient(lambda body: response(body, finish='length')))):
            args = copy.copy(self.args)
            args.job_dir = str(self.data / 'ai_output_jobs' / ('failed-' + str(number)))
            result = self.run_job(args, fake)
            self.assertEqual(result['state'], 'failed')
        self.assertEqual(self.store.status(WID)['counts']['failed'], 2)

    def test_input_parse_rejects_duplicates_invalid_timing_utf8_and_oversized_single_cue(self):
        for text, code in ((SRT.replace('\n3\n', '\n1\n'), 'SRT_DUPLICATE_CUE_ID'),
                           (SRT.replace('00:00:01,250', '00:60:01,250'), 'SRT_TIMING_INVALID'),
                           (SRT.replace('00:00:00,001', '00:00:01,250'), 'SRT_CUE_INVALID')):
            self.source.write_text(text, encoding='utf-8')
            with self.assertRaisesRegex(generator.GenerationError, '^' + code + '$'):
                self.run_job()
        self.source.write_bytes(b'\xff\xff')
        with self.assertRaisesRegex(generator.GenerationError, '^SRT_UTF8_REQUIRED$'):
            self.run_job()
        self.source.write_text('1\n00:00:00,000 --> 00:00:01,000\n' + 'a' * 3000, encoding='utf-8')
        self.args.max_request_bytes = 2048
        with self.assertRaisesRegex(generator.GenerationError, '^SINGLE_CUE_EXCEEDS_REQUEST_BUDGET$'):
            self.run_job()
        self.assertEqual(len(self.client.calls), 0)

    def test_request_sizes_are_bounded_without_splitting_or_dropping_cues(self):
        _, cues = generator.read_srt(self.source)
        self.args.batch_cues = 50
        self.args.max_request_bytes = max(len(generator.encoded(generator.request_body(self.args, [cue]))) for cue in cues)
        parts = generator.batches(self.args, cues)
        self.assertEqual([c['cue_id'] for part in parts for c in part], ['1', '3', '7'])
        self.assertTrue(all(len(generator.encoded(generator.request_body(self.args, part))) <= self.args.max_request_bytes for part in parts))

    def test_context_is_bounded_to_selected_source_and_not_returned_as_output(self):
        self.args.cue_start = 2
        self.args.cue_count = 2
        self.run_job()
        bodies = [json.loads(json.loads(raw)['messages'][1]['content']) for raw in self.client.calls]
        self.assertEqual([c['cue_id'] for c in bodies[0]['adjacent_context']['after']], ['7'])
        self.assertEqual(bodies[0]['adjacent_context']['before'], [])
        self.assertEqual([c['cue_id'] for c in bodies[1]['adjacent_context']['before']], ['3'])
        self.assertEqual([c['cue_id'] for c in self.store.get_cues(WID, self.state()['run_id'])['cues']], ['3', '7'])
        self.assertEqual(self.source.read_text(encoding='utf-8'), SRT)

    def test_context_is_included_in_request_byte_budget(self):
        _, cues = generator.read_srt(self.source)
        nearby = generator.context_provider(cues)
        self.args.max_request_bytes = max(len(generator.encoded(generator.request_body(self.args, [cue], context=nearby([cue])))) for cue in cues)
        parts = generator.batches(self.args, cues, nearby=nearby)
        self.assertEqual([c['cue_id'] for part in parts for c in part], ['1', '3', '7'])
        self.assertTrue(all(len(generator.encoded(generator.request_body(self.args, part, context=nearby(part)))) <= self.args.max_request_bytes for part in parts))
        self.args.max_request_bytes = 1
        with self.assertRaisesRegex(generator.GenerationError, 'SINGLE_CUE_EXCEEDS_REQUEST_BUDGET'):
            generator.batches(self.args, cues, nearby=nearby)

    def test_quality_report_is_content_free_and_aggregate_manifest_has_no_accuracy_claim(self):
        self.run_job()
        report = json.loads((Path(self.args.job_dir) / 'subtitle-quality.json').read_text(encoding='utf-8'))
        quality = self.store.get_run(WID, self.state()['run_id'])['parameters']['subtitle_quality']
        self.assertEqual(quality['status'], 'checked')
        self.assertEqual(quality['profile'], 'en')
        self.assertEqual(quality['cue_count'], 3)
        self.assertFalse(quality['meaning_verified'])
        self.assertNotIn('flagged_cues', quality)
        self.assertNotIn('Synthetic English', json.dumps(report))
        self.assertEqual(quality['report_sha256'], generator.sha(generator.encoded(report)))

    def test_quality_limit_does_not_discard_translation_or_report_pass(self):
        with mock.patch.object(generator, 'analyze', side_effect=ValueError('bounded')):
            result = self.run_job()
        self.assertEqual(result['state'], 'completed')
        quality = self.store.get_run(WID, self.state()['run_id'])['parameters']['subtitle_quality']
        self.assertEqual(quality['status'], 'not_checked')
        self.assertNotIn('flagged_count', quality)
        self.assertFalse(quality['meaning_verified'])

    def test_uncalibrated_language_is_explicit(self):
        self.args.target_language = 'es'
        self.run_job()
        quality = self.store.get_run(WID, self.state()['run_id'])['parameters']['subtitle_quality']
        self.assertEqual(quality['profile'], 'uncalibrated')
        self.assertEqual(quality['flag_counts']['needs_language_calibration'], 3)

    def test_resume_refuses_changed_quality_rules_even_if_prompts_are_identical(self):
        self.args.max_batches = 1
        self.run_job()
        before = len(self.client.calls)
        substitute = self.root / 'synthetic-quality-revision.py'
        substitute.write_text('# altered thresholds only', encoding='utf-8')
        self.args.resume = True
        with mock.patch.object(generator.quality_rules, '__file__', str(substitute)):
            with self.assertRaises(generator.GenerationError):
                self.run_job()
        self.assertEqual(len(self.client.calls), before)

    def test_final_store_commit_replay_is_idempotent_after_checkpoint_failure(self):
        original = generator.atomic_json
        def interrupted(path, value):
            if path.name == 'state.json' and value.get('status') == 'completed':
                raise KeyboardInterrupt()
            return original(path, value)
        with mock.patch.object(generator, 'atomic_json', side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.run_job()
        self.assertEqual(self.store.status(WID)['counts']['completed'], 1)
        self.args.resume = True
        result = self.run_job()
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(result['requests_this_run'], 0)
        self.assertEqual(self.store.status(WID)['counts']['completed'], 1)

    def test_cli_stdout_never_prints_source_paths_work_ids_or_exception_details(self):
        stream = io.StringIO()
        with mock.patch.object(generator, 'run', side_effect=OSError('PRIVATE SENTINEL ' + str(self.source))), contextlib.redirect_stdout(stream):
            code = generator.main(['--srt', str(self.source), '--data-root', str(self.data), '--job-dir', self.args.job_dir,
                                   '--work-id', WID, '--endpoint', self.args.endpoint, '--endpoint-id', self.args.endpoint_id, '--model', self.args.model])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(stream.getvalue())['error'], 'LOCAL_GENERATION_FAILED')
        self.assertNotIn('PRIVATE SENTINEL', stream.getvalue())
        self.assertNotIn(str(self.source), stream.getvalue())
        self.assertNotIn(WID, stream.getvalue())
        stderr = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
            generator.main(['--invalid-private-argument'])
        self.assertEqual(stderr.getvalue(), '')

    def test_source_hardlinks_and_protected_paths_are_rejected_before_model_use(self):
        link = self.root / 'hardlinked.srt'
        os.link(self.source, link)
        with self.assertRaisesRegex(generator.GenerationError, '^PATH_REFUSED$'):
            self.run_job()
        with self.assertRaisesRegex(generator.GenerationError, '^PATH_REFUSED$'):
            generator.checked_path(self.root / 'Owner_Private' / 'never-read.srt', file=True)
        self.assertFalse((self.root / 'Owner_Private').exists())
        self.assertEqual(len(self.client.calls), 0)

    def test_many_small_batches_do_not_reparse_or_reserialize_whole_source_per_request(self):
        total = 30
        text = '\n\n'.join(f'{n}\n00:00:00,000 --> 00:00:01,000\nSynthetic source {n}' for n in range(1, total + 1))
        self.source.write_text(text, encoding='utf-8')
        self.args.max_batches = 100
        original_encoded = generator.encoded
        full_cue_list_visits = 0
        def counted(value):
            nonlocal full_cue_list_visits
            if isinstance(value, list) and len(value) > self.args.batch_cues and isinstance(value[0], dict) and 'cue_id' in value[0]:
                full_cue_list_visits += len(value)
            return original_encoded(value)
        with mock.patch.object(generator, 'read_srt', wraps=generator.read_srt) as reads, mock.patch.object(generator, 'encoded', side_effect=counted):
            result = self.run_job()
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(result['requests_this_run'], total)
        self.assertEqual(reads.call_count, 2)
        self.assertLessEqual(full_cue_list_visits, total)

    def test_sample_preserves_original_ids_times_full_input_hash_and_selection(self):
        self.args.cue_start = 2
        self.args.cue_count = 2
        original = self.source.read_bytes()
        result = self.run_job()
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(result['source_cues'], 2)
        self.assertEqual(result['run_id'], self.state()['run_id'])
        saved = self.store.get_run(WID, result['run_id'])
        cues = self.store.get_cues(WID, result['run_id'])['cues']
        self.assertEqual([cue['cue_id'] for cue in cues], ['3', '7'])
        self.assertEqual([(cue['start_ms'], cue['end_ms']) for cue in cues], [(1250, 2500), (3000, 4500)])
        self.assertEqual(saved['inputs'][0]['sha256'], generator.sha(original))
        _, original_cues = generator.read_srt(self.source)
        selection = {'start_ordinal': 2, 'cue_count': 2, 'source_total_cues': 3,
                     'selected_cues_sha256': generator.sha(generator.encoded(original_cues[1:])),
                     'full_source': False}
        self.assertEqual(saved['parameters']['selection'], selection)
        self.assertEqual(result['selection'], selection)
        self.assertEqual(self.state()['identity']['selection'], selection)
        resume = (Path(self.args.job_dir) / 'RESUME.md').read_text(encoding='utf-8')
        vector = json.loads(resume.split('```json\n', 1)[1].split('\n```', 1)[0])
        self.assertEqual(vector[vector.index('--cue-start') + 1], '2')
        self.assertEqual(vector[vector.index('--cue-count') + 1], '2')
        self.assertEqual(self.source.read_bytes(), original)

    def test_start_without_count_selects_remaining_ordinals(self):
        self.args.cue_start = 3  # SRT cue ID here is 7, not 3.
        result = self.run_job()
        self.assertEqual(result['selection']['cue_count'], 1)
        self.assertEqual(self.store.get_cues(WID, result['run_id'])['cues'][0]['cue_id'], '7')

    def test_invalid_or_out_of_range_sample_never_truncates_or_calls_model(self):
        for start, count in ((0, 1), (-1, 1), (True, 1), (1, 0), (1, -1), (1, True),
                             (4, None), (3, 2), (1, 4), (1, generator.MAX_CUES + 1)):
            args = copy.copy(self.args)
            args.cue_start, args.cue_count = start, count
            with self.subTest(start=start, count=count), self.assertRaisesRegex(generator.GenerationError, '^CUE_SELECTION_'):
                self.run_job(args)
        self.assertEqual(self.client.calls, [])
        self.assertFalse(Path(self.args.job_dir).exists())

    def test_sample_pause_resume_binds_selection_and_reports_finalized_id_only(self):
        self.args.cue_start, self.args.cue_count = 2, 2
        self.args.max_batches = 1
        paused = self.run_job()
        self.assertEqual(paused['state'], 'paused')
        self.assertNotIn('run_id', paused)
        self.args.resume = True
        for start, count in ((1, 2), (2, 1)):
            changed = copy.copy(self.args)
            changed.cue_start, changed.cue_count = start, count
            with self.assertRaisesRegex(generator.GenerationError, '^RESUME_INPUT_OR_SETTINGS_CHANGED$'):
                self.run_job(changed)
        resumed = self.run_job()
        self.assertEqual(resumed['state'], 'completed')
        self.assertEqual(resumed['requests_this_run'], 1)
        self.assertEqual(resumed['selection'], paused['selection'])
        self.assertEqual(self.run_job()['run_id'], resumed['run_id'])

    def test_sample_revision_requires_exact_parent_sample_and_full_original_hash(self):
        self.args.cue_start, self.args.cue_count = 2, 2
        direct = self.run_job()
        revision = copy.copy(self.args)
        revision.job_dir = str(self.data / 'ai_output_jobs' / 'sample-revision')
        revision.revise_run = direct['run_id']
        revision.cue_start = 1
        with self.assertRaisesRegex(generator.GenerationError, '^REVISION_SELECTION_MISMATCH$'):
            self.run_job(revision)
        revision.cue_start = 2
        self.source.write_bytes(self.source.read_bytes().replace('窓'.encode(), '扉'.encode()))
        with self.assertRaisesRegex(generator.GenerationError, '^REVISION_SOURCE_MISMATCH$'):
            self.run_job(revision)  # The changed cue is outside the requested sample.
        self.source.write_text(SRT, encoding='utf-8', newline='')
        final = self.run_job(revision)
        self.assertEqual(final['selection'], direct['selection'])
        saved = self.store.get_cues(WID, final['run_id'])['cues']
        self.assertEqual(saved[0]['source_cues'], [{'run_id': direct['run_id'], 'cue_id': '3'}])

    def test_legacy_parent_without_selection_is_allowed_only_for_exact_full_source(self):
        self.run_job()
        full = self.state()['run_id']
        manifest = self.store.get_run(WID, full)
        legacy = {key: copy.deepcopy(manifest[key]) for key in
                  ('work_id', 'role', 'engine', 'parameters', 'prompt_sha256', 'inputs',
                   'evidence_kind', 'language', 'status')}
        legacy['parameters'].pop('selection')
        legacy['run_id'] = 'a' * 32
        legacy['output'] = {'cues': self.store.get_cues(WID, full)['cues']}
        self.store.create_run(legacy)
        revision = copy.copy(self.args)
        revision.job_dir = str(self.data / 'ai_output_jobs' / 'legacy-revision')
        revision.revise_run = legacy['run_id']
        self.assertEqual(self.run_job(revision)['state'], 'completed')
        legacy['run_id'] = 'b' * 32
        legacy['output']['cues'] = legacy['output']['cues'][1:]
        self.store.create_run(legacy)
        revision.job_dir = str(self.data / 'ai_output_jobs' / 'legacy-sample-refused')
        revision.revise_run, revision.cue_start, revision.cue_count = legacy['run_id'], 2, 2
        with self.assertRaisesRegex(generator.GenerationError, '^REVISION_SELECTION_MISMATCH$'):
            self.run_job(revision)

    def test_remaining_job_deadline_caps_every_new_request_timeout(self):
        self.args.max_seconds = 120
        self.args.timeout = 100
        elapsed = [0.0]
        timeouts = []
        def callback(body):
            elapsed[0] += 45.0
            return response(body)
        fake = FakeClient(callback)
        def factory(endpoint, key, timeout):
            timeouts.append(timeout)
            return fake
        result = generator.run(self.args, client_factory=factory, clock=lambda: elapsed[0])
        self.assertEqual(timeouts, [100, 75.0, 30.0])
        self.assertEqual(result['state'], 'completed')  # Mock ignores timeouts; the real client receives each cap.

    def test_budget_expiry_pauses_without_another_request_or_uncertain_marker(self):
        self.args.max_seconds = 1
        elapsed = [0.0]
        def callback(body):
            elapsed[0] = 1.0
            return response(body)
        result = self.run_job(client=FakeClient(callback), clock=lambda: elapsed[0])
        self.assertEqual(result['state'], 'paused')
        self.assertEqual(result['requests_this_run'], 1)
        self.assertIsNone(self.state()['inflight'])
        self.assertNotIn('run_id', result)

    def test_checkpoint_write_time_is_deducted_before_request_or_clean_pause(self):
        self.args.max_seconds = 1
        for spent in (0.75, 1.0):
            args = copy.copy(self.args)
            args.job_dir = str(self.data / 'ai_output_jobs' / ('journal-' + str(spent)))
            args.cue_count = 1
            elapsed, timeouts = [0.0], []
            original = generator.atomic_json
            def journal(path, value):
                original(path, value)
                if path.name == 'state.json' and value.get('inflight'):
                    elapsed[0] = spent
            def factory(endpoint, key, timeout):
                timeouts.append(timeout)
                return FakeClient()
            with self.subTest(spent=spent), mock.patch.object(generator, 'atomic_json', side_effect=journal):
                result = generator.run(args, client_factory=factory, clock=lambda: elapsed[0])
            self.assertEqual(timeouts, [0.25] if spent < 1 else [])
            self.assertEqual(result['state'], 'completed' if spent < 1 else 'paused')
            self.assertIsNone(self.state(args)['inflight'])

    def test_client_configuration_failure_does_not_leave_uncertain_request(self):
        with self.assertRaisesRegex(generator.GenerationError, '^AUTH_ENV_MISSING_OR_INVALID$'):
            generator.run(self.args, client_factory=lambda *args: (_ for _ in ()).throw(
                generator.GenerationError('AUTH_ENV_MISSING_OR_INVALID')))
        self.assertIsNone(self.state()['inflight'])


class NetworkAndResponseTests(unittest.TestCase):
    def test_fractional_remaining_timeout_is_supported_and_invalid_values_refused(self):
        with mock.patch.object(urllib.request, 'build_opener'):
            self.assertEqual(generator.LocalClient('http://127.0.0.1/v1', timeout=0.125).timeout, 0.125)
            for timeout in (0, -1, True, float('nan'), float('inf'), 301):
                with self.subTest(timeout=timeout), self.assertRaisesRegex(generator.GenerationError, '^TIMEOUT_INVALID$'):
                    generator.LocalClient('http://127.0.0.1/v1', timeout=timeout)

    def test_endpoint_policy_refuses_public_dns_cloud_metadata_userinfo_and_redirect_paths(self):
        for url in ('https://example.com/v1', 'http://localhost:8080/v1', 'http://8.8.8.8/v1',
                    'http://169.254.169.254/v1', 'http://100.100.100.200/v1', 'http://0.0.0.0/v1',
                    'http://user:secret@127.0.0.1/v1', 'http://127.0.0.1/v1?key=x',
                    'http://127.0.0.1/proxy/v1', 'file:///v1', 'http://[::ffff:127.0.0.1]/v1',
                    'http://[fd00::1%eth0]/v1', 'http://127.0.0.1/v1\n'):
            with self.subTest(url=url), self.assertRaisesRegex(generator.GenerationError, '^LOCAL_LITERAL_ENDPOINT_REQUIRED$'):
                generator.local_endpoint(url)
        for url in ('http://127.0.0.1:8080/v1', 'http://10.0.0.10/v1', 'https://192.168.1.10/v1', 'http://100.84.0.10/v1', 'http://[::1]:8080/v1', 'http://[fd00::1]/v1'):
            self.assertEqual(generator.local_endpoint(url), url)

    def test_environment_proxy_is_disabled_and_key_is_header_only(self):
        opener = mock.Mock()
        response_mock = mock.MagicMock()
        response_mock.__enter__.return_value = response_mock
        response_mock.read1.side_effect = [b'{}', b'']
        response_mock.status = 200
        opener.open.return_value = response_mock
        with mock.patch.dict(os.environ, {'HTTP_PROXY': 'http://cloud.invalid', 'HTTPS_PROXY': 'http://cloud.invalid', 'ALL_PROXY': 'http://cloud.invalid', 'SYNTHETIC_LOCAL_KEY': 'synthetic-secret'}), mock.patch('urllib.request.build_opener', return_value=opener) as build:
            client = generator.LocalClient('http://127.0.0.1:8080/v1', 'SYNTHETIC_LOCAL_KEY', 17)
            result = client.request(b'{"synthetic":true}')
        proxies = [value for value in build.call_args.args if isinstance(value, urllib.request.ProxyHandler)]
        self.assertEqual(proxies[0].proxies, {})
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_header('Authorization'), 'Bearer synthetic-secret')
        self.assertNotIn(b'synthetic-secret', request.data)
        self.assertEqual(opener.open.call_args.kwargs['timeout'], 17)
        self.assertTrue(all(call.args[0] <= 65536 for call in response_mock.read1.call_args_list))
        self.assertTrue(result['complete'])

    def test_redirects_are_rejected_even_for_private_destinations(self):
        handler = generator.NoRedirect()
        for target in ('https://example.com/v1', 'http://192.168.1.10/v1'):
            with self.assertRaisesRegex(generator.GenerationError, '^REDIRECT_REFUSED$'):
                handler.redirect_request(urllib.request.Request('http://127.0.0.1/v1'), None, 302, 'private', {}, target)

    def test_http_error_body_and_oversize_response_retained_without_leaking_exception(self):
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.HTTPError('http://127.0.0.1/v1', 400, 'PRIVATE REASON', {}, io.BytesIO(b'{"private":"synthetic"}'))
        with mock.patch('urllib.request.build_opener', return_value=opener):
            client = generator.LocalClient('http://127.0.0.1/v1')
            result = client.request(b'{}')
        self.assertEqual(result['raw'], b'{"private":"synthetic"}')
        self.assertEqual(result['transport_code'], 'HTTP_REJECTED')
        self.assertNotIn('PRIVATE REASON', str(result))
        result_mock = mock.MagicMock()
        result_mock.__enter__.return_value = result_mock
        result_mock.read1.return_value = b'x' * (generator.MAX_RESPONSE + 1)
        result_mock.status = 200
        opener.open.side_effect = None
        opener.open.return_value = result_mock
        result = client.request(b'{}')
        self.assertEqual(result['transport_code'], 'RESPONSE_TOO_LARGE')
        self.assertFalse(result['complete'])

    def test_incomplete_and_timed_out_bodies_keep_every_available_chunk(self):
        for error in (http.client.IncompleteRead(b'partial', 50), TimeoutError('PRIVATE MESSAGE')):
            reply = mock.MagicMock()
            reply.__enter__.return_value = reply
            reply.status = 200
            reply.read1.side_effect = [b'first-', error]
            opener = mock.Mock()
            opener.open.return_value = reply
            with mock.patch('urllib.request.build_opener', return_value=opener):
                result = generator.LocalClient('http://127.0.0.1/v1').request(b'{}')
            self.assertEqual(result['raw'], b'first-partial' if isinstance(error, http.client.IncompleteRead) else b'first-')
            self.assertFalse(result['complete'])
            self.assertEqual(result['transport_code'], 'LOCAL_RESPONSE_INCOMPLETE')
            self.assertNotIn('PRIVATE MESSAGE', str(result))

    def test_http_error_partial_bytes_are_not_discarded(self):
        class Partial(io.BytesIO):
            def read1(self, count=-1):
                raise http.client.IncompleteRead(b'failed-body-prefix', 50)
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.HTTPError('http://127.0.0.1/v1', 500, 'PRIVATE REASON', {}, Partial())
        with mock.patch('urllib.request.build_opener', return_value=opener):
            result = generator.LocalClient('http://127.0.0.1/v1').request(b'{}')
        self.assertEqual(result['raw'], b'failed-body-prefix')
        self.assertFalse(result['complete'])
        self.assertEqual(result['transport_code'], 'HTTP_REJECTED')

    def test_body_deadline_stops_a_trickling_response_and_marks_prefix_incomplete(self):
        reply = SimpleNamespace(length=None, read1=mock.Mock(return_value=b'x'))
        times = iter([0, 0.9, 1.1])
        raw, complete, code = generator.bounded_response(reply, 1, clock=lambda: next(times))
        self.assertEqual(raw, b'xx')
        self.assertFalse(complete)
        self.assertEqual(code, 'LOCAL_REQUEST_DEADLINE')
        self.assertEqual(reply.read1.call_count, 2)

    def test_early_eof_against_content_length_is_not_accepted_as_complete(self):
        reply = SimpleNamespace(length=20, read1=mock.Mock(side_effect=[b'short', b'']))
        raw, complete, code = generator.bounded_response(reply, 10, clock=lambda: 0)
        self.assertEqual(raw, b'short')
        self.assertFalse(complete)
        self.assertEqual(code, 'LOCAL_RESPONSE_INCOMPLETE')

    def test_structural_validation_rejects_duplicate_ids_wrong_types_missing_and_empty_rows(self):
        expected = [{'cue_id': '1', 'start_ms': 0, 'end_ms': 1000, 'text': 'Synthetic source'}]
        args = argparse.Namespace(model='synthetic', source_language='ja', target_language='en', max_output_tokens=512, no_thinking=False)
        body = generator.encoded(generator.request_body(args, expected))
        mutations = (lambda cues: cues.clear(), lambda cues: cues[0].update(text=''),
                     lambda cues: cues[0].update(start_ms=False), lambda cues: cues[0].update(cue_id='unknown'),
                     lambda cues: cues[0].update(extra='unsupported'))
        for change in mutations:
            with self.assertRaises(generator.GenerationError):
                generator.validate_response(response(body, change=change), expected, 'synthetic')
        with self.assertRaisesRegex(generator.GenerationError, '^DUPLICATE_JSON_KEY$'):
            generator.strict_json('{"cues":[],"cues":[]}')


if __name__ == '__main__':
    unittest.main()
