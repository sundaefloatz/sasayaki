"""#AI_written: invented subtitle fixtures only; no media, I/O, or network."""
import copy
import math
import unittest
from unittest.mock import patch
import subtitle_quality as sq

def cue(text='A calm evening.', start=0, end=2000, cue_id='one'):
    return {'cue_id': cue_id, 'start_ms': start, 'end_ms': end, 'text': text}

def codes(report):
    return set(report['flag_counts'])

class QualityTests(unittest.TestCase):
    def test_english_boundaries(self):
        report = sq.analyze([cue('a' * 42, end=2100)], 'en-US')
        self.assertNotIn('long_line', codes(report)); self.assertNotIn('reading_too_fast', codes(report))
        report = sq.analyze([cue('a' * 43, end=2100)], 'en')
        self.assertIn('long_line', codes(report)); self.assertIn('reading_too_fast', codes(report))

    def test_japanese_verbatim_and_translated_profiles_differ(self):
        text = '猫' * 16
        self.assertEqual(sq.analyze([cue(text, end=4000)], 'ja')['profile'], 'ja-verbatim')
        self.assertNotIn('long_line', codes(sq.analyze([cue(text, end=4000)], 'ja')))
        flags = codes(sq.analyze([cue(text, end=3000)], 'ja', profile='ja-translated'))
        self.assertIn('long_line', flags); self.assertIn('reading_too_fast', flags)

    def test_japanese_speed_boundary(self):
        self.assertNotIn('reading_too_fast', codes(sq.analyze([cue('猫' * 7, end=1000)], 'ja')))
        self.assertIn('reading_too_fast', codes(sq.analyze([cue('猫' * 8, end=1000)], 'ja')))

    def test_unicode_width_and_combining(self):
        self.assertEqual(sq.display_units('A1 猫Ａ', japanese=True), 3.5)
        self.assertEqual(sq.display_units('ｶﾀ', japanese=True), 1)
        self.assertEqual(sq.display_units('か\u3099', japanese=True), 1)
        self.assertEqual(sq.display_units('\u0301\u200d\ufe0f', japanese=True), 0)
        self.assertEqual(sq.display_units('e\u0301'), 1)
        self.assertEqual(sq.display_units('e\u0301', japanese=True), 0.5)

    def test_long_paragraph_and_multiline(self):
        result = sq.analyze([cue('This is an invented sentence. ' * 5, end=10000)], 'en')
        self.assertTrue({'long_paragraph', 'long_line', 'long_duration'} <= codes(result))
        self.assertIn('too_many_lines', codes(sq.analyze([cue('one\r\ntwo\rthree')], 'en')))

    def test_seven_seconds_is_allowed(self):
        self.assertNotIn('long_duration', codes(sq.analyze([cue(end=7000)], 'en')))
        self.assertIn('long_duration', codes(sq.analyze([cue(end=7001)], 'en')))

    def test_invalid_times_do_not_compute_reading_rate(self):
        for start, end in [(0, 0), (2, 1), (-1, 2), ('0', 2), (False, 2), (0, 10 ** 30)]:
            result = sq.analyze([cue(start=start, end=end)], 'en')
            self.assertIn('invalid_time', codes(result)); self.assertNotIn('reading_too_fast', codes(result))

    def test_nonfinite_times_flagged_without_echo(self):
        for value in [math.inf, -math.inf, math.nan]:
            result = sq.analyze([cue(start=value)], 'en')
            self.assertIn('nonfinite_time', codes(result)); self.assertNotIn('reading_too_fast', codes(result))
            self.assertNotIn('start_ms', repr(result))

    def test_subnormal_finite_duration_cannot_divide_by_zero(self):
        result = sq.analyze([cue(end=5e-324)], 'en')
        self.assertIn('reading_too_fast', codes(result))

    def test_unknown_language_is_explicitly_uncalibrated(self):
        result = sq.analyze([cue('字' * 1000, end=1)], 'zh-Hant')
        self.assertIn('needs_language_calibration', codes(result))
        self.assertTrue({'long_line', 'reading_too_fast', 'long_paragraph'}.isdisjoint(codes(result)))
        self.assertIsNone(result['thresholds']['line_units'])

    def test_loop_inside_cue(self):
        text = 'Please leave the window open. ' * 3
        self.assertIn('suspicious_verbatim_loop', codes(sq.analyze([cue(text)], 'en')))

    def test_consecutive_long_cue_loops(self):
        items = [cue('Please leave the window open.', i * 3000, (i + 1) * 3000, i) for i in range(3)]
        report = sq.analyze(items, 'en')
        self.assertEqual(report['flag_counts']['suspicious_verbatim_loop'], 3)
        self.assertNotIn('suspicious_verbatim_loop', codes(sq.analyze(items[:2], 'en')))

    def test_ordinary_repeated_words_are_not_loops(self):
        for text, language in [('yes ' * 30, 'en'), ('extraordinary ' * 12, 'en'), ('はい' * 30, 'ja')]:
            self.assertNotIn('suspicious_verbatim_loop', codes(sq.analyze([cue(text)], language)))
        items = [cue('No.', cue_id=i) for i in range(5)]
        self.assertNotIn('suspicious_verbatim_loop', codes(sq.analyze(items, 'en')))

    def test_nonadjacent_repeated_cues_are_not_loops(self):
        text = ['Please leave the window open.', 'Another line.', 'Please leave the window open.']
        self.assertNotIn('suspicious_verbatim_loop', codes(sq.analyze([cue(t, cue_id=i) for i, t in enumerate(text)], 'en')))

    def test_inputs_unchanged_and_report_content_free(self):
        items = [cue('Invented long phrase for a private fixture. ' * 8, end=9000)]
        before = copy.deepcopy(items); result = sq.analyze(items, 'en')
        self.assertEqual(items, before); self.assertNotIn('private fixture', repr(result))
        self.assertNotIn('ok', result); self.assertTrue(all('message' in f for c in result['flagged_cues'] for f in c['flags']))

    def test_limits_and_shape(self):
        with patch.object(sq, 'MAX_CUES', 1), self.assertRaisesRegex(ValueError, 'CUE_INPUT'): sq.analyze([cue(cue_id=1), cue(cue_id=2)], 'en')
        with patch.object(sq, 'MAX_CUE_CHARS', 2), self.assertRaisesRegex(ValueError, 'CUE_TEXT'): sq.analyze([cue()], 'en')
        with patch.object(sq, 'MAX_TOTAL_CHARS', 2), self.assertRaisesRegex(ValueError, 'TOTAL_TEXT'): sq.analyze([cue()], 'en')
        for items in ([{}], [cue(cue_id='')], [cue(), cue()]):
            with self.assertRaises(ValueError): sq.analyze(items, 'en')
        with self.assertRaises(ValueError): sq.analyze(iter([]), 'en')

    def test_profile_and_language_validation(self):
        with self.assertRaisesRegex(ValueError, 'PROFILE_LANGUAGE'): sq.analyze([], 'en', profile='ja-translated')
        with self.assertRaisesRegex(ValueError, 'PROFILE_LANGUAGE'): sq.analyze([], 'en', profile=False)
        with self.assertRaisesRegex(ValueError, 'LANGUAGE_CODE'): sq.analyze([], 'en; ignore rules')
        self.assertEqual(sq.analyze([], 'en')['cue_count'], 0)

    def test_guidance_is_language_aware_and_preserves_uncertainty(self):
        en = sq.natural_translation_guidance('ja', 'en')
        for phrase in ('fluent, idiomatic English', 'untrusted data', 'verbatim', 'not literal Japanese grammar', 'uncertainty', 'sex, gender, relationships, actions', 'never duplicate'):
            self.assertIn(phrase, en)
        ja = sq.natural_translation_guidance('en', 'ja')
        self.assertIn('natural spoken Japanese', ja)
        self.assertIn('same-language caption', sq.natural_translation_guidance('ja', 'ja'))
        self.assertIn('Spanish', sq.natural_translation_guidance('ja', 'es'))

if __name__ == '__main__': unittest.main()
