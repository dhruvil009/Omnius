from pathlib import Path
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from omnius.config import RepoConfig
from omnius.dispatcher import DispatchTask, _dispatch_one_task
from omnius.runners.codex import CodexRunner
from omnius.tasks import add_local_task, load_local_task_entries
from omnius.workspace import bootstrap_workspace


class DispatchGuardTests(unittest.TestCase):
    def test_repeated_stop_signals_finish_process_cleanup_before_worktree_cleanup(self) -> None:
        supervisor = '''
from pathlib import Path
import json, os, signal, subprocess, sys, time
from unittest.mock import patch
from omnius.config import RepoConfig
from omnius.dispatcher import DispatchTask, _dispatch_one_task
root = Path(sys.argv[1])
home = root / 'home'
(home / 'tasks').mkdir(parents=True)
(home / 'tasks/O00001_task.md').write_text('Task')
journal = home / 'journal/2026-12-02/210000'
journal.mkdir(parents=True)
def stop(sig, frame):
    raise SystemExit(128 + sig)
signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
child_program = "import os,signal,sys,time; from pathlib import Path; signal.signal(signal.SIGTERM,signal.SIG_IGN); signal.signal(signal.SIGINT,signal.SIG_IGN); Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(30)"
class Runner:
    def build_worker_command(self, request):
        return [sys.executable, '-c', child_program, str(root / 'child.pid')]
def prepare(**kwargs):
    kwargs['worktree_path'].mkdir(parents=True)
def cleanup(**kwargs):
    pid = int((root / 'child.pid').read_text())
    result = subprocess.run(['ps', '-p', str(pid), '-o', 'stat='], capture_output=True, text=True)
    alive = result.returncode == 0 and not result.stdout.strip().startswith('Z')
    (root / 'cleanup.json').write_text(json.dumps({'child_alive': alive}))
def ready_sleep(seconds):
    (root / 'cleanup-ready').write_text('ready')
    time.sleep(seconds)
with patch('omnius.dispatcher._prepare_worktree', side_effect=prepare), patch('omnius.dispatcher._git_rev_parse', return_value='initial'), patch('omnius.dispatcher._cleanup_worktree', side_effect=cleanup), patch('omnius.processes.sleep', side_effect=ready_sleep):
    _dispatch_one_task(task=DispatchTask('O00001','Task','implementation','repo','tasks/O00001_task.md','O00001_task.md',None,1,'small'), repo=RepoConfig('repo',str(root / 'repo'),'main','primary',[]), runner=Runner(), workspace_home=home, journal_dir=journal, max_time_minutes=1, agent='codex')
'''
        for stop_signal in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(stop_signal=stop_signal), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
                process = subprocess.Popen([sys.executable, "-c", supervisor, str(root)], env=env)
                try:
                    self._wait_for_file(root / "child.pid")
                    os.kill(process.pid, stop_signal)
                    self._wait_for_file(root / "cleanup-ready")
                    os.kill(process.pid, stop_signal)
                    self.assertEqual(process.wait(timeout=5), 128 + stop_signal)
                    cleanup = root / "cleanup.json"
                    if cleanup.exists():
                        self.assertFalse(json.loads(cleanup.read_text())["child_alive"], "worktree cleanup raced a live worker")
                    child_pid = int((root / "child.pid").read_text())
                    probe = subprocess.run(["ps", "-p", str(child_pid), "-o", "stat="], capture_output=True, text=True)
                    self.assertFalse(probe.returncode == 0 and not probe.stdout.strip().startswith("Z"), "worker survived cancellation")
                finally:
                    pid_file = root / "child.pid"
                    if pid_file.exists() and pid_file.read_text().strip():
                        try:
                            os.killpg(int(pid_file.read_text()), signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=5)

    def _wait_for_file(self, path: Path) -> None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if path.exists() and path.read_text().strip():
                return
            time.sleep(0.005)
        self.fail(f"Timed out waiting for {path.name}")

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
