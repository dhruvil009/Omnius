import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from omnius.config import load_config, render_default_config
from omnius.dispatcher import dispatch_manifest, initialize_dispatch_log
from omnius.logs import collect_error_summary
from omnius.planner import build_manifest_tasks
from omnius.runners.codex import CodexRunner
from omnius.status import load_status_snapshot
from omnius.tasks import add_local_task, load_local_task_entries
from omnius.workspace import bootstrap_workspace


class DispatchBookkeepingTests(unittest.TestCase):
    def test_worker_evidence_survives_archive_or_cost_write_failure(self) -> None:
        for failure in ("archive_collision", "cost_write"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                bootstrap_workspace(home)
                config_path = home / "omnius.toml"
                config_path.write_text(render_default_config(
                    timezone="UTC", runner_default="codex", repo_slug="example",
                    repo_path=str(home / "repo"), repo_branch="main",
                ))
                task = add_local_task(home=home, title="Finished work", repo_slug="example", body="task")
                tasks = build_manifest_tasks(
                    local_entries=load_local_task_entries(home), recurring_entries=[], default_task_budget_minutes=1,
                )
                if failure == "archive_collision":
                    (home / "tasks" / "completed" / task.filename).write_text("Existing archive")
                else:
                    (home / "costs").write_text("Cannot make a cost directory here")
                journal = home / "journal" / "2026-12-02" / "210000"
                journal.mkdir(parents=True)
                log = journal / "dispatch_log.json"
                initialize_dispatch_log(log, pipeline_id="run", runner_name="codex", repo_slug="example", branch="main")
                result = {
                    "id": "O00001", "title": "Finished work", "status": "SUCCESS", "summary": "Committed changes",
                    "branch": "omnius/2026-12-02/O00001", "cost_usd": 0.1,
                }
                with patch("omnius.dispatcher._dispatch_one_task", return_value=result), self.assertRaises(OSError):
                    dispatch_manifest(
                        manifest={"run_date": "2026-12-02", "tasks": tasks}, runner=CodexRunner(),
                        config=load_config(config_path), workspace_home=home, journal_dir=journal, dispatch_log_path=log,
                    )
                saved = json.loads(log.read_text())["tasks"]["O00001"]
                self.assertEqual(saved["status"], "SUCCESS")
                self.assertEqual(saved["branch"], result["branch"])
                self.assertEqual(saved["summary"], "Committed changes")
                self.assertTrue(saved["bookkeeping_error"])
                self.assertEqual(len(collect_error_summary(home)["tasks"]), 1)
                self.assertEqual(len(load_status_snapshot(home).payload["attention"]), 1)
                if failure == "archive_collision":
                    self.assertTrue(task.path.exists())
                    self.assertEqual((home / "tasks" / "completed" / task.filename).read_text(), "Existing archive")
                else:
                    self.assertFalse(task.path.exists())
                    self.assertTrue((home / "tasks" / "completed" / task.filename).exists())
