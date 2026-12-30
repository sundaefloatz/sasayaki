"""Chinese originals in the player's subtitle response, from isolated derived SRTs."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "subs_for.py"


class ChineseSubtitles(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = dict(os.environ, SASAYAKI_ROOT=str(scratch / "media"), SASAYAKI_DATA=str(scratch / "data"),
                        SASAYAKI_WIKI=str(scratch / "wiki"), PYTHONIOENCODING="utf-8")
        self.derived = scratch / "data" / "derived" / "sample" / "track"
        self.derived.mkdir(parents=True)

    def track(self, lane, start, end, text):
        (self.derived / (lane + ".srt")).write_text(
            f"1\n00:00:{start:02},000 --> 00:00:{end:02},000\n{text}\n", encoding="utf-8")

    def payload(self):
        return json.loads(subprocess.check_output([sys.executable, SCRIPT, "--id", r"sample\track.m4a", "--json"],
                                                  env=self.env, encoding="utf-8"))

    def test_translated_original_keeps_chinese_times(self):
        self.track("zh", 1, 4, "听雨声")
        self.track("en", 2, 3, "listen to the rain")
        payload = self.payload()
        self.assertEqual(payload["lang"], "zh+en")
        self.assertEqual(payload["src"], {"zh": "machine", "en": "machine"})
        self.assertEqual(payload["cues"], [
            {"t0": 1, "t1": 4, "ja": "", "zh": "听雨声", "en": "listen to the rain", "ko": ""}])

    def test_untranslated_original_is_playable(self):
        self.track("zh", 0, 2, "雨声")
        payload = self.payload()
        self.assertEqual([row["zh"] for row in payload["cues"]], ["雨声"])
        self.assertEqual(payload["lang"], "zh")

    def test_japanese_wins_and_chinese_pairs_by_overlap(self):
        self.track("ja", 2, 6, "雨の音")
        self.track("zh", 3, 5, "机器字幕")
        self.track("official.zh", 3, 5, "雨声")
        for translated in (False, True):
            with self.subTest(translated=translated):
                if translated:
                    self.track("en", 2, 6, "rain")
                payload = self.payload()
                self.assertEqual(payload["lang"], "both" if translated else "ja+zh")
                self.assertEqual(payload["src"].get("zh"), "creator")
                self.assertEqual([(r["t0"], r["t1"], r["ja"], r["zh"]) for r in payload["cues"]],
                                 [(2, 6, "雨の音", "雨声")])

    def test_korean_pairs_to_chinese_source(self):
        self.track("zh", 1, 4, "雨声")
        self.track("ko", 2, 3, "빗소리")
        payload = self.payload()
        self.assertEqual(payload["lang"], "zh+ko")
        self.assertEqual([(r["t0"], r["t1"], r["zh"], r["ko"]) for r in payload["cues"]],
                         [(1, 4, "雨声", "빗소리")])
