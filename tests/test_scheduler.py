import json
import plistlib
import subprocess
import sys
import tempfile
import unittest
import venv
from pathlib import Path
from unittest.mock import patch

from omnius.scheduler import (
    build_omnius_run_command,
    build_scheduler_environment,
    install_launchd_schedule,
    inspect_launchd_schedule,
    install_cron_schedule,
    render_cron_block,
    render_launchd_plist,
    replace_managed_cron_block,
    translate_cron_to_launchd,
    uninstall_launchd_schedule,
)


def _cron_command_and_input(command: str) -> tuple[str, str]:
    # crontab(5) parses percent signs before invoking the shell. Preserve
    # backslashes except the one escaping %, as Cronie's do_command.c does:
    # https://github.com/cronie-crond/cronie/blob/master/src/do_command.c
    shell_command: list[str] = []
    escaped = False
    for index, character in enumerate(command):
        if escaped:
            if character == "%":
                shell_command.pop()
            shell_command.append(character)
            escaped = False
        elif character == "%":
            return "".join(shell_command), command[index + 1:]
        else:
            shell_command.append(character)
            escaped = character == "\\"
    return "".join(shell_command), ""


class CronSchedulerTests(unittest.TestCase):
    def test_cron_execution_preserves_percent_backslashes_spaces_and_quotes(self) -> None:
        for special in ("plain space's", "50%", r"one\%", r"two\\%", r"three\\\%", r"%\%"):
            with self.subTest(special=special):
                with tempfile.TemporaryDirectory() as tmp:
                    home = Path(tmp) / special
                    (home / "logs").mkdir(parents=True)
                    executable = Path(tmp) / ("python-" + special)
                    executable.symlink_to(sys.executable)
                    path_env = f"{Path(tmp) / ('bin-' + special)}:/usr/bin:/bin"
                    arguments = ["", special, "%", r"\%", r"\\%", "$HOME; $(false)"]
                    code = (
                        "import json, os, sys; "
                        "print(json.dumps({'argv': sys.argv[1:], 'home': os.environ['OMNIUS_HOME'], "
                        "'path': os.environ['PATH'], 'timezone': os.environ['TZ']}))"
                    )
                    block = render_cron_block(
                        "0 21 * * *",
                        [str(executable), "-c", code, *arguments],
                        workspace_home=home,
                        timezone="UTC",
                        path_env=path_env,
                    )
                    cron_command = block.splitlines()[1].split(maxsplit=5)[5]
                    shell_command, stdin = _cron_command_and_input(cron_command)
                    self.assertEqual(stdin, "", "Cron treated part of the command as stdin")

                    result = subprocess.run(
                        ["/bin/sh", "-c", shell_command],
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )

                    self.assertEqual(result.returncode, 0, result.stderr)
                    output = json.loads((home / "logs" / "omnius-cron.log").read_text(encoding="utf-8"))
                    self.assertEqual(output, {"argv": arguments, "home": str(home), "path": path_env, "timezone": "UTC"})

    def test_cron_rejects_line_breaks_and_nul_in_commands_and_environment(self) -> None:
        for character in ("\n", "\r", "\x00"):
            for field in ("command", "workspace_home", "path_env", "timezone"):
                with self.subTest(character=character, field=field):
                    values = {
                        "command": ["omnius", "run"],
                        "workspace_home": Path("/tmp/workspace"),
                        "path_env": "/usr/bin:/bin",
                        "timezone": "UTC",
                    }
                    invalid = "value" + character + "* * * * * injected-command"
                    if field == "command":
                        values[field] = [invalid, "run"]
                    elif field == "workspace_home":
                        values[field] = Path(invalid)
                    else:
                        values[field] = invalid
                    with self.assertRaises(ValueError):
                        render_cron_block("0 21 * * *", **values)

    def test_scheduler_preserves_virtualenv_interpreter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            environment = Path(tmp) / "venv"
            venv.EnvBuilder(with_pip=False, symlinks=True).create(environment)
            command = build_omnius_run_command(str(environment / "bin" / "python"))
            result = subprocess.run(
                [command[0], "-c", "import sys; print(sys.prefix)"],
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(Path(result.stdout.strip()), environment)

    def test_install_preserves_crontab_when_read_fails(self) -> None:
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 1, "", "crontab: permission denied")

        with patch("omnius.scheduler.subprocess.run", side_effect=run):
            with self.assertRaisesRegex(RuntimeError, "permission denied"):
                install_cron_schedule(schedule="0 21 * * *", command=["omnius", "run"])
        self.assertEqual(calls, [["crontab", "-l"]])

    def test_install_rejects_broken_managed_block_before_writing(self) -> None:
        for existing in (
            "# BEGIN OMNIUS\n0 0 * * * unrelated-job\n",
            "# END OMNIUS\n0 0 * * * unrelated-job\n",
            "# BEGIN OMNIUS\n# BEGIN OMNIUS\n# END OMNIUS\n",
        ):
            with self.subTest(existing=existing), self.assertRaisesRegex(ValueError, "OMNIUS"):
                replace_managed_cron_block(existing, "0 21 * * *", ["omnius", "run"])

    def test_cron_rejects_malformed_fields_and_embedded_newlines(self) -> None:
        for schedule in ("60 21 * * *", "0 24 * * *", "0 21 0 * *", "0 21 * 13 *",
                         "0 21 * * 8", "0 21 * * 4-1", "*/0 * * * *",
                         "0, * * * *", "0 21\n* * *", "0 21 * * nope"):
            with self.subTest(schedule=schedule), self.assertRaises(ValueError):
                render_cron_block(schedule, ["python3", "-m", "omnius", "run"])

    def test_cron_accepts_standard_lists_steps_ranges_and_names(self) -> None:
        for schedule in ("*/15 9-17 * JAN,MAR MON-FRI", "0,30 0-23/2 1-31 1-12 0,7"):
            with self.subTest(schedule=schedule):
                self.assertIn(schedule, render_cron_block(schedule, ["omnius", "run"]))

    def test_build_scheduler_environment_includes_workspace_timezone_scheduled_marker_and_path(self) -> None:
        env = build_scheduler_environment(
            workspace_home=Path("/tmp/.omnius"),
            timezone="America/Los_Angeles",
            path_env="/usr/local/bin:/usr/bin:/bin",
        )

        self.assertEqual(
            env,
            {
                "OMNIUS_HOME": "/tmp/.omnius",
                "OMNIUS_SCHEDULED": "1",
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "TZ": "America/Los_Angeles",
            },
        )

    def test_render_cron_block_uses_python_module_command(self) -> None:
        block = render_cron_block("0 21 * * 0-4", build_omnius_run_command("/tmp/python3"))
        self.assertIn("# BEGIN OMNIUS", block)
        self.assertIn("/tmp/python3 -m omnius run", block)
        self.assertIn("0 21 * * 0-4", block)

    def test_render_cron_block_injects_scheduler_environment_for_command(self) -> None:
        block = render_cron_block(
            "0 21 * * 0-4",
            build_omnius_run_command("/tmp/python3"),
            workspace_home=Path("/tmp/.omnius"),
            timezone="America/Los_Angeles",
            path_env="/usr/local/bin:/usr/bin:/bin",
        )

        self.assertIn("cd /tmp/.omnius && env ", block)
        self.assertIn("OMNIUS_HOME=/tmp/.omnius", block)
        self.assertIn("OMNIUS_SCHEDULED=1", block)
        self.assertIn("TZ=America/Los_Angeles", block)
        self.assertIn("PATH=/usr/local/bin:/usr/bin:/bin", block)
        self.assertIn(">> /tmp/.omnius/logs/omnius-cron.log 2>&1", block)

    def test_replace_managed_cron_block_preserves_unmanaged_lines(self) -> None:
        updated = replace_managed_cron_block(
            "# existing\nMAILTO=user@example.com\n",
            "0 21 * * 0-4",
            build_omnius_run_command("/tmp/python3"),
        )
        self.assertIn("MAILTO=user@example.com", updated)
        self.assertEqual(updated.count("# BEGIN OMNIUS"), 1)
        self.assertEqual(updated.count("# END OMNIUS"), 1)


class LaunchdSchedulerTests(unittest.TestCase):
    def test_launchd_accepts_sunday_alias_without_duplicate_intervals(self) -> None:
        self.assertEqual(translate_cron_to_launchd("0 21 * * 0,7"), [
            {"Weekday": 0, "Hour": 21, "Minute": 0},
        ])

    def test_custom_workspace_uses_user_launchagents_for_entire_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_home = Path(tmp) / "user"
            workspace = Path(tmp) / "external" / "omnius"
            expected = user_home / "Library" / "LaunchAgents" / "dev.omnius.pipeline.plist"
            command = ["/usr/bin/python3", "-m", "omnius", "run"]
            with patch("pathlib.Path.home", return_value=user_home), patch("omnius.scheduler.subprocess.run"):
                installed = install_launchd_schedule(
                    workspace_home=workspace, schedule="0 21 * * 0-4", command=command,
                )
                self.assertEqual(installed, expected)
                payload = plistlib.loads(expected.read_bytes())
                self.assertEqual(payload["WorkingDirectory"], str(workspace))
                status = inspect_launchd_schedule(
                    workspace_home=workspace, schedule="0 21 * * 0-4", command=command,
                )
                self.assertTrue(status.installed)
                self.assertTrue(status.matches_config)
                uninstall_launchd_schedule(workspace_home=workspace)
                self.assertFalse(expected.exists())

    def test_translate_supported_cron_to_launchd_intervals(self) -> None:
        intervals = translate_cron_to_launchd("0 21 * * 0-4")
        self.assertEqual(len(intervals), 5)
        self.assertEqual(intervals[0], {"Weekday": 0, "Hour": 21, "Minute": 0})
        self.assertEqual(intervals[-1], {"Weekday": 4, "Hour": 21, "Minute": 0})

    def test_translate_launchd_rejects_unsupported_cron(self) -> None:
        with self.assertRaisesRegex(ValueError, "launchd"):
            translate_cron_to_launchd("*/15 21 * * 0-4")

    def test_render_launchd_plist_contains_expected_program_arguments(self) -> None:
        command = build_omnius_run_command("/tmp/python3")
        payload = plistlib.loads(
            render_launchd_plist(
                schedule="0 21 * * 0-4",
                command=command,
                home=Path("/tmp/.omnius"),
                timezone="America/Los_Angeles",
                path_env="/usr/local/bin:/usr/bin:/bin",
            )
        )
        self.assertEqual(payload["Label"], "dev.omnius.pipeline")
        self.assertEqual(payload["ProgramArguments"], command)
        self.assertEqual(payload["StandardOutPath"], "/tmp/.omnius/logs/omnius-launchd.log")
        self.assertEqual(
            payload["EnvironmentVariables"],
            {
                "OMNIUS_HOME": "/tmp/.omnius",
                "OMNIUS_SCHEDULED": "1",
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "TZ": "America/Los_Angeles",
            },
        )
