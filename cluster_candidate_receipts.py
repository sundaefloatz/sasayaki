"""Build a whole-work comparison from verified chunk receipts, without I/O.

Chunks are excerpts, not independent full-work transcriptions. Their exact raw
receipts remain local in the evidence envelope. No quality judgment is inferred.
"""
from __future__ import annotations

import math
import json
import re
from uuid import uuid4

from ai_candidate_receipts import (
    CandidateReceiptError, MAX_CUES, MAX_SECONDS,
    normalize_work_id, validate_receipt,
)

MAX_CHUNKS = 64
DURATION_TOLERANCE = 0.1
INTERNAL_DURATION_TOLERANCE = 0.02
MAX_END_OVERSHOOT = 1.201
_HASH = re.compile(r'^[a-f0-9]{64}$')
_ID = re.compile(r'^[a-f0-9]{32}$')
_LABEL = re.compile(r'^[A-Za-z0-9_.-]{1,64}$')


def _error(code):
    raise CandidateReceiptError(code)


def _seconds(value, *, positive=False):
    if (type(value) not in (int, float) or not math.isfinite(value)
            or value < 0 or value > MAX_SECONDS or (positive and value == 0)):
        _error('INVALID_CHUNK_TIMING')
    return float(value)


def _hash(value):
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        _error('INVALID_CHUNK_DIGEST')
    return value


def _bounded_encoded(value, limit):
    output = bytearray()
    try:
        encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
        for part in encoder.iterencode(value):
            raw = part.encode('utf-8')
            if len(output) + len(raw) > limit:
                _error('RAW_OUTPUT_TOO_LARGE')
            output.extend(raw)
    except (TypeError, ValueError, UnicodeError, RecursionError) as error:
        if isinstance(error, CandidateReceiptError):
            raise
        _error('INVALID_CHUNK_JSON')
    return bytes(output)


def prepare_cluster_candidate(*, work_id, audio_sha256, duration, chunks, run_id=None, coordinator=None):
    """Return payload/raw_output/seconds cues for a completed chunked ASR job.

    Extraction must already be verified by the coordinator. This additionally
    binds every receipt to that extraction and rejects missing coverage. Small
    decoder/postprocessor end overshoots are clamped and listed, never hidden.
    There is deliberately no text-based deduplication or boundary word guessing.
    """
    work_id = normalize_work_id(work_id)
    _hash(audio_sha256)
    duration = _seconds(duration, positive=True)
    run_id = uuid4().hex if run_id is None else run_id
    if not isinstance(run_id, str) or not _ID.fullmatch(run_id):
        _error('INVALID_CLUSTER_RUN_ID')
    if not isinstance(chunks, list) or not 1 <= len(chunks) <= MAX_CHUNKS:
        _error('INVALID_CHUNK_COUNT')
    # Bound aggregate evidence before copying it. One large worker result cannot
    # multiply into unbounded allocations across all lanes.
    from ai_evidence_receipts import MAX_RAW_BYTES
    remaining, detached = MAX_RAW_BYTES - 2, []
    for chunk in chunks:
        raw_chunk = _bounded_encoded(chunk, remaining)
        remaining -= len(raw_chunk) + 1
        detached.append(json.loads(raw_chunk))
    chunks = detached
    expected_fields = {'index', 'start', 'end', 'decoded_duration', 'audio_sha256', 'receipt'}
    merged, adjustments, models, executions, prompts, languages = [], [], [], [], [], set()
    receipt_ids = set()
    previous_end = 0.0
    zero_cue_chunks = 0
    for index, chunk in enumerate(chunks):
        if not isinstance(chunk, dict) or set(chunk) != expected_fields:
            _error('INVALID_CHUNK_FIELDS')
        if type(chunk['index']) is not int or chunk['index'] != index:
            _error('CHUNK_ORDER_MISMATCH')
        start, end = _seconds(chunk['start']), _seconds(chunk['end'], positive=True)
        decoded = _seconds(chunk['decoded_duration'], positive=True)
        if end <= start or abs(start - previous_end) > 1e-6 or end > duration + 1e-6:
            _error('INCOMPLETE_CHUNK_COVERAGE')
        tolerance = DURATION_TOLERANCE if index == len(chunks) - 1 else INTERNAL_DURATION_TOLERANCE
        if abs(decoded - (end - start)) > tolerance + 1e-9:
            _error('CHUNK_EXTRACTION_DURATION_MISMATCH')
        previous_end = end
        _hash(chunk['audio_sha256'])
        receipt = validate_receipt(chunk['receipt'])
        if receipt['receipt_id'] in receipt_ids:
            _error('REUSED_CHUNK_RECEIPT')
        receipt_ids.add(receipt['receipt_id'])
        if receipt['audio_sha256'] != chunk['audio_sha256']:
            _error('CHUNK_AUDIO_MISMATCH')
        details = receipt['parameters']['details']
        if details.get('decode_completed') is not True:
            _error('CHUNK_DECODE_NOT_CONFIRMED')
        reported = _seconds(details.get('decoded_duration'), positive=True)
        if (abs(reported - decoded) > tolerance + 1e-9
                or abs(reported - (end - start)) > tolerance + 1e-9):
            _error('CHUNK_DECODE_DURATION_MISMATCH')
        identity = {key: receipt['engine'][key] for key in ('model_id', 'runtime', 'revision')}
        if identity not in models:
            models.append(identity)
        execution = {key: receipt['parameters'][key] for key in ('device', 'compute_type')}
        if execution not in executions:
            executions.append(execution)
        if receipt['prompt_sha256'] not in prompts:
            prompts.append(receipt['prompt_sha256'])
        languages.add(receipt['language'])
        if not receipt['cues']:
            zero_cue_chunks += 1
        limit = min(end - start, decoded, reported)
        for local_ordinal, cue in enumerate(receipt['cues'], 1):
            if cue['start'] >= limit or cue['end'] > limit + MAX_END_OVERSHOOT + 1e-9:
                _error('CHUNK_CUE_OUT_OF_BOUNDS')
            bounded_end = min(cue['end'], limit)
            if bounded_end <= cue['start']:
                _error('CHUNK_CUE_OUT_OF_BOUNDS')
            # Original cue IDs can be 96 chars; use their bounded ordinal in the
            # visible ID and preserve the exact original ID in the raw receipt.
            cue_id = f'c{index:04d}.{local_ordinal}'
            if bounded_end != cue['end']:
                adjustments.append({'cue_id': cue_id, 'source_cue_id': cue['cue_id'],
                                    'end_before': cue['end'], 'end_after': bounded_end})
            absolute_start, absolute_end = start + cue['start'], start + bounded_end
            if round(absolute_end * 1000) <= round(absolute_start * 1000):
                _error('CHUNK_CUE_BELOW_STORE_PRECISION')
            merged.append({'cue_id': cue_id, 'start': absolute_start, 'end': absolute_end,
                           'text': cue['text'], '_chunk': index})
            if len(merged) > MAX_CUES:
                _error('TOO_MANY_MERGED_CUES')
    if abs(previous_end - duration) > 1e-6:
        _error('INCOMPLETE_CHUNK_COVERAGE')
    if len(languages) != 1:
        _error('CHUNK_LANGUAGE_MISMATCH')
    if not merged:
        _error('NO_TRANSCRIPTION_OUTPUT')
    if coordinator is not None:
        coordinator = json.loads(_bounded_encoded(coordinator, 16384))
        if (not isinstance(coordinator, dict) or set(coordinator) != {
                'plan_sha256', 'processing_code_sha256', 'lanes', 'chunk_lane_ids'}):
            _error('INVALID_COORDINATOR_PROVENANCE')
        _hash(coordinator['plan_sha256'])
        _hash(coordinator['processing_code_sha256'])
        lanes, lane_ids = coordinator['lanes'], coordinator['chunk_lane_ids']
        if (not isinstance(lanes, list) or not 1 <= len(lanes) <= 16
                or not isinstance(lane_ids, list) or len(lane_ids) != len(chunks)):
            _error('INVALID_COORDINATOR_PROVENANCE')
        by_id = {}
        for lane in lanes:
            if (not isinstance(lane, dict) or set(lane) != {'id', 'kind', 'model_id'}
                    or not isinstance(lane['id'], str) or not _LABEL.fullmatch(lane['id'])
                    or lane['id'] in by_id or lane['kind'] not in ('local', 'remote')
                    or not isinstance(lane['model_id'], str) or not 1 <= len(lane['model_id']) <= 256
                    or any(ord(c) < 32 for c in lane['model_id'])):
                _error('INVALID_COORDINATOR_PROVENANCE')
            by_id[lane['id']] = lane
        for lane_id, chunk in zip(lane_ids, chunks):
            if (not isinstance(lane_id, str) or lane_id not in by_id
                    or by_id[lane_id]['model_id'] != chunk['receipt']['engine']['model_id']):
                _error('CHUNK_LANE_MISMATCH')
    # Stable time order only; repeated words and overlapping cues are evidence.
    merged.sort(key=lambda cue: (cue['start'], cue['_chunk']))
    for cue in merged:
        cue.pop('_chunk')
    raw = {'schema': 'sasayaki_chunked_asr_v1', 'source_audio_sha256': audio_sha256,
           'source_duration': duration, 'chunks': chunks, 'adjustments': adjustments,
           'merge_policy': 'offset_keep_repetition_clamp_small_end_overshoot_v1',
           'duration_tolerance_seconds': DURATION_TOLERANCE,
           'internal_duration_tolerance_seconds': INTERNAL_DURATION_TOLERANCE,
           'max_end_overshoot_seconds': MAX_END_OVERSHOOT,
           'cue_id_policy': 'cZERO_BASED_CHUNK.ONE_BASED_RECEIPT_CUE_ORDINAL'}
    if coordinator is not None:
        raw['coordinator'] = coordinator
    import hashlib
    raw_hash = hashlib.sha256(_bounded_encoded(raw, MAX_RAW_BYTES)).hexdigest()
    engine = (dict(models[0]) if len(models) == 1 else
              {'model_id': f'mixed-asr-workers ({len(models)} models)',
               'runtime': 'chunked-asr-composite', 'revision': 'unknown'})
    parameters = {'adapter': 'cluster_candidate_receipts', 'adapter_version': 1,
                  'chunk_count': len(chunks), 'model_count': len(models), 'models': models,
                  'executions': executions, 'source_duration_seconds': duration,
                  'decoded_seconds': sum(chunk['decoded_duration'] for chunk in chunks),
                  'zero_cue_chunks': zero_cue_chunks, 'clamped_cues': len(adjustments),
                  'merge_policy': raw['merge_policy'], 'chunk_manifest_sha256': raw_hash,
                  'runtime_claim_source': 'worker_reported', 'prompt_hashes': prompts,
                  'cue_id_policy': raw['cue_id_policy']}
    if coordinator is not None:
        parameters.update(coordinator_plan_sha256=coordinator['plan_sha256'],
                          processing_code_sha256=coordinator['processing_code_sha256'],
                          worker_lanes=coordinator['lanes'], chunk_lane_ids=coordinator['chunk_lane_ids'])
    payload = {'run_id': run_id, 'work_id': work_id, 'role': 'transcription',
               'engine': engine, 'parameters': parameters,
               'prompt_sha256': prompts[0] if len(prompts) == 1 else None,
               'inputs': [{'kind': 'audio', 'sha256': audio_sha256},
                          {'kind': 'metadata', 'sha256': raw_hash}],
               'evidence_kind': 'acoustic_transcription', 'language': next(iter(languages)),
               'status': 'completed', 'output': {'text': '', 'cues': [
                   {'cue_id': cue['cue_id'], 'start_ms': round(cue['start'] * 1000),
                    'end_ms': round(cue['end'] * 1000), 'text': cue['text']} for cue in merged]}}
    from ai_outputs import validate_candidate_payload
    validate_candidate_payload(payload)
    return {'payload': payload, 'raw_output': raw, 'cues': merged}
