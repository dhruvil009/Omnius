import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

from tests import test_run_pipeline as pipeline_fixtures


class RunTimezoneTests(unittest.TestCase):
    def test_configured_timezone_controls_run_date_journal_and_recurring_day(self) -> None:
        fixtures = pipeline_fixtures.RunPipelineTests()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / ".omnius"
            repo = fixtures._create_repo_with_origin(root)
            fixtures._write_config(home=home, repo=repo)
            fixtures._write_recurring_task(home)
            recurring_task = home / "tasks" / "recurring" / "R00001_daily_cleanup.md"
            recurring_task.write_text(recurring_task.read_text().replace("schedule: daily", "schedule: weekly:wed"))
            fake_bin, fake_codex = fixtures._write_fake_run_binaries(root)
            environment = {
                **os.environ,
                "OMNIUS_HOME": str(home),
                "OMNIUS_CODEX_BIN": str(fake_codex),
                "PYTHONPATH": str(pipeline_fixtures.SRC),
                "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
                "TZ": "UTC",
            }
            script = textwrap.dedent(
                """
                from datetime import datetime, timezone
                import time
                import omnius.cli as cli

                time.tzset()

                class FrozenDatetime(datetime):
                    @classmethod
                    def now(cls, tz=None):
                        instant = datetime(2026, 12, 3, 3, 30, tzinfo=timezone.utc)
                        return instant.replace(tzinfo=None) if tz is None else instant.astimezone(tz)

                cli.datetime = FrozenDatetime
                raise SystemExit(cli.main(["run"]))
                """
            )

            result = subprocess.run(
                [sys.executable, "-c", script],
                cwd=pipeline_fixtures.ROOT,
                env=environment,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            [log_path] = (home / "journal").rglob("dispatch_log.json")
            manifest = json.loads((log_path.parent / "manifest.json").read_text())
            dispatch_log = json.loads(log_path.read_text())
            recurring_state = json.loads((home / "state" / "recurring_state.json").read_text())
            self.assertEqual(manifest["run_date"], "2026-12-02")
            self.assertEqual(log_path.parent.relative_to(home / "journal"), Path("2026-12-02/193000"))
            self.assertEqual(dispatch_log["pipeline"]["started_at"], "2026-12-02T19:30:00-08:00")
            self.assertEqual([task["id"] for task in manifest["tasks"]], ["R00001"])
            self.assertEqual(recurring_state["R00001"]["last_succeeded"], "2026-12-02")
