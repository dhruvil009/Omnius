import json
from pathlib import Path
import tempfile
import importlib.resources
import unittest
from unittest.mock import patch

from omnius.planner import (
    build_manifest_tasks,
    build_planner_prompt,
    choose_planner_response,
    choose_planner_response_with_metadata,
    load_manifest_schema,
    load_planner_prompt_template,
    parse_planner_response,
    validate_manifest,
)
from omnius.tasks import LocalTaskEntry, RecurringTaskEntry, add_local_task, load_local_task_entries
from omnius.workspace import bootstrap_workspace


class PlannerTests(unittest.TestCase):
    def test_manifest_rejects_unsafe_or_inconsistent_task_paths_and_budgets(self) -> None:
        task = {
            "id": "O00001", "title": "Example", "type": "implementation", "repo_slug": "repo",
            "source_ref": "tasks/O00001_example.md", "filename": "O00001_example.md",
            "max_time_minutes": 10, "complexity": "small",
        }
        for patch in ({"id": "../escape"}, {"id": ""}, {"filename": "../escape.md"},
                      {"filename": "O00002_other.md"}, {"source_ref": "tasks/O00002_other.md"},
                      {"source_ref": "tasks/completed/O00001_example.md"},
                      {"max_time_minutes": 0}, {"max_time_minutes": -1}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                validate_manifest({
                    "run_date": "2026-05-05", "journal_dir": "/tmp/journal", "summary": "one task",
                    "tasks": [{**task, **patch}], "skipped": [], "notes": "",
                })

    def test_packaged_planner_resources_use_importlib_resources(self) -> None:
        with patch("importlib.resources.files", wraps=importlib.resources.files) as mock_files:
            load_planner_prompt_template()

        self.assertGreaterEqual(mock_files.call_count, 1)

    def test_packaged_planner_resources_load(self) -> None:
        template = load_planner_prompt_template()
        schema = load_manifest_schema()

        self.assertIn("Omnius planner", template)
        self.assertEqual(schema["type"], "object")
        self.assertIn("run_date", schema["required"])

    def test_build_planner_prompt_includes_labeled_sections(self) -> None:
        prompt = build_planner_prompt(
            template="TEMPLATE",
            run_date="2026-05-03",
            journal_dir="/tmp/journal",
            repos_table="example -> /tmp/example",
            local_tasks="LOCAL",
            recurring_tasks="<none>",
            github_issues="<none>",
            pr_review_comments="<none>",
            pending_approval="<none>",
        )

        self.assertIn("RUN_DATE\n2026-05-03", prompt)
        self.assertIn("LOCAL_TASKS\nLOCAL", prompt)
        self.assertIn("RECURRING_TASKS\n<none>", prompt)
        self.assertIn("GITHUB_ISSUES\n<none>", prompt)
        self.assertIn("PR_REVIEW_COMMENTS\n<none>", prompt)
        self.assertIn("PENDING_APPROVAL\n<none>", prompt)

    def test_parse_planner_response_returns_manifest_dict(self) -> None:
        manifest = parse_planner_response(
            json.dumps(
                {
                    "run_date": "2026-05-03",
                    "journal_dir": "/tmp/journal",
                    "summary": "0 tasks",
                    "tasks": [],
                    "skipped": [],
                    "notes": "stub",
                }
            )
        )

        self.assertEqual(manifest["summary"], "0 tasks")
        self.assertEqual(manifest["tasks"], [])

    def test_choose_planner_response_prefers_valid_planner_manifest(self) -> None:
        planner_response = json.dumps(
            {
                "run_date": "2026-05-06",
                "journal_dir": "/tmp/journal",
                "summary": "planner manifest",
                "tasks": [],
                "skipped": [],
                "notes": "from planner",
            }
        )

        chosen = choose_planner_response(
            planner_output=planner_response,
            fallback_manifest_response='{"summary":"fallback"}\n',
        )

        self.assertEqual(chosen, planner_response)

    def test_choose_planner_response_falls_back_when_planner_output_is_invalid(self) -> None:
        fallback_manifest = '{"run_date":"2026-05-06","journal_dir":"/tmp/journal","summary":"fallback","tasks":[],"skipped":[],"notes":"stub"}\n'

        chosen = choose_planner_response(
            planner_output="not valid json",
            fallback_manifest_response=fallback_manifest,
        )

        self.assertEqual(chosen, fallback_manifest)

    def test_choose_planner_response_with_metadata_records_fallback_reason(self) -> None:
        fallback_manifest = '{"run_date":"2026-05-06","journal_dir":"/tmp/journal","summary":"fallback","tasks":[],"skipped":[],"notes":"stub"}\n'

        selection = choose_planner_response_with_metadata(
            planner_output="not valid json",
            fallback_manifest_response=fallback_manifest,
        )

        self.assertEqual(selection.response_text, fallback_manifest)
        self.assertFalse(selection.used_runner_output)
        self.assertEqual(selection.fallback_reason, "invalid_json")

    def test_choose_planner_response_with_metadata_falls_back_for_non_object_json(self) -> None:
        fallback_manifest = '{"run_date":"2026-05-06","journal_dir":"/tmp/journal","summary":"fallback","tasks":[],"skipped":[],"notes":"stub"}\n'

        selection = choose_planner_response_with_metadata(
            planner_output="[]",
            fallback_manifest_response=fallback_manifest,
        )

        self.assertEqual(selection.response_text, fallback_manifest)
        self.assertFalse(selection.used_runner_output)
        self.assertTrue(selection.fallback_reason.startswith("invalid_manifest"))

    def test_validate_manifest_accepts_minimal_milestone_one_contract(self) -> None:
        manifest = {
            "run_date": "2026-05-03",
            "journal_dir": "/tmp/journal",
            "summary": "0 tasks",
            "tasks": [],
            "skipped": [],
            "notes": "stub",
        }

        validate_manifest(manifest)

    def test_validate_manifest_accepts_v2_contract_fields(self) -> None:
        manifest = {
            "version": 2,
            "created_at": "2026-05-21T21:00:00-07:00",
            "mode": "planner",
            "run_date": "2026-05-21",
            "journal_dir": "/tmp/journal",
            "summary": "1 task planned",
            "tasks": [
                {
                    "id": "O00001",
                    "title": "Add sample",
                    "type": "implementation",
                    "repo_slug": "example",
                    "source": "local_queue",
                    "source_ref": "tasks/O00001_add_sample.md",
                    "filename": "O00001_add_sample.md",
                    "priority": 3,
                    "project_context": "repo-local task",
                    "file_paths": ["README.md"],
                    "quality_phases": ["implement", "verify"],
                    "completion_contract": {
                        "artifact": "committed_branch_or_pr",
                        "archive_on": "SUCCESS_WITH_ARTIFACT",
                    },
                    "max_time_minutes": 120,
                    "complexity": "small",
                }
            ],
            "skipped": [{"id": "O00002", "skip_reason": "budget"}],
            "notes": "stub",
        }

        validate_manifest(manifest, allowed_repo_slugs={"example"})

    def test_validate_manifest_accepts_typed_implementation_task(self) -> None:
        manifest = {
            "run_date": "2026-05-05",
            "journal_dir": "/tmp/journal",
            "summary": "1 task planned",
            "tasks": [
                {
                    "id": "O00001",
                    "title": "Add sample",
                    "type": "implementation",
                    "repo_slug": "example",
                    "source_ref": "tasks/O00001_add_sample.md",
                    "filename": "O00001_add_sample.md",
                    "agent": "codex",
                    "max_time_minutes": 120,
                    "complexity": "small",
                }
            ],
            "skipped": [],
            "notes": "stub",
        }

        validate_manifest(manifest)

    def test_validate_manifest_accepts_supported_task_types(self) -> None:
        for task_type in ("implementation", "design", "research", "comment_resolution"):
            with self.subTest(task_type=task_type):
                manifest = {
                    "run_date": "2026-05-05",
                    "journal_dir": "/tmp/journal",
                    "summary": "1 task planned",
                    "tasks": [
                        {
                            "id": "O00001",
                            "title": "Typed task",
                            "type": task_type,
                            "repo_slug": "example",
                            "source_ref": "tasks/O00001_typed.md",
                            "filename": "O00001_typed.md",
                            "max_time_minutes": 120,
                            "complexity": "small",
                        }
                    ],
                    "skipped": [],
                    "notes": "stub",
                }

                validate_manifest(manifest)

    def test_validate_manifest_rejects_unsupported_task_type(self) -> None:
        manifest = {
            "run_date": "2026-05-05",
            "journal_dir": "/tmp/journal",
            "summary": "1 task planned",
            "tasks": [
                {
                    "id": "O00001",
                    "title": "Typed task",
                    "type": "maintenance",
                    "repo_slug": "example",
                    "source_ref": "tasks/O00001_typed.md",
                    "filename": "O00001_typed.md",
                    "max_time_minutes": 120,
                    "complexity": "small",
                }
            ],
            "skipped": [],
            "notes": "stub",
        }

        with self.assertRaisesRegex(ValueError, "manifest.tasks\\[0\\].type"):
            validate_manifest(manifest)

    def test_validate_manifest_rejects_duplicate_task_ids(self) -> None:
        manifest = {
            "run_date": "2026-05-05",
            "journal_dir": "/tmp/journal",
            "summary": "2 tasks planned",
            "tasks": [
                {
                    "id": "O00001",
                    "title": "Add sample",
                    "type": "implementation",
                    "repo_slug": "example",
                    "source_ref": "tasks/O00001_add_sample.md",
                    "filename": "O00001_add_sample.md",
                    "max_time_minutes": 120,
                    "complexity": "small",
                },
                {
                    "id": "O00001",
                    "title": "Duplicate",
                    "type": "implementation",
                    "repo_slug": "example",
                    "source_ref": "tasks/O00001_duplicate.md",
                    "filename": "O00001_duplicate.md",
                    "max_time_minutes": 120,
                    "complexity": "small",
                },
            ],
            "skipped": [],
            "notes": "stub",
        }

        with self.assertRaisesRegex(ValueError, "Duplicate manifest task id"):
            validate_manifest(manifest)

    def test_validate_manifest_rejects_source_refs_outside_tasks_dir(self) -> None:
        manifest = {
            "run_date": "2026-05-05",
            "journal_dir": "/tmp/journal",
            "summary": "1 task planned",
            "tasks": [
                {
                    "id": "O00001",
                    "title": "Add sample",
                    "type": "implementation",
                    "repo_slug": "example",
                    "source_ref": "../outside.md",
                    "filename": "outside.md",
                    "max_time_minutes": 120,
                    "complexity": "small",
                }
            ],
            "skipped": [],
            "notes": "stub",
        }

        with self.assertRaisesRegex(ValueError, "source_ref"):
            validate_manifest(manifest)

    def test_validate_manifest_rejects_unknown_repo_slugs_when_allowed_set_is_provided(self) -> None:
        manifest = {
            "run_date": "2026-05-05",
            "journal_dir": "/tmp/journal",
            "summary": "1 task planned",
            "tasks": [
                {
                    "id": "O00001",
                    "title": "Add sample",
                    "type": "implementation",
                    "repo_slug": "missing",
                    "source_ref": "tasks/O00001_add_sample.md",
                    "filename": "O00001_add_sample.md",
                    "max_time_minutes": 120,
                    "complexity": "small",
                }
            ],
            "skipped": [],
            "notes": "stub",
        }

        with self.assertRaisesRegex(ValueError, "unknown repo_slug"):
            validate_manifest(manifest, allowed_repo_slugs={"example"})

    def test_validate_manifest_rejects_invalid_task_agent(self) -> None:
        with self.assertRaisesRegex(ValueError, "agent"):
            validate_manifest(
                {
                    "run_date": "2026-05-05",
                    "journal_dir": "/tmp/journal",
                    "summary": "1 task planned",
                    "tasks": [
                        {
                            "id": "O00001",
                            "title": "Add sample",
                            "type": "implementation",
                            "repo_slug": "example",
                            "source_ref": "tasks/O00001_add_sample.md",
                            "filename": "O00001_add_sample.md",
                            "agent": "bogus",
                            "max_time_minutes": 120,
                            "complexity": "small",
                        }
                    ],
                    "skipped": [],
                    "notes": "stub",
                }
            )

    def test_validate_manifest_rejects_missing_or_invalid_required_fields(self) -> None:
        with self.assertRaisesRegex(ValueError, "summary"):
            validate_manifest(
                {
                    "run_date": "2026-05-03",
                    "journal_dir": "/tmp/journal",
                    "tasks": [],
                    "skipped": [],
                    "notes": "stub",
                }
            )

    def test_build_manifest_tasks_combines_local_and_due_recurring_entries(self) -> None:
        manifest_tasks = build_manifest_tasks(
            local_entries=[
                LocalTaskEntry(
                    task_id="O00001",
                    filename="O00001_add_sample.md",
                    body="---\ntitle: Add sample\nrepo: example\n---\nBody\n",
                    agent="claude",
                )
            ],
            recurring_entries=[
                RecurringTaskEntry(
                    task_id="R00001",
                    filename="R00001_daily_cleanup.md",
                    title="Daily cleanup",
                    repo_slug="example",
                    schedule="daily",
                    task_type="research",
                    complexity="medium",
                    max_time_minutes=45,
                    retry_on_failure="next_run",
                    only_if_last_succeeded=False,
                    body="---\ntitle: Daily cleanup\nrepo: example\nschedule: daily\n---\nRecurring body\n",
                )
            ],
            default_task_budget_minutes=120,
        )

        self.assertEqual(
            manifest_tasks,
            [
                {
                    "id": "O00001",
                    "title": "Add sample",
                    "type": "implementation",
                    "repo_slug": "example",
                    "source": "local_queue",
                    "source_ref": "tasks/O00001_add_sample.md",
                    "filename": "O00001_add_sample.md",
                    "priority": 3,
                    "project_context": "local task queue",
                    "file_paths": [],
                    "quality_phases": ["implement", "verify"],
                    "completion_contract": {
                        "artifact": "committed_branch_or_pr",
                        "archive_on": "SUCCESS_WITH_ARTIFACT",
                    },
                    "agent": "claude",
                    "max_time_minutes": 120,
                    "complexity": "small",
                },
                {
                    "id": "R00001",
                    "title": "Daily cleanup",
                    "type": "research",
                    "repo_slug": "example",
                    "source": "recurring_queue",
                    "source_ref": "tasks/recurring/R00001_daily_cleanup.md",
                    "filename": "R00001_daily_cleanup.md",
                    "priority": 4,
                    "project_context": "recurring task queue",
                    "file_paths": [],
                    "quality_phases": ["implement", "verify"],
                    "completion_contract": {
                        "artifact": "committed_branch_or_pr",
                        "archive_on": "SUCCESS_WITH_ARTIFACT",
                    },
                    "max_time_minutes": 45,
                    "complexity": "medium",
                },
            ],
        )

    def test_build_manifest_tasks_preserves_supported_local_task_type(self) -> None:
        manifest_tasks = build_manifest_tasks(
            local_entries=[
                LocalTaskEntry(
                    task_id="O00001",
                    filename="O00001_research.md",
                    body="---\ntitle: Research sample\nrepo: example\ntype: research\n---\nBody\n",
                )
            ],
            recurring_entries=[],
            default_task_budget_minutes=120,
        )

        self.assertEqual(manifest_tasks[0]["type"], "research")

    def test_local_task_time_limit_survives_fallback_planning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            bootstrap_workspace(home)
            add_local_task(home=home, title="Quick task", repo_slug="example", body="work", max_time_minutes=1)
            tasks = build_manifest_tasks(
                local_entries=load_local_task_entries(home), recurring_entries=[], default_task_budget_minutes=120,
            )
            self.assertEqual(tasks[0]["max_time_minutes"], 1)

    def test_planner_cannot_extend_explicit_task_time_limits(self) -> None:
        tasks = build_manifest_tasks(
            local_entries=[LocalTaskEntry("O00001", "O00001_quick.md", "---\ntitle: Quick\nrepo: example\n---\n")],
            recurring_entries=[], default_task_budget_minutes=120,
        )
        for source_ref, planner_budget, expected in (
            ("tasks/O00001_quick.md", 120, 5), ("tasks/O00001_quick.md", 2, 2),
            ("tasks/./O00001_quick.md", 120, 5), ("tasks//O00001_quick.md", 120, 5),
        ):
            with self.subTest(source_ref=source_ref, planner_budget=planner_budget):
                response = json.dumps({
                    "run_date": "2026-12-02", "journal_dir": "/tmp/journal", "summary": "Work",
                    "tasks": [{**tasks[0], "source_ref": source_ref, "max_time_minutes": planner_budget}], "skipped": [], "notes": "",
                })
                selection = choose_planner_response_with_metadata(
                    planner_output=response, fallback_manifest_response="unused",
                    task_time_limits={"tasks/O00001_quick.md": 5},
                )
                self.assertTrue(selection.used_runner_output)
                self.assertEqual(json.loads(selection.response_text)["tasks"][0]["max_time_minutes"], expected)

    def test_build_manifest_tasks_rejects_unsupported_local_task_type(self) -> None:
        with self.assertRaisesRegex(ValueError, "type"):
            build_manifest_tasks(
                local_entries=[
                    LocalTaskEntry(
                        task_id="O00001",
                        filename="O00001_bad.md",
                        body="---\ntitle: Bad sample\nrepo: example\ntype: maintenance\n---\nBody\n",
                    )
                ],
                recurring_entries=[],
                default_task_budget_minutes=120,
            )

        with self.assertRaisesRegex(ValueError, "max_time_minutes"):
            validate_manifest(
                {
                    "run_date": "2026-05-05",
                    "journal_dir": "/tmp/journal",
                    "summary": "1 task planned",
                    "tasks": [
                        {
                            "id": "O00001",
                            "title": "Add sample",
                            "type": "implementation",
                            "repo_slug": "example",
                            "source_ref": "tasks/O00001_add_sample.md",
                            "filename": "O00001_add_sample.md",
                            "max_time_minutes": "120",
                            "complexity": "small",
                        }
                    ],
                    "skipped": [],
                    "notes": "stub",
                }
            )

        with self.assertRaisesRegex(ValueError, "tasks"):
            validate_manifest(
                {
                    "run_date": "2026-05-03",
                    "journal_dir": "/tmp/journal",
                    "summary": "0 tasks",
                    "tasks": {},
                    "skipped": [],
                    "notes": "stub",
                }
            )
