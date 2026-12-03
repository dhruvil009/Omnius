import os
from pathlib import Path
import signal
import tempfile
import unittest
from unittest.mock import patch

from omnius.cli import main
from omnius.config import render_default_config


class PipelineCleanupTests(unittest.TestCase):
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
