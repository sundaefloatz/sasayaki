"""Synthetic research safety checks; no model, network, user data or secrets."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_creator_index as index
import sandbox_research as sandbox


class ResearchSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.corpus = self.root / "corpus.jsonl"
        self.target = self.root / "creator_index.json"
        self.target.write_text('{"known_good":true}', encoding="utf-8")
        self.good = self.target.read_bytes()
        self.patches = contextlib.ExitStack()
        self.patches.enter_context(patch.object(index, "CORPUS", str(self.corpus)))
        self.patches.enter_context(patch.object(index, "INDEX", str(self.target)))
        self.patches.enter_context(patch.object(index, "_WIKI", str(self.root / "wiki")))
        self.patches.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def tearDown(self):
        self.patches.close()
        self.temp.cleanup()

    def corpus_rows(self, count=2):
        self.corpus.write_text("\n".join(json.dumps({"creator": f"Synthetic {n}", "title": "Fixture"})
                                         for n in range(count)), encoding="utf-8")

    def test_bad_or_empty_corpus_preserves_good_index(self):
        for content in ("", "[]", '{"creator":"../escape"}', '{"creator":22}', "{broken"):
            with self.subTest(content=content), patch.object(index, "embed") as embed:
                self.corpus.write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError):
                    index.build()
                self.assertEqual(self.target.read_bytes(), self.good)
                embed.assert_not_called()

    def test_partial_or_invalid_embeddings_preserve_good_index(self):
        self.corpus_rows()
        for vectors in ([], [[1.0]], [None, None], [[1.0], [1.0, 2.0]],
                        [[1.0], [float("nan")]], [[1.0], [0.0]]):
            with self.subTest(vectors=vectors), patch.object(index, "embed", return_value=vectors):
                with self.assertRaises(RuntimeError):
                    index.build()
                self.assertEqual(self.target.read_bytes(), self.good)

    def test_valid_vectors_publish_complete_json(self):
        self.corpus_rows()
        with patch.object(index, "embed", return_value=[[1.0, 0.5], [0.5, 1.0]]):
            result = index.build()
        self.assertEqual(result["embedded"], 2)
        self.assertEqual(json.loads(self.target.read_text())["dim"], 2)

    def test_interrupted_publish_preserves_good_index(self):
        self.corpus_rows()
        with patch.object(index, "embed", return_value=[[1.0], [1.0]]), \
                patch("remote_catalog.os.replace", side_effect=OSError("fixture disk failure")):
            with self.assertRaises(OSError):
                index.build()
        self.assertEqual(self.target.read_bytes(), self.good)
        self.assertFalse(list(self.root.glob("*.tmp")))

    def test_bad_vector_dimensions_never_match(self):
        self.assertEqual(index.cos([1.0], [1.0, 2.0]), 0)
        self.assertEqual(index.cos([float("inf")], [1.0]), 0)
        self.assertEqual(index._research_snippet("../outside"), "")

    def test_personal_music_and_system_folders_excluded(self):
        for name in ("the owner 2", "_staging", "Sasayaki", "Synthetic Creator"):
            folder = self.root / name
            folder.mkdir()
            (folder / "fixture.mp3").touch()
        with patch.object(sandbox, "ROOT", str(self.root)):
            self.assertEqual(sandbox.creator_dirs(), ["Synthetic Creator"])

    def test_short_embedding_reply_keeps_every_unresolved_creator(self):
        with patch.object(sandbox, "SANDBOX", str(self.root)), \
                patch.object(sandbox, "load_roster", return_value=({}, [])), \
                patch.object(sandbox, "creator_dirs", return_value=["Alpha", "Beta"]), \
                patch.object(sandbox, "sample_titles", return_value=[]), \
                patch.object(index, "embed", return_value=[[1.0]]), \
                patch.object(sys, "argv", ["sandbox_research.py", "--triage"]):
            self.assertEqual(sandbox.main(), 0)
        triage = json.loads((self.root / "creator_triage.json").read_text())
        self.assertEqual([row["folder"] for row in triage["new"]], ["Alpha", "Beta"])

    def test_private_subprocess_reports_failure_and_timeout(self):
        with patch.object(sandbox.subprocess, "run", return_value=subprocess.CompletedProcess([], 4, b"private fixture", b"private error")) as run:
            self.assertEqual(sandbox.run_private(["python", "fixture.py"], str(self.root), 12), "exit 4")
            self.assertEqual(run.call_args.kwargs["timeout"], 12)
        with patch.object(sandbox.subprocess, "run", side_effect=subprocess.TimeoutExpired([], 12)):
            self.assertEqual(sandbox.run_private([], str(self.root), 12), "timed out")

    def test_failed_research_is_nonzero_and_not_counted_as_success(self):
        with patch.object(sandbox, "SANDBOX", str(self.root)), \
                patch.object(sandbox, "load_roster", return_value=({}, [])), \
                patch.object(sandbox, "creator_dirs", return_value=["Synthetic"]), \
                patch.object(sandbox, "sample_titles", return_value=[]), \
                patch.object(index, "embed", return_value=[[1.0]]), \
                patch.object(sandbox, "_sources_size", return_value=0), \
                patch.object(sandbox, "run_private", return_value="exit 4"), \
                patch.object(sys, "argv", ["sandbox_research.py", "--research"]):
            self.assertEqual(sandbox.main(), 1)
        self.assertIn("researched 0 new creators; failed 1", (self.root / "research_log.txt").read_text())

    def test_missing_staleness_count_refreshes_existing_profile(self):
        wiki = self.root / "wiki"
        (wiki / "Synthetic").mkdir(parents=True)
        (wiki / "Synthetic" / "_profile.md").write_text("fixture" * 100)
        with patch.object(sandbox, "SANDBOX", str(self.root)), \
                patch.object(sandbox, "load_roster", return_value=({}, [])), \
                patch.object(sandbox, "creator_dirs", return_value=["Synthetic"]), \
                patch.object(sandbox, "sample_titles", return_value=[]), \
                patch.object(index, "embed", return_value=[[1.0]]), \
                patch.object(sandbox.paths, "WIKI", str(wiki)), \
                patch.object(sandbox.paths, "require_wiki_skill"), \
                patch.object(sandbox, "llm_up", return_value=(True, ["fixture"])), \
                patch.object(sandbox, "_work_count", return_value=1), \
                patch.object(sandbox, "run_private", return_value=None) as run, \
                patch.object(sandbox.time, "sleep"), \
                patch.object(sys, "argv", ["sandbox_research.py", "--deep"]):
            self.assertEqual(sandbox.main(), 0)
            run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
