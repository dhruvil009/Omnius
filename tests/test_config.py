import tempfile
import textwrap
import tomllib
import unittest
from pathlib import Path

from omnius.config import ConfigError, load_config, render_default_config


class ConfigTests(unittest.TestCase):
    def test_load_config_reads_minimal_valid_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "omnius.toml").write_text(
                textwrap.dedent(
                    """
                    [global]
                    timezone = "America/Los_Angeles"
                    pipeline_cron = "0 21 * * 0-4"
                    pipeline_budget_minutes = 540
                    default_task_budget_minutes = 120
                    max_consecutive_failures = 3
                    notification_backend = "none"

                    [runner]
                    default = "codex"

                    [runners.codex]
                    enabled = true

                    [capabilities]
                    brainstorm = "auto"
                    review_diff = "auto"
                    autonomous_testing = "auto"
                    second_opinion = "auto"

                    [[repos]]
                    slug = "example"
                    path = "~/code/example"
                    branch = "main"
                    role = "author"
                    labels = ["omnius"]
                    """
                ).strip()
            )

            config = load_config(home / "omnius.toml")

            self.assertEqual(config.runner.default, "codex")
            self.assertEqual(config.runner.planner_dayprep_mode, "placeholder")
            self.assertEqual(config.repos[0].slug, "example")

    def test_load_config_rejects_unknown_runner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "omnius.toml").write_text(
                (
                    "[global]\n"
                    "timezone = 'America/Los_Angeles'\n"
                    "pipeline_cron = '0 21 * * 0-4'\n"
                    "pipeline_budget_minutes = 540\n"
                    "default_task_budget_minutes = 120\n"
                    "max_consecutive_failures = 3\n"
                    "notification_backend = 'none'\n"
                    "[runner]\n"
                    "default = 'bogus'\n"
                    "[runners.bogus]\n"
                    "enabled = true\n"
                    "[capabilities]\n"
                    "brainstorm = 'auto'\n"
                    "review_diff = 'auto'\n"
                    "autonomous_testing = 'auto'\n"
                    "second_opinion = 'auto'\n"
                )
            )

            with self.assertRaises(ConfigError):
                load_config(home / "omnius.toml")

    def test_load_config_accepts_claude_runner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "omnius.toml").write_text(
                textwrap.dedent(
                    """
                    [global]
                    timezone = "America/Los_Angeles"
                    pipeline_cron = "0 21 * * 0-4"
                    pipeline_budget_minutes = 540
                    default_task_budget_minutes = 120
                    max_consecutive_failures = 3
                    notification_backend = "none"

                    [runner]
                    default = "claude"

                    [runners.claude]
                    enabled = true

                    [capabilities]
                    brainstorm = "auto"
                    review_diff = "auto"
                    autonomous_testing = "auto"
                    second_opinion = "auto"
                    """
                ).strip()
            )

            config = load_config(home / "omnius.toml")

            self.assertEqual(config.runner.default, "claude")
            self.assertEqual(config.runner.planner_dayprep_mode, "placeholder")

    def test_load_config_accepts_real_planner_dayprep_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "omnius.toml").write_text(self._valid_config_text(planner_dayprep_mode="real"))

            config = load_config(home / "omnius.toml")

        self.assertEqual(config.runner.planner_dayprep_mode, "real")

    def test_load_config_rejects_invalid_planner_dayprep_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "omnius.toml").write_text(self._valid_config_text(planner_dayprep_mode="eager"))

            with self.assertRaisesRegex(ConfigError, "planner_dayprep_mode"):
                load_config(home / "omnius.toml")

    def test_render_default_config_uses_safe_placeholder_invocation_mode(self) -> None:
        rendered = render_default_config(
            timezone="America/Los_Angeles",
            runner_default="codex",
            repo_slug="example",
            repo_path="/tmp/example",
            repo_branch="main",
        )

        self.assertIn('planner_dayprep_mode = "placeholder"', rendered)

    def test_render_default_config_preserves_special_characters_in_strings(self) -> None:
        values = ('a"b', r"a\b", "a\nb\r\t\b\f\x00\x1f\x7f", "café 🛠")
        for value in values:
            with self.subTest(value=value):
                rendered = render_default_config(
                    timezone=value,
                    runner_default=value,
                    repo_slug=value,
                    repo_path=value,
                    repo_branch=value,
                )

                parsed = tomllib.loads(rendered)

                self.assertEqual(parsed["global"]["timezone"], value)
                self.assertEqual(parsed["runner"]["default"], value)
                self.assertEqual(parsed["repos"][0]["slug"], value)
                self.assertEqual(parsed["repos"][0]["path"], value)
                self.assertEqual(parsed["repos"][0]["branch"], value)

    def test_load_config_wraps_missing_required_sections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "omnius.toml").write_text(
                textwrap.dedent(
                    """
                    [global]
                    timezone = "America/Los_Angeles"
                    pipeline_cron = "0 21 * * 0-4"
                    pipeline_budget_minutes = 540
                    default_task_budget_minutes = 120
                    max_consecutive_failures = 3
                    notification_backend = "none"

                    [capabilities]
                    brainstorm = "auto"
                    review_diff = "auto"
                    autonomous_testing = "auto"
                    second_opinion = "auto"
                    """
                ).strip()
            )

            with self.assertRaisesRegex(ConfigError, r"^Invalid config structure in "):
                load_config(home / "omnius.toml")

    def test_load_config_wraps_wrong_value_types(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "omnius.toml").write_text(
                textwrap.dedent(
                    """
                    [global]
                    timezone = "America/Los_Angeles"
                    pipeline_cron = "0 21 * * 0-4"
                    pipeline_budget_minutes = "540"
                    default_task_budget_minutes = 120
                    max_consecutive_failures = 3
                    notification_backend = "none"

                    [runner]
                    default = "codex"

                    [capabilities]
                    brainstorm = "auto"
                    review_diff = "auto"
                    autonomous_testing = "auto"
                    second_opinion = "auto"

                    [[repos]]
                    slug = "example"
                    path = "~/code/example"
                    branch = "main"
                    role = "author"
                    labels = "omnius"
                    """
                ).strip()
            )

            with self.assertRaisesRegex(ConfigError, r"^Invalid config structure in "):
                load_config(home / "omnius.toml")

    def test_load_config_rejects_repos_that_are_not_an_array(self) -> None:
        for repos in ('""', "{}"):
            with self.subTest(repos=repos):
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "omnius.toml"
                    path.write_text(f"repos = {repos}\n" + self._valid_config_text())

                    with self.assertRaisesRegex(ConfigError, r"^Invalid config structure in "):
                        load_config(path)

    def test_load_config_rejects_duplicate_repo_slugs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "omnius.toml"
            path.write_text(
                self._valid_config_text()
                + "\n[[repos]]\nslug = 'example'\npath = '/tmp/first'\n"
                "branch = 'main'\nrole = 'primary'\nlabels = []\n"
                "[[repos]]\nslug = 'example'\npath = '/tmp/second'\n"
                "branch = 'main'\nrole = 'primary'\nlabels = []\n"
            )

            with self.assertRaisesRegex(ConfigError, "Duplicate repo slug: example"):
                load_config(path)

    def test_load_config_rejects_unusable_repo_slugs(self) -> None:
        for slug in ("", " ", " example", "example ", "example\\nother", "example\u0085other", "example\u2028other", "example\u2029other"):
            with self.subTest(slug=slug):
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "omnius.toml"
                    path.write_text(
                        self._valid_config_text()
                        + f'\n[[repos]]\nslug = "{slug}"\npath = "/tmp/example"\n'
                        'branch = "main"\nrole = "primary"\nlabels = []\n'
                    )

                    with self.assertRaisesRegex(ConfigError, "repos.slug"):
                        load_config(path)

    def test_load_config_rejects_repo_paths_that_depend_on_working_directory(self) -> None:
        for repo_path in ("", " ", ".", "example", "../example"):
            with self.subTest(repo_path=repo_path):
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "omnius.toml"
                    path.write_text(
                        self._valid_config_text()
                        + f'\n[[repos]]\nslug = "example"\npath = "{repo_path}"\n'
                        'branch = "main"\nrole = "primary"\nlabels = []\n'
                    )

                    with self.assertRaisesRegex(ConfigError, "repos.path"):
                        load_config(path)

    def test_load_config_wraps_missing_file_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)

            with self.assertRaisesRegex(ConfigError, r"^Failed to load config from "):
                load_config(home / "omnius.toml")

    def test_load_config_wraps_malformed_toml_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "omnius.toml").write_text("[global\ntimezone = 'America/Los_Angeles'\n")

            with self.assertRaisesRegex(ConfigError, r"^Failed to load config from "):
                load_config(home / "omnius.toml")

    def test_load_config_wraps_utf8_decode_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "omnius.toml").write_bytes(b"\x80")

            with self.assertRaisesRegex(ConfigError, r"^Failed to load config from "):
                load_config(home / "omnius.toml")

    def test_load_config_rejects_non_positive_runtime_limits(self) -> None:
        invalid_values = {
            "pipeline_budget_minutes": 0,
            "default_task_budget_minutes": -5,
            "max_consecutive_failures": 0,
        }
        for field_name, field_value in invalid_values.items():
            with self.subTest(field_name=field_name, field_value=field_value):
                with tempfile.TemporaryDirectory() as tmp:
                    home = Path(tmp)
                    (home / "omnius.toml").write_text(self._valid_config_text(**{field_name: field_value}))

                    with self.assertRaisesRegex(ConfigError, field_name):
                        load_config(home / "omnius.toml")

    def test_load_config_rejects_invalid_capability_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "omnius.toml").write_text(self._valid_config_text(brainstorm="bogus"))

            with self.assertRaisesRegex(ConfigError, "brainstorm"):
                load_config(home / "omnius.toml")

    def test_load_config_rejects_invalid_timezone_keys(self) -> None:
        for timezone in ("", "Invalid/Timezone", "PST", "../UTC", "/etc/localtime"):
            with self.subTest(timezone=timezone):
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "omnius.toml"
                    path.write_text(self._valid_config_text().replace("America/Los_Angeles", timezone))

                    with self.assertRaisesRegex(ConfigError, "timezone"):
                        load_config(path)

    def _valid_config_text(self, **overrides: object) -> str:
        values: dict[str, object] = {
            "pipeline_budget_minutes": 540,
            "default_task_budget_minutes": 120,
            "max_consecutive_failures": 3,
            "brainstorm": "auto",
            "review_diff": "auto",
            "autonomous_testing": "auto",
            "second_opinion": "auto",
            "planner_dayprep_mode": "placeholder",
        }
        values.update(overrides)
        return textwrap.dedent(
            f"""
            [global]
            timezone = "America/Los_Angeles"
            pipeline_cron = "0 21 * * 0-4"
            pipeline_budget_minutes = {values["pipeline_budget_minutes"]}
            default_task_budget_minutes = {values["default_task_budget_minutes"]}
            max_consecutive_failures = {values["max_consecutive_failures"]}
            notification_backend = "none"

            [runner]
            default = "codex"
            planner_dayprep_mode = "{values["planner_dayprep_mode"]}"

            [capabilities]
            brainstorm = "{values["brainstorm"]}"
            review_diff = "{values["review_diff"]}"
            autonomous_testing = "{values["autonomous_testing"]}"
            second_opinion = "{values["second_opinion"]}"
            """
        ).strip()
