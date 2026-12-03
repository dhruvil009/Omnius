import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from omnius.runners.codex import CodexRunner
from omnius.runners.claude import ClaudeRunner


class RunnerInvocationTests(unittest.TestCase):
    def test_claude_permission_denials_include_actionable_setup_guidance(self) -> None:
        for status, field in (("BLOCKED", "reason"), ("FAILURE", "error"), ("PARTIAL", "notes")):
            with self.subTest(status=status):
                output = json.dumps({
                    "type": "result", "subtype": "success", "is_error": False,
                    "structured_output": {"status": status, field: "Could not finish"},
                    "permission_denials": [{"tool_name": "Edit", "tool_input": {"file_path": "sample.py"}}],
                })
                result = ClaudeRunner().normalize_worker_output(output)
                self.assertEqual(result["status"], status)
                self.assertIn("Could not finish", result[field])
                self.assertIn("Edit", result[field])
                self.assertIn("/permissions", result[field])

    def test_codex_text_calls_work_from_a_nonrepository_scheduler_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_codex = root / "codex"
            fake_codex.write_text(
                f"#!{sys.executable}\n"
                "import subprocess, sys\n"
                "if '--skip-git-repo-check' not in sys.argv:\n"
                "    result = subprocess.run(['git', 'rev-parse', '--git-dir'], capture_output=True)\n"
                "    if result.returncode:\n"
                "        sys.exit('Not inside a trusted Git directory')\n"
                "print('Generated text')\n"
            )
            fake_codex.chmod(0o755)
            runner = CodexRunner(planner_dayprep_mode="real")
            with contextlib.chdir(root), patch.dict(os.environ, {"OMNIUS_CODEX_BIN": str(fake_codex)}):
                for method, output_field in (("invoke_planner", "plan_text"), ("invoke_dayprep", "brief_markdown")):
                    with self.subTest(method=method):
                        result = getattr(runner, method)(task_id="test", prompt="Compile the supplied inputs")
                        self.assertEqual(getattr(result, output_field), "Generated text")
                        self.assertIn("read-only", result.command)
