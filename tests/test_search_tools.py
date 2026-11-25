import json
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import s04_hooks as hooks
from search_tools import MAX_MATCHES, MAX_PREVIEW_CHARS, grep_files


@unittest.skipUnless(which("rg"), "ripgrep is required")
class GrepToolTest(unittest.TestCase):
    def test_tool_returns_file_and_line_without_shell_approval(self):
        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / "例子.py").write_text("aXb\na.b\n", encoding="utf-8")
            (workspace / "notes.txt").write_text("a.b\n", encoding="utf-8")
            call = SimpleNamespace(function=SimpleNamespace(
                name="grep", arguments=json.dumps({"pattern": "a.b", "glob": "**/*.py"}),
            ))
            with patch("builtins.input", side_effect=AssertionError("grep unexpectedly prompted")):
                result = hooks.execute_tool(hooks.create_hooks(), call, workspace)
            self.assertEqual(result, {"matches": [{"path": "例子.py", "line": 2, "text": "a.b"}], "truncated": False})
            regex = grep_files(workspace, pattern="a.b", glob="**/*.py", regex=True)
            self.assertEqual([match["line"] for match in regex["matches"]], [1, 2])

    def test_total_limit_and_preview_preserve_the_match(self):
        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            long_line = "字" * 500 + " unique_marker " + "尾" * 500
            (workspace / "a.txt").write_text((long_line + "\n") * (MAX_MATCHES // 2 + 1), encoding="utf-8")
            (workspace / "b.txt").write_text((long_line + "\n") * (MAX_MATCHES // 2 + 1), encoding="utf-8")
            result = grep_files(workspace, pattern="unique_marker")
            self.assertTrue(result["truncated"])
            self.assertEqual(len(result["matches"]), MAX_MATCHES)
            preview = result["matches"][0]["text"]
            self.assertIn("unique_marker", preview)
            self.assertLessEqual(len(preview), MAX_PREVIEW_CHARS + 2)

    def test_explicit_glob_still_excludes_env_files(self):
        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / ".env").write_text("local_config_marker\n", encoding="utf-8")
            result = grep_files(workspace, pattern="local_config_marker", glob="**/.env")
            self.assertEqual(result, {"matches": [], "truncated": False})
            self.assertIn("error", grep_files(workspace, pattern="local_config_marker", glob="../*.txt"))
