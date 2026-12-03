from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from omnius.config import RepoConfig
from omnius.dispatcher import DispatchTask, _dispatch_one_task
from omnius.runners.codex import CodexRunner
from omnius.tasks import add_local_task, load_local_task_entries
from omnius.workspace import bootstrap_workspace


class DispatchGuardTests(unittest.TestCase):
    def test_source_replaced_by_symlink_after_prefetch_never_reaches_worker(self) -> None:
        for replacement in ("file", "directory"):
            with self.subTest(replacement=replacement), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                home = root / "home"
                bootstrap_workspace(home)
                added = add_local_task(home=home, title="Work", repo_slug="example", body="Allowed task")
                [entry] = load_local_task_entries(home)
                if replacement == "file":
                    outside = root / "outside.md"
                    outside.write_text("OUTSIDE_WORKSPACE_MARKER")
                    added.path.unlink()
                    added.path.symlink_to(outside)
                else:
                    outside = root / "outside_tasks"
                    (home / "tasks").rename(outside)
                    (outside / entry.filename).write_text("OUTSIDE_WORKSPACE_MARKER")
                    (home / "tasks").symlink_to(outside, target_is_directory=True)
                journal = home / "journal" / "2026-12-02" / "210000"
                journal.mkdir(parents=True)
                task = DispatchTask(
                    task_id=entry.task_id, title="Work", task_type="implementation", repo_slug="example",
                    source_ref=f"tasks/{entry.filename}", filename=entry.filename, agent=None,
                    max_time_minutes=1, complexity="small",
                )
                with patch("omnius.dispatcher._prepare_worktree") as prepare, patch(
                    "omnius.dispatcher._git_rev_parse", return_value="initial",
                ), patch("omnius.dispatcher._cleanup_worktree") as cleanup, patch(
                    "omnius.dispatcher._run_worker_process", return_value=1,
                ) as worker:
                    result = _dispatch_one_task(
                        task=task, repo=RepoConfig("example", str(root / "repo"), "main", "primary", ()),
                        runner=CodexRunner(), workspace_home=home, journal_dir=journal,
                        max_time_minutes=1, agent="codex",
                    )
                self.assertEqual(result["status"], "FAILURE")
                worker.assert_not_called()
                prepare.assert_not_called()
                cleanup.assert_not_called()
                self.assertIn("task directory", result["error"])
                self.assertFalse((journal / f"{entry.task_id}_prompt.md").exists())
