import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from omnius.runners import (
    ClaudeRunner,
    CodexRunner,
    WorkerRequest,
    WorkerResult,
    load_worker_result_schema,
    load_worker_result_schema_path,
    load_worker_result_schema_text,
)
from omnius.runners.base import UsageStats, normalize_runner_text_output, parse_usage_stats, run_runner_text_command, usage_stats_to_dict
from omnius.processes import ProcessGroupCleanupError, terminate_process_group


class RunnerCommandTests(unittest.TestCase):
    def test_group_cleanup_ignores_only_zombie_members_on_linux(self) -> None:
        for state in ("Z", "R"):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as tmp:
                process = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
                process.wait(timeout=5)
                proc_root = Path(tmp)
                member = proc_root / str(process.pid + 1)
                member.mkdir()
                (member / "stat").write_text(f"{member.name} (child with ) spaces) {state} 1 {process.pid} 0\n")
                with patch("sys.platform", "linux"), patch(
                    "omnius.processes._PROC_ROOT", proc_root, create=True,
                ), patch("omnius.processes.os.killpg", return_value=None):
                    if state == "Z":
                        terminate_process_group(process, pgid=process.pid, grace_seconds=0.01, timeout_seconds=0.03)
                    else:
                        with self.assertRaises(ProcessGroupCleanupError):
                            terminate_process_group(process, pgid=process.pid, grace_seconds=0.01, timeout_seconds=0.03)
                self.assertEqual(process.returncode, 0)

    def test_group_cleanup_reaps_parent_when_group_signaling_is_denied(self) -> None:
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        try:
            with patch("omnius.processes.os.killpg", side_effect=PermissionError("denied")):
                with self.assertRaises(ProcessGroupCleanupError):
                    terminate_process_group(process, pgid=process.pid, timeout_seconds=0.2)
            self.assertIsNotNone(process.poll(), "cleanup failure left the provider parent alive")
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)

    def test_group_cleanup_does_not_signal_a_reused_leader_pid(self) -> None:
        process = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        process.wait(timeout=5)
        with patch("omnius.processes.os.getpgid", return_value=process.pid), patch(
            "omnius.processes.os.killpg", side_effect=AssertionError("signaled a recycled group"),
        ):
            terminate_process_group(process, pgid=process.pid)
        self.assertEqual(process.returncode, 0)

    def test_group_cleanup_deadline_bounds_a_group_that_does_not_disappear(self) -> None:
        process = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        process.wait(timeout=5)
        started = time.monotonic()
        with patch("omnius.processes.os.killpg", return_value=None):
            with self.assertRaisesRegex(ProcessGroupCleanupError, "deadline"):
                terminate_process_group(process, pgid=process.pid, grace_seconds=0.01, timeout_seconds=0.03)
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(process.returncode, 0)

    def test_text_command_stops_descendants_on_normal_and_nonzero_exit(self) -> None:
        program = """import os, signal, sys, time
from pathlib import Path
ready_read, ready_write = os.pipe()
if os.fork() == 0:
    os.close(ready_read)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with open(os.devnull, 'w') as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
    Path(sys.argv[1]).write_text(str(os.getpid()))
    os.write(ready_write, b'ready')
    os.close(ready_write)
    time.sleep(30)
    os._exit(0)
os.close(ready_write)
os.read(ready_read, 5)
os.close(ready_read)
print('provider text', flush=True)
if int(sys.argv[2]):
    print('parent error', file=sys.stderr, flush=True)
raise SystemExit(int(sys.argv[2]))
"""
        for exit_code in (0, 2):
            with self.subTest(exit_code=exit_code), tempfile.TemporaryDirectory() as tmp:
                child_pid_path = Path(tmp) / "child.pid"
                command = [sys.executable, "-c", program, str(child_pid_path), str(exit_code)]
                try:
                    if exit_code:
                        with self.assertRaisesRegex(RuntimeError, r"failed \(2\): parent error"):
                            run_runner_text_command(command, timeout_seconds=5)
                    else:
                        self.assertEqual(run_runner_text_command(command, timeout_seconds=5), ("provider text\n", 0))
                    child_pid = self._wait_for_child_pid(child_pid_path)
                    self.assertFalse(self._process_is_running(child_pid), "provider child survived completed command")
                finally:
                    if child_pid_path.exists():
                        try:
                            os.kill(int(child_pid_path.read_text()), signal.SIGKILL)
                        except ProcessLookupError:
                            pass

    def test_text_command_reaps_provider_group_on_timeout_or_interruption(self) -> None:
        program = """import subprocess, sys, time
child_program = '''import os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(sys.argv[1]).write_text(str(os.getpid()))
time.sleep(30)
'''
subprocess.Popen([sys.executable, '-c', child_program, sys.argv[1]])
if sys.argv[2] != 'parent-exit':
    time.sleep(30)
"""
        for scenario in ("timeout", "parent-exit", "interrupt"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                child_pid_path = Path(tmp) / "child.pid"
                processes = []
                original_popen = subprocess.Popen

                def spawn(*args, **kwargs):
                    process = original_popen(*args, **kwargs)
                    processes.append(process)
                    if scenario == "interrupt":
                        def interrupt(*args, **kwargs):
                            self._wait_for_child_pid(child_pid_path)
                            raise KeyboardInterrupt
                        process.communicate = interrupt
                    return process

                try:
                    with patch("omnius.runners.base.subprocess.Popen", side_effect=spawn):
                        expected_error = KeyboardInterrupt if scenario == "interrupt" else subprocess.TimeoutExpired
                        with self.assertRaises(expected_error):
                            run_runner_text_command(
                                [sys.executable, "-c", program, str(child_pid_path), scenario],
                                timeout_seconds=1,
                            )
                    child_pid = self._wait_for_child_pid(child_pid_path)
                    self.assertIsNotNone(processes[0].poll(), "provider parent was not reaped")
                    deadline = time.monotonic() + 2
                    while self._process_is_running(child_pid) and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertFalse(self._process_is_running(child_pid), "provider child survived cleanup")
                finally:
                    if child_pid_path.exists() and child_pid_path.read_text().strip():
                        try:
                            os.kill(int(child_pid_path.read_text()), signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    for process in processes:
                        if process.poll() is None:
                            process.kill()
                        process.wait(timeout=5)

    def _wait_for_child_pid(self, path: Path) -> int:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if path.exists() and path.read_text().strip():
                return int(path.read_text())
            time.sleep(0.01)
        self.fail("provider child did not start")

    def _process_is_running(self, pid: int) -> bool:
        probe = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True, check=False)
        return probe.returncode == 0 and not probe.stdout.strip().startswith("Z")

    def test_runner_text_invocations_honor_configured_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_runner = Path(tmp) / "slow-runner"
            fake_runner.write_text("#!/bin/sh\nsleep 0.3\nprintf 'Finished\\n'\n", encoding="utf-8")
            fake_runner.chmod(0o755)
            with patch.dict(os.environ, {
                "OMNIUS_CODEX_BIN": str(fake_runner),
                "OMNIUS_CLAUDE_BIN": str(fake_runner),
            }, clear=False):
                for runner_class in (CodexRunner, ClaudeRunner):
                    for method in ("invoke_planner", "invoke_dayprep"):
                        with self.subTest(runner=runner_class.__name__, method=method):
                            runner = runner_class(planner_dayprep_mode="real")
                            runner.text_timeout_seconds = 0.05

                            with self.assertRaises(subprocess.TimeoutExpired):
                                getattr(runner, method)(task_id="text-run", prompt="Produce text")

    def test_usage_rejects_negative_and_nonfinite_costs(self) -> None:
        for cost in (-0.01, float("nan"), float("inf"), -float("inf"), 10 ** 1000):
            with self.subTest(cost=cost), self.assertRaisesRegex(ValueError, "cost_usd"):
                parse_usage_stats({"cost_usd": cost})

    def test_usage_rejects_negative_token_and_turn_counts(self) -> None:
        for field in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_create_tokens", "turns"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                parse_usage_stats({field: -1})

    def test_usage_preserves_zero_and_unknown_metrics(self) -> None:
        zero_usage = {
            "cost_usd": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_create_tokens": 0,
            "turns": 0,
        }

        self.assertEqual(usage_stats_to_dict(parse_usage_stats(zero_usage)), zero_usage)
        self.assertIsNone(parse_usage_stats(None))
        self.assertEqual(parse_usage_stats({"cost_usd": None, "input_tokens": None}), UsageStats())
        self.assertEqual(parse_usage_stats({"future_provider_metric": 1}), UsageStats())

    def test_worker_result_schema_resource_loads(self) -> None:
        schema = load_worker_result_schema()
        path = load_worker_result_schema_path()
        schema_text = load_worker_result_schema_text()

        self.assertTrue(path.exists())
        self.assertEqual(schema["type"], "object")
        self.assertIn("status", schema["required"])
        self.assertIn('"status"', schema_text)

    def test_worker_result_schema_satisfies_strict_provider_contract(self) -> None:
        # Codex forwards this schema unchanged with strict=true to the Responses API.
        def check_object_contract(schema: dict[str, object], path: str) -> None:
            if "properties" in schema:
                with self.subTest(path=path, constraint="closed object"):
                    self.assertIs(schema.get("additionalProperties"), False)
                with self.subTest(path=path, constraint="required fields"):
                    self.assertEqual(set(schema.get("required", [])), set(schema["properties"]))
                for name, child in schema["properties"].items():
                    check_object_contract(child, f"{path}.{name}")
            if "items" in schema:
                check_object_contract(schema["items"], f"{path}[]")

        check_object_contract(load_worker_result_schema(), "worker_result")

    def test_worker_result_schema_allows_unavailable_optional_values(self) -> None:
        properties = load_worker_result_schema()["properties"]
        for name in (
            "branch", "pr_url", "summary", "artifact_path", "files_changed", "commands_run",
            "tests_run", "tests_skipped", "notes", "reason", "error", "usage",
        ):
            with self.subTest(field=name):
                self.assertIn("null", properties[name]["type"])
        for name, field in properties["usage"]["properties"].items():
            with self.subTest(field=f"usage.{name}"):
                self.assertIn("null", field["type"])

    def test_worker_request_and_result_are_normalized_dataclasses(self) -> None:
        request = WorkerRequest(
            task_id="O00001",
            prompt="Implement the task",
            prompt_path=Path("/tmp/prompt.md"),
            worktree_path=Path("/tmp/worktree"),
            journal_dir=Path("/tmp/journal"),
            branch="omnius/2026-05-05/O00001",
            base_ref="origin/main",
            max_time_minutes=120,
        )
        result = WorkerResult(status="SUCCESS", branch=request.branch, summary="done")

        self.assertEqual(request.task_id, "O00001")
        self.assertEqual(request.max_time_minutes, 120)
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(result.summary, "done")

    def test_codex_worker_command_uses_noninteractive_exec_with_schema(self) -> None:
        runner = CodexRunner()
        request = WorkerRequest(
            task_id="O00001",
            prompt="Implement the task",
            prompt_path=Path("/tmp/prompt.md"),
            worktree_path=Path("/tmp/worktree"),
            journal_dir=Path("/tmp/journal"),
            branch="omnius/2026-05-05/O00001",
            base_ref="origin/main",
            max_time_minutes=120,
        )

        command = runner.build_worker_command(request)

        self.assertEqual(command[:4], ["codex", "--ask-for-approval", "never", "exec"])
        self.assertEqual(command[command.index("--sandbox") + 1], "workspace-write")
        self.assertIn("--cd", command)
        self.assertIn("--output-schema", command)
        self.assertIn(str(request.worktree_path), command)
        self.assertEqual(command[-1], request.prompt)

    def test_claude_worker_command_uses_print_json_schema_mode(self) -> None:
        runner = ClaudeRunner()
        request = WorkerRequest(
            task_id="O00001",
            prompt="Implement the task",
            prompt_path=Path("/tmp/prompt.md"),
            worktree_path=Path("/tmp/worktree"),
            journal_dir=Path("/tmp/journal"),
            branch="omnius/2026-05-05/O00001",
            base_ref="origin/main",
            max_time_minutes=120,
        )

        command = runner.build_worker_command(request)

        self.assertEqual(command[0], "claude")
        self.assertIn("--print", command)
        self.assertIn("--output-format", command)
        self.assertIn("json", command)
        self.assertIn("--json-schema", command)
        self.assertIn("--permission-mode", command)
        self.assertEqual(command[-1], request.prompt)

    def test_runner_commands_honor_executable_env_overrides(self) -> None:
        request = WorkerRequest(
            task_id="O00001",
            prompt="Implement the task",
            prompt_path=Path("/tmp/prompt.md"),
            worktree_path=Path("/tmp/worktree"),
            journal_dir=Path("/tmp/journal"),
            branch="omnius/2026-05-05/O00001",
            base_ref="origin/main",
            max_time_minutes=120,
        )
        with patch.dict(
            os.environ,
            {
                "OMNIUS_CODEX_BIN": "/tmp/fake-codex",
                "OMNIUS_CLAUDE_BIN": "/tmp/fake-claude",
            },
            clear=False,
        ):
            codex_command = CodexRunner().build_worker_command(request)
            claude_command = ClaudeRunner().build_worker_command(request)

        self.assertEqual(codex_command[0], "/tmp/fake-codex")
        self.assertEqual(claude_command[0], "/tmp/fake-claude")

    def test_codex_health_uses_non_mutating_fake_binary_version_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_codex = self._write_fake_runner(Path(tmp), "fake-codex", version="codex 1.2.3", output="{}")
            with patch.dict(os.environ, {"OMNIUS_CODEX_BIN": str(fake_codex)}, clear=False):
                runner = CodexRunner()

                probe = runner.version_probe()
                health = runner.health_check()

        self.assertTrue(probe.available)
        self.assertEqual(probe.version, "codex 1.2.3")
        self.assertTrue(health.ok)
        self.assertIn("codex 1.2.3", health.summary)

    def test_codex_health_reports_missing_binary(self) -> None:
        with patch.dict(os.environ, {"OMNIUS_CODEX_BIN": "/tmp/omnius-missing-codex"}, clear=False):
            health = CodexRunner().health_check()

        self.assertFalse(health.ok)
        self.assertIn("not found", health.summary)

    def test_real_codex_planner_normalizes_json_and_records_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_codex = self._write_fake_runner(
                Path(tmp),
                "fake-codex",
                version="codex 1.2.3",
                output='{"plan_text":"Plan from fake codex"}',
            )
            with patch.dict(os.environ, {"OMNIUS_CODEX_BIN": str(fake_codex)}, clear=False):
                invocation = CodexRunner(planner_dayprep_mode="real").invoke_planner(
                    task_id="planner-run",
                    prompt="Plan this run",
                )

        self.assertEqual(invocation.plan_text, "Plan from fake codex")
        self.assertIsNotNone(invocation.command)
        self.assertEqual(invocation.command[0], str(fake_codex))
        self.assertEqual(invocation.command[1:4], ["--ask-for-approval", "never", "exec"])
        self.assertEqual(invocation.command[invocation.command.index("--sandbox") + 1], "read-only")

    def test_real_codex_dayprep_uses_global_approval_flag_with_read_only_sandbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_codex = self._write_fake_runner(
                Path(tmp),
                "fake-codex",
                version="codex 1.2.3",
                output='{"brief_markdown":"# Day prep"}',
            )
            with patch.dict(os.environ, {"OMNIUS_CODEX_BIN": str(fake_codex)}, clear=False):
                invocation = CodexRunner(planner_dayprep_mode="real").invoke_dayprep(
                    task_id="dayprep-run",
                    prompt="Compile brief",
                )

        self.assertEqual(invocation.brief_markdown, "# Day prep")
        self.assertEqual(invocation.command[1:4], ["--ask-for-approval", "never", "exec"])
        self.assertEqual(invocation.command[invocation.command.index("--sandbox") + 1], "read-only")

    def test_real_claude_dayprep_normalizes_content_fixture_and_records_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_claude = self._write_fake_runner(
                Path(tmp),
                "fake-claude",
                version="claude 4.0.0",
                output='{"content":[{"type":"text","text":"# Brief\\n\\nFrom fake claude"}]}',
            )
            with patch.dict(os.environ, {"OMNIUS_CLAUDE_BIN": str(fake_claude)}, clear=False):
                invocation = ClaudeRunner(planner_dayprep_mode="real").invoke_dayprep(
                    task_id="dayprep-run",
                    prompt="Compile brief",
                )

        self.assertEqual(invocation.brief_markdown, "# Brief\n\nFrom fake claude")
        self.assertIsNotNone(invocation.command)
        self.assertEqual(invocation.command[0], str(fake_claude))
        self.assertIn("--print", invocation.command)

    def test_real_claude_dayprep_preserves_empty_json_result(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_claude = self._write_fake_runner(
                Path(tmp),
                "fake-claude",
                version="claude 4.0.0",
                output='{"type":"result","subtype":"success","is_error":false,"result":""}',
            )
            with patch.dict(os.environ, {"OMNIUS_CLAUDE_BIN": str(fake_claude)}, clear=False):
                invocation = ClaudeRunner(planner_dayprep_mode="real").invoke_dayprep(
                    task_id="dayprep-run", prompt="Compile brief",
                )

        self.assertEqual(invocation.brief_markdown, "")

    def test_placeholder_planner_does_not_execute_configured_binary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "called"
            fake_codex = Path(tmp) / "fake-codex"
            fake_codex.write_text(
                f"#!/bin/sh\nprintf called > {marker}\nexit 99\n",
                encoding="utf-8",
            )
            fake_codex.chmod(0o755)

            with patch.dict(os.environ, {"OMNIUS_CODEX_BIN": str(fake_codex)}, clear=False):
                invocation = CodexRunner().invoke_planner(task_id="planner-run", prompt="Plan this run")

        self.assertIn("placeholder", invocation.plan_text)
        self.assertIsNone(invocation.command)
        self.assertFalse(marker.exists())

    def test_normalize_runner_text_output_accepts_jsonl_fixture_output(self) -> None:
        output = '{"event":"started"}\n{"plan_text":"Final plan"}\n'

        self.assertEqual(normalize_runner_text_output(output, preferred_keys=("plan_text",)), "Final plan")

    def test_normalize_runner_text_output_skips_trailing_jsonl_events(self) -> None:
        output = '{"plan_text":"Final plan"}\n{"event":"done"}\n'

        self.assertEqual(normalize_runner_text_output(output, preferred_keys=("plan_text",)), "Final plan")

    def test_normalize_runner_text_output_preserves_explicit_empty_final_text(self) -> None:
        output = '{"text":"Earlier text"}\n{"result":""}\n{"event":"done"}\n'

        self.assertEqual(normalize_runner_text_output(output), "")

    def test_normalize_runner_text_output_keeps_generic_empty_object_fallback(self) -> None:
        self.assertEqual(normalize_runner_text_output("{}"), "{}")

    def test_claude_worker_rejects_error_envelopes_and_retains_usage(self) -> None:
        for subtype, is_error in (("success", True), ("error_max_turns", False)):
            with self.subTest(subtype=subtype, is_error=is_error):
                envelope = self._claude_result()
                envelope.update(subtype=subtype, is_error=is_error, errors=["Turn limit reached"])

                result = ClaudeRunner().normalize_worker_output(json.dumps(envelope))

                self.assertEqual(result["status"], "FAILURE")
                self.assertIn("Turn limit reached", result["error"])
                self.assertEqual(result["usage"]["cost_usd"], 0.18)
                self.assertEqual(result["usage"]["input_tokens"], 120)

    def test_claude_worker_error_without_structured_output_preserves_diagnostic_and_cost(self) -> None:
        envelope = self._claude_result()
        del envelope["structured_output"]
        envelope.update(subtype="error_during_execution", is_error=True, result="Authentication failed")

        result = ClaudeRunner().normalize_worker_output(json.dumps(envelope))

        self.assertEqual(result["status"], "FAILURE")
        self.assertIn("Authentication failed", result["error"])
        self.assertEqual(result["usage"]["cost_usd"], 0.18)

    def test_claude_worker_requires_structured_output_object(self) -> None:
        for structured_output in (None, [], "{\"status\":\"SUCCESS\"}"):
            with self.subTest(structured_output=structured_output):
                envelope = self._claude_result()
                envelope["structured_output"] = structured_output
                with self.assertRaisesRegex(ValueError, "structured_output"):
                    ClaudeRunner().normalize_worker_output(json.dumps(envelope))

    def test_claude_worker_preserves_report_and_prefers_provider_usage(self) -> None:
        envelope = self._claude_result()
        envelope["structured_output"]["usage"] = {"cost_usd": 999, "model": "invented"}

        result = ClaudeRunner().normalize_worker_output(json.dumps(envelope))

        self.assertEqual(result["summary"], "done")
        self.assertEqual(result["files_changed"], ["app.py"])
        self.assertEqual(result["tests_skipped"], [{"command": "integration", "reason": "offline"}])
        self.assertEqual(result["usage"], {
            "cost_usd": 0.18,
            "turns": 2,
            "input_tokens": 120,
            "output_tokens": 35,
            "cache_read_tokens": 400,
            "cache_create_tokens": 50,
            "model": "claude-sonnet-4-6",
        })

    def test_claude_worker_does_not_attribute_multiple_models_to_one_model(self) -> None:
        envelope = self._claude_result()
        envelope["modelUsage"]["claude-haiku-4-5"] = {}

        result = ClaudeRunner().normalize_worker_output(json.dumps(envelope))

        self.assertNotIn("model", result["usage"])
        self.assertEqual(result["usage"]["cost_usd"], 0.18)

    def _claude_result(self) -> dict[str, object]:
        # CLI result envelope: https://code.claude.com/docs/en/agent-sdk/typescript#sdkresultmessage
        return {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "duration_ms": 10,
            "duration_api_ms": 5,
            "num_turns": 2,
            "result": "",
            "stop_reason": "end_turn",
            "session_id": "session-fixture",
            "uuid": "result-fixture",
            "total_cost_usd": 0.18,
            "usage": {
                "input_tokens": 120,
                "output_tokens": 35,
                "cache_read_input_tokens": 400,
                "cache_creation_input_tokens": 50,
                "server_tool_use": {"web_search_requests": 0, "web_fetch_requests": 0},
                "service_tier": "standard",
            },
            "modelUsage": {"claude-sonnet-4-6": {
                "inputTokens": 120,
                "outputTokens": 35,
                "cacheReadInputTokens": 400,
                "cacheCreationInputTokens": 50,
                "webSearchRequests": 0,
                "costUSD": 0.18,
                "contextWindow": 200000,
                "maxOutputTokens": 64000,
            }},
            "permission_denials": [],
            "structured_output": {
                "status": "SUCCESS",
                "branch": "omnius/2026-05-05/O00001",
                "summary": "done",
                "files_changed": ["app.py"],
                "tests_skipped": [{"command": "integration", "reason": "offline"}],
            },
        }

    def _write_fake_runner(self, directory: Path, name: str, *, version: str, output: str) -> Path:
        path = directory / name
        path.write_text(
            "\n".join(
                [
                    "#!/bin/sh",
                    'if [ "$1" = "--version" ]; then',
                    f"  printf '%s\\n' '{version}'",
                    "  exit 0",
                    "fi",
                    "cat <<'EOF'",
                    output,
                    "EOF",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path
