"""The English-and-Japanese transcriber must say so when a work did not come out right.

Found by review on 2026-10-11 (older behaviour): whatever happened to the works in a batch, the tool
printed DONE and exited 0, so a runner recorded the stage as done and never came back for a work that
failed; and a work whose Japanese second pass failed on every segment was written and counted as clean.
A second review the same day added: such a work must not be WRITTEN either ("has a transcript" is all a
later run checks), and these tests must fail when the process exit code, the whole-or-nothing write or
the one-in-twenty rule is taken out.
Everything here runs against a fake speech library: no model, no GPU, no real audio.
"""
import contextlib
import io
import json
import os
import runpy
import sys
import tempfile
import types
import unittest
from unittest import mock

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, APP)
import bilingual_transcribe as bt  # noqa: E402

RATE = bt.SAMPLE_RATE


class _Seg:
    def __init__(self, start, end, text):
        self.start, self.end, self.text = start, end, text


class _Info:
    language, language_probability = "ja", 0.9


def fake_speech_library(ja_segments=2, second_pass_failures=0):
    """faster_whisper stand-in. A file called bad.wav decodes to one second more than the others and its
    first pass raises; every other file comes back as one English segment followed by `ja_segments`
    Japanese ones (two seconds each). The first `second_pass_failures` second passes raise."""
    seconds = 2 * (ja_segments + 1)
    state = {"second_passes": 0}
    package = types.ModuleType("faster_whisper")
    audio = types.ModuleType("faster_whisper.audio")
    audio.decode_audio = lambda path, sampling_rate=RATE: [0.0] * (sampling_rate * (seconds + (1 if os.path.basename(path) == "bad.wav" else 0)))

    class WhisperModel:
        def __init__(self, name, device=None, compute_type=None):
            self.name = name

        def transcribe(self, samples, **kw):
            if kw.get("language") == "ja":                       # the second pass, one slice at a time
                state["second_passes"] += 1
                if state["second_passes"] <= second_pass_failures:
                    raise RuntimeError("CUDA failed with error out of memory")
                return [_Seg(0.0, len(samples) / RATE, "いくよ")], _Info()
            if len(samples) == (seconds + 1) * RATE:
                raise RuntimeError("could not decode")
            segs = [_Seg(0.0, 2.0, "Okay so today we are doing ear cleaning")]
            segs += [_Seg(2.0 * (k + 1), 2.0 * (k + 2), f"いくよ、耳かきするね{k}") for k in range(ja_segments)]
            return segs, _Info()

    package.WhisperModel = WhisperModel
    package.audio = audio
    return {"faster_whisper": package, "faster_whisper.audio": audio}


class BatchExitCode(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def _config(self, names, missing=()):
        items = []
        for name in names:
            path = os.path.join(self.dir, name)
            if name not in missing and not os.path.exists(path):
                open(path, "wb").close()
            items.append({"input": path, "srt_transcribe": os.path.join(self.dir, name + ".ja.srt")})
        config = os.path.join(self.dir, "config.json")
        with open(config, "w", encoding="utf-8") as fh:
            json.dump({"en_model": "EN", "ja_model": "JA", "device": "cpu", "compute_type": "int8", "items": items}, fh)
        return config

    def _run(self, names, missing=(), **library):
        config = self._config(names, missing)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(sys.modules, fake_speech_library(**library)), \
                mock.patch.object(sys, "argv", ["bilingual_transcribe.py", config]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bt.main()
        return code, out.getvalue(), err.getvalue()

    def _as_a_process(self, names, missing=(), **library):
        """Run the file the way a runner does (python bilingual_transcribe.py <config>) and return its exit code."""
        config = self._config(names, missing)
        with mock.patch.dict(sys.modules, fake_speech_library(**library)), \
                mock.patch.object(sys, "argv", ["bilingual_transcribe.py", config]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as stopped:
            runpy.run_path(bt.__file__, run_name="__main__")
        return stopped.exception.code

    def _written(self, name):
        return os.path.exists(os.path.join(self.dir, name + ".ja.srt"))

    def test_a_clean_batch_exits_zero_and_leaves_no_temporary_file(self):
        code, out, err = self._run(["a.wav", "b.wav"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "DONE")
        self.assertTrue(self._written("a.wav") and self._written("b.wav"))
        self.assertEqual([f for f in os.listdir(self.dir) if f.endswith(".tmp")], [])
        self.assertNotIn("ERROR on", err)

    def test_a_failed_work_is_reported_and_the_rest_still_run(self):
        code, out, err = self._run(["a.wav", "bad.wav", "c.wav"])
        self.assertEqual(code, 1)
        self.assertIn("ERROR on bad.wav", err)
        self.assertIn("needing attention", out)
        self.assertTrue(self._written("a.wav") and self._written("c.wav"))      # one bad work does not stop the batch
        self.assertFalse(self._written("bad.wav"))                                # and it stays pending

    def test_a_missing_input_is_a_problem_too(self):
        code, _out, err = self._run(["a.wav", "gone.wav"], missing=("gone.wav",))
        self.assertEqual(code, 1)
        self.assertIn("MISSING INPUT", err)
        self.assertTrue(self._written("a.wav"))

    def test_the_process_itself_exits_with_that_code(self):
        self.assertEqual(self._as_a_process(["a.wav"]), 0)
        self.assertEqual(self._as_a_process(["a.wav", "gone.wav"], missing=("gone.wav",)), 1)

    def test_a_work_whose_second_pass_failed_is_not_written_and_stays_pending(self):
        code, _out, err = self._run(["a.wav"], second_pass_failures=2)
        self.assertEqual(code, 1)
        self.assertIn("ERROR on a.wav: 2 of 2 Japanese second passes failed", err)
        self.assertFalse(self._written("a.wav"))               # a written transcript would never be redone
        code, out, _err = self._run(["a.wav"])                  # the next run, with the fault gone, does the work
        self.assertEqual((code, out.strip()), (0, "DONE"))
        self.assertTrue(self._written("a.wav"))

    def test_one_failure_in_twenty_is_reported_but_the_work_is_kept(self):
        code, _out, err = self._run(["a.wav"], ja_segments=40, second_pass_failures=2)      # 2 of 40 = exactly one in twenty
        self.assertEqual(code, 0)
        self.assertIn("WARNING on a.wav: 2 of 40 Japanese second passes failed; those cues keep", err)
        self.assertNotIn("ERROR on", err)                       # runners count "ERROR on" as a failed work
        self.assertTrue(self._written("a.wav"))

    def test_just_over_one_in_twenty_is_not_kept(self):
        code, _out, err = self._run(["a.wav"], ja_segments=40, second_pass_failures=3)
        self.assertEqual(code, 1)
        self.assertIn("3 of 40 Japanese second passes failed -- nothing written", err)
        self.assertFalse(self._written("a.wav"))

    def test_the_transcript_is_swapped_in_whole(self):
        target = os.path.join(self.dir, "a.wav.ja.srt")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("OLD")
        seen = {}

        def spy(cues, path):
            with open(path, encoding="utf-8") as fh:
                seen["the old transcript is still whole when the writer starts"] = fh.read() == "OLD"
            return real(cues, path)

        real = bt.write_srt_atomic
        with mock.patch.object(bt, "write_srt_atomic", side_effect=spy) as swapped:
            code, _out, _err = self._run(["a.wav"])
        self.assertEqual(code, 0)
        self.assertEqual(swapped.call_count, 1)
        self.assertTrue(all(seen.values()))
        with open(target, encoding="utf-8") as fh:
            self.assertNotEqual(fh.read(), "OLD")

    def _old(self, name="a.wav"):
        target = os.path.join(self.dir, name + ".ja.srt")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("OLD")
        return target

    def _content(self, target):
        with open(target, encoding="utf-8") as fh:
            return fh.read()

    def test_a_write_that_fails_half_way_keeps_the_old_transcript(self):
        import fw_transcribe
        target = self._old()

        def half_then_fail(segments, stream):
            stream.write("1\n00:00:00,000 --> 00:00:01,000\nhalf\n\n")
            raise OSError(28, "No space left on device")

        with mock.patch.object(fw_transcribe, "_write_srt_stream", side_effect=half_then_fail):
            code, _out, err = self._run(["a.wav"])
        self.assertEqual(code, 1)
        self.assertIn("ERROR on a.wav", err)
        self.assertEqual(self._content(target), "OLD")                              # not a cut-off file
        self.assertEqual([f for f in os.listdir(self.dir) if f.endswith(".tmp")], [])

    def test_a_transcript_briefly_held_open_elsewhere_is_swapped_on_a_later_try(self):
        target = self._old()
        real, tries = bt.write_srt_atomic, {"n": 0}

        def busy_twice(cues, path):
            tries["n"] += 1
            if tries["n"] <= 2:
                raise PermissionError(13, "Access is denied")
            return real(cues, path)

        with mock.patch.object(bt, "write_srt_atomic", side_effect=busy_twice), mock.patch.object(bt.time, "sleep"):
            code, _out, err = self._run(["a.wav"])
        self.assertEqual((code, tries["n"]), (0, 3))
        self.assertNotIn("ERROR on", err)
        self.assertNotEqual(self._content(target), "OLD")

    def test_a_transcript_that_stays_locked_is_kept_and_reported_never_overwritten_in_place(self):
        target = self._old()
        with mock.patch.object(bt, "write_srt_atomic", side_effect=PermissionError(13, "Access is denied")), \
                mock.patch.object(bt.time, "sleep"):
            code, _out, err = self._run(["a.wav"])
        self.assertEqual(code, 1)
        self.assertIn("ERROR on a.wav", err)
        self.assertEqual(self._content(target), "OLD")

    def test_a_refused_work_leaves_an_existing_transcript_alone_and_says_so(self):
        target = self._old()
        code, _out, err = self._run(["a.wav"], second_pass_failures=2)
        self.assertEqual(code, 1)
        self.assertIn("the transcript already there was left as it was", err)
        self.assertNotIn("stays pending", err)
        self.assertEqual(self._content(target), "OLD")

    def test_an_item_without_an_output_path_is_reported(self):
        config = self._config(["a.wav"])
        with open(config, encoding="utf-8") as fh:
            cfg = json.load(fh)
        del cfg["items"][0]["srt_transcribe"]
        with open(config, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(sys.modules, fake_speech_library()), mock.patch.object(sys, "argv", ["bilingual_transcribe.py", config]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bt.main()
        self.assertEqual(code, 1)
        self.assertIn('no "srt_transcribe" output path', err.getvalue())


if __name__ == "__main__":
    unittest.main()
