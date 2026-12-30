"""Player-facing subtitle rows, using only invented cue timings and text."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from subs_for import cap_durations, merge


class SubtitleMerge(unittest.TestCase):
    def test_fractional_korean_starts(self):
        en = [(12.34, 14, "one"), (25.67, 28, "two")]
        ko = [(12.42, 13, "first"), (13, 14, "part"), (25.72, 27, "second")]
        self.assertEqual([r["ko"] for r in merge([], en, ko)], ["first part", "second"])

    def test_different_timelines_keep_all_60_lines_on_overlapping_rows(self):
        ja = [(3*i, 3*i + 3, f"j{i}") for i in range(40)]
        en = [(2*i + 0.6, 2*i + 2.6, f"e{i}") for i in range(60)]
        rows = merge(ja, en)
        self.assertEqual(len(rows), 40)  # every English cue has a Japanese match
        placed = [(text, row) for row in rows for text in row["en"].split()]
        self.assertCountEqual((text for text, _ in placed), (text for _, _, text in en))
        for text, row in placed:
            start, end, _ = en[int(text[1:])]
            self.assertGreater(min(end, row["t1"]) - max(start, row["t0"]), 0, text)

    def test_missing_english_cue_does_not_shift_later_lines(self):
        ja = [(i, i + 1, f"j{i}") for i in range(40)]
        en = [(i, i + 1, f"e{i}") for i in range(40) if i != 5]
        pairs = [(r["ja"], r["en"]) for r in merge(ja, en)]
        self.assertEqual(pairs, [(f"j{i}", "" if i == 5 else f"e{i}") for i in range(40)])

    def test_same_timeline_rows(self):
        ja = [(0.123, 1.456, "a"), (2, 4, "b")]
        en = [(0.123, 1.456, "A"), (2, 4, "B")]
        self.assertEqual(merge(ja, en), [
            {"t0": 0.12, "t1": 1.46, "ja": "a", "zh": "", "en": "A", "ko": ""},
            {"t0": 2, "t1": 4, "ja": "b", "zh": "", "en": "B", "ko": ""},
        ])

    def test_zip_tolerance_is_for_translations_not_korean(self):
        ja = [(1, 1.1, "base")]
        shifted = [(1.3, 1.4, "shifted")]
        self.assertEqual(merge(ja, shifted, shifted), [
            {"t0": 1, "t1": 1.1, "ja": "base", "zh": "", "en": "shifted", "ko": ""},
            {"t0": 1.3, "t1": 1.4, "ja": "", "zh": "", "en": "", "ko": "shifted"},
        ])

    def test_touching_orphans_keep_their_own_times_and_lane(self):
        ja = [(3, 4, "j")]
        en = [(4, 5, "after"), (1, 3, "before")]
        ko = [(1, 2, "separate")]
        self.assertEqual(merge(ja, en, ko), [
            {"t0": 1, "t1": 3, "ja": "", "zh": "", "en": "before", "ko": ""},
            {"t0": 1, "t1": 2, "ja": "", "zh": "", "en": "", "ko": "separate"},
            {"t0": 3, "t1": 4, "ja": "j", "zh": "", "en": "", "ko": ""},
            {"t0": 4, "t1": 5, "ja": "", "zh": "", "en": "after", "ko": ""},
        ])

    def test_each_single_lane(self):
        for lang in ("ja", "zh", "en", "ko"):
            lanes = {"ja": [], "zh": [], "en": [], "ko": []}
            lanes[lang] = [(2.345, 3.456, "solo")]
            expected = {"t0": 2.35, "t1": 3.46, "ja": "", "zh": "", "en": "", "ko": ""}
            expected[lang] = "solo"
            with self.subTest(lang=lang):
                self.assertEqual(merge(**lanes), [expected])

    def test_most_overlap_then_earlier_row_and_join_in_time_order(self):
        ja = [(5, 10, "second"), (0, 5, "first")]
        en = [(6, 7, "last"), (3, 8, "mostly second"), (4, 6, "tie")]
        self.assertEqual([r["en"] for r in merge(ja, en)], ["tie", "mostly second last"])

    def test_nested_cues_keep_earliest_maximum(self):
        ja = [(0, 3, "a"), (1, 2, "nested"), (2, 8, "b"), (3, 9, "c"), (8, 10, "d")]
        ko = [(0, 10, "wide"), (1, 2, "short"), (2, 9, "both"), (6, 9, "late")]
        self.assertEqual([r["ko"] for r in merge(ja, [], ko)], ["short", "", "wide both", "late", ""])


class ServedDurationCap(unittest.TestCase):
    def test_giant_cue_is_clamped_to_max(self):
        self.assertEqual(cap_durations([{"t0": 0, "t1": 2325.7}]), [{"t0": 0, "t1": 20}])

    def test_short_cue_is_untouched(self):
        self.assertEqual(cap_durations([{"t0": 2, "t1": 4}]), [{"t0": 2, "t1": 4}])

    def test_each_cue_is_clamped_independently(self):
        rows = cap_durations([{"t0": 0, "t1": 100}, {"t0": 50, "t1": 150}, {"t0": 100, "t1": 200}])
        self.assertEqual([(r["t0"], r["t1"]) for r in rows], [(0, 20), (50, 70), (100, 120)])

    def test_empty_list_returns_empty(self):
        self.assertEqual(cap_durations([]), [])
