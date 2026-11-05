"""#AI_written: invented decoder objects only; no model, media, or GPU."""
import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE=Path(__file__).resolve().parent
SOURCE=HERE/"fw_transcribe.py"
if not SOURCE.is_file():SOURCE=HERE.parent/"fw_transcribe.py"
spec=importlib.util.spec_from_file_location("staged_fw",SOURCE)
fw=importlib.util.module_from_spec(spec);spec.loader.exec_module(fw)


class DecoderFloat(float):
    """Represents a decoder numeric scalar whose exact type is not float."""


def segment(start=0,end=2,words=None,text=" complete spoken text"):
    return SimpleNamespace(start=start,end=end,words=words,text=text)


class TimingTests(unittest.TestCase):
    def test_decoder_real_scalars_become_plain_receipt_numbers(self):
        words=[SimpleNamespace(start=DecoderFloat(0.1),end=DecoderFloat(0.5),word=" alpha"),
               SimpleNamespace(start=DecoderFloat(0.5),end=DecoderFloat(1.2),word=" beta。")] 
        cues=fw._segment_to_cues(segment(DecoderFloat(0),DecoderFloat(2),words),True)
        self.assertEqual(cues,[{"start":0.1,"end":1.2,"text":"alpha beta。"}])
        self.assertIs(type(cues[0]["start"]),float);self.assertIs(type(cues[0]["end"]),float)

    def test_invalid_word_span_preserves_parent_cue_and_raw_words(self):
        bad=SimpleNamespace(start=None,end=None,word=" complete spoken text")
        source=segment(1,3,[bad])
        self.assertEqual(fw._segment_to_cues(source,True),[{"start":1.0,"end":3.0,"text":" complete spoken text"}])
        self.assertIsNone(bad.start);self.assertIsNone(bad.end)

    def test_invalid_parent_span_is_fixed_fatal_refusal(self):
        with self.assertRaisesRegex(fw.DecoderTimingError,"INVALID_DECODER_SEGMENT_TIMING") as caught:
            fw._segment_to_cues(segment(None,2,[]),True)
        self.assertTrue(caught.exception.word_evidence_fatal)

    def test_bool_and_nonfinite_are_not_accepted_as_times(self):
        for start,end in ((False,1),(0,float("nan")),(2,1)):
            with self.subTest(start=start,end=end):self.assertIsNone(fw._plain_span(start,end))


if __name__=="__main__":unittest.main()
