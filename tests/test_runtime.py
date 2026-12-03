from concurrent.futures import ThreadPoolExecutor, TimeoutError
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from omnius.runtime import (
    PipelineAlreadyRunning,
    acquire_pipeline_lock,
    read_pipeline_pid,
    recover_pipeline_lock,
    stop_pipeline,
)


class RuntimeLockTests(unittest.TestCase):
    def test_released_handle_cannot_mutate_a_later_run_with_same_id(self) -> None:
        for operation in ("update_worker", "release"):
            with self.subTest(operation=operation):
                with tempfile.TemporaryDirectory() as tmp:
                    state_dir = Path(tmp)
                    kwargs = dict(
                        state_dir=state_dir,
                        pipeline_id="same-id",
                        journal_dir=state_dir / "journal",
                        runner_name="codex",
                    )
                    old_lock = acquire_pipeline_lock(**kwargs)
                    old_lock.release()
                    new_lock = acquire_pipeline_lock(**kwargs)
                    payload = read_pipeline_pid(state_dir)

                    if operation == "release":
                        old_lock.release()
                    else:
                        old_lock.update_worker(active_worker_pid=5678, active_worker_pgid=None)

                    self.assertEqual(read_pipeline_pid(state_dir), payload)
                    new_lock.release()

    def test_concurrent_acquisition_during_publication_has_one_owner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            publishing = threading.Event()
            resume = threading.Event()
            serialize = json.dumps

            def pause_publication(payload: object, *args: object, **kwargs: object) -> str:
                if isinstance(payload, dict) and payload.get("pipeline_id") == "first":
                    publishing.set()
                    if not resume.wait(timeout=5):
                        raise TimeoutError("First acquisition did not resume")
                return serialize(payload, *args, **kwargs)

            def acquire(pipeline_id: str) -> object:
                try:
                    return acquire_pipeline_lock(
                        state_dir=state_dir,
                        pipeline_id=pipeline_id,
                        journal_dir=Path(tmp) / "journal",
                        runner_name="codex",
                    )
                except PipelineAlreadyRunning as exc:
                    return exc

            with patch("omnius.runtime.json.dumps", side_effect=pause_publication):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    first = pool.submit(acquire, "first")
                    try:
                        self.assertTrue(publishing.wait(timeout=5))
                        second = pool.submit(acquire, "second")
                        try:
                            second.result(timeout=0.2)
                        except TimeoutError:
                            pass
                    finally:
                        resume.set()
                    first_lock = first.result(timeout=5)
                    second_result = second.result(timeout=5)

            self.assertNotIsInstance(first_lock, PipelineAlreadyRunning)
            self.assertIsInstance(second_result, PipelineAlreadyRunning)
            self.assertEqual(read_pipeline_pid(state_dir)["pipeline_id"], "first")
            first_lock.release()

    def test_concurrent_stale_replacement_has_one_owner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir()
            (state_dir / "pipeline.pid").write_text(
                json.dumps({"pid": 1234, "pipeline_id": "stale"}), encoding="utf-8"
            )
            checking = threading.Event()
            resume = threading.Event()

            def check_first(pid: int) -> bool:
                if pid == 1234:
                    checking.set()
                    if not resume.wait(timeout=5):
                        raise TimeoutError("Stale inspection did not resume")
                    return False
                return True

            def acquire(pipeline_id: str, checker: object) -> object:
                try:
                    return acquire_pipeline_lock(
                        state_dir=state_dir,
                        pipeline_id=pipeline_id,
                        journal_dir=Path(tmp) / "journal",
                        runner_name="codex",
                        pid_checker=checker,
                    )
                except PipelineAlreadyRunning as exc:
                    return exc

            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(acquire, "first", check_first)
                try:
                    self.assertTrue(checking.wait(timeout=5))
                    second = pool.submit(acquire, "second", lambda pid: pid != 1234)
                    try:
                        second.result(timeout=0.2)
                    except TimeoutError:
                        pass
                finally:
                    resume.set()
                first_lock = first.result(timeout=5)
                second_result = second.result(timeout=5)

            self.assertNotIsInstance(first_lock, PipelineAlreadyRunning)
            self.assertIsInstance(second_result, PipelineAlreadyRunning)
            self.assertEqual(read_pipeline_pid(state_dir)["pipeline_id"], "first")
            first_lock.release()

    def test_recovery_cannot_remove_a_concurrently_acquired_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir()
            (state_dir / "pipeline.pid").write_text(
                json.dumps({"pid": 1234, "pipeline_id": "stale"}), encoding="utf-8"
            )
            checking = threading.Event()
            resume = threading.Event()

            def check_stale(_pid: int) -> bool:
                checking.set()
                if not resume.wait(timeout=5):
                    raise TimeoutError("Recovery did not resume")
                return False

            with ThreadPoolExecutor(max_workers=2) as pool:
                recovering = pool.submit(recover_pipeline_lock, state_dir=state_dir, pid_checker=check_stale)
                try:
                    self.assertTrue(checking.wait(timeout=5))
                    acquiring = pool.submit(
                        acquire_pipeline_lock,
                        state_dir=state_dir,
                        pipeline_id="fresh",
                        journal_dir=Path(tmp) / "journal",
                        runner_name="codex",
                        pid_checker=lambda pid: pid != 1234,
                    )
                    try:
                        acquiring.result(timeout=0.2)
                    except TimeoutError:
                        pass
                finally:
                    resume.set()
                recovering.result(timeout=5)
                lock = acquiring.result(timeout=5)

            self.assertIsNotNone(read_pipeline_pid(state_dir))
            self.assertEqual(read_pipeline_pid(state_dir)["pipeline_id"], "fresh")
            lock.release()

    def test_read_pipeline_pid_tolerates_concurrent_removal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            (state_dir / "pipeline.pid").write_text('{"pid": 1234}', encoding="utf-8")
            with patch.object(Path, "read_text", side_effect=FileNotFoundError):
                self.assertIsNone(read_pipeline_pid(state_dir))

    def test_acquire_pipeline_lock_writes_state_and_release_removes_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            journal_dir = Path(tmp) / "journal" / "2026-05-21" / "210000"

            lock = acquire_pipeline_lock(
                state_dir=state_dir,
                pipeline_id="pipeline-20260521-210000",
                journal_dir=journal_dir,
                runner_name="codex",
            )
            lock.update_worker(active_worker_pid=4321, active_worker_pgid=4321)
            payload = read_pipeline_pid(state_dir)

            self.assertIsNotNone(payload)
            self.assertEqual(payload["pid"], os.getpid())
            self.assertEqual(payload["pipeline_id"], "pipeline-20260521-210000")
            self.assertEqual(payload["journal_dir"], str(journal_dir))
            self.assertEqual(payload["runner"], "codex")
            self.assertEqual(payload["active_worker_pid"], 4321)
            self.assertEqual(payload["active_worker_pgid"], 4321)

            lock.update_worker(active_worker_pid=None, active_worker_pgid=None)
            lock.release()

            self.assertIsNone(read_pipeline_pid(state_dir))

    def test_acquire_pipeline_lock_rejects_live_existing_pid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir()
            (state_dir / "pipeline.pid").write_text(
                json.dumps({"pid": 1234, "pipeline_id": "existing"}) + "\n",
                encoding="utf-8",
            )

            with self.assertRaises(PipelineAlreadyRunning):
                acquire_pipeline_lock(
                    state_dir=state_dir,
                    pipeline_id="new",
                    journal_dir=Path(tmp) / "journal",
                    runner_name="codex",
                    pid_checker=lambda _pid: True,
                )

    def test_acquire_pipeline_lock_replaces_stale_existing_pid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir()
            (state_dir / "pipeline.pid").write_text(
                json.dumps({"pid": 1234, "pipeline_id": "stale"}) + "\n",
                encoding="utf-8",
            )

            lock = acquire_pipeline_lock(
                state_dir=state_dir,
                pipeline_id="fresh",
                journal_dir=Path(tmp) / "journal",
                runner_name="codex",
                pid_checker=lambda _pid: False,
            )
            payload = read_pipeline_pid(state_dir)

            self.assertEqual(payload["pipeline_id"], "fresh")
            self.assertEqual(payload["stale_replaced"]["pid"], 1234)
            lock.release()

    def test_stop_pipeline_dry_run_reports_without_signaling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir()
            (state_dir / "pipeline.pid").write_text(
                json.dumps({"pid": 1234, "pipeline_id": "running"}) + "\n",
                encoding="utf-8",
            )
            signals: list[tuple[int, int]] = []

            result = stop_pipeline(
                state_dir=state_dir,
                dry_run=True,
                force=False,
                pid_checker=lambda _pid: True,
                kill_pid=lambda pid, sig: signals.append((pid, sig)),
            )

            self.assertEqual(result.status, "running")
            self.assertFalse(result.removed_lock)
            self.assertEqual(signals, [])
            self.assertIsNotNone(read_pipeline_pid(state_dir))

    def test_stop_pipeline_force_preserves_lock_while_processes_are_alive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir()
            (state_dir / "pipeline.pid").write_text(
                json.dumps(
                    {
                        "pid": 1234,
                        "pipeline_id": "running",
                        "active_worker_pid": 5678,
                        "active_worker_pgid": 5678,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            worker_group_signals: list[tuple[int, int]] = []
            pid_signals: list[tuple[int, int]] = []

            result = stop_pipeline(
                state_dir=state_dir,
                dry_run=False,
                force=True,
                pid_checker=lambda _pid: True,
                kill_pid=lambda pid, sig: pid_signals.append((pid, sig)),
                kill_pgid=lambda pgid, sig: worker_group_signals.append((pgid, sig)),
            )

            self.assertEqual(result.status, "signaled")
            self.assertFalse(result.removed_lock)
            self.assertEqual(worker_group_signals, [(5678, signal.SIGTERM)])
            self.assertEqual(pid_signals, [(1234, signal.SIGTERM)])
            self.assertIsNotNone(read_pipeline_pid(state_dir))

            with self.assertRaises(PipelineAlreadyRunning):
                acquire_pipeline_lock(
                    state_dir=state_dir,
                    pipeline_id="overlap",
                    journal_dir=Path(tmp) / "journal",
                    runner_name="codex",
                    pid_checker=lambda _pid: True,
                )

    def test_recover_preserves_lock_for_orphaned_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            payload = {"pid": 1234, "pipeline_id": "orphan", "active_worker_pid": 5678}
            (state_dir / "pipeline.pid").write_text(json.dumps(payload), encoding="utf-8")

            result = recover_pipeline_lock(state_dir=state_dir, pid_checker=lambda pid: pid == 5678)

            self.assertEqual(result.status, "running")
            self.assertFalse(result.removed_lock)
            self.assertEqual(read_pipeline_pid(state_dir), payload)

    def test_acquire_rejects_orphaned_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            payload = {"pid": 1234, "pipeline_id": "orphan", "active_worker_pid": 5678}
            (state_dir / "pipeline.pid").write_text(json.dumps(payload), encoding="utf-8")

            with self.assertRaises(PipelineAlreadyRunning):
                acquire_pipeline_lock(
                    state_dir=state_dir,
                    pipeline_id="overlap",
                    journal_dir=state_dir / "journal",
                    runner_name="codex",
                    pid_checker=lambda pid: pid == 5678,
                )
            self.assertEqual(read_pipeline_pid(state_dir), payload)

    def test_recover_preserves_live_worker_group_after_leader_exits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            payload = {
                "pid": 1234,
                "pipeline_id": "orphan",
                "active_worker_pid": 5678,
                "active_worker_pgid": 5678,
            }
            (state_dir / "pipeline.pid").write_text(json.dumps(payload), encoding="utf-8")
            with patch("omnius.runtime.os.killpg", return_value=None):
                result = recover_pipeline_lock(state_dir=state_dir, pid_checker=lambda _pid: False)

            self.assertEqual(result.status, "running")
            self.assertFalse(result.removed_lock)
            self.assertEqual(read_pipeline_pid(state_dir), payload)

    def test_stop_signals_orphan_worker_and_retains_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            payload = {"pid": 1234, "pipeline_id": "orphan", "active_worker_pid": 5678}
            (state_dir / "pipeline.pid").write_text(json.dumps(payload), encoding="utf-8")
            signals: list[tuple[int, int]] = []

            result = stop_pipeline(
                state_dir=state_dir,
                dry_run=False,
                force=True,
                pid_checker=lambda pid: pid == 5678,
                kill_pid=lambda pid, sig: signals.append((pid, sig)),
            )

            self.assertEqual(result.status, "signaled")
            self.assertFalse(result.removed_lock)
            self.assertEqual(signals, [(5678, signal.SIGTERM)])
            self.assertEqual(read_pipeline_pid(state_dir), payload)

    def test_stop_removes_lock_after_signaled_processes_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            payload = {"pid": 1234, "pipeline_id": "running", "active_worker_pid": 5678}
            (state_dir / "pipeline.pid").write_text(json.dumps(payload), encoding="utf-8")
            live_pids = {1234, 5678}

            result = stop_pipeline(
                state_dir=state_dir,
                dry_run=False,
                force=True,
                pid_checker=lambda pid: pid in live_pids,
                kill_pid=lambda pid, _sig: live_pids.remove(pid),
            )

            self.assertEqual(result.status, "signaled")
            self.assertTrue(result.removed_lock)
            self.assertEqual(live_pids, set())
            self.assertIsNone(read_pipeline_pid(state_dir))

    def test_stop_does_not_signal_unrelated_or_own_process_group(self) -> None:
        for worker_pid, worker_pgid in ((5678, 9876), (os.getpgrp(), os.getpgrp())):
            with self.subTest(worker_pid=worker_pid, worker_pgid=worker_pgid):
                with tempfile.TemporaryDirectory() as tmp:
                    state_dir = Path(tmp)
                    payload = {
                        "pid": 1234,
                        "pipeline_id": "running",
                        "active_worker_pid": worker_pid,
                        "active_worker_pgid": worker_pgid,
                    }
                    (state_dir / "pipeline.pid").write_text(json.dumps(payload), encoding="utf-8")
                    group_signals: list[tuple[int, int]] = []
                    stop_pipeline(
                        state_dir=state_dir,
                        dry_run=False,
                        force=True,
                        pid_checker=lambda _pid: True,
                        kill_pid=lambda _pid, _sig: None,
                        kill_pgid=lambda pid, sig: group_signals.append((pid, sig)),
                    )
                    self.assertEqual(group_signals, [])

    def test_release_keeps_lock_for_live_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            lock = acquire_pipeline_lock(
                state_dir=state_dir,
                pipeline_id="running",
                journal_dir=state_dir / "journal",
                runner_name="codex",
            )
            lock.update_worker(active_worker_pid=5678, active_worker_pgid=None)

            with patch("omnius.runtime.pid_is_alive", return_value=True):
                lock.release()

            self.assertIsNotNone(read_pipeline_pid(state_dir))
            self.assertEqual(read_pipeline_pid(state_dir)["active_worker_pid"], 5678)
            lock.update_worker(active_worker_pid=None, active_worker_pgid=None)
            lock.release()
            self.assertIsNone(read_pipeline_pid(state_dir))

    def test_real_orphan_worker_blocks_recovery_and_restart_until_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            worker = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import signal, sys\n"
                    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                    "print('ready', flush=True)\n"
                    "sys.stdin.readline()\n",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            try:
                ready, _, _ = select.select([worker.stdout], [], [], 5)
                self.assertTrue(ready, "Worker did not become ready")
                self.assertEqual(worker.stdout.readline().strip(), "ready")
                payload = {
                    "pipeline_id": "orphan",
                    "active_worker_pid": worker.pid,
                    "active_worker_pgid": worker.pid,
                }
                (state_dir / "pipeline.pid").write_text(json.dumps(payload), encoding="utf-8")

                self.assertFalse(recover_pipeline_lock(state_dir=state_dir).removed_lock)
                stopped = stop_pipeline(state_dir=state_dir, dry_run=False, force=True)
                self.assertEqual(stopped.status, "signaled")
                self.assertFalse(stopped.removed_lock)
                with self.assertRaises(PipelineAlreadyRunning):
                    acquire_pipeline_lock(
                        state_dir=state_dir,
                        pipeline_id="overlap",
                        journal_dir=state_dir / "journal",
                        runner_name="codex",
                    )
                self.assertEqual(read_pipeline_pid(state_dir), payload)
            finally:
                worker.kill()
                worker.communicate(timeout=5)

            self.assertTrue(recover_pipeline_lock(state_dir=state_dir).removed_lock)
            self.assertIsNone(read_pipeline_pid(state_dir))

    def test_recover_pipeline_lock_removes_stale_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir()
            (state_dir / "pipeline.pid").write_text(
                json.dumps({"pid": 1234, "pipeline_id": "stale"}) + "\n",
                encoding="utf-8",
            )

            result = recover_pipeline_lock(state_dir=state_dir, pid_checker=lambda _pid: False)

            self.assertEqual(result.status, "stale_removed")
            self.assertTrue(result.removed_lock)
            self.assertIsNone(read_pipeline_pid(state_dir))
