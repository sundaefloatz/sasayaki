"""Display form of served cues. Archive text and merge() stay untouched."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from subs_for import LINE_CAP, merge, present, present_text, text_width


def widths(text, lang):
    return [text_width(line, lang) for line in text.split("\n")]


class PresentSoundCues(unittest.TestCase):
    def test_lick_wall_is_one_line(self):
        wall = ", ".join(["*lick*"] * 25)
        shown = present_text(wall, "en")
        self.assertEqual(shown, "*lick* ×25")
        self.assertNotIn("\n", shown)

    def test_starred_phrase_repeat_collapses_inside_the_token(self):
        self.assertEqual(present_text("*lick lick lick lick*", "en"), "*lick* ×4")
        self.assertEqual(present_text("*soft breath soft breath soft breath*", "en"), "*soft breath* ×3")
        self.assertEqual(present_text("*soft breath*", "en"), "*soft breath*")

    def test_japanese_onomatopoeia_wall_is_one_line(self):
        self.assertEqual(present_text("れろっ、れろっ、れろっ、れろっ、れろっ", "ja"), "れろっ ×5")
        self.assertEqual(present_text("ぺろぺろぺろぺろぺろぺろぺろぺろ", "ja"), "ぺろ ×8")

    def test_mixed_cue_keeps_speech_and_collapses_the_sound_run(self):
        raw = "*soft breath*…*soft breath*…already on…*lick lick*"
        self.assertEqual(present_text(raw, "en"), "*soft breath* ×2 · already on · *lick* ×2")

    def test_speech_repetition_is_not_a_sound_wall(self):
        raw = "大好きです大好きです"
        shown = present_text(raw, "ja")
        self.assertNotIn("×", shown)
        self.assertIn("大好きです", shown)

    def test_untranslated_marker_is_unchanged(self):
        self.assertEqual(present_text("*…*", "en"), "*…*")

    def test_present_does_not_mutate_merge_rows_or_timings(self):
        rows = merge([(0.123, 1.456, "あいうえおかきくけこさしすせそ")], [(0.123, 1.456, "*lick*, *lick*, *lick*")])
        shown = present(rows)
        self.assertEqual(rows[0]["ja"], "あいうえおかきくけこさしすせそ")
        self.assertEqual(rows[0]["en"], "*lick*, *lick*, *lick*")
        self.assertEqual(shown[0]["t0"], rows[0]["t0"])
        self.assertEqual(shown[0]["t1"], rows[0]["t1"])
        self.assertEqual(shown[0]["en"], "*lick* ×3")
        self.assertIn("\n", shown[0]["ja"])
        self.assertNotEqual(shown[0]["ja"], rows[0]["ja"])


class PresentLineCaps(unittest.TestCase):
    def test_japanese_fullwidth_cap_is_13(self):
        raw = "あいうえおかきくけこさしすせそ"  # 15
        shown = present_text(raw, "ja")
        self.assertEqual(shown.split("\n"), ["あいうえおかきくけこさしす", "せそ"])
        self.assertTrue(all(w <= LINE_CAP["ja"] for w in widths(shown, "ja")))

    def test_japanese_prefers_a_punctuation_break(self):
        raw = "下から、次…ぺろぺろって舐めていくね…大丈夫"
        shown = present_text(raw, "ja")
        lines = shown.split("\n")
        self.assertEqual(lines[0], "下から、次…")
        self.assertTrue(any(line.startswith("ぺろぺろって") for line in lines))
        self.assertTrue(all(text_width(line, "ja") <= LINE_CAP["ja"] for line in lines))

    def test_japanese_halfwidth_counts_as_half(self):
        self.assertNotIn("\n", present_text("a" * 26, "ja"))
        shown = present_text("a" * 27, "ja")
        self.assertEqual(len(shown.split("\n")), 2)
        self.assertTrue(all(w <= LINE_CAP["ja"] for w in widths(shown, "ja")))

    def test_english_breaks_on_words_at_42(self):
        raw = "The quick brown fox jumps over the lazy dog tonight"
        shown = present_text(raw, "en")
        self.assertGreater(len(raw), 42)
        lines = shown.split("\n")
        self.assertGreater(len(lines), 1)
        self.assertTrue(all(len(line) <= 42 for line in lines))
        self.assertNotIn("jumps", lines[0][-3:])  # word stays whole
        self.assertEqual(shown.replace("\n", " "), raw)

    def test_chinese_and_korean_caps(self):
        self.assertNotIn("\n", present_text("字" * 16, "zh"))
        zh = present_text("字" * 17, "zh")
        self.assertTrue(all(len(line) <= 16 for line in zh.split("\n")))
        self.assertNotIn("\n", present_text("가" * 16, "ko"))
        ko = present_text("가" * 17, "ko")
        self.assertTrue(all(text_width(line, "ko") <= 16 for line in ko.split("\n")))

    def test_sound_summary_stays_one_line_past_the_cap(self):
        wall = ", ".join(f"*sound{i}*" for i in range(6))
        shown = present_text(wall, "ja")
        self.assertNotIn("\n", shown)
        self.assertIn("*sound0*", shown)
        self.assertGreater(text_width(shown, "ja"), LINE_CAP["ja"])


class SpeechIsNotSound(unittest.TestCase):
    def test_short_hiragana_speech_is_left_alone(self):
        for raw in ("すき、すき、だいすき", "うん、うん、そう", "だめ、だめ、だめ", "ねえ、ちょっと、こっちきて"):
            self.assertEqual(present_text(raw, "ja"), raw)

    def test_speech_keeps_its_punctuation_when_wrapped(self):
        raw = "おはよう、きょうも、がんばろうね"
        self.assertEqual("".join(present_text(raw, "ja").split()), raw)

    def test_one_word_four_times_still_condenses(self):
        self.assertEqual(present_text("ん、ん、ん、ん", "ja"), "ん ×4")
        self.assertEqual(present_text("ちゅ、ちゅ、ちゅ、ちゅ", "ja"), "ちゅ ×4")
