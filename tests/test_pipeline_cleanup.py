import os
from pathlib import Path
import signal
import tempfile
import unittest
from unittest.mock import patch

from omnius.cli import _resolve_workspace_home, main
from omnius.config import render_default_config


class PipelineCleanupTests(unittest.TestCase):
    def test_empty_workspace_override_uses_default_home(self) -> None:
        with patch.dict(os.environ, {"OMNIUS_HOME": ""}):
            self.assertEqual(_resolve_workspace_home(), Path.home() / ".omnius")

    def test_relative_workspace_home_is_stable_when_worker_changes_directory(self) -> None:
        with patch.dict(os.environ, {"OMNIUS_HOME": "relative-workspace"}):
            home = _resolve_workspace_home()
        self.assertEqual(home, Path.cwd() / "relative-workspace")
        self.assertTrue(home.is_absolute())

    def test_runtime_lock_and_signal_handlers_are_released_on_all_exit_paths(self) -> None:
        for boundary, error in (("initialize_dispatch_log", OSError("disk full")),
                                ("run_preflight", KeyboardInterrupt())):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                (home / "omnius.toml").write_text(render_default_config(
                    timezone="UTC", runner_default="codex", repo_slug="repo",
                    repo_path=str(home / "repo"), repo_branch="main",
                ), encoding="utf-8")
                previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
                try:
                    with patch.dict(os.environ, {"OMNIUS_HOME": str(home)}):
                        with patch(f"omnius.cli.{boundary}", side_effect=error):
                            with self.assertRaises(type(error)):
                                main(["run"])
                    self.assertFalse((home / "state" / "pipeline.pid").exists())
                    self.assertEqual({sig: signal.getsignal(sig) for sig in previous}, previous)
                finally:
                    for sig, handler in previous.items():
                        signal.signal(sig, handler)
