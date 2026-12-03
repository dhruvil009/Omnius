from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import importlib.resources as resources
from typing import Callable
from urllib.parse import urlsplit

from omnius.config import OmniusConfig, RepoConfig, SUPPORTED_RUNNERS
from omnius.costs import SessionCostRecord, update_aggregate_cost_ledger, write_session_cost_record
from omnius.processes import ProcessGroupCleanupError, terminate_process_group
from omnius.recurring import record_recurring_task_result
from omnius.runners import get_runner
from omnius.runners.base import RunnerAdapter, UsageStats, WorkerRequest, parse_usage_stats
from omnius.tasks import archive_local_task_success, move_local_task_to_pending_approval, read_task_source


_WORKER_PROMPT_TEMPLATES = {
    "implementation": "worker_implementation.md",
    "design": "worker_design.md",
    "research": "worker_research.md",
    "comment_resolution": "worker_comment_resolution.md",
}


def _write_json_atomic(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f"{path.name}.",
        suffix=".tmp",
        text=True,
    )
    os.close(descriptor)
    temp_path = Path(temp_name)
    temp_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp_path, path)


def initialize_dispatch_log(
    path: Path,
    *,
    pipeline_id: str,
    runner_name: str,
    repo_slug: str,
    branch: str,
) -> dict[str, object]:
    path.parent.mkdir(parents=True, exist_ok=True)

    payload = {
        "pipeline": {
            "pipeline_id": pipeline_id,
            "runner": runner_name,
            "repo_slug": repo_slug,
            "branch": branch,
            "circuit_breaker": {
                "state": "closed",
                "consecutive_failures": 0,
            },
        },
        "tasks": {},
    }
    with path.open("x", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return payload


def load_dispatch_log(path: Path) -> dict[str, object]:
    return json.loads(path.read_text(encoding="utf-8"))


def _merge_patch(base: dict[str, object], patch: dict[str, object]) -> dict[str, object]:
    merged = dict(base)
    for key, value in patch.items():
        existing = merged.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            merged[key] = _merge_patch(existing, value)
            continue
        merged[key] = value
    return merged


def update_dispatch_log(path: Path, *, patch: dict[str, object]) -> dict[str, object]:
    payload = load_dispatch_log(path)
    merged = _merge_patch(payload, patch)
    _write_json_atomic(path, merged)
    return merged


@dataclass(frozen=True)
class DispatchTask:
    task_id: str
    title: str
    task_type: str
    repo_slug: str
    source_ref: str
    filename: str
    agent: str | None
    max_time_minutes: int
    complexity: str


def dispatch_manifest(
    *,
    manifest: dict[str, object],
    runner: RunnerAdapter,
    config: OmniusConfig,
    workspace_home: Path,
    journal_dir: Path,
    dispatch_log_path: Path,
    planner_usage: UsageStats | None = None,
    runner_resolver: Callable[[str], RunnerAdapter] = get_runner,
    worker_observer: Callable[[int | None, int | None], None] | None = None,
    pipeline_started_at: float | None = None,
) -> dict[str, object]:
    repo_lookup = {repo.slug: repo for repo in config.repos}
    run_date = date.fromisoformat(str(manifest["run_date"]))
    failure_threshold = config.global_config.max_consecutive_failures
    consecutive_failures = 0
    if pipeline_started_at is None:
        pipeline_started_at = time.monotonic()
    known_total_cost_usd = planner_usage.cost_usd if planner_usage is not None else None
    update_dispatch_log(
        dispatch_log_path,
        patch={
            "pipeline": {
                "circuit_breaker": {
                    "consecutive_failures": consecutive_failures,
                    "state": "closed",
                    "threshold": failure_threshold,
                }
            }
        },
    )
    for raw_task in manifest.get("tasks", []):
        task = _parse_dispatch_task(raw_task)
        effective_agent = _resolve_task_agent(task=task, default_runner_name=config.runner.default)
        task_runner = runner if task.agent in (None, config.runner.default) else runner_resolver(effective_agent)
        remaining_budget_minutes = config.global_config.pipeline_budget_minutes - ((time.monotonic() - pipeline_started_at) / 60)
        if remaining_budget_minutes <= 0:
            task_state = _build_skipped_task_state(task=task, status="BUDGET_EXHAUSTED", agent=effective_agent)
            update_dispatch_log(
                dispatch_log_path,
                patch={"tasks": {task.task_id: task_state}},
            )
            continue
        if consecutive_failures >= failure_threshold:
            task_state = _build_skipped_task_state(task=task, status="CIRCUIT_BREAKER_SKIPPED", agent=effective_agent)
            update_dispatch_log(
                dispatch_log_path,
                patch={"tasks": {task.task_id: task_state}},
            )
            continue

        repo = repo_lookup.get(task.repo_slug)
        if repo is None:
            raise ValueError(f"Manifest task {task.task_id} referenced unknown repo_slug: {task.repo_slug}")
        task_state = _dispatch_one_task(
            task=task,
            repo=repo,
            runner=task_runner,
            workspace_home=workspace_home,
            journal_dir=journal_dir,
            max_time_minutes=min(task.max_time_minutes, remaining_budget_minutes),
            agent=effective_agent,
            worker_observer=worker_observer,
        )
        # Preserve execution evidence before queue or cost bookkeeping can fail.
        update_dispatch_log(dispatch_log_path, patch={"tasks": {task.task_id: task_state}})
        try:
            _apply_task_side_effects(
                task=task,
                task_state=task_state,
                workspace_home=workspace_home,
                run_date=run_date,
                failure_threshold=failure_threshold,
            )
            _write_task_cost_record_if_present(
                workspace_home=workspace_home,
                journal_dir=journal_dir,
                task=task,
                task_state=task_state,
            )
        except Exception as exc:
            task_state["bookkeeping_error"] = str(exc)
            update_dispatch_log(dispatch_log_path, patch={"tasks": {task.task_id: task_state}})
            raise
        known_total_cost_usd = _accumulate_known_cost(known_total_cost_usd, task_state.get("cost_usd"))
        consecutive_failures = 0 if task_state["status"] == "SUCCESS" else consecutive_failures + 1
        pipeline_patch: dict[str, object] = {
            "circuit_breaker": {
                "consecutive_failures": consecutive_failures,
                "state": "open" if consecutive_failures >= failure_threshold else "closed",
            }
        }
        if known_total_cost_usd is not None:
            pipeline_patch["total_cost_usd"] = round(known_total_cost_usd, 3)
        update_dispatch_log(
            dispatch_log_path,
            patch={
                "tasks": {task.task_id: task_state},
                "pipeline": pipeline_patch,
            },
        )
    result = load_dispatch_log(dispatch_log_path)
    if known_total_cost_usd is not None:
        update_aggregate_cost_ledger(
            costs_dir=workspace_home / "costs",
            run_date=run_date.isoformat(),
            total_tasks=len(result.get("tasks", {})),
            success_count=_count_successes(result),
            total_cost_usd=known_total_cost_usd,
            notes=_aggregate_notes(result),
        )
    return result


def _dispatch_one_task(
    *,
    task: DispatchTask,
    repo: RepoConfig,
    runner: RunnerAdapter,
    workspace_home: Path,
    journal_dir: Path,
    max_time_minutes: float,
    agent: str,
    worker_observer: Callable[[int | None, int | None], None] | None = None,
) -> dict[str, object]:
    started_at = time.monotonic()
    deadline = started_at + max_time_minutes * 60
    started_at_wall_clock = _now_iso()
    ended_at_wall_clock: str | None = None
    repo_path = Path(repo.path).expanduser()
    branch = f"omnius/{journal_dir.parent.name}/{task.task_id}"
    base_ref = f"origin/{repo.branch}"
    worktree_path = repo_path / ".omnius" / "worktrees" / journal_dir.parent.name / task.task_id
    prompt_path = journal_dir / f"{task.task_id}_prompt.md"
    stdout_path = journal_dir / f"{task.task_id}_stdout.json"
    stderr_path = journal_dir / f"{task.task_id}_stderr.log"
    task_state: dict[str, object] = {}
    worker_cleanup_failed = False
    worktree_preparation_started = False

    try:
        task_body = read_task_source(workspace_home, task.source_ref)
        worktree_preparation_started = True
        _prepare_worktree(repo_path=repo_path, base_branch=repo.branch, branch=branch, worktree_path=worktree_path, deadline=deadline)
        initial_commit = _git_rev_parse(worktree_path=worktree_path, ref="HEAD", deadline=deadline)
        remaining_minutes = (deadline - time.monotonic()) / 60
        if remaining_minutes <= 0:
            raise _WorkerTimeout
        prompt_text = _render_worker_prompt(
            task=task,
            branch=branch,
            base_ref=base_ref,
            journal_dir=journal_dir,
            task_body=task_body,
            max_time_minutes=remaining_minutes,
        )
        prompt_path.write_text(prompt_text, encoding="utf-8")
        request = WorkerRequest(
            task_id=task.task_id,
            prompt=prompt_text,
            prompt_path=prompt_path,
            worktree_path=worktree_path,
            journal_dir=journal_dir,
            branch=branch,
            base_ref=base_ref,
            max_time_minutes=remaining_minutes,
        )
        returncode = _run_worker_process(
            runner=runner,
            request=request,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            worker_observer=worker_observer,
        )
        task_state = _classify_worker_result(
            task=task,
            stdout_path=stdout_path,
            branch=branch,
            runner=runner,
        )
        if returncode != 0 and task_state["status"] == "SUCCESS":
            task_state["status"] = "FAILURE"
            task_state["error"] = f"Worker exited with code {returncode} despite declaring SUCCESS"
        task_state = _verify_completion_artifact(
            task=task,
            task_state=task_state,
            worktree_path=worktree_path,
            base_ref=base_ref,
            expected_branch=branch,
            initial_commit=initial_commit,
        )
        ended_at_wall_clock = _now_iso()
    except ProcessGroupCleanupError as exc:
        worker_cleanup_failed = True
        raise ProcessGroupCleanupError(f"{exc}; worktree retained at {worktree_path}") from exc
    except (KeyboardInterrupt, SystemExit):
        # Cancellation can also arrive while a cleanup failure is propagating.
        # Preserve the worktree whenever shutdown did not return normally.
        worker_cleanup_failed = True
        raise
    except (_WorkerTimeout, subprocess.TimeoutExpired):
        task_state = {
            "id": task.task_id,
            "title": task.title,
            "repo_slug": task.repo_slug,
            "agent": agent,
            "status": "TIMEOUT",
            "branch": branch,
        }
        ended_at_wall_clock = _now_iso()
    except Exception as exc:
        task_state = {
            "id": task.task_id,
            "title": task.title,
            "repo_slug": task.repo_slug,
            "agent": agent,
            "status": "FAILURE",
            "branch": branch,
            "error": str(exc),
        }
        ended_at_wall_clock = _now_iso()
    finally:
        if worktree_preparation_started and not worker_cleanup_failed:
            try:
                _cleanup_worktree(repo_path=repo_path, worktree_path=worktree_path)
            except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                task_state["worktree_path"] = str(worktree_path)
                task_state["cleanup_error"] = f"Worktree retained for review at {worktree_path}: {exc}"

    duration_seconds = time.monotonic() - started_at
    task_state["agent"] = agent
    task_state["start"] = started_at_wall_clock
    task_state["start_monotonic"] = started_at
    task_state["end"] = ended_at_wall_clock
    task_state["duration_seconds"] = round(duration_seconds, 3)
    return task_state


def _apply_task_side_effects(
    *,
    task: DispatchTask,
    task_state: dict[str, object],
    workspace_home: Path,
    run_date: date,
    failure_threshold: int,
) -> None:
    status = str(task_state["status"])
    if task.task_id.startswith("O"):
        if status == "SUCCESS":
            archive_local_task_success(
                home=workspace_home,
                task_id=task.task_id,
                filename=task.filename,
                run_date=run_date.isoformat(),
            )
        elif status == "PARTIAL":
            move_local_task_to_pending_approval(
                home=workspace_home,
                task_id=task.task_id,
                filename=task.filename,
            )
        return

    if task.task_id.startswith("R"):
        record_recurring_task_result(
            workspace_home,
            task_id=task.task_id,
            run_date=run_date,
            status=status,
            max_consecutive_failures=failure_threshold,
        )


def _build_skipped_task_state(*, task: DispatchTask, status: str, agent: str) -> dict[str, object]:
    return {
        "id": task.task_id,
        "title": task.title,
        "repo_slug": task.repo_slug,
        "agent": agent,
        "status": status,
    }


def _write_task_cost_record_if_present(
    *,
    workspace_home: Path,
    journal_dir: Path,
    task: DispatchTask,
    task_state: dict[str, object],
) -> None:
    usage = _usage_from_task_state(task_state)
    if usage is None:
        return
    write_session_cost_record(
        costs_dir=workspace_home / "costs",
        session=SessionCostRecord(
            file_stem=f"{journal_dir.parent.name}_{journal_dir.name}_{task.task_id}",
            session_name=f"worker {task.task_id}",
            started_at=_optional_string(task_state.get("start")),
            ended_at=_optional_string(task_state.get("end")),
            status=str(task_state["status"]),
            task_id=task.task_id,
            task_type=task.task_type,
            complexity=task.complexity,
            usage=usage,
        ),
    )


def _accumulate_known_cost(current_total: float | None, raw_cost: object) -> float | None:
    if raw_cost is None:
        return current_total
    if isinstance(raw_cost, bool) or not isinstance(raw_cost, (int, float)):
        return current_total
    if current_total is None:
        return float(raw_cost)
    return current_total + float(raw_cost)


def _count_successes(dispatch_result: dict[str, object]) -> int:
    tasks = dispatch_result.get("tasks", {})
    if not isinstance(tasks, dict):
        return 0
    return sum(1 for task_state in tasks.values() if isinstance(task_state, dict) and task_state.get("status") == "SUCCESS")


def _aggregate_notes(dispatch_result: dict[str, object]) -> str:
    pipeline = dispatch_result.get("pipeline", {})
    if isinstance(pipeline, dict):
        breaker = pipeline.get("circuit_breaker", {})
        if isinstance(breaker, dict) and breaker.get("state") == "open":
            return "circuit breaker tripped"
    tasks = dispatch_result.get("tasks", {})
    if not isinstance(tasks, dict):
        return ""
    budget_exhausted = any(
        isinstance(task_state, dict) and task_state.get("status") == "BUDGET_EXHAUSTED"
        for task_state in tasks.values()
    )
    if budget_exhausted:
        return "pipeline budget exhausted"
    return ""


def _prepare_worktree(*, repo_path: Path, base_branch: str, branch: str, worktree_path: Path, deadline: float | None = None) -> None:
    _remove_existing_worktree(repo_path=repo_path, worktree_path=worktree_path, deadline=deadline)
    _run_git(repo_path, ["fetch", "origin", base_branch], deadline=deadline)
    if _branch_exists(repo_path, branch, deadline=deadline):
        _run_git(repo_path, ["worktree", "add", str(worktree_path), branch], deadline=deadline)
        return
    _run_git(repo_path, ["worktree", "add", "-b", branch, str(worktree_path), f"origin/{base_branch}"], deadline=deadline)


def _remove_existing_worktree(*, repo_path: Path, worktree_path: Path, deadline: float | None = None) -> None:
    listed = subprocess.run(
        ["git", "-C", str(repo_path), "worktree", "list", "--porcelain", "-z"],
        capture_output=True,
        text=True,
        check=True,
        timeout=_git_timeout(deadline),
    )
    registered = any(
        field.startswith("worktree ") and Path(field.removeprefix("worktree ")).resolve() == worktree_path.resolve()
        for field in listed.stdout.split("\0")
    )
    if registered:
        _run_git(worktree_path, ["symbolic-ref", "--quiet", "HEAD"], deadline=deadline)
        subprocess.run(
            ["git", "-C", str(repo_path), "worktree", "remove", str(worktree_path)],
            check=True,
            capture_output=True,
            text=True,
            timeout=_git_timeout(deadline),
        )
    if worktree_path.exists():
        # An unregistered directory may contain work from an interrupted setup.
        # Only remove it when empty; never recursively discard its contents.
        worktree_path.rmdir()


def _cleanup_worktree(*, repo_path: Path, worktree_path: Path) -> None:
    if not worktree_path.exists():
        return
    # Removing a detached worktree can discard the only reference to its commits.
    _run_git(worktree_path, ["symbolic-ref", "--quiet", "HEAD"])
    subprocess.run(
        ["git", "-C", str(repo_path), "worktree", "remove", str(worktree_path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=_git_timeout(None),
    )


def _render_worker_prompt(
    *,
    task: DispatchTask,
    branch: str,
    base_ref: str,
    journal_dir: Path,
    task_body: str,
    max_time_minutes: float | None = None,
) -> str:
    template = _load_worker_prompt_template(task.task_type)
    return template.format(
        task_id=task.task_id,
        title=task.title,
        source_ref=task.source_ref,
        branch=branch,
        base_ref=base_ref,
        journal_dir=str(journal_dir),
        max_time_minutes=task.max_time_minutes if max_time_minutes is None else round(max_time_minutes, 2),
        complexity=task.complexity,
        task_type=task.task_type,
        task_body=task_body,
    )


def _load_worker_prompt_template(task_type: str = "implementation") -> str:
    template_name = _WORKER_PROMPT_TEMPLATES.get(task_type)
    if template_name is None:
        supported_types = ", ".join(sorted(_WORKER_PROMPT_TEMPLATES))
        raise ValueError(f"Unsupported task type '{task_type}'. Supported task types: {supported_types}")
    resource = resources.files("omnius").joinpath("resources", "prompts", template_name)
    return resource.read_text(encoding="utf-8")


def _run_worker_process(
    *,
    runner: RunnerAdapter,
    request: WorkerRequest,
    stdout_path: Path,
    stderr_path: Path,
    worker_observer: Callable[[int | None, int | None], None] | None = None,
) -> int:
    worker_env = {
        **os.environ,
        "OMNIUS_WORKER": "1",
        "OMNIUS_TASK_ID": request.task_id,
        "OMNIUS_JOURNAL_DIR": str(request.journal_dir),
        "OMNIUS_BRANCH": request.branch,
        "OMNIUS_BASE_REF": request.base_ref,
    }
    command = runner.build_worker_command(request)
    with stdout_path.open("w", encoding="utf-8") as stdout_handle:
        with stderr_path.open("w", encoding="utf-8") as stderr_handle:
            process = subprocess.Popen(
                command,
                cwd=request.worktree_path,
                env=worker_env,
                stdin=subprocess.DEVNULL,
                stdout=stdout_handle,
                stderr=stderr_handle,
                text=True,
                start_new_session=True,
            )
            worker_pgid = process.pid
            try:
                if worker_observer is not None:
                    worker_observer(process.pid, worker_pgid)
                timeout_seconds = request.max_time_minutes * 60
                try:
                    process.wait(timeout=timeout_seconds)
                except subprocess.TimeoutExpired as exc:
                    raise _WorkerTimeout from exc
                return process.returncode
            finally:
                # A successful leader can leave children behind. Stop the whole
                # group before clearing metadata or allowing worktree cleanup.
                terminate_process_group(process, pgid=worker_pgid)
                if worker_observer is not None:
                    worker_observer(None, None)


def _classify_worker_result(
    *, task: DispatchTask, stdout_path: Path, branch: str, runner: RunnerAdapter
) -> dict[str, object]:
    stdout_text = stdout_path.read_text(encoding="utf-8").strip()
    try:
        payload = runner.normalize_worker_output(stdout_text)
    except ValueError as exc:
        return {
            "id": task.task_id,
            "title": task.title,
            "repo_slug": task.repo_slug,
            "status": "CRASH",
            "branch": branch,
            "error": "Malformed worker JSON output" if isinstance(exc, json.JSONDecodeError) else str(exc),
        }
    if not isinstance(payload, dict):
        return {
            "id": task.task_id,
            "title": task.title,
            "repo_slug": task.repo_slug,
            "status": "CRASH",
            "branch": branch,
            "error": "Worker output must be a JSON object",
        }

    try:
        usage = parse_usage_stats(payload.get("usage"))
    except ValueError as exc:
        return {
            "id": task.task_id,
            "title": task.title,
            "repo_slug": task.repo_slug,
            "status": "CRASH",
            "branch": branch,
            "error": str(exc),
        }

    status = payload.get("status")
    if status == "SUCCESS":
        summary = payload.get("summary")
        result_branch = payload.get("branch")
        if not isinstance(summary, str) or not isinstance(result_branch, str):
            return {
                "id": task.task_id,
                "title": task.title,
                "repo_slug": task.repo_slug,
                "status": "CRASH",
                "branch": branch,
                "error": "SUCCESS worker output missing required fields",
            }
        result = {
            "id": task.task_id,
            "title": task.title,
            "repo_slug": task.repo_slug,
            "status": "SUCCESS",
            "branch": result_branch,
            "summary": summary,
            "pr_url": payload.get("pr_url"),
        }
        _apply_report_fields(result, payload)
        _apply_usage_fields(result, usage)
        return result

    if status == "PARTIAL":
        result = {
            "id": task.task_id,
            "title": task.title,
            "repo_slug": task.repo_slug,
            "status": "PARTIAL",
            "branch": payload.get("branch") or branch,
            "notes": payload.get("notes"),
        }
        _apply_report_fields(result, payload)
        _apply_usage_fields(result, usage)
        return result
    if status == "BLOCKED":
        result = {
            "id": task.task_id,
            "title": task.title,
            "repo_slug": task.repo_slug,
            "status": "BLOCKED",
            "branch": branch,
            "reason": payload.get("reason"),
        }
        _apply_usage_fields(result, usage)
        return result
    if status == "FAILURE":
        result = {
            "id": task.task_id,
            "title": task.title,
            "repo_slug": task.repo_slug,
            "status": "FAILURE",
            "branch": branch,
            "error": payload.get("error"),
        }
        _apply_usage_fields(result, usage)
        return result
    return {
        "id": task.task_id,
        "title": task.title,
        "repo_slug": task.repo_slug,
        "status": "CRASH",
        "branch": branch,
        "error": "Worker output status was missing or unsupported",
    }


def _verify_completion_artifact(
    *,
    task: DispatchTask,
    task_state: dict[str, object],
    worktree_path: Path,
    base_ref: str,
    expected_branch: str,
    initial_commit: str,
) -> dict[str, object]:
    if task_state.get("status") != "SUCCESS":
        return task_state

    pr_url = _optional_string(task_state.get("pr_url"))
    try:
        parsed_url = urlsplit(pr_url or "")
        valid_pr_url = parsed_url.scheme in {"http", "https"} and bool(parsed_url.hostname) and bool(parsed_url.path.strip("/"))
    except ValueError:
        valid_pr_url = False
    if valid_pr_url:
        task_state["artifact_status"] = "SUCCESS_WITH_ARTIFACT"
        task_state["artifact_type"] = "pr_url"
        return task_state

    try:
        commit_count = _git_ahead_count(worktree_path=worktree_path, base_ref=base_ref)
        head_commit = _git_rev_parse(worktree_path=worktree_path, ref="HEAD")
        branch_commit = _git_rev_parse(worktree_path=worktree_path, ref=f"refs/heads/{expected_branch}")
    except subprocess.CalledProcessError as exc:
        return _downgrade_success_without_artifact(
            task=task,
            task_state=task_state,
            expected_branch=expected_branch,
            reason=f"Worker declared SUCCESS but Omnius could not verify a durable artifact: {exc}",
        )

    if (commit_count > 0 and head_commit != initial_commit and branch_commit == head_commit
            and task_state.get("branch") == expected_branch):
        task_state["artifact_status"] = "SUCCESS_WITH_ARTIFACT"
        task_state["artifact_type"] = "committed_branch"
        task_state["artifact_commit_count"] = commit_count
        task_state["artifact_commit"] = head_commit
        return task_state

    return _downgrade_success_without_artifact(
        task=task,
        task_state=task_state,
        expected_branch=expected_branch,
        reason="Worker declared SUCCESS but Omnius could not verify a new durable artifact on the task branch.",
    )


def _downgrade_success_without_artifact(
    *,
    task: DispatchTask,
    task_state: dict[str, object],
    expected_branch: str,
    reason: str,
) -> dict[str, object]:
    downgraded = dict(task_state)
    downgraded["id"] = task.task_id
    downgraded["title"] = task.title
    downgraded["repo_slug"] = task.repo_slug
    downgraded["status"] = "NO_ARTIFACT"
    downgraded["branch"] = _optional_string(task_state.get("branch")) or expected_branch
    downgraded["artifact_status"] = "NO_ARTIFACT"
    downgraded["reason"] = reason
    return downgraded


def _apply_usage_fields(task_state: dict[str, object], usage: UsageStats | None) -> None:
    if usage is None:
        return
    if usage.cost_usd is not None:
        task_state["cost_usd"] = usage.cost_usd
    if usage.turns is not None:
        task_state["turns"] = usage.turns
    if usage.model is not None:
        task_state["model"] = usage.model
    tokens = _usage_tokens_payload(usage)
    if tokens:
        task_state["tokens"] = tokens


def _apply_report_fields(task_state: dict[str, object], payload: dict[str, object]) -> None:
    for key in ("files_changed", "commands_run", "tests_run"):
        value = payload.get(key)
        if _is_string_list(value):
            task_state[key] = value
    tests_skipped = payload.get("tests_skipped")
    if _is_tests_skipped_list(tests_skipped):
        task_state["tests_skipped"] = tests_skipped
    artifact_path = payload.get("artifact_path")
    if isinstance(artifact_path, str) and artifact_path:
        task_state["artifact_path"] = artifact_path


def _is_string_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _is_tests_skipped_list(value: object) -> bool:
    if not isinstance(value, list):
        return False
    for item in value:
        if not isinstance(item, dict):
            return False
        if not isinstance(item.get("command"), str) or not isinstance(item.get("reason"), str):
            return False
    return True


def _usage_tokens_payload(usage: UsageStats) -> dict[str, int]:
    payload: dict[str, int] = {}
    if usage.input_tokens is not None:
        payload["input"] = usage.input_tokens
    if usage.output_tokens is not None:
        payload["output"] = usage.output_tokens
    if usage.cache_read_tokens is not None:
        payload["cache_read"] = usage.cache_read_tokens
    if usage.cache_create_tokens is not None:
        payload["cache_create"] = usage.cache_create_tokens
    return payload


def _usage_from_task_state(task_state: dict[str, object]) -> UsageStats | None:
    if not any(key in task_state for key in ("cost_usd", "turns", "model", "tokens")):
        return None
    tokens = task_state.get("tokens")
    input_tokens = output_tokens = cache_read_tokens = cache_create_tokens = None
    if isinstance(tokens, dict):
        input_tokens = _coerce_int_value(tokens.get("input"))
        output_tokens = _coerce_int_value(tokens.get("output"))
        cache_read_tokens = _coerce_int_value(tokens.get("cache_read"))
        cache_create_tokens = _coerce_int_value(tokens.get("cache_create"))
    return UsageStats(
        cost_usd=_coerce_float_value(task_state.get("cost_usd")),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_create_tokens=cache_create_tokens,
        turns=_coerce_int_value(task_state.get("turns")),
        model=_optional_string(task_state.get("model")),
    )


def _coerce_float_value(value: object) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _coerce_int_value(value: object) -> int | None:
    if type(value) is not int:
        return None
    return value


def _optional_string(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return value


def _parse_dispatch_task(raw_task: object) -> DispatchTask:
    if not isinstance(raw_task, dict):
        raise ValueError("Manifest task entries must be JSON objects")
    task_id = str(raw_task["id"])
    return DispatchTask(
        task_id=task_id,
        title=str(raw_task["title"]),
        task_type=str(raw_task["type"]),
        repo_slug=str(raw_task["repo_slug"]),
        source_ref=str(raw_task["source_ref"]),
        filename=str(raw_task["filename"]),
        agent=_parse_optional_agent(raw_task.get("agent"), task_id=task_id),
        max_time_minutes=int(raw_task["max_time_minutes"]),
        complexity=str(raw_task["complexity"]),
    )


def _resolve_task_agent(*, task: DispatchTask, default_runner_name: str) -> str:
    return task.agent or default_runner_name


def _parse_optional_agent(value: object, *, task_id: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Manifest task {task_id} field 'agent' must be a string")
    normalized = value.strip().lower()
    if normalized not in SUPPORTED_RUNNERS:
        raise ValueError(f"Manifest task {task_id} field 'agent' must be one of: {', '.join(sorted(SUPPORTED_RUNNERS))}")
    return normalized


def _git_timeout(deadline: float | None) -> float:
    if deadline is None:
        return 60.0
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _WorkerTimeout
    return remaining


def _run_git(repo_path: Path, args: list[str], *, deadline: float | None = None) -> None:
    subprocess.run(
        ["git", "-C", str(repo_path), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=_git_timeout(deadline),
    )


def _git_ahead_count(*, worktree_path: Path, base_ref: str) -> int:
    completed = subprocess.run(
        ["git", "-C", str(worktree_path), "rev-list", "--count", f"{base_ref}..HEAD"],
        check=True,
        capture_output=True,
        text=True,
        timeout=_git_timeout(None),
    )
    return int(completed.stdout.strip() or "0")


def _git_rev_parse(*, worktree_path: Path, ref: str, deadline: float | None = None) -> str:
    completed = subprocess.run(
        ["git", "-C", str(worktree_path), "rev-parse", "--verify", ref],
        check=True,
        capture_output=True,
        text=True,
        timeout=_git_timeout(deadline),
    )
    return completed.stdout.strip()


def _branch_exists(repo_path: Path, branch: str, *, deadline: float | None = None) -> bool:
    completed = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "--verify", "--quiet", branch],
        capture_output=True,
        text=True,
        timeout=_git_timeout(deadline),
    )
    return completed.returncode == 0


def _now_iso() -> str:
    return __import__("datetime").datetime.now().astimezone().isoformat()


class _WorkerTimeout(RuntimeError):
    pass
