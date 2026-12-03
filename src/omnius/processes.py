from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import sys
from time import monotonic, sleep


_PROC_ROOT = Path("/proc")


class ProcessGroupCleanupError(RuntimeError):
    """The caller must retain worker diagnostics and any in-use worktree."""


def terminate_process_group(
    process: subprocess.Popen[str],
    *,
    pgid: int,
    grace_seconds: float = 0.1,
    timeout_seconds: float = 5.0,
) -> None:
    """Stop a dedicated session's remaining processes and reap its leader."""
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
    try:
        _terminate_process_group(process, pgid=pgid, grace_seconds=grace_seconds, timeout_seconds=timeout_seconds)
    finally:
        # Deliver pending cancellation only after cleanup has completed or failed
        # conservatively. A second stop signal must not interrupt child reaping.
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)


def _terminate_process_group(
    process: subprocess.Popen[str],
    *,
    pgid: int,
    grace_seconds: float,
    timeout_seconds: float,
) -> None:
    if pgid != process.pid or pgid <= 0 or pgid == os.getpgrp():
        raise ProcessGroupCleanupError(f"Refusing to terminate non-worker process group {pgid}")
    deadline = monotonic() + timeout_seconds
    try:
        if _group_exists(process, pgid):
            _signal_group(process, pgid, signal.SIGTERM)
            sleep(min(grace_seconds, max(0.0, deadline - monotonic())))
            while _group_exists(process, pgid):
                _signal_group(process, pgid, signal.SIGKILL)
                if monotonic() >= deadline:
                    raise ProcessGroupCleanupError(f"Worker process group {pgid} did not exit before cleanup deadline")
                sleep(min(0.01, max(0.0, deadline - monotonic())))
        process.wait(timeout=max(0.0, deadline - monotonic()))
    except (OSError, subprocess.TimeoutExpired, ProcessGroupCleanupError) as exc:
        # Even when a descendant cannot be signaled, reap our own child.
        # Leave the group failure visible so callers retain its diagnostics.
        try:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=max(0.1, deadline - monotonic()))
        except (OSError, subprocess.TimeoutExpired):
            pass
        if isinstance(exc, ProcessGroupCleanupError):
            raise
        raise ProcessGroupCleanupError(f"Unable to stop worker process group {pgid}: {exc}") from exc


def _group_exists(process: subprocess.Popen[str], pgid: int) -> bool:
    process.poll()
    if process.returncode is not None:
        try:
            os.getpgid(process.pid)
        except ProcessLookupError:
            pass
        else:
            # The original leader has been reaped. A process at its PID now
            # belongs to a later invocation; do not signal that process group.
            return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    if sys.platform.startswith("linux") and process.returncode is not None and _group_has_only_zombies(pgid):
        return False
    return True


def _group_has_only_zombies(pgid: int) -> bool:
    found_member = False
    try:
        for directory in _PROC_ROOT.iterdir():
            if not directory.name.isdigit():
                continue
            try:
                stat = (directory / "stat").read_text(encoding="utf-8", errors="replace")
            except FileNotFoundError:
                continue
            # The parenthesized process name can contain spaces and ')' itself.
            fields = stat.rsplit(")", 1)[-1].split()
            if len(fields) < 3:
                return False
            if int(fields[2]) == pgid:
                found_member = True
                if fields[0] not in {"Z", "X"}:
                    return False
    except (OSError, ValueError):
        return False
    return found_member


def _signal_group(process: subprocess.Popen[str], pgid: int, sig: int) -> None:
    if _group_exists(process, pgid):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            pass
