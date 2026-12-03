import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from omnius.cli import main
from omnius.config import render_default_config
from omnius.preflight import PreflightResult
from omnius.runners.base import DayPrepInvocation, PlannerInvocation, RunnerAdapter
from omnius.tasks import add_local_task
from omnius.workspace import bootstrap_workspace


class TimedPlanner(RunnerAdapter):
    name = "codex"

    def __init__(self, clock):
        self.clock = clock
        self.planner_timeouts = []
        self.dayprep_called = False

    def health_check(self):
        raise AssertionError("preflight is replaced at the external boundary")

    def discover_capabilities(self):
        return {}

    def invoke_planner(self, *, task_id, prompt):
        self.planner_timeouts.append(self.text_timeout_seconds)
        self.clock[0] += 120
        return PlannerInvocation(self.name, task_id, prompt, "placeholder")

    def build_worker_command(self, request):
        raise AssertionError("no worker may start after planning consumes the budget")

    def invoke_dayprep(self, *, task_id, prompt):
        self.dayprep_called = True
        return DayPrepInvocation(self.name, task_id, "# Local brief")


class RunBudgetTests(unittest.TestCase):
    def test_planning_time_is_counted_before_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            bootstrap_workspace(home)
            (home / "omnius.toml").write_text(render_default_config(
                timezone="UTC", runner_default="codex", repo_slug="repo",
                repo_path=str(home / "repo"), repo_branch="main",
            ).replace("pipeline_budget_minutes = 540", "pipeline_budget_minutes = 1"))
            add_local_task(home=home, title="Test", repo_slug="repo", body="work")
            now = [0.0]
            runner = TimedPlanner(now)
            with patch.dict(os.environ, {"OMNIUS_HOME": str(home)}), patch(
                "time.monotonic", side_effect=lambda: now[0],
            ), patch("omnius.cli.get_runner", return_value=runner), patch(
                "omnius.cli.run_preflight", return_value=PreflightResult(True, "", "codex", {}),
            ):
                self.assertEqual(main(["run"]), 1)
            [log] = (home / "journal").rglob("dispatch_log.json")
            payload = json.loads(log.read_text())
            self.assertEqual(payload["tasks"]["O00001"]["status"], "BUDGET_EXHAUSTED")
            self.assertEqual(runner.planner_timeouts, [60.0])
            self.assertFalse(runner.dayprep_called)
            self.assertTrue(payload["dayprep"]["used_fallback"])

    def test_exhausted_budget_prevents_planner_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            bootstrap_workspace(home)
            (home / "omnius.toml").write_text(render_default_config(
                timezone="UTC", runner_default="codex", repo_slug="repo",
                repo_path=str(home / "repo"), repo_branch="main",
            ).replace("pipeline_budget_minutes = 540", "pipeline_budget_minutes = 1"))
            now = [0.0]
            runner = TimedPlanner(now)

            def preflight(**kwargs):
                now[0] += 120
                return PreflightResult(True, "", "codex", {})

            with patch.dict(os.environ, {"OMNIUS_HOME": str(home)}), patch(
                "time.monotonic", side_effect=lambda: now[0],
            ), patch("omnius.cli.get_runner", return_value=runner), patch(
                "omnius.cli.run_preflight", side_effect=preflight,
            ):
                self.assertEqual(main(["run"]), 1)
            self.assertEqual(runner.planner_timeouts, [])
            self.assertFalse(runner.dayprep_called)
            [log] = (home / "journal").rglob("dispatch_log.json")
            self.assertIn("budget exhausted", json.loads(log.read_text())["pipeline"]["error"])
