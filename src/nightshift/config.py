"""Load and validate a run.toml configuration file."""

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(ValueError):
    """The run.toml file is missing or invalid."""


# Scratch files an agent writes while working: they must not reset the supervisor's idle clock, so by
# default they are dropped from the fingerprint the idle check compares (filter_idle_fingerprint in
# supervise.py). A run.toml can replace the list; an empty list ignores nothing.
DEFAULT_IDLE_IGNORE = [
    "*.lcov", "*.coverage", ".coverage*", ".tmp_*", "*.tmp", "tmp-*", "tmp_*", "*-tmp*",
    ".covtmp*", "*cov*.txt", "*.log", "*probe*",
]


@dataclass(frozen=True)
class RunConfig:
    """Validated settings for one nightshift run."""

    name: str
    repo: Path
    test: list[str]
    branch: str = ""
    base: str = ""
    prefix: str = "T"
    command: list[str] = field(default_factory=lambda: ["nightshift"])
    templates: str = ""
    protect: list[str] = field(default_factory=list)
    # path of the hold file another program creates while it needs the machine; None when run.hold is empty
    hold: Path | None = None
    lint: list[str] = field(default_factory=list)
    pre: list[list[str]] = field(default_factory=list)
    min_passed: int = 1
    wait_seconds: int = 25
    timeout_hint_seconds: int = 30
    launch: list[str] = field(default_factory=list)
    status: list[str] = field(default_factory=list)
    running_pattern: str = "running"
    session_pattern: str = ""
    poll_seconds: int = 30
    max_sessions: int = 20
    launch_grace_polls: int = 4
    status_retry_polls: int = 10
    idle_minutes: int = 60
    idle_ignore: list[str] = field(default_factory=lambda: list(DEFAULT_IDLE_IGNORE))
    item_minutes: int = 0
    stop: list[str] = field(default_factory=list)
    stop_settle_seconds: int = 60
    stop_fallback: list[str] = field(default_factory=list)
    launch_backoff_seconds: int = 60
    max_launch_failures: int = 6
    launch_ok_codes: list[int] = field(default_factory=lambda: [0])
    block: list[list[str]] = field(default_factory=list)  # extra guard-hook rules as [pattern, reason] pairs


_SECTIONS = ("run", "check", "agent")

_RUN_KEYS = {"name", "repo", "branch", "base", "prefix", "command", "templates", "protect", "hold"}
_CHECK_KEYS = {"lint", "pre", "test", "min_passed", "wait_seconds", "timeout_hint_seconds"}
_AGENT_KEYS = {
    "block",
    "launch",
    "status",
    "running_pattern",
    "session_pattern",
    "poll_seconds",
    "max_sessions",
    "launch_grace_polls",
    "status_retry_polls",
    "idle_minutes",
    "idle_ignore",
    "item_minutes",
    "stop",
    "stop_settle_seconds",
    "stop_fallback",
    "launch_backoff_seconds",
    "max_launch_failures",
    "launch_ok_codes",
}


def load_config(run_dir: Path) -> RunConfig:
    """Load and validate <run dir>/run.toml into a RunConfig."""
    path = run_dir / "run.toml"
    if not path.is_file():
        raise ConfigError(f"missing run.toml in {run_dir}")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in run.toml: {exc}") from exc

    for key in data:
        if key not in _SECTIONS:
            raise ConfigError(f"unknown key '{key}'")

    run = _section(data, "run", _RUN_KEYS)
    check = _section(data, "check", _CHECK_KEYS)
    agent = _section(data, "agent", _AGENT_KEYS)

    name = _required_str(run, "run", "name")
    if not re.fullmatch(r"[A-Za-z0-9-]+", name):
        raise ConfigError("invalid value for 'run.name': letters, digits and dashes only")

    repo_raw = _required_str(run, "run", "repo")
    repo = Path(repo_raw)
    if not repo.is_absolute():
        repo = (run_dir / repo).resolve()

    branch = _str(run, "run", "branch", "")
    base = _str(run, "run", "base", "")
    prefix = _str(run, "run", "prefix", "T")
    if not re.fullmatch(r"[A-Z]{1,3}", prefix):
        raise ConfigError("invalid value for 'run.prefix': 1 to 3 capital letters")

    command = _str_list(run, "run", "command", ["nightshift"])
    if not command:
        raise ConfigError("invalid value for 'run.command': at least one part is required")

    templates = _str(run, "run", "templates", "")
    protect = _str_list(run, "run", "protect", [])

    hold_raw = _str(run, "run", "hold", "")
    # the file belongs to another program; a relative path is relative to the run dir, like repo and templates
    hold: Path | None = None
    if hold_raw:
        hold = Path(hold_raw)
        if not hold.is_absolute():
            hold = (run_dir / hold).resolve()

    lint = _str_list(check, "check", "lint", [])
    pre = _str_list_of_lists(check, "check", "pre", [])
    test = _required_str_list(check, "check", "test")
    min_passed = _int(check, "check", "min_passed", 1)
    wait_seconds = _int(check, "check", "wait_seconds", 25)
    timeout_hint_seconds = _int(check, "check", "timeout_hint_seconds", 30)

    launch = _str_list(agent, "agent", "launch", [])
    status = _str_list(agent, "agent", "status", [])
    running_pattern = _str(agent, "agent", "running_pattern", "running")
    session_pattern = _str(agent, "agent", "session_pattern", "")
    if session_pattern:
        try:
            compiled = re.compile(session_pattern)
        except re.error as exc:
            raise ConfigError(f"invalid value for 'agent.session_pattern': {exc}") from exc
        if compiled.groups != 1:
            raise ConfigError("invalid value for 'agent.session_pattern': exactly one capture group is required")
    poll_seconds = _int(agent, "agent", "poll_seconds", 30)
    max_sessions = _int(agent, "agent", "max_sessions", 20)
    launch_grace_polls = _int(agent, "agent", "launch_grace_polls", 4)
    status_retry_polls = _int(agent, "agent", "status_retry_polls", 10)
    if status_retry_polls < 1:
        raise ConfigError("invalid value for 'agent.status_retry_polls': must be at least 1")
    idle_minutes = _int(agent, "agent", "idle_minutes", 60)
    idle_ignore = _str_list(agent, "agent", "idle_ignore", list(DEFAULT_IDLE_IGNORE))
    item_minutes = _int(agent, "agent", "item_minutes", 0)
    if item_minutes < 0:
        raise ConfigError("invalid value for 'agent.item_minutes': must be at least 0")
    stop = _str_list(agent, "agent", "stop", [])
    if any("{session}" in arg for arg in stop) and not session_pattern:
        raise ConfigError("'agent.stop' uses {session} but 'agent.session_pattern' is not set")
    stop_settle_seconds = _int(agent, "agent", "stop_settle_seconds", 60)
    if stop_settle_seconds < 0:
        raise ConfigError("invalid value for 'agent.stop_settle_seconds': must be at least 0")
    stop_fallback = _str_list(agent, "agent", "stop_fallback", [])
    # The fallback runs after the session ended, so a {session} placeholder could never be filled.
    if any("{session}" in arg for arg in stop_fallback):
        raise ConfigError("'agent.stop_fallback' cannot use {session}: the session is already gone when it runs")
    launch_backoff_seconds = _int(agent, "agent", "launch_backoff_seconds", 60)
    max_launch_failures = _int(agent, "agent", "max_launch_failures", 6)
    if launch_backoff_seconds < 1:
        raise ConfigError("invalid value for 'agent.launch_backoff_seconds': must be at least 1")
    if max_launch_failures < 1:
        raise ConfigError("invalid value for 'agent.max_launch_failures': must be at least 1")
    launch_ok_codes = _int_list(agent, "agent", "launch_ok_codes", [0])
    block = _block_pairs(agent, "agent", "block")

    return RunConfig(
        name=name,
        repo=repo,
        test=test,
        branch=branch,
        base=base,
        prefix=prefix,
        command=command,
        templates=templates,
        protect=protect,
        hold=hold,
        lint=lint,
        pre=pre,
        min_passed=min_passed,
        wait_seconds=wait_seconds,
        timeout_hint_seconds=timeout_hint_seconds,
        launch=launch,
        status=status,
        running_pattern=running_pattern,
        session_pattern=session_pattern,
        poll_seconds=poll_seconds,
        max_sessions=max_sessions,
        launch_grace_polls=launch_grace_polls,
        status_retry_polls=status_retry_polls,
        idle_minutes=idle_minutes,
        idle_ignore=idle_ignore,
        item_minutes=item_minutes,
        stop=stop,
        stop_settle_seconds=stop_settle_seconds,
        stop_fallback=stop_fallback,
        launch_backoff_seconds=launch_backoff_seconds,
        max_launch_failures=max_launch_failures,
        launch_ok_codes=launch_ok_codes,
        block=block,
    )


def command_prefix(config: RunConfig) -> str:
    """Join run.command with spaces, quoting parts that need shell protection."""
    return " ".join(quote_arg(part) for part in config.command)


def quote_arg(part: str) -> str:
    """Wrap one command argument in double quotes when it contains a space or a glob character."""
    if any(ch in part for ch in (" ", "*", "?", "[")):
        return f'"{part}"'
    return part


def _section(data: dict[str, object], name: str, allowed: set[str]) -> dict[str, object]:
    """Return the named top level table and reject unknown keys inside it."""
    if name not in data:
        return {}
    value = data[name]
    if not isinstance(value, dict):
        raise ConfigError(f"wrong type for '{name}': expected a table")
    for key in value:
        if key not in allowed:
            raise ConfigError(f"unknown key '{name}.{key}'")
    return value


def _str(table: dict[str, object], where: str, key: str, default: str) -> str:
    """Return a string field or its default when the key is absent."""
    if key not in table:
        return default
    value = table[key]
    if not isinstance(value, str):
        raise ConfigError(f"wrong type for '{where}.{key}': expected str")
    return value


def _int(table: dict[str, object], where: str, key: str, default: int) -> int:
    """Return an integer field or its default when the key is absent."""
    if key not in table:
        return default
    value = table[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"wrong type for '{where}.{key}': expected int")
    return value


def _int_list(table: dict[str, object], where: str, key: str, default: list[int]) -> list[int]:
    """Return a list of integers or its default when the key is absent."""
    if key not in table:
        return default
    value = table[key]
    if not isinstance(value, list) or any(isinstance(item, bool) or not isinstance(item, int) for item in value):
        raise ConfigError(f"wrong type for '{where}.{key}': expected a list of integers")
    return list(value)


def _str_list(table: dict[str, object], where: str, key: str, default: list[str]) -> list[str]:
    """Return a list of strings or its default when the key is absent."""
    if key not in table:
        return default
    value = table[key]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"wrong type for '{where}.{key}': expected a list of str")
    return list(value)


def _str_list_of_lists(table: dict[str, object], where: str, key: str, default: list[list[str]]) -> list[list[str]]:
    """Return a list of commands (each a list of strings) or its default when the key is absent."""
    if key not in table:
        return default
    value = table[key]
    if not isinstance(value, list):
        raise ConfigError(f"wrong type for '{where}.{key}': expected a list of commands")
    for index, item in enumerate(value):
        if not isinstance(item, list) or not all(isinstance(part, str) for part in item):
            raise ConfigError(f"wrong type for '{where}.{key}[{index}]': expected a list of str")
    return [list(item) for item in value]


def _block_pairs(table: dict[str, object], where: str, key: str) -> list[list[str]]:
    """Return guard-hook rules as [pattern, reason] pairs; both parts are non-empty and every pattern compiles."""
    if key not in table:
        return []
    value = table[key]
    if not isinstance(value, list):
        raise ConfigError(f"wrong type for '{where}.{key}': expected a list of [pattern, reason] pairs")
    pairs: list[list[str]] = []
    for index, item in enumerate(value):
        parts_ok = (
            isinstance(item, list) and len(item) == 2 and all(isinstance(part, str) and part for part in item)
        )
        if not parts_ok:
            raise ConfigError(
                f"wrong type for '{where}.{key}[{index}]': expected a [pattern, reason] pair of two non-empty strings"
            )
        try:
            re.compile(item[0], re.I)
        except re.error as exc:
            raise ConfigError(f"invalid value for '{where}.{key}': {item[0]}: {exc}") from exc
        pairs.append([str(item[0]), str(item[1])])
    return pairs


def _required_str(table: dict[str, object], where: str, key: str) -> str:
    """Return a required string field or raise when it is missing."""
    if key not in table:
        raise ConfigError(f"missing required key '{where}.{key}'")
    value = table[key]
    if not isinstance(value, str):
        raise ConfigError(f"wrong type for '{where}.{key}': expected str")
    return value


def _required_str_list(table: dict[str, object], where: str, key: str) -> list[str]:
    """Return a required list of strings or raise when it is missing."""
    if key not in table:
        raise ConfigError(f"missing required key '{where}.{key}'")
    value = table[key]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"wrong type for '{where}.{key}': expected a list of str")
    return list(value)
