"""Path resolution tests using temporary layouts; no real media or research code is read."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


APP = Path(__file__).resolve().parents[1]


class PathsConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.app = self.root / "app with spaces"
        self.app.mkdir()
        shutil.copyfile(APP / "paths.py", self.app / "paths.py")
        self.media = self.root / "media"
        self.media.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("SASAYAKI_")}
        self.env["SASAYAKI_ROOT"] = str(self.media)

    def config(self, **overrides):
        result = subprocess.run([sys.executable, str(self.app / "paths.py"), "config"],
                                env={**self.env, **overrides}, check=True,
                                capture_output=True, text=True, encoding="utf-8")
        return json.loads(result.stdout)

    def test_legacy_layout_without_marker(self):
        value = self.config()
        self.assertEqual(value["data"], str(self.media / "_data"))
        self.assertEqual(value["wiki"], str(self.media / "_wiki"))
        self.assertFalse((self.media / "_data").exists())

    def test_migrated_app_outside_media(self):
        (self.app / "_data").mkdir()
        (self.app / "_data" / ".layout_migrated").touch()
        value = self.config()
        self.assertEqual(value["data"], str(self.app / "_data"))
        self.assertEqual(value["wiki"], str(self.app / "_wiki"))
        self.assertEqual(value["root"], str(self.media))

    def test_fixture_overrides_win_over_marker(self):
        (self.app / "_data").mkdir()
        (self.app / "_data" / ".layout_migrated").touch()
        override = self.root / "fixture outputs"
        value = self.config(SASAYAKI_DATA=str(override / "data"),
                            SASAYAKI_WIKI=str(override / "wiki"),
                            SASAYAKI_WIKI_SKILL=str(override / "tools"))
        self.assertEqual(value["data"], str(override / "data"))
        self.assertEqual(value["wiki"], str(override / "wiki"))
        self.assertEqual(value["wiki_skill"], str(override / "tools"))
        self.assertFalse(override.exists())

    def test_missing_research_code_is_explicit(self):
        result = subprocess.run([sys.executable, str(self.app / "paths.py"), "wiki-skill"],
                                env={**self.env, "SASAYAKI_WIKI_SKILL": str(self.root / "missing")},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("SASAYAKI_WIKI_SKILL", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_research_resolution_never_imports_external_code(self):
        skill = self.root / "fake tools"
        skill.mkdir()
        (skill / "wiki_refs.py").write_text("raise AssertionError('must not import')", encoding="utf-8")
        with patch.dict(os.environ, {**self.env, "SASAYAKI_WIKI_SKILL": str(skill)}, clear=True):
            spec = importlib.util.spec_from_file_location("fixture_paths", self.app / "paths.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        self.assertEqual(module.require_wiki_skill("wiki_refs.py"), str(skill))
        with self.assertRaisesRegex(RuntimeError, "SASAYAKI_WIKI_SKILL"):
            module.require_wiki_skill("missing.py")


if __name__ == "__main__":
    unittest.main()
