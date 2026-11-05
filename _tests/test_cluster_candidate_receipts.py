"""Invented, deterministic chunked-transcription evidence; no model/media I/O."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ai_candidate_receipts import CandidateReceiptError, build_asr_receipt, digest
from cluster_candidate_receipts import prepare_cluster_candidate


class ClusterReceipts(unittest.TestCase):
    def chunk(self, index, start, end, *, model='fixture-whisper', cues=None, empty=False,
              language='ja', revision='unknown', decoded=None):
        decoded = end - start if decoded is None else decoded
        audio_hash = hashlib.sha256(f'generated PCM chunk {index}'.encode()).hexdigest()
        cues = ([] if empty else [{'start': 0.2, 'end': 1.2, 'text': 'Invented repeated phrase.'}]
                ) if cues is None else cues
        receipt = build_asr_receipt(cues, audio_sha256=audio_hash, model_id=model,
            model_revision=revision, device='cpu', compute_type='int8',
            details={'decode_completed': True, 'decoded_duration': decoded}, language=language,
            **({'allow_empty': True} if empty else {}))
        return dict(index=index, start=start, end=end, decoded_duration=decoded,
                    audio_sha256=audio_hash, receipt=receipt)

    def chunks(self):
        return [self.chunk(0, 0, 5), self.chunk(1, 5, 10)]

    def prepare(self, chunks=None, **kwargs):
        return prepare_cluster_candidate(work_id='Fixture/Nested/Track.wav',
            audio_sha256='a' * 64, duration=10, chunks=self.chunks() if chunks is None else chunks,
            run_id='b' * 32, **kwargs)

    def assertCode(self, code, chunks, **kwargs):
        with self.assertRaises(CandidateReceiptError) as ctx:
            self.prepare(chunks, **kwargs)
        self.assertEqual(ctx.exception.code, code)

    def test_same_model_keeps_identity_and_full_source_provenance(self):
        result = self.prepare()
        payload = result['payload']
        self.assertEqual(payload['engine'], {'model_id': 'fixture-whisper', 'runtime': 'faster-whisper', 'revision': 'unknown'})
        self.assertEqual(payload['inputs'][0], {'kind': 'audio', 'sha256': 'a' * 64})
        self.assertEqual(payload['inputs'][1]['sha256'], digest(result['raw_output']))
        self.assertEqual(payload['parameters']['chunk_manifest_sha256'], digest(result['raw_output']))
        self.assertEqual([cue['start_ms'] for cue in payload['output']['cues']], [200, 5200])
        self.assertEqual(payload['parameters']['chunk_count'], 2)

    def test_different_models_are_explicit_composite_with_table(self):
        result = self.prepare([self.chunk(0, 0, 5), self.chunk(1, 5, 10, model='second-whisper')])
        payload = result['payload']
        self.assertEqual(payload['engine']['runtime'], 'chunked-asr-composite')
        self.assertEqual(payload['parameters']['model_count'], 2)
        self.assertIn('mixed-asr-workers', payload['engine']['model_id'])

    def test_different_revision_is_not_reported_as_one_engine(self):
        result = self.prepare([self.chunk(0, 0, 5), self.chunk(1, 5, 10, revision='known-r2')])
        self.assertEqual(result['payload']['parameters']['model_count'], 2)

    def test_exact_raw_receipts_unchanged_and_detached(self):
        chunks = self.chunks()
        original = copy.deepcopy(chunks)
        result = self.prepare(chunks)
        self.assertEqual(chunks, original)
        self.assertEqual(result['raw_output']['chunks'], original)
        chunks[0]['receipt']['cues'][0]['text'] = 'later caller edit'
        self.assertEqual(result['raw_output']['chunks'], original)

    def test_repeated_words_are_never_deduplicated(self):
        repeated = [{'start': 0, 'end': .3, 'text': 'tap'}, {'start': .4, 'end': .7, 'text': 'tap'}]
        result = self.prepare([self.chunk(0, 0, 5, cues=repeated), self.chunk(1, 5, 10)])
        self.assertEqual([cue['text'] for cue in result['cues']][:2], ['tap', 'tap'])

    def test_overlapping_cues_preserved(self):
        cues = [{'start': .5, 'end': 1.5, 'text': 'a'}, {'start': 1., 'end': 2., 'text': 'b'}]
        result = self.prepare([self.chunk(0, 0, 5, cues=cues), self.chunk(1, 5, 10)])
        self.assertEqual(len(result['cues']), 3)

    def test_small_end_overshoot_clamped_and_recorded(self):
        chunk = self.chunk(0, 0, 5, cues=[{'start': 4.7, 'end': 5.9, 'text': 'tail'}])
        result = self.prepare([chunk, self.chunk(1, 5, 10)])
        self.assertEqual(result['cues'][0]['end'], 5)
        self.assertEqual(result['payload']['parameters']['clamped_cues'], 1)
        self.assertEqual(result['raw_output']['adjustments'][0]['end_before'], 5.9)
        self.assertEqual(result['raw_output']['chunks'][0]['receipt']['cues'][0]['end'], 5.9)

    def test_large_overshoot_rejected(self):
        self.assertCode('CHUNK_CUE_OUT_OF_BOUNDS', [self.chunk(0, 0, 5, cues=[
            {'start': 4, 'end': 7, 'text': 'bad'}]), self.chunk(1, 5, 10)])

    def test_cue_start_at_boundary_rejected(self):
        self.assertCode('CHUNK_CUE_OUT_OF_BOUNDS', [self.chunk(0, 0, 5, cues=[
            {'start': 5, 'end': 5.4, 'text': 'bad'}]), self.chunk(1, 5, 10)])

    def test_small_final_extraction_tolerance_clamps_to_actual_audio(self):
        result = self.prepare([self.chunk(0, 0, 5), self.chunk(1, 5, 10, decoded=4.95,
            cues=[{'start': 4.5, 'end': 5, 'text': 'tail'}])])
        self.assertEqual(result['cues'][-1]['end'], 9.95)
        self.assertEqual(result['payload']['parameters']['decoded_seconds'], 9.95)

    def test_internal_gap_cannot_use_final_duration_tolerance(self):
        self.assertCode('CHUNK_EXTRACTION_DURATION_MISMATCH', [
            self.chunk(0, 0, 5, decoded=4.95), self.chunk(1, 5, 10)])

    def test_partial_audio_rejected(self):
        self.assertCode('CHUNK_EXTRACTION_DURATION_MISMATCH', [
            self.chunk(0, 0, 5), self.chunk(1, 5, 10, decoded=4)])

    def test_reported_decoder_duration_must_match_wav(self):
        chunks = self.chunks()
        chunks[0]['receipt']['parameters']['details']['decoded_duration'] = 2
        self.assertCode('CHUNK_DECODE_DURATION_MISMATCH', chunks)

    def test_unconfirmed_decoder_rejected(self):
        chunks = self.chunks()
        chunks[0]['receipt']['parameters']['details'].pop('decode_completed')
        self.assertCode('CHUNK_DECODE_NOT_CONFIRMED', chunks)

    def test_worker_audio_hash_must_match_uploaded_bytes(self):
        chunks = self.chunks()
        chunks[0]['receipt']['audio_sha256'] = '0' * 64
        self.assertCode('CHUNK_AUDIO_MISMATCH', chunks)

    def test_missing_middle_interval_rejected(self):
        self.assertCode('INCOMPLETE_CHUNK_COVERAGE', [self.chunk(0, 0, 4), self.chunk(1, 5, 10)])

    def test_overlap_interval_rejected(self):
        self.assertCode('INCOMPLETE_CHUNK_COVERAGE', [self.chunk(0, 0, 6), self.chunk(1, 5, 10)])

    def test_missing_final_interval_rejected(self):
        self.assertCode('INCOMPLETE_CHUNK_COVERAGE', [self.chunk(0, 0, 5)])

    def test_out_of_order_completion_must_be_ordered_by_plan_first(self):
        self.assertCode('CHUNK_ORDER_MISMATCH', list(reversed(self.chunks())))

    def test_duplicate_receipt_rejected(self):
        chunks = self.chunks()
        chunks[1]['receipt']['receipt_id'] = chunks[0]['receipt']['receipt_id']
        self.assertCode('REUSED_CHUNK_RECEIPT', chunks)

    def test_language_mismatch_rejected(self):
        self.assertCode('CHUNK_LANGUAGE_MISMATCH', [self.chunk(0, 0, 5), self.chunk(1, 5, 10, language='en')])

    def test_verified_zero_cue_chunk_kept_as_evidence(self):
        result = self.prepare([self.chunk(0, 0, 5, empty=True), self.chunk(1, 5, 10)])
        self.assertEqual(result['payload']['parameters']['zero_cue_chunks'], 1)
        self.assertEqual(len(result['raw_output']['chunks']), 2)
        self.assertEqual(result['cues'][0]['start'], 5.2)

    def test_all_empty_not_published_as_full_transcription(self):
        self.assertCode('NO_TRANSCRIPTION_OUTPUT', [self.chunk(0, 0, 5, empty=True), self.chunk(1, 5, 10, empty=True)])

    def test_internal_reported_shortfall_cannot_chain_tolerances(self):
        chunks = [self.chunk(0, 0, 5, decoded=4.98), self.chunk(1, 5, 10)]
        chunks[0]['receipt']['parameters']['details']['decoded_duration'] = 4.96
        self.assertCode('CHUNK_DECODE_DURATION_MISMATCH', chunks)

    def test_final_reported_shortfall_cannot_chain_tolerances(self):
        chunks = [self.chunk(0, 0, 5), self.chunk(1, 5, 10, decoded=4.90)]
        chunks[1]['receipt']['parameters']['details']['decoded_duration'] = 4.80
        self.assertCode('CHUNK_DECODE_DURATION_MISMATCH', chunks)

    def test_long_source_ids_have_short_deterministic_merged_ids(self):
        result = self.prepare([self.chunk(0, 0, 5, cues=[
            {'cue_id': 'x' * 96, 'start': 0, 'end': 1, 'text': 'long id'}]), self.chunk(1, 5, 10)])
        self.assertEqual(result['cues'][0]['cue_id'], 'c0000.1')
        self.assertEqual(result['raw_output']['chunks'][0]['receipt']['cues'][0]['cue_id'], 'x' * 96)

    def test_inexact_millisecond_after_boundary_clamp_rejected(self):
        self.assertCode('CHUNK_CUE_BELOW_STORE_PRECISION', [self.chunk(0, 0, 5, cues=[
            {'start': 4.9996, 'end': 5.5, 'text': 'too short'}]), self.chunk(1, 5, 10)])

    def test_non_numeric_boolean_and_nonfinite_duration_rejected(self):
        for value in (True, float('nan'), float('inf'), -1, '5'):
            with self.subTest(value=value):
                chunks = self.chunks()
                chunks[0]['decoded_duration'] = value
                with self.assertRaises(CandidateReceiptError):
                    self.prepare(chunks)

    def test_receipt_evidence_bound_enforced_without_trimming(self):
        with patch('ai_evidence_receipts.MAX_RAW_BYTES', 10):
            self.assertCode('RAW_OUTPUT_TOO_LARGE', self.chunks())

    def coordinator(self):
        return {'plan_sha256': 'd' * 64, 'processing_code_sha256': 'e' * 64,
                'lanes': [{'id': 'remote-0', 'kind': 'remote', 'model_id': 'fixture-whisper'}],
                'chunk_lane_ids': ['remote-0', 'remote-0']}

    def test_coordinator_lane_map_bound_to_raw_manifest(self):
        coordinator = self.coordinator()
        result = self.prepare(coordinator=coordinator)
        self.assertEqual(result['raw_output']['coordinator'], coordinator)
        self.assertEqual(result['payload']['parameters']['chunk_lane_ids'], ['remote-0'] * 2)
        self.assertEqual(result['payload']['inputs'][1]['sha256'], digest(result['raw_output']))

    def test_wrong_coordinator_model_rejected(self):
        coordinator = self.coordinator()
        coordinator['lanes'][0]['model_id'] = 'incorrect model'
        self.assertCode('CHUNK_LANE_MISMATCH', self.chunks(), coordinator=coordinator)

    def test_extra_url_or_credentials_not_retained_as_coordinator_metadata(self):
        coordinator = self.coordinator()
        coordinator['lanes'][0]['url'] = 'http://127.0.0.1'
        self.assertCode('INVALID_COORDINATOR_PROVENANCE', self.chunks(), coordinator=coordinator)

    def test_store_import_replay_matches_cues_and_evidence_hash(self):
        from ai_evidence_receipts import spool_evidence_candidate
        from collect_ai_candidates import collect
        from ai_outputs import OutputStore
        result = self.prepare()
        with tempfile.TemporaryDirectory(prefix='sasayaki-chunk-evidence-synthetic-') as temp:
            root = Path(temp)
            inbox, data = root / 'inbox', root / 'data'
            data.mkdir()
            saved = spool_evidence_candidate(result['payload'], outbox=inbox, raw_output=result['raw_output'])
            first = collect(inbox=inbox, data_root=data, receipts=[saved.name], synthetic=True)
            second = collect(inbox=inbox, data_root=data, receipts=[saved.name], synthetic=True)
            self.assertEqual(first['imported'], 1)
            self.assertEqual(second['replayed'], 1)
            store = OutputStore(data)
            page = store.get_cues(result['payload']['work_id'], result['payload']['run_id'])
            self.assertEqual(page['cues'], result['payload']['output']['cues'])
            manifest = store.get_run(result['payload']['work_id'], result['payload']['run_id'])
            self.assertFalse(manifest['canonical_changed'])
            self.assertEqual(manifest['parameters']['chunk_manifest_sha256'], digest(result['raw_output']))


if __name__ == '__main__':
    unittest.main()
