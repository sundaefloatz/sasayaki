"""#AI_written: a captured ffmpeg ebur128 stderr tail (synthetic tone / silence) and the gain formula; no media, no ffmpeg."""
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

HERE=Path(__file__).resolve().parent
SOURCE=HERE/"compute_loudness.py"
if not SOURCE.is_file():SOURCE=HERE.parent/"compute_loudness.py"
spec=importlib.util.spec_from_file_location("staged_loudness",SOURCE)
cl=importlib.util.module_from_spec(spec);spec.loader.exec_module(cl)

# tail of `ffmpeg -f lavfi -i sine=frequency=440:duration=3 -map 0:a:0 -af ebur128=peak=true -f null -`
TONE="""[Parsed_ebur128_0 @ 0000016a47a13c40] t: 2.899979   TARGET:-23 LUFS    M: -21.8 S:-120.7     I: -21.8 LUFS       LRA:   0.0 LU  FTPK: -18.1 dBFS  TPK: -18.1 dBFS
[Parsed_ebur128_0 @ 0000016a47a13c40] t: 2.999979   TARGET:-23 LUFS    M: -21.8 S: -21.8     I: -21.8 LUFS       LRA:  20.0 LU  FTPK: -18.1 dBFS  TPK: -18.1 dBFS
[Parsed_ebur128_0 @ 0000016a47a13c40] Summary:

  Integrated loudness:
    I:         -21.8 LUFS
    Threshold: -31.8 LUFS

  Loudness range:
    LRA:        20.0 LU
    Threshold: -41.8 LUFS
    LRA low:   -41.8 LUFS
    LRA high:  -21.8 LUFS

  True peak:
    Peak:      -18.1 dBFS
[out#0/null @ 0000016a47a14d40] video:0KiB audio:281KiB subtitle:0KiB other streams:0KiB global headers:0KiB muxing overhead: unknown
size=N/A time=00:00:03.00 bitrate=N/A speed= 226x elapsed=0:00:00.01
"""
# same command over anullsrc (2 s of digital silence)
SILENT="""[Parsed_ebur128_0 @ 000001decb984140] Summary:

  Integrated loudness:
    I:         -70.0 LUFS
    Threshold:   0.0 LUFS

  Loudness range:
    LRA:         0.0 LU
    Threshold:   0.0 LUFS
    LRA low:     0.0 LUFS
    LRA high:    0.0 LUFS

  True peak:
    Peak:       -inf dBFS
"""


class ParseTests(unittest.TestCase):
    def test_summary_block_yields_the_three_numbers(self):
        self.assertEqual(cl.parse_ebur128(TONE),{"i":-21.8,"tp":-18.1,"lra":20.0})

    def test_progress_lines_alone_are_not_a_result(self):
        progress="\n".join(l for l in TONE.splitlines() if "Summary:" not in l and not l.startswith("  "))
        self.assertIsNone(cl.parse_ebur128(progress))
        self.assertIsNone(cl.parse_ebur128(""));self.assertIsNone(cl.parse_ebur128(None))

    def test_silent_work_gets_null_integrated_and_peak(self):
        self.assertEqual(cl.parse_ebur128(SILENT),{"i":None,"tp":None,"lra":0.0})

    def test_numbers_are_rounded_to_one_decimal(self):
        self.assertEqual(cl.parse_ebur128(TONE.replace("I:         -21.8 LUFS","I:         -21.84 LUFS"))["i"],-21.8)


class GainTests(unittest.TestCase):
    def test_target_is_unity(self):
        self.assertEqual(cl.playback_gain(-23.0),1.0)

    def test_loud_work_is_turned_down(self):
        self.assertAlmostEqual(cl.playback_gain(-13.0),10**(-10/20),places=6)   # 10 LU hot -> -10 dB
        self.assertAlmostEqual(cl.playback_gain(-17.0),10**(-6/20),places=6)

    def test_quiet_work_is_never_boosted(self):
        self.assertEqual(cl.playback_gain(-33.0),1.0)
        self.assertEqual(cl.playback_gain(-28.5),1.0)

    def test_floor_and_missing(self):
        self.assertEqual(cl.playback_gain(-60.0),1.0)     # far below target: still a ceiling, no boost
        self.assertEqual(cl.playback_gain(20.0),0.1)      # absurdly hot: floor at 0.1 (-20 dB)
        self.assertEqual(cl.playback_gain(None),1.0)
        self.assertEqual(cl.playback_gain("x"),1.0)


class SignatureTests(unittest.TestCase):
    def test_needs_build_follows_the_size_mtime_signature(self):
        with tempfile.TemporaryDirectory() as d:
            audio=os.path.join(d,"a.wav");out=os.path.join(d,"loudness.json")
            with open(audio,"wb") as f:f.write(b"\0"*16)
            self.assertTrue(cl.needs_build(audio,out,False))                                   # missing
            with open(out,"w",encoding="utf-8") as f:json.dump({"i":-20.0,"_sig":cl.signature(audio)},f)
            self.assertFalse(cl.needs_build(audio,out,False))                                  # matches
            self.assertTrue(cl.needs_build(audio,out,True))                                    # --force
            with open(audio,"ab") as f:f.write(b"\0")
            self.assertTrue(cl.needs_build(audio,out,False))                                   # size changed
            with open(out,"w",encoding="utf-8") as f:f.write("not json")
            self.assertTrue(cl.needs_build(audio,out,False))                                   # unreadable


if __name__=="__main__":
    unittest.main()
