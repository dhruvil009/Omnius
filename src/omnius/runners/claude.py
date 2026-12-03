from __future__ import annotations

import os

from omnius.runners.base import (
    DayPrepInvocation,
    PlannerInvocation,
    RunnerAdapter,
    RunnerCapability,
    RunnerHealth,
    RunnerVersionProbe,
    WorkerRequest,
    load_worker_result_schema_text,
    normalize_runner_text_output,
    parse_usage_stats,
    probe_runner_version,
    run_runner_text_command,
    usage_stats_to_dict,
)


class ClaudeRunner(RunnerAdapter):
    def __init__(self, *, planner_dayprep_mode: str = "placeholder") -> None:
        self.planner_dayprep_mode = planner_dayprep_mode

    @property
    def name(self) -> str:
        return "claude"

    def version_probe(self) -> RunnerVersionProbe:
        return probe_runner_version(runner_name=self.name, executable=self._executable())

    def health_check(self) -> RunnerHealth:
        probe = self.version_probe()
        if not probe.available:
            return RunnerHealth(ok=False, summary=probe.detail)
        return RunnerHealth(
            ok=True,
            summary=f"claude runner available: {probe.version}. Preapprove required worker tools via Claude /permissions.",
        )

    def discover_capabilities(self) -> dict[str, RunnerCapability]:
        probe = self.version_probe()
        detail = f"available via {probe.version}" if probe.available else probe.detail
        return {
            "brainstorm": RunnerCapability(
                name="brainstorm",
                available=probe.available,
                detail=detail,
            ),
            "review_diff": RunnerCapability(
                name="review_diff",
                available=probe.available,
                detail=detail,
            ),
            "autonomous_testing": RunnerCapability(
                name="autonomous_testing",
                available=probe.available,
                detail=detail,
            ),
            "second_opinion": RunnerCapability(
                name="second_opinion",
                available=probe.available,
                detail=detail,
            ),
        }

    def invoke_planner(self, *, task_id: str, prompt: str) -> PlannerInvocation:
        if self.planner_dayprep_mode == "real":
            command = self._build_text_command(prompt)
            output, returncode = run_runner_text_command(command, timeout_seconds=self.text_timeout_seconds)
            return PlannerInvocation(
                runner_name=self.name,
                task_id=task_id,
                prompt=prompt,
                plan_text=normalize_runner_text_output(output, preferred_keys=("plan_text", "text", "message", "content")),
                command=_redact_prompt_argument(command),
                returncode=returncode,
            )
        return PlannerInvocation(
            runner_name=self.name,
            task_id=task_id,
            prompt=prompt,
            plan_text=f"claude placeholder plan for {task_id}: {prompt}",
        )

    def invoke_dayprep(self, *, task_id: str, prompt: str) -> DayPrepInvocation:
        if self.planner_dayprep_mode == "real":
            command = self._build_text_command(prompt)
            output, returncode = run_runner_text_command(command, timeout_seconds=self.text_timeout_seconds)
            return DayPrepInvocation(
                runner_name=self.name,
                task_id=task_id,
                brief_markdown=normalize_runner_text_output(
                    output,
                    preferred_keys=("brief_markdown", "markdown", "text", "message", "content"),
                ),
                command=_redact_prompt_argument(command),
                returncode=returncode,
            )
        return DayPrepInvocation(
            runner_name=self.name,
            task_id=task_id,
            brief_markdown=f"# Omnius — Day Prep\n\nclaude placeholder brief for {task_id}\n",
        )

    def build_worker_command(self, request: WorkerRequest) -> list[str]:
        return [
            self._executable(),
            "--print",
            "--output-format",
            "json",
            "--json-schema",
            load_worker_result_schema_text(),
            "--permission-mode",
            "dontAsk",
            request.prompt,
        ]

    def _build_text_command(self, prompt: str) -> list[str]:
        return [
            self._executable(),
            "--print",
            "--output-format",
            "json",
            prompt,
        ]

    def normalize_worker_output(self, output: str) -> object:
        payload = super().normalize_worker_output(output)
        if not isinstance(payload, dict) or payload.get("type") != "result":
            return payload

        usage = payload.get("usage")
        if usage is None:
            usage = {}
        if not isinstance(usage, dict):
            raise ValueError("Claude usage must be a JSON object")
        model_usage = payload.get("modelUsage")
        model = next(iter(model_usage)) if isinstance(model_usage, dict) and len(model_usage) == 1 else None
        normalized_usage = usage_stats_to_dict(parse_usage_stats({
            "cost_usd": payload.get("total_cost_usd"),
            "turns": payload.get("num_turns"),
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "cache_read_tokens": usage.get("cache_read_input_tokens"),
            "cache_create_tokens": usage.get("cache_creation_input_tokens"),
            "model": model,
        }))
        if payload.get("subtype") != "success" or payload.get("is_error") is not False:
            errors = payload.get("errors")
            detail = "; ".join(error for error in errors if isinstance(error, str)) if isinstance(errors, list) else ""
            if not detail and isinstance(payload.get("result"), str):
                detail = payload["result"]
            error = f"Claude worker failed ({payload.get('subtype', 'unknown')})"
            result = {"status": "FAILURE", "error": f"{error}: {detail}" if detail else error}
        else:
            structured_output = payload.get("structured_output")
            if not isinstance(structured_output, dict):
                raise ValueError("Claude result missing structured_output object")
            result = dict(structured_output)
        if normalized_usage is not None:
            result["usage"] = normalized_usage
        denials = payload.get("permission_denials")
        if isinstance(denials, list) and denials and result.get("status") != "SUCCESS":
            tools = sorted({
                denial["tool_name"] for denial in denials
                if isinstance(denial, dict) and isinstance(denial.get("tool_name"), str)
            })
            field = {"BLOCKED": "reason", "PARTIAL": "notes"}.get(result.get("status"), "error")
            detail = result.get(field) or "Worker could not finish"
            result[field] = (
                f"{detail}. Claude denied tools: {', '.join(tools) or 'required tools'}. "
                "Use Claude /permissions in this repository to preapprove the required edits and commands "
                "before rerunning; unattended Omnius workers use dontAsk mode."
            )
        return result

    def _executable(self) -> str:
        return os.environ.get("OMNIUS_CLAUDE_BIN", "claude")


def _redact_prompt_argument(command: list[str]) -> list[str]:
    if not command:
        return []
    return [*command[:-1], "<prompt>"]
