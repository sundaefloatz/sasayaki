"""Source labels and empty-state reasons served by the subtitle CLI."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "subs_for.py"


class SubtitleSources(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = scratch / "media"
        self.data = scratch / "data"
        self.env = dict(os.environ, SASAYAKI_ROOT=str(self.root), SASAYAKI_DATA=str(self.data),
                        SASAYAKI_WIKI=str(scratch / "wiki"), PYTHONIOENCODING="utf-8")

    def artifact(self, name, text, folder="sample", legacy=False):
        directory = self.root / folder if legacy else self.data / "derived" / folder / "track"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / ("track." + name if legacy else name)).write_text(text, encoding="utf-8")

    def track(self, name, text="words", **kwargs):
        self.artifact(name, f"1\n00:00:00,000 --> 00:00:01,000\n{text}\n", **kwargs)

    def payload(self, folder="sample"):
        output = subprocess.check_output([sys.executable, SCRIPT, "--id", folder + r"\track.m4a", "--json"],
                                         env=self.env, encoding="utf-8")
        return json.loads(output)

    def test_creator_and_machine_labels(self):
        self.track("official.ja.srt")
        self.track("ja.srt")
        self.track("rseg.en.srt")
        self.assertEqual(self.payload().get("src"), {"ja": "creator", "en": "machine"})

    def test_untranslated_counts_only_whole_english_markers(self):
        self.track("en.srt", "*…*\n\n2\n00:00:01,000 --> 00:00:02,000\nliteral *…* in text")
        self.track("ja.srt", "*…*")
        self.assertEqual(self.payload().get("untranslated"), 1)

    def test_dlsite_plain_tracks_are_shipped(self):
        folder = "DLsite/Audio/sample"
        self.track("ja.srt", folder=folder, legacy=True)
        self.track("en.srt", folder=folder)
        self.assertEqual(self.payload(folder).get("src"), {"ja": "shipped", "en": "shipped"})

    def test_revised_english_and_creator_korean(self):
        self.track("ja.srt")
        self.track("claude.en.srt", legacy=True)
        self.track("ko.srt")
        payload = self.payload()
        self.assertEqual(payload.get("src"), {"ja": "machine", "en": "revised", "ko": "creator"})
        self.assertEqual(payload.get("untranslated"), 0)

    def test_no_speech(self):
        self.artifact("work_lang.json", '{"status":"no-speech"}')
        payload = self.payload()
        self.assertEqual(payload["cues"], [])
        self.assertEqual(payload.get("why"), "No talking in this work")

    def test_mismatch(self):
        self.artifact("work_lang.json", '{"status":"mismatch"}')
        self.assertEqual(self.payload().get("why"), "Held back: audio language did not match")

    def test_missing_or_unrecognized_verdict(self):
        self.assertEqual(self.payload().get("why"), "Not subtitled yet")
        self.artifact("work_lang.json", '{"status":"uncertain"}')
        self.assertEqual(self.payload().get("why"), "Not subtitled yet")
