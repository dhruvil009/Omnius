from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import textwrap
import tomllib
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ConfigError(ValueError):
    pass


SUPPORTED_RUNNERS = frozenset({"codex", "claude"})
CAPABILITY_POLICY_MODES = frozenset({"auto", "force", "disable"})
PLANNER_DAYPREP_MODES = frozenset({"placeholder", "real"})
DEFAULT_PIPELINE_CRON = "0 21 * * 0-4"
DEFAULT_PIPELINE_BUDGET_MINUTES = 540
DEFAULT_TASK_BUDGET_MINUTES = 120
DEFAULT_MAX_CONSECUTIVE_FAILURES = 3
DEFAULT_NOTIFICATION_BACKEND = "none"
DEFAULT_PLANNER_DAYPREP_MODE = "placeholder"


@dataclass(frozen=True)
class GlobalConfig:
    timezone: str
    pipeline_cron: str
    pipeline_budget_minutes: int
    default_task_budget_minutes: int
    max_consecutive_failures: int
    notification_backend: str


@dataclass(frozen=True)
class RunnerSelection:
    default: str
    planner_dayprep_mode: str = DEFAULT_PLANNER_DAYPREP_MODE


@dataclass(frozen=True)
class CapabilityConfig:
    brainstorm: str
    review_diff: str
    autonomous_testing: str
    second_opinion: str

    def as_dict(self) -> dict[str, str]:
        return {
            "brainstorm": self.brainstorm,
            "review_diff": self.review_diff,
            "autonomous_testing": self.autonomous_testing,
            "second_opinion": self.second_opinion,
        }


@dataclass(frozen=True)
class RepoConfig:
    slug: str
    path: str
    branch: str
    role: str
    labels: list[str]


@dataclass(frozen=True)
class OmniusConfig:
    global_config: GlobalConfig
    runner: RunnerSelection
    capabilities: CapabilityConfig
    repos: list[RepoConfig]


def _require_str(value: object) -> None:
    if not isinstance(value, str):
        raise TypeError("expected str")


def _require_int(value: object) -> None:
    if type(value) is not int:
        raise TypeError("expected int")


def _require_str_list(value: object) -> None:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise TypeError("expected list[str]")


def _validate_config_types(
    global_config: GlobalConfig,
    runner_default: object,
    planner_dayprep_mode: object,
    capabilities: CapabilityConfig,
    repos: list[RepoConfig],
) -> None:
    _require_str(global_config.timezone)
    _require_str(global_config.pipeline_cron)
    _require_int(global_config.pipeline_budget_minutes)
    _require_int(global_config.default_task_budget_minutes)
    _require_int(global_config.max_consecutive_failures)
    _require_str(global_config.notification_backend)
    _require_str(runner_default)
    _require_str(planner_dayprep_mode)
    _require_str(capabilities.brainstorm)
    _require_str(capabilities.review_diff)
    _require_str(capabilities.autonomous_testing)
    _require_str(capabilities.second_opinion)

    for repo in repos:
        _require_str(repo.slug)
        _require_str(repo.path)
        _require_str(repo.branch)
        _require_str(repo.role)
        _require_str_list(repo.labels)


def _validate_config_values(
    global_config: GlobalConfig,
    capabilities: CapabilityConfig,
    repos: list[RepoConfig],
    *,
    planner_dayprep_mode: str,
) -> None:
    try:
        ZoneInfo(global_config.timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError("Invalid config value for timezone: must name an available IANA time zone") from exc

    if len(global_config.pipeline_cron.split()) != 5:
        raise ConfigError("Invalid config value for pipeline_cron: must be a 5-field cron expression")

    positive_int_fields = {
        "pipeline_budget_minutes": global_config.pipeline_budget_minutes,
        "default_task_budget_minutes": global_config.default_task_budget_minutes,
        "max_consecutive_failures": global_config.max_consecutive_failures,
    }
    for field_name, value in positive_int_fields.items():
        if value <= 0:
            raise ConfigError(f"Invalid config value for {field_name}: must be greater than 0")

    for field_name, value in capabilities.as_dict().items():
        if value not in CAPABILITY_POLICY_MODES:
            raise ConfigError(
                f"Invalid config value for capabilities.{field_name}: "
                f"must be one of {', '.join(sorted(CAPABILITY_POLICY_MODES))}"
            )

    if planner_dayprep_mode not in PLANNER_DAYPREP_MODES:
        raise ConfigError(
            "Invalid config value for runner.planner_dayprep_mode: "
            f"must be one of {', '.join(sorted(PLANNER_DAYPREP_MODES))}"
        )

    repo_slugs: set[str] = set()
    for repo in repos:
        if not repo.slug or repo.slug != repo.slug.strip() or any(
            ord(character) < 32 or ord(character) == 127 or character in "\u0085\u2028\u2029"
            for character in repo.slug
        ):
            raise ConfigError(
                "Invalid config value for repos.slug: must be nonempty without "
                "surrounding whitespace or control characters"
            )
        if repo.slug in repo_slugs:
            raise ConfigError(f"Duplicate repo slug: {repo.slug}")
        repo_slugs.add(repo.slug)
        try:
            absolute_repo_path = Path(repo.path).expanduser().is_absolute()
        except RuntimeError as exc:
            raise ConfigError("Invalid config value for repos.path: cannot expand home directory") from exc
        if not absolute_repo_path:
            raise ConfigError(
                "Invalid config value for repos.path: must be an absolute path or start with ~/"
            )


def load_config(path: Path) -> OmniusConfig:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to load config from {path}") from exc

    try:
        runner_section = data["runner"]
        runner_default = runner_section["default"]
        planner_dayprep_mode = runner_section.get("planner_dayprep_mode", DEFAULT_PLANNER_DAYPREP_MODE)
        global_config = GlobalConfig(**data["global"])
        capabilities = CapabilityConfig(**data["capabilities"])
        repo_entries = data.get("repos", [])
        if not isinstance(repo_entries, list):
            raise TypeError("expected repos to be an array of tables")
        repos = [RepoConfig(**repo) for repo in repo_entries]
        _validate_config_types(global_config, runner_default, planner_dayprep_mode, capabilities, repos)
    except (KeyError, TypeError) as exc:
        raise ConfigError(f"Invalid config structure in {path}") from exc

    _validate_config_values(global_config, capabilities, repos, planner_dayprep_mode=planner_dayprep_mode)

    if runner_default not in SUPPORTED_RUNNERS:
        raise ConfigError(f"Unsupported runner: {runner_default}")

    return OmniusConfig(
        global_config=global_config,
        runner=RunnerSelection(default=runner_default, planner_dayprep_mode=planner_dayprep_mode),
        capabilities=capabilities,
        repos=repos,
    )


def _toml_string(value: str) -> str:
    # TOML shares JSON escapes but forbids raw DEL and Unicode surrogate escapes.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def render_default_config(
    *,
    timezone: str,
    runner_default: str,
    repo_slug: str,
    repo_path: str,
    repo_branch: str,
) -> str:
    return textwrap.dedent(
        f"""
        [global]
        timezone = {_toml_string(timezone)}
        pipeline_cron = "{DEFAULT_PIPELINE_CRON}"
        pipeline_budget_minutes = {DEFAULT_PIPELINE_BUDGET_MINUTES}
        default_task_budget_minutes = {DEFAULT_TASK_BUDGET_MINUTES}
        max_consecutive_failures = {DEFAULT_MAX_CONSECUTIVE_FAILURES}
        notification_backend = "{DEFAULT_NOTIFICATION_BACKEND}"

        [runner]
        default = {_toml_string(runner_default)}
        planner_dayprep_mode = "{DEFAULT_PLANNER_DAYPREP_MODE}"

        [capabilities]
        brainstorm = "auto"
        review_diff = "auto"
        autonomous_testing = "auto"
        second_opinion = "auto"

        [[repos]]
        slug = {_toml_string(repo_slug)}
        path = {_toml_string(repo_path)}
        branch = {_toml_string(repo_branch)}
        role = "primary"
        labels = []
        """
    ).strip() + "\n"
