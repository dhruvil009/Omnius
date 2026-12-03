from concurrent.futures import ThreadPoolExecutor
import multiprocessing
import os
import signal
import tempfile
import textwrap
from threading import Event
import unittest
from pathlib import Path
from unittest.mock import patch

from omnius.tasks import (
    RecurringTaskEntry,
    add_local_task,
    archive_local_task_success,
    complete_local_task,
    list_active_task_entries,
    list_completed_task_entries,
    list_pending_task_entries,
    list_recurring_command_entries,
    load_local_task_entries,
    load_recurring_task_entries,
    move_local_task_to_pending_approval,
    render_local_tasks_section,
    show_task_entry,
)
from omnius.workspace import bootstrap_workspace


def _run_concurrent_task_updates(home: Path, start, results, operations: list[tuple[str, str]]) -> None:
    try:
        start.wait(timeout=10)
        for operation, value in operations:
            if operation == "add":
                add_local_task(home=home, title=value, repo_slug="example", body=value)
            else:
                complete_local_task(home=home, task_id=value, run_date="2026-12-02")
        results.put(None)
    except Exception as exc:
        results.put(f"{type(exc).__name__}: {exc}")


class TaskParsingTests(unittest.TestCase):
    def test_local_task_loader_rejects_invalid_time_limits(self) -> None:
        for budget in ("0", "-1", "1.5", "invalid"):
            with self.subTest(budget=budget), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                bootstrap_workspace(home)
                task = add_local_task(home=home, title="Quick task", repo_slug="example", body="work", max_time_minutes=1)
                task.path.write_text(task.path.read_text().replace("max_time_minutes: 1", f"max_time_minutes: {budget}"))
                with self.assertRaisesRegex(ValueError, "max_time_minutes"):
                    load_local_task_entries(home)

    def test_task_index_loaders_reject_filenames_outside_the_task_directory(self) -> None:
        for path_kind in ("relative", "absolute"):
            for loader in (load_local_task_entries, list_active_task_entries, list_completed_task_entries):
                with self.subTest(path_kind=path_kind, loader=loader.__name__):
                    with tempfile.TemporaryDirectory() as tmp:
                        home = Path(tmp) / ".omnius"
                        bootstrap_workspace(home)
                        external = Path(tmp) / "O00001_external.md"
                        external.write_text("External document")
                        (home / external.name).write_text("Workspace document")
                        filename = "../../O00001_external.md" if path_kind == "relative" else str(external)
                        (home / "tasks.md").write_text(
                            f"## Active\n- O00001: Example [file: {filename}]\n\n"
                            f"## Completed\n- O00001: Example [file: {filename}]\n"
                        )

                        with self.assertRaisesRegex(ValueError, "filename"):
                            loader(home)

    def test_completing_a_traversal_filename_preserves_the_external_document(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            external = Path(tmp) / "O00001_external.md"
            external.write_text("External document")
            (home / "tasks.md").write_text(
                "## Active\n- O00001: External [file: ../../O00001_external.md]\n\n## Completed\n"
            )
            original_index = (home / "tasks.md").read_text()

            with self.assertRaisesRegex(ValueError, "filename"):
                complete_local_task(home=home, task_id="O00001")

            self.assertEqual(external.read_text(), "External document")
            self.assertEqual((home / "tasks.md").read_text(), original_index)

    def test_moving_a_traversal_filename_preserves_the_external_document(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            external = Path(tmp) / "O00001_external.md"
            external.write_text("External document")
            (home / "tasks.md").write_text(
                "## Active\n- O00001: External [file: ../../O00001_external.md]\n\n## Completed\n"
            )

            with self.assertRaisesRegex(ValueError, "filename"):
                move_local_task_to_pending_approval(home=home, task_id="O00001", filename="../../O00001_external.md")

            self.assertEqual(external.read_text(), "External document")

    def test_task_index_rejects_symlinks_to_external_documents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            external = Path(tmp) / "external.md"
            external.write_text("External document")
            (home / "tasks" / "O00001_external.md").symlink_to(external)
            (home / "tasks.md").write_text(
                "## Active\n- O00001: External [file: O00001_external.md]\n\n## Completed\n"
            )

            with self.assertRaisesRegex(ValueError, "filename"):
                load_local_task_entries(home)

    def test_load_local_task_entries_reads_only_active_index_entries_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            (home / "tasks.md").write_text(
                textwrap.dedent(
                    """
                    ## Format
                    - <ID>: <Title> [file: <filename>.md]

                    ## Active
                    - O00001: Add sample [file: O00001_add_sample.md]
                    - O00002: Fix parser [file: O00002_fix_parser.md]

                    ## Completed
                    - O99999: Done already [file: O99999_done.md]
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )
            (home / "tasks" / "O00001_add_sample.md").write_text(
                textwrap.dedent(
                    """
                    ---
                    title: Add sample
                    repo: example
                    ---
                    Body 1
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )
            (home / "tasks" / "O00002_fix_parser.md").write_text(
                textwrap.dedent(
                    """
                    ---
                    title: Fix parser
                    repo: example
                    ---
                    Body 2
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )
            (home / "tasks" / "O99999_done.md").write_text("completed\n", encoding="utf-8")

            entries = load_local_task_entries(home)

        self.assertEqual([entry.task_id for entry in entries], ["O00001", "O00002"])
        self.assertEqual(entries[0].filename, "O00001_add_sample.md")
        self.assertIn("Body 1", entries[0].body)
        self.assertIn("Body 2", entries[1].body)
        self.assertIsNone(entries[0].agent)
        self.assertIsNone(entries[1].agent)

    def test_load_local_task_entries_parses_optional_agent_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            (home / "tasks.md").write_text(
                "## Format\n"
                "- <ID>: <Title> [file: <filename>.md]\n\n"
                "## Active\n"
                "- O00001: Add sample [file: O00001_add_sample.md]\n\n"
                "## Completed\n",
                encoding="utf-8",
            )
            (home / "tasks" / "O00001_add_sample.md").write_text(
                textwrap.dedent(
                    """
                    ---
                    title: Add sample
                    repo: example
                    agent: claude
                    ---
                    Body 1
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )

            [entry] = load_local_task_entries(home)

        self.assertEqual(entry.agent, "claude")

    def test_load_local_task_entries_rejects_invalid_agent_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            (home / "tasks.md").write_text(
                "## Format\n"
                "- <ID>: <Title> [file: <filename>.md]\n\n"
                "## Active\n"
                "- O00001: Add sample [file: O00001_add_sample.md]\n\n"
                "## Completed\n",
                encoding="utf-8",
            )
            (home / "tasks" / "O00001_add_sample.md").write_text(
                textwrap.dedent(
                    """
                    ---
                    title: Add sample
                    repo: example
                    agent: bogus
                    ---
                    Body 1
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "agent"):
                load_local_task_entries(home)

    def test_render_local_tasks_section_formats_loaded_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            (home / "tasks.md").write_text(
                "## Format\n"
                "- <ID>: <Title> [file: <filename>.md]\n\n"
                "## Active\n"
                "- O00001: Add sample [file: O00001_add_sample.md]\n\n"
                "## Completed\n",
                encoding="utf-8",
            )
            (home / "tasks" / "O00001_add_sample.md").write_text(
                "Task body\n",
                encoding="utf-8",
            )

            rendered = render_local_tasks_section(load_local_task_entries(home))

        self.assertEqual(
            rendered,
            "--- Task ID: O00001 | File: O00001_add_sample.md ---\nTask body\n",
        )

    def test_render_local_tasks_section_returns_none_when_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)

            rendered = render_local_tasks_section(load_local_task_entries(home))

        self.assertEqual(rendered, "<none>")

    def test_load_local_task_entries_rejects_malformed_non_empty_active_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            (home / "tasks.md").write_text(
                "## Format\n"
                "- <ID>: <Title> [file: <filename>.md]\n\n"
                "## Active\n"
                "not a task entry\n\n"
                "## Completed\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "Malformed task entry"):
                load_local_task_entries(home)

    def test_archive_local_task_success_moves_file_and_updates_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            (home / "tasks.md").write_text(
                "## Format\n"
                "- <ID>: <Title> [file: <filename>.md]\n\n"
                "## Active\n"
                "- O00001: Add sample [file: O00001_add_sample.md]\n\n"
                "## Completed\n",
                encoding="utf-8",
            )
            (home / "tasks" / "O00001_add_sample.md").write_text("Task body\n", encoding="utf-8")

            archive_local_task_success(
                home=home,
                task_id="O00001",
                filename="O00001_add_sample.md",
                run_date="2026-05-05",
            )

            updated_index = (home / "tasks.md").read_text(encoding="utf-8")
            original_task_exists = (home / "tasks" / "O00001_add_sample.md").exists()
            archived_task_exists = (home / "tasks" / "completed" / "O00001_add_sample.md").exists()

        self.assertFalse(original_task_exists)
        self.assertTrue(archived_task_exists)
        self.assertNotIn("- O00001: Add sample [file: O00001_add_sample.md]", updated_index)
        self.assertIn("- 2026-05-05: O00001: Add sample [file: O00001_add_sample.md]", updated_index)


class RecurringTaskParsingTests(unittest.TestCase):
    def test_load_recurring_task_entries_reads_recurring_markdown_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            (home / "tasks" / "recurring" / "R00001_review_backlog.md").write_text(
                textwrap.dedent(
                    """
                    ---
                    title: Review backlog
                    repo: example
                    schedule: weekly:wed
                    type: research
                    complexity: medium
                    max_time_minutes: 45
                    retry_on_failure: immediate
                    only_if_last_succeeded: true
                    ---
                    Check stale issues and triage them.
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )
            (home / "tasks" / "recurring" / "notes.md").write_text("ignore me\n", encoding="utf-8")

            entries = load_recurring_task_entries(home)

        self.assertEqual(
            entries,
            [
                RecurringTaskEntry(
                    task_id="R00001",
                    filename="R00001_review_backlog.md",
                    title="Review backlog",
                    repo_slug="example",
                    schedule="weekly:wed",
                    task_type="research",
                    complexity="medium",
                    max_time_minutes=45,
                    retry_on_failure="immediate",
                    only_if_last_succeeded=True,
                    body=textwrap.dedent(
                        """
                        ---
                        title: Review backlog
                        repo: example
                        schedule: weekly:wed
                        type: research
                        complexity: medium
                        max_time_minutes: 45
                        retry_on_failure: immediate
                        only_if_last_succeeded: true
                        ---
                        Check stale issues and triage them.
                        """
                    ).strip()
                    + "\n",
                )
            ],
        )

    def test_load_recurring_task_entries_applies_defaults_for_optional_frontmatter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            (home / "tasks" / "recurring" / "R00002_cleanup.md").write_text(
                textwrap.dedent(
                    """
                    ---
                    title: Cleanup
                    repo: example
                    schedule: daily:weekdays
                    ---
                    Light cleanup.
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )

            [entry] = load_recurring_task_entries(home)

        self.assertEqual(entry.task_id, "R00002")
        self.assertEqual(entry.task_type, "implementation")
        self.assertEqual(entry.complexity, "small")
        self.assertIsNone(entry.max_time_minutes)
        self.assertEqual(entry.retry_on_failure, "next_run")
        self.assertFalse(entry.only_if_last_succeeded)

    def test_load_recurring_task_entries_requires_schedule_frontmatter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            (home / "tasks" / "recurring" / "R00003_missing_schedule.md").write_text(
                textwrap.dedent(
                    """
                    ---
                    title: Missing schedule
                    repo: example
                    ---
                    Broken task.
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "schedule"):
                load_recurring_task_entries(home)

    def test_load_recurring_task_entries_rejects_unknown_retry_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            (home / "tasks" / "recurring" / "R00004_invalid_retry.md").write_text(
                textwrap.dedent(
                    """
                    ---
                    title: Invalid retry
                    repo: example
                    schedule: daily
                    retry_on_failure: true
                    ---
                    Broken task.
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "retry_on_failure"):
                load_recurring_task_entries(home)

    def test_load_recurring_task_entries_rejects_non_spec_schedule_forms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            (home / "tasks" / "recurring" / "R00005_invalid_schedule.md").write_text(
                textwrap.dedent(
                    """
                    ---
                    title: Invalid schedule
                    repo: example
                    schedule: weekdays
                    ---
                    Broken task.
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "schedule"):
                load_recurring_task_entries(home)

    def test_load_recurring_task_entries_rejects_non_positive_max_time_minutes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            (home / "tasks" / "recurring" / "R00006_invalid_budget.md").write_text(
                textwrap.dedent(
                    """
                    ---
                    title: Invalid budget
                    repo: example
                    schedule: daily
                    max_time_minutes: 0
                    ---
                    Broken task.
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, r"Task R00006.*max_time_minutes"):
                load_recurring_task_entries(home)

    def test_load_recurring_task_entries_rejects_malformed_max_time_minutes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            (home / "tasks" / "recurring" / "R00007_invalid_budget.md").write_text(
                textwrap.dedent(
                    """
                    ---
                    title: Invalid budget
                    repo: example
                    schedule: daily
                    max_time_minutes: forty-five
                    ---
                    Broken task.
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, r"Task R00007.*max_time_minutes"):
                load_recurring_task_entries(home)


class TaskCommandHelperTests(unittest.TestCase):
    def test_task_readers_wait_for_a_relocation_to_finish(self) -> None:
        readers = (
            ("local", load_local_task_entries, []),
            ("active", list_active_task_entries, []),
            ("completed", list_completed_task_entries, ["O00001"]),
            ("show", lambda home: [show_task_entry(home, "O00001")], ["O00001"]),
        )
        for name, reader, expected_ids in readers:
            with self.subTest(reader=name):
                with tempfile.TemporaryDirectory() as tmp:
                    home = Path(tmp) / ".omnius"
                    bootstrap_workspace(home)
                    entry = add_local_task(home=home, title="Current task", repo_slug="example", body="Body")
                    source_removed = Event()
                    release_writer = Event()
                    reader_started = Event()
                    original_unlink = Path.unlink

                    def pause_after_removing_source(path, *args, **kwargs):
                        result = original_unlink(path, *args, **kwargs)
                        if path == entry.path:
                            source_removed.set()
                            if not release_writer.wait(5):
                                raise TimeoutError("Writer was not released")
                        return result

                    def read_snapshot():
                        reader_started.set()
                        return reader(home)

                    with patch.object(Path, "unlink", pause_after_removing_source):
                        with ThreadPoolExecutor(max_workers=2) as executor:
                            writer = executor.submit(complete_local_task, home=home, task_id=entry.task_id)
                            try:
                                self.assertTrue(source_removed.wait(5))
                                reading = executor.submit(read_snapshot)
                                self.assertTrue(reader_started.wait(5))
                                with self.assertRaises(TimeoutError):
                                    reading.result(timeout=0.1)
                            finally:
                                release_writer.set()
                            writer.result(timeout=5)
                            snapshot = reading.result(timeout=5)

                    self.assertEqual([item.task_id for item in snapshot], expected_ids)

    def test_signal_after_index_publication_preserves_the_committed_task(self) -> None:
        for interrupted_signal in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(interrupted_signal=interrupted_signal):
                with tempfile.TemporaryDirectory() as tmp:
                    home = Path(tmp) / ".omnius"
                    bootstrap_workspace(home)
                    original_replace = os.replace
                    previous_handler = signal.getsignal(interrupted_signal)
                    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})

                    def interrupt(_signum, _frame):
                        raise InterruptedError("Interrupted after index publication")

                    def publish_then_interrupt(source, destination):
                        original_replace(source, destination)
                        os.kill(os.getpid(), interrupted_signal)

                    try:
                        signal.signal(interrupted_signal, interrupt)
                        with patch("omnius.tasks.os.replace", publish_then_interrupt):
                            with self.assertRaisesRegex(InterruptedError, "Interrupted after index publication"):
                                add_local_task(home=home, title="New task", repo_slug="example", body="Body")
                        self.assertEqual(
                            signal.pthread_sigmask(signal.SIG_BLOCK, set()), previous_mask | {signal.SIGUSR1}
                        )
                    finally:
                        signal.signal(interrupted_signal, previous_handler)
                        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)

                    self.assertTrue((home / "tasks" / "O00001_new_task.md").exists())
                    self.assertEqual([entry.task_id for entry in list_active_task_entries(home)], ["O00001"])

    def test_concurrent_add_and_complete_preserve_every_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            old_tasks = [
                add_local_task(home=home, title=f"Old task {number}", repo_slug="example", body="Old body")
                for number in range(8)
            ]
            operations = [
                [("add", f"New task A{number}") for number in range(8)],
                [("add", f"New task B{number}") for number in range(8)],
                [("complete", entry.task_id) for entry in old_tasks[:4]],
                [("complete", entry.task_id) for entry in old_tasks[4:]],
            ]
            context = multiprocessing.get_context("spawn")
            start = context.Barrier(len(operations))
            results = context.Queue()
            processes = [
                context.Process(target=_run_concurrent_task_updates, args=(home, start, results, updates))
                for updates in operations
            ]
            try:
                for process in processes:
                    process.start()
                for process in processes:
                    process.join(timeout=20)
                self.assertTrue(all(not process.is_alive() for process in processes), "Task commands did not finish")
                self.assertEqual([process.exitcode for process in processes], [0, 0, 0, 0])
                self.assertEqual([results.get(timeout=5) for _ in processes], [None, None, None, None])
            finally:
                for process in processes:
                    if process.is_alive():
                        process.terminate()
                        process.join(timeout=5)
                results.close()
                results.join_thread()

            active = list_active_task_entries(home)
            completed = list_completed_task_entries(home)
            expected_titles = {f"New task {prefix}{number}" for prefix in ("A", "B") for number in range(8)}
            self.assertEqual({entry.title for entry in active}, expected_titles)
            self.assertEqual(len({entry.task_id for entry in active}), 16)
            self.assertEqual({entry.task_id for entry in completed}, {entry.task_id for entry in old_tasks})
            self.assertEqual(len(list((home / "tasks").glob("O*.md"))), 16)
            self.assertEqual(len(list((home / "tasks" / "completed").glob("O*.md"))), 8)

    def test_add_local_task_rolls_back_when_the_index_is_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            (home / "tasks.md").write_text("Invalid index")

            with self.assertRaises(ValueError):
                add_local_task(home=home, title="New task", repo_slug="example", body="Body")

            self.assertEqual(list((home / "tasks").glob("O*.md")), [])
            self.assertEqual((home / "tasks.md").read_text(), "Invalid index")

    def test_task_mutations_roll_back_when_the_index_cannot_be_published(self) -> None:
        for operation in ("add", "complete", "pending"):
            with self.subTest(operation=operation):
                with tempfile.TemporaryDirectory() as tmp:
                    home = Path(tmp) / ".omnius"
                    bootstrap_workspace(home)
                    entry = add_local_task(home=home, title="Current task", repo_slug="example", body="Current body")
                    original_index = (home / "tasks.md").read_bytes()
                    original_body = entry.path.read_bytes()

                    with patch("omnius.tasks.os.replace", side_effect=OSError("Index publication failed")):
                        with self.assertRaisesRegex(OSError, "Index publication failed"):
                            if operation == "add":
                                add_local_task(home=home, title="New task", repo_slug="example", body="New body")
                            elif operation == "complete":
                                complete_local_task(home=home, task_id=entry.task_id)
                            else:
                                move_local_task_to_pending_approval(home=home, task_id=entry.task_id, filename=entry.filename)

                    self.assertEqual((home / "tasks.md").read_bytes(), original_index)
                    self.assertEqual(entry.path.read_bytes(), original_body)
                    self.assertEqual(list((home / "tasks").glob("O*.md")), [entry.path])
                    self.assertEqual(list((home / "tasks" / "completed").iterdir()), [])
                    self.assertEqual(list((home / "tasks" / "pending_approval").iterdir()), [])

    def test_task_relocation_does_not_overwrite_an_existing_destination(self) -> None:
        for subdirectory in ("completed", "pending_approval"):
            with self.subTest(subdirectory=subdirectory):
                with tempfile.TemporaryDirectory() as tmp:
                    home = Path(tmp) / ".omnius"
                    bootstrap_workspace(home)
                    entry = add_local_task(home=home, title="Current task", repo_slug="example", body="Current body")
                    original_body = entry.path.read_text()
                    original_index = (home / "tasks.md").read_text()
                    destination = home / "tasks" / subdirectory / entry.filename
                    destination.write_text("Previously saved task")

                    with self.assertRaises(FileExistsError):
                        if subdirectory == "completed":
                            complete_local_task(home=home, task_id=entry.task_id)
                        else:
                            move_local_task_to_pending_approval(home=home, task_id=entry.task_id, filename=entry.filename)

                    self.assertEqual(destination.read_text(), "Previously saved task")
                    self.assertEqual(entry.path.read_text(), original_body)
                    self.assertEqual((home / "tasks.md").read_text(), original_index)

    def test_task_titles_with_section_names_survive_add_list_and_complete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            first = add_local_task(
                home=home,
                title="Fix ## Completed and ## Active headings",
                repo_slug="example",
                body="First task",
            )
            second = add_local_task(home=home, title="Follow up", repo_slug="example", body="Second task")

            self.assertEqual([entry.task_id for entry in list_active_task_entries(home)], [first.task_id, second.task_id])
            complete_local_task(home=home, task_id=first.task_id, run_date="2026-12-02")

            self.assertEqual([entry.task_id for entry in list_active_task_entries(home)], [second.task_id])
            completed = list_completed_task_entries(home)
            self.assertEqual([entry.title for entry in completed], ["Fix ## Completed and ## Active headings"])
            self.assertEqual(completed[0].metadata["completed_on"], "2026-12-02")

    def test_add_local_task_allocates_next_id_and_writes_frontmatter_and_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            (home / "tasks.md").write_text(
                "## Format\n"
                "- <ID>: <Title> [file: <filename>.md]\n\n"
                "## Active\n"
                "- O00002: Existing task [file: O00002_existing_task.md]\n\n"
                "## Completed\n"
                "- 2026-05-30: O00005: Done task [file: O00005_done_task.md]\n",
                encoding="utf-8",
            )
            (home / "tasks" / "O00002_existing_task.md").write_text(
                "---\ntitle: Existing task\nrepo: omnius\n---\nExisting body\n",
                encoding="utf-8",
            )

            entry = add_local_task(
                home=home,
                title="Resolve CLI gap",
                repo_slug="omnius",
                body="Implement task commands.",
                agent="codex",
                task_type="research",
                max_time_minutes=45,
            )

            task_text = (home / "tasks" / "O00006_resolve_cli_gap.md").read_text(encoding="utf-8")
            index_text = (home / "tasks.md").read_text(encoding="utf-8")

        self.assertEqual(entry.task_id, "O00006")
        self.assertEqual(entry.title, "Resolve CLI gap")
        self.assertEqual(entry.status, "active")
        self.assertEqual(
            task_text,
            "---\n"
            "title: Resolve CLI gap\n"
            "repo: omnius\n"
            "agent: codex\n"
            "type: research\n"
            "max_time_minutes: 45\n"
            "---\n"
            "Implement task commands.\n",
        )
        self.assertIn("- O00006: Resolve CLI gap [file: O00006_resolve_cli_gap.md]", index_text)

    def test_add_local_task_rejects_control_characters_in_title_and_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)

            invalid_cases = (
                {"title": "Bad\nTitle", "repo_slug": "omnius"},
                {"title": "Bad\tTitle", "repo_slug": "omnius"},
                {"title": "Valid title", "repo_slug": "omnius\nrepo"},
                {"title": "Valid title", "repo_slug": "omnius\x1frepo"},
                {"title": "Bad\u0085Title", "repo_slug": "omnius"},
                {"title": "Bad\u2028Title", "repo_slug": "omnius"},
                {"title": "Bad\u2029Title", "repo_slug": "omnius"},
                {"title": "Valid title", "repo_slug": "omnius\u2028repo"},
            )

            for invalid_case in invalid_cases:
                with self.subTest(invalid_case=invalid_case):
                    with self.assertRaisesRegex(ValueError, "control characters"):
                        add_local_task(
                            home=home,
                            title=invalid_case["title"],
                            repo_slug=invalid_case["repo_slug"],
                            body="Body",
                        )

            index_text = (home / "tasks.md").read_text(encoding="utf-8")
            task_files = sorted(path.name for path in (home / "tasks").glob("O*.md"))

        self.assertEqual(task_files, [])
        self.assertEqual(index_text, "## Format\n- <ID>: <Title> [file: <filename>.md]\n\n## Active\n\n## Completed\n")

    def test_complete_local_task_archives_active_task_by_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            (home / "tasks.md").write_text(
                "## Format\n"
                "- <ID>: <Title> [file: <filename>.md]\n\n"
                "## Active\n"
                "- O00001: Add sample [file: O00001_add_sample.md]\n\n"
                "## Completed\n",
                encoding="utf-8",
            )
            (home / "tasks" / "O00001_add_sample.md").write_text(
                "---\ntitle: Add sample\nrepo: example\n---\nTask body\n",
                encoding="utf-8",
            )

            entry = complete_local_task(home=home, task_id="O00001", run_date="2026-05-31")
            index_text = (home / "tasks.md").read_text(encoding="utf-8")
            original_task_exists = (home / "tasks" / "O00001_add_sample.md").exists()
            archived_task_exists = (home / "tasks" / "completed" / "O00001_add_sample.md").exists()

        self.assertEqual(entry.status, "completed")
        self.assertEqual(entry.metadata["completed_on"], "2026-05-31")
        self.assertFalse(original_task_exists)
        self.assertTrue(archived_task_exists)
        self.assertIn("- 2026-05-31: O00001: Add sample [file: O00001_add_sample.md]", index_text)

    def test_complete_local_task_returns_completed_entry_when_recurring_task_is_malformed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            (home / "tasks.md").write_text(
                "## Format\n"
                "- <ID>: <Title> [file: <filename>.md]\n\n"
                "## Active\n"
                "- O00001: Add sample [file: O00001_add_sample.md]\n\n"
                "## Completed\n",
                encoding="utf-8",
            )
            (home / "tasks" / "O00001_add_sample.md").write_text(
                "---\ntitle: Add sample\nrepo: example\n---\nTask body\n",
                encoding="utf-8",
            )
            (home / "tasks" / "recurring" / "R00001_broken.md").write_text(
                "---\ntitle: Broken recurring\nrepo: example\n---\nBroken body\n",
                encoding="utf-8",
            )

            entry = complete_local_task(home=home, task_id="O00001", run_date="2026-05-31")
            archived_task_exists = (home / "tasks" / "completed" / "O00001_add_sample.md").exists()

        self.assertEqual(entry.status, "completed")
        self.assertEqual(entry.task_id, "O00001")
        self.assertTrue(archived_task_exists)

    def test_show_and_status_specific_list_helpers_cover_task_locations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".omnius"
            bootstrap_workspace(home)
            (home / "tasks.md").write_text(
                "## Format\n"
                "- <ID>: <Title> [file: <filename>.md]\n\n"
                "## Active\n"
                "- O00001: Active task [file: O00001_active_task.md]\n\n"
                "## Completed\n"
                "- 2026-05-30: O00003: Completed task [file: O00003_completed_task.md]\n",
                encoding="utf-8",
            )
            (home / "tasks" / "O00001_active_task.md").write_text(
                "---\ntitle: Active task\nrepo: omnius\n---\nActive body\n",
                encoding="utf-8",
            )
            (home / "tasks" / "pending_approval" / "O00002_pending_task.md").write_text(
                "---\ntitle: Pending task\nrepo: omnius\n---\nPending body\n",
                encoding="utf-8",
            )
            (home / "tasks" / "completed" / "O00003_completed_task.md").write_text(
                "---\ntitle: Completed task\nrepo: omnius\n---\nCompleted body\n",
                encoding="utf-8",
            )
            (home / "tasks" / "recurring" / "R00001_recurring_task.md").write_text(
                "---\n"
                "title: Recurring task\n"
                "repo: omnius\n"
                "schedule: daily\n"
                "type: design\n"
                "---\n"
                "Recurring body\n",
                encoding="utf-8",
            )

            pending_entries = list_pending_task_entries(home)
            recurring_entries = list_recurring_command_entries(home)
            completed_entries = list_completed_task_entries(home)
            active = show_task_entry(home, "O00001")
            pending = show_task_entry(home, "O00002")
            recurring = show_task_entry(home, "R00001")
            completed = show_task_entry(home, "O00003")

        self.assertEqual([entry.task_id for entry in pending_entries], ["O00002"])
        self.assertEqual([entry.task_id for entry in recurring_entries], ["R00001"])
        self.assertEqual([entry.task_id for entry in completed_entries], ["O00003"])
        self.assertEqual(active.status, "active")
        self.assertEqual(pending.status, "pending")
        self.assertEqual(recurring.status, "recurring")
        self.assertEqual(completed.status, "completed")
        self.assertEqual(completed.metadata["completed_on"], "2026-05-30")
