"""A looping model reply must never be written as a subtitle line.

2026-10-11: the first translation pass through the AI server (an OpenAI-style llama.cpp server, which
has no "repeat limit" abort) wrote 55 cues as 3,000-22,000 character lines: the model looped on a
repeated-sound cue, ran to the token cap, and the loop was accepted as that cue's translation.

The same day, keeping "the lines before the loop" of such a reply was tried and withdrawn: reviews kept
finding reply shapes that put loop text on healthy cues. An exception for one-cue batches was tried and
withdrawn too. The rule these tests pin down has no special cases: a reply that ran to the token cap is
thrown away whole and the batch is asked again in halves.
"""
import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import translate_subs as ts  # noqa: E402


class _Stub(BaseHTTPRequestHandler):
    """A model server with one canned reply. `ollama` switches between the two wire formats."""
    ollama = False
    reply_finish = "stop"
    reply_content = "1\tHello."

    def log_message(self, *args):
        pass

    def _send(self, status, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if type(self).ollama and self.path.endswith("/api/version"):
            return self._send(200, {"version": "0.0-test"})
        self._send(404, {})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        cls = type(self)
        if cls.ollama:
            return self._send(200, {"message": {"content": cls.reply_content}, "done_reason": cls.reply_finish})
        self._send(200, {"choices": [{"finish_reason": cls.reply_finish, "message": {"content": cls.reply_content}}]})


class _OllamaStub(_Stub):
    ollama = True


def _serve(handler):
    srv = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/v1"


class ChatTokenCap(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv, cls.base = _serve(_Stub)
        cls.osrv, cls.obase = _serve(_OllamaStub)

    @classmethod
    def tearDownClass(cls):
        for srv in (cls.srv, cls.osrv):
            srv.shutdown()
            srv.server_close()

    def test_a_normal_reply_comes_back(self):
        _Stub.reply_finish, _Stub.reply_content = "stop", "1\tHello."
        self.assertEqual(ts.chat("m", "sys", "1\tこんにちは", api=self.base), "1\tHello.")

    def test_a_reply_that_ran_to_the_token_cap_is_reported_as_a_loop(self):
        _Stub.reply_finish, _Stub.reply_content = "length", "1\t" + "kiss " * 900
        with self.assertRaises(ts.RepeatAbort):
            ts.chat("m", "sys", "1\tちゅっちゅっ", api=self.base)

    def test_the_local_server_format_is_checked_the_same_way(self):
        _OllamaStub.reply_finish, _OllamaStub.reply_content = "stop", "1\tHello."
        self.assertEqual(ts.chat("m", "sys", "1\tこんにちは", api=self.obase), "1\tHello.")
        _OllamaStub.reply_finish, _OllamaStub.reply_content = "length", "1\t" + "kiss " * 900
        with self.assertRaises(ts.RepeatAbort):
            ts.chat("m", "sys", "1\tちゅっちゅっ", api=self.obase)

    def test_a_reply_cut_inside_its_reasoning_is_a_cut_reply_too(self):
        _Stub.reply_finish = "length"
        _Stub.reply_content = "<think>\nOne line to translate.\n1\tThe line is a greeting.\n2\tmaybe"
        with self.assertRaises(ts.RepeatAbort):
            ts.chat("m", "sys", "1\tこんにちは", api=self.base)

    def test_closed_reasoning_is_stripped_and_an_unclosed_tag_does_not_eat_the_answer(self):
        _Stub.reply_finish, _Stub.reply_content = "stop", "<think>plan</think>\n1\tHello."
        self.assertEqual(ts.chat("m", "sys", "1\tこんにちは", api=self.base), "1\tHello.")
        _Stub.reply_content = "<think>\n1\tHello."
        self.assertEqual(ts.parse_indexed(ts.chat("m", "sys", "1\tこんにちは", api=self.base)), {1: "Hello."})

    def test_a_cut_reply_with_no_text_at_all_is_a_server_fault_not_a_loop(self):
        for stub, base in ((_Stub, self.base), (_OllamaStub, self.obase)):
            stub.reply_finish, stub.reply_content = "length", None
            with self.subTest(server=stub.__name__), self.assertRaises(TypeError):
                ts.chat("m", "sys", "1\tこんにちは", api=base)


class NothingIsKeptOfACutReply(unittest.TestCase):
    def _run(self, cues, mock, chunk=8):
        calls = {"n": 0}

        def counted(*a, **kw):
            calls["n"] += 1
            return mock(*a, **kw)

        real, ts.chat = ts.chat, counted
        try:
            en, info = ts.translate_cues("mock", cues, chunk=chunk, log=lambda *_: None)
        finally:
            ts.chat = real
        return en, info, calls["n"]

    @staticmethod
    def _cut(text):
        """A cut reply. The text rides along the way an earlier version of chat() attached it; the
        translator must not look at it."""
        err = ts.RepeatAbort("reply ran to the token cap")
        err.partial = text
        return err

    @staticmethod
    def _rows(user):
        return [row.split("\t", 1) for row in user.splitlines()]

    @staticmethod
    def _n(text):
        return "".join(ch for ch in text if ch.isdigit())

    def test_no_loop_shape_reaches_a_healthy_cue(self):
        """Every reply shape the reviews produced: the looping cue is marked, its neighbours are right."""
        cues = [(f"00:00:{i:02d},000 --> 00:00:{i:02d},900", "ちゅっ、ループ" if i == 2 else f"日本語の行{i}") for i in range(8)]
        shapes = {
            "one long line": lambda idx: [f"{idx}\t" + "kiss " * 600],
            "a loop line under every following number": lambda idx: [f"{n}\t*kiss*" for n in range(idx, 400)] + ["400\t*ki"],
            "a loop that grows on every line": lambda idx: [f"{idx + k}\t*" + " ".join(["kiss"] * (k + 1)) + "*" for k in range(5)] + [f"{idx + 5}\t" + "*kiss* " * 600],
            "numbering that starts again": lambda idx: [f"{idx}\t*kiss*", "1\t*kiss*", "2\t*kiss*", f"{idx}\t*ki"],
            "unnumbered loop lines": lambda idx: ["*kiss*"] * 10 + [f"{idx}\tkiss kiss kiss"],
            "an answer wrapped onto two lines, then the loop": lambda idx: [f"{idx}\tYou know, I really", "want to tell you."] + ["kiss kiss kiss"] * 300,
        }
        for name, loop in shapes.items():
            with self.subTest(shape=name):
                def mock(_model, _sys, user, api=None, temperature=None, max_tokens=0, loop=loop):
                    out = []
                    for idx, text in self._rows(user):
                        if "ループ" in text:
                            raise self._cut("\n".join(out + loop(int(idx))))
                        out.append(f"{idx}\tEN {self._n(text)}")
                    return "\n".join(out)

                en, info, _calls = self._run(cues, mock)
                self.assertEqual([en[i] for i in range(8) if i != 2], [f"EN {i}" for i in range(8) if i != 2])
                self.assertEqual(en[2], ts.PLACEHOLDER)
                self.assertEqual(info["causes"], {"repeat-loop": 1})

    def test_several_looping_cues_do_not_use_up_the_request_cap(self):
        looping = {1, 5, 9, 13, 17, 21}
        cues = [(f"00:00:{i:02d},000 --> 00:00:{i:02d},900", f"ループ{i}" if i in looping else f"日本語の行{i}") for i in range(25)]

        def mock(_model, _sys, user, api=None, temperature=None, max_tokens=0):
            if "ループ" in user:
                raise ts.RepeatAbort("reply ran to the token cap")
            return "\n".join(f"{idx}\tEN {self._n(text)}" for idx, text in self._rows(user))

        en, info, _calls = self._run(cues, mock)
        for i, line in enumerate(en):
            self.assertEqual(line, ts.PLACEHOLDER if i in looping else f"EN {i}")
        self.assertEqual(info["causes"], {"repeat-loop": 6})                # none lost to the request cap

    def test_a_loop_that_comes_back_as_text_is_not_charged_against_the_request_cap_either(self):
        looping = set(range(0, 48, 2))
        cues = [(f"00:{i // 60:02d}:{i % 60:02d},000 --> 00:{i // 60:02d}:{i % 60:02d},900",
                 f"ループ{i}" if i in looping else f"日本語の行{i}") for i in range(96)]

        def mock(_model, _sys, user, api=None, temperature=None, max_tokens=0):
            return "\n".join(f"{idx}\t" + ("kiss " * 700 if "ループ" in text else f"EN {self._n(text)}") for idx, text in self._rows(user))

        en, info, _calls = self._run(cues, mock)
        for i, line in enumerate(en):
            self.assertEqual(line, ts.PLACEHOLDER if i in looping else f"EN {i}")
        self.assertEqual(info["causes"], {"repeat-loop": 24})               # no healthy line lost to "call-cap"

    def test_a_server_whose_replies_never_stop_ends_in_markers_not_in_run_on_text(self):
        """The known price of keeping nothing: every cue is marked (visible, exit 1) and the run ends."""
        cues = [(f"00:00:{i:02d},000 --> 00:00:{i:02d},900", f"日本語の行{i}") for i in range(8)]

        def mock(_model, _sys, user, api=None, temperature=None, max_tokens=0):
            raise self._cut("\n".join(f"{idx}\tEN {self._n(text)}" for idx, text in self._rows(user)) + "\n9\tand so on" * 300)

        en, info, calls = self._run(cues, mock)
        self.assertEqual(en, [ts.PLACEHOLDER] * 8)
        self.assertEqual(info["causes"], {"repeat-loop": 8})
        self.assertEqual(calls, 1 + 2 + 4 + 16)                             # 8 -> 4+4 -> 2x4 -> each cue twice

    def test_a_cue_that_loops_alone_gets_one_more_try_not_three(self):
        cues = [("00:00:00,000 --> 00:00:01,000", "ループ0")]

        def mock(*_a, **_kw):
            raise ts.RepeatAbort("reply ran to the token cap")

        en, info, calls = self._run(cues, mock)
        self.assertEqual((en, info["causes"], calls), ([ts.PLACEHOLDER], {"repeat-loop": 1}, 2))

    def test_tries_lost_to_other_faults_do_not_use_up_the_one_extra_try(self):
        cues = [("00:00:00,000 --> 00:00:01,000", "日本語の行5")]
        script = iter([ConnectionError("dropped"), ts.RepeatAbort("reply ran to the token cap"), "1\tEN 5"])

        def mock(*_a, **_kw):
            step = next(script)
            if isinstance(step, Exception):
                raise step
            return step

        en, info, calls = self._run(cues, mock)
        self.assertEqual((en, info["causes"], calls), (["EN 5"], {}, 3))

    def test_every_request_is_numbered_from_one_without_gaps(self):
        # cue 0 is English already and cue 2 is a plain sound: neither is sent, so the range 0..5 has holes
        cues = [("00:00:00,000 --> 00:00:01,000", "Okay, let's start."), ("00:00:01,000 --> 00:00:02,000", "日本語の行1"),
                ("00:00:02,000 --> 00:00:03,000", "はぁ"), ("00:00:03,000 --> 00:00:04,000", "日本語の行3"),
                ("00:00:04,000 --> 00:00:05,000", "日本語の行4")]
        seen = []

        def mock(_model, _sys, user, api=None, temperature=None, max_tokens=0):
            rows = self._rows(user)
            seen.append([int(idx) for idx, _ in rows])
            return "\n".join(f"{idx}\tEN {self._n(text)}" for idx, text in rows)

        en, _info, _calls = self._run(cues, mock)
        self.assertTrue(seen and all(idxs == list(range(1, len(idxs) + 1)) for idxs in seen), seen)
        self.assertEqual([en[1], en[3], en[4]], ["EN 1", "EN 3", "EN 4"])


class RunawayLines(unittest.TestCase):
    CUES = [(f"00:00:{i:02d},000 --> 00:00:{i:02d},900", "ちゅっ、ループ" if i == 5 else f"日本語の行{i}") for i in range(12)]

    def _run(self, mock):
        real, ts.chat = ts.chat, mock
        try:
            return ts.translate_cues("mock", self.CUES, chunk=8, log=lambda *_: None)
        finally:
            ts.chat = real

    def _check(self, en, info):
        self.assertEqual(len(en), len(self.CUES))
        self.assertEqual(en[5], ts.PLACEHOLDER)                       # the looping cue: marked, not dropped
        self.assertEqual(info["causes"], {"repeat-loop": 1})
        for i, line in enumerate(en):
            if i != 5:
                self.assertEqual(line, f"EN {i}")                     # its neighbours are untouched
        self.assertLess(max(len(line) for line in en), 100)

    def test_a_loop_that_comes_back_as_text_is_not_written(self):
        def mock(_model, _sys, user, api=None, temperature=None, max_tokens=0):
            out = []
            for row in user.splitlines():
                idx, text = row.split("\t", 1)
                n = "".join(ch for ch in text if ch.isdigit())
                out.append(f"{idx}\t" + ("kiss " * 2000 if "ループ" in text else f"EN {n}"))
            return "\n".join(out)
        self._check(*self._run(mock))

    def test_a_loop_reported_by_the_server_is_isolated(self):
        def mock(_model, _sys, user, api=None, temperature=None, max_tokens=0):
            if "ループ" in user:
                raise ts.RepeatAbort("reply ran to the token cap")
            return "\n".join(f"{row.split(chr(9), 1)[0]}\tEN {''.join(ch for ch in row.split(chr(9), 1)[1] if ch.isdigit())}"
                             for row in user.splitlines())
        self._check(*self._run(mock))

    def test_the_length_guard_leaves_real_lines_alone(self):
        self.assertFalse(ts._runaway("え", "Huh? What was that just now?"))
        self.assertFalse(ts._runaway("あ" * 50, "a" * 200))
        self.assertTrue(ts._runaway("好き", "I love you, " * 60))

    def test_a_long_run_in_the_source_does_not_hide_a_loop(self):
        # 222 repeated characters reach the model as four, so the allowance must come from those four
        cues = [("00:00:00,000 --> 00:00:01,000", "ぞ" * 222 + "駄目だ"), ("00:00:01,000 --> 00:00:02,000", "日本語の行1")]

        def mock(_model, _sys, user, api=None, temperature=None, max_tokens=0):
            out = []
            for row in user.splitlines():
                idx, text = row.split("\t", 1)
                out.append(f"{idx}\t" + ("slurp " * 95 if "駄目" in text else "EN 1"))      # 570 characters, then it stops
            return "\n".join(out)

        real, ts.chat = ts.chat, mock
        try:
            en, info = ts.translate_cues("mock", cues, chunk=8, log=lambda *_: None)
        finally:
            ts.chat = real
        self.assertEqual(en, [ts.PLACEHOLDER, "EN 1"])
        self.assertEqual(info["causes"], {"repeat-loop": 1})


class CommandLineHelp(unittest.TestCase):
    def test_help_renders_the_stream_progress_text(self):
        result = subprocess.run(
            [sys.executable, ts.__file__, "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"},
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("emit [translate NN%] lines for the live dashboard", result.stdout)


if __name__ == "__main__":
    unittest.main()
