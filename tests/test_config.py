"""Tests for loading and validating run.toml."""

from pathlib import Path

import pytest

from nightshift.config import ConfigError, RunConfig, command_prefix, load_config


def _write(run_dir: Path, text: str) -> None:
    (run_dir / "run.toml").write_text(text, encoding="utf-8")


MINIMAL = """\
[run]
name = "demo"
repo = "."

[check]
test = ["pytest", "-q"]
"""


def test_full_valid_file(tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir()
    _write(
        tmp_path,
        """\
[run]
name = "demo-run"
repo = "repo"
branch = "night"
prefix = "AB"
command = ["python", "-m", "nightshift"]
protect = [".github/", "src/policy.py"]

[check]
lint = ["ruff", "check"]
pre = [["mypy", "--strict"], ["ruff", "format", "--check"]]
test = ["pytest", "-q"]
min_passed = 3
wait_seconds = 20
timeout_hint_seconds = 45

[agent]
launch = ["lms", "start"]
status = ["lms", "status"]
running_pattern = "is running"
poll_seconds = 10
max_sessions = 5
launch_grace_polls = 2
status_retry_polls = 7
idle_minutes = 5
item_minutes = 9
stop = ["lms", "stop"]
""",
    )
    cfg = load_config(tmp_path)
    assert isinstance(cfg, RunConfig)
    assert cfg.name == "demo-run"
    assert cfg.repo == tmp_path / "repo"
    assert cfg.branch == "night"
    assert cfg.prefix == "AB"
    assert cfg.command == ["python", "-m", "nightshift"]
    assert cfg.protect == [".github/", "src/policy.py"]
    assert cfg.lint == ["ruff", "check"]
    assert cfg.pre == [["mypy", "--strict"], ["ruff", "format", "--check"]]
    assert cfg.test == ["pytest", "-q"]
    assert cfg.min_passed == 3
    assert cfg.wait_seconds == 20
    assert cfg.timeout_hint_seconds == 45
    assert cfg.launch == ["lms", "start"]
    assert cfg.status == ["lms", "status"]
    assert cfg.running_pattern == "is running"
    assert cfg.poll_seconds == 10
    assert cfg.max_sessions == 5
    assert cfg.launch_grace_polls == 2
    assert cfg.status_retry_polls == 7
    assert cfg.idle_minutes == 5
    assert cfg.item_minutes == 9
    assert cfg.stop == ["lms", "stop"]


def test_defaults_when_optional_keys_missing(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL)
    cfg = load_config(tmp_path)
    assert cfg.branch == ""
    assert cfg.prefix == "T"
    assert cfg.command == ["nightshift"]
    assert cfg.protect == []
    assert cfg.lint == []
    assert cfg.pre == []
    assert cfg.min_passed == 1
    assert cfg.wait_seconds == 25
    assert cfg.timeout_hint_seconds == 30
    assert cfg.launch == []
    assert cfg.status == []
    assert cfg.running_pattern == "running"
    assert cfg.poll_seconds == 30
    assert cfg.max_sessions == 20
    assert cfg.launch_grace_polls == 4
    assert cfg.status_retry_polls == 10
    assert cfg.idle_minutes == 60
    assert cfg.idle_ignore == [
        "*.lcov", "*.coverage", ".coverage*", ".tmp_*", "*.tmp", "tmp-*", "tmp_*", "*-tmp*",
        ".covtmp*", "*cov*.txt", "*.log", "*probe*",
    ]
    assert cfg.item_minutes == 0
    assert cfg.stop == []
    assert cfg.launch_backoff_seconds == 60
    assert cfg.max_launch_failures == 6
    assert cfg.launch_ok_codes == [0]


def test_relative_repo_resolved_against_run_dir(tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir()
    _write(tmp_path, MINIMAL.replace('repo = "."', 'repo = "repo"'))
    cfg = load_config(tmp_path)
    assert cfg.repo == tmp_path / "repo"


def test_absolute_repo_left_alone(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    _write(tmp_path, MINIMAL.replace('repo = "."', f'repo = "{target.as_posix()}"'))
    cfg = load_config(tmp_path)
    assert cfg.repo == target


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"missing run\.toml"):
        load_config(tmp_path)


def test_bad_toml_includes_message(tmp_path: Path) -> None:
    _write(tmp_path, "[run]\nname = \n")
    with pytest.raises(ConfigError, match=r"invalid TOML in run\.toml"):
        load_config(tmp_path)


def test_missing_required_name(tmp_path: Path) -> None:
    _write(tmp_path, '[run]\nrepo = "."\n\n[check]\ntest = ["x"]')
    with pytest.raises(ConfigError, match=r"missing required key 'run\.name'"):
        load_config(tmp_path)


def test_missing_required_repo(tmp_path: Path) -> None:
    _write(tmp_path, '[run]\nname = "demo"\n\n[check]\ntest = ["x"]')
    with pytest.raises(ConfigError, match=r"missing required key 'run\.repo'"):
        load_config(tmp_path)


def test_missing_required_test(tmp_path: Path) -> None:
    _write(tmp_path, '[run]\nname = "demo"\nrepo = "."\n\n[check]')
    with pytest.raises(ConfigError, match=r"missing required key 'check\.test'"):
        load_config(tmp_path)


def test_wrong_type_str(tmp_path: Path) -> None:
    _write(tmp_path, '[run]\nname = 5\nrepo = "."\n\n[check]\ntest = ["x"]')
    with pytest.raises(ConfigError, match=r"wrong type for 'run\.name': expected str"):
        load_config(tmp_path)


def test_wrong_type_int(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL.replace('test = ["pytest", "-q"]', 'test = ["x"]\nmin_passed = "3"'))
    with pytest.raises(ConfigError, match=r"wrong type for 'check\.min_passed': expected int"):
        load_config(tmp_path)


def test_branch_wrong_type_rejected(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL.replace('name = "demo"', 'name = "demo"\nbranch = 5'))
    with pytest.raises(ConfigError, match=r"wrong type for 'run\.branch': expected str"):
        load_config(tmp_path)


def test_bool_is_not_an_int(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL.replace('test = ["pytest", "-q"]', 'test = ["x"]\nwait_seconds = true'))
    with pytest.raises(ConfigError, match=r"wrong type for 'check\.wait_seconds': expected int"):
        load_config(tmp_path)


def test_wrong_type_list_of_str(tmp_path: Path) -> None:
    _write(tmp_path, '[run]\nname = "demo"\nrepo = "."\n\n[check]\ntest = "pytest"')
    with pytest.raises(ConfigError, match=r"wrong type for 'check\.test': expected a list of str"):
        load_config(tmp_path)


def test_pre_flat_list_of_strings_is_rejected(tmp_path: Path) -> None:
    _write(
        tmp_path,
        '[run]\nname = "demo"\nrepo = "."\n\n[check]\ntest = ["x"]\npre = ["mypy", "--strict"]',
    )
    with pytest.raises(ConfigError, match=r"wrong type for 'check\.pre\[0\]': expected a list of str"):
        load_config(tmp_path)


def test_pre_entry_with_non_string_part_is_rejected(tmp_path: Path) -> None:
    _write(
        tmp_path,
        '[run]\nname = "demo"\nrepo = "."\n\n[check]\ntest = ["x"]\npre = [["mypy", 5]]',
    )
    with pytest.raises(ConfigError, match=r"wrong type for 'check\.pre\[0\]': expected a list of str"):
        load_config(tmp_path)


def test_pre_not_a_list_is_rejected(tmp_path: Path) -> None:
    _write(
        tmp_path,
        '[run]\nname = "demo"\nrepo = "."\n\n[check]\ntest = ["x"]\npre = "mypy"',
    )
    with pytest.raises(ConfigError, match=r"wrong type for 'check\.pre': expected a list of commands"):
        load_config(tmp_path)


def test_invalid_name_with_space_and_punctuation(tmp_path: Path) -> None:
    _write(tmp_path, '[run]\nname = "bad name!"\nrepo = "."\n\n[check]\ntest = ["x"]')
    with pytest.raises(ConfigError, match=r"invalid value for 'run\.name'"):
        load_config(tmp_path)


def test_invalid_prefix_lowercase(tmp_path: Path) -> None:
    _write(tmp_path, '[run]\nname = "demo"\nrepo = "."\nprefix = "ab"\n\n[check]\ntest = ["x"]')
    with pytest.raises(ConfigError, match=r"invalid value for 'run\.prefix'"):
        load_config(tmp_path)


def test_invalid_prefix_too_long(tmp_path: Path) -> None:
    _write(tmp_path, '[run]\nname = "demo"\nrepo = "."\nprefix = "TOOLONG"\n\n[check]\ntest = ["x"]')
    with pytest.raises(ConfigError, match=r"invalid value for 'run\.prefix'"):
        load_config(tmp_path)


def test_command_not_a_list_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, '[run]\nname = "demo"\nrepo = "."\ncommand = "nightshift"\n\n[check]\ntest = ["x"]')
    with pytest.raises(ConfigError, match=r"wrong type for 'run\.command': expected a list of str"):
        load_config(tmp_path)


def test_command_with_non_string_part_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, '[run]\nname = "demo"\nrepo = "."\ncommand = ["nightshift", 5]\n\n[check]\ntest = ["x"]')
    with pytest.raises(ConfigError, match=r"wrong type for 'run\.command': expected a list of str"):
        load_config(tmp_path)


def test_command_empty_list_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, '[run]\nname = "demo"\nrepo = "."\ncommand = []\n\n[check]\ntest = ["x"]')
    with pytest.raises(ConfigError, match=r"invalid value for 'run\.command'"):
        load_config(tmp_path)


def test_protect_not_a_list_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, '[run]\nname = "demo"\nrepo = "."\nprotect = ".github/"\n\n[check]\ntest = ["x"]')
    with pytest.raises(ConfigError, match=r"wrong type for 'run\.protect': expected a list of str"):
        load_config(tmp_path)


def test_protect_with_non_string_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, '[run]\nname = "demo"\nrepo = "."\nprotect = [".github/", 5]\n\n[check]\ntest = ["x"]')
    with pytest.raises(ConfigError, match=r"wrong type for 'run\.protect': expected a list of str"):
        load_config(tmp_path)


def test_command_prefix_joins_parts_with_spaces() -> None:
    config = RunConfig(name="demo", repo=Path("repo"), test=["pytest"], command=["python", "-m", "nightshift"])
    assert command_prefix(config) == "python -m nightshift"


def test_command_prefix_quotes_part_with_space() -> None:
    config = RunConfig(
        name="demo",
        repo=Path("repo"),
        test=["pytest"],
        command=["C:/Program Files/nightshift/python.exe", "-m", "nightshift"],
    )
    assert command_prefix(config) == '"C:/Program Files/nightshift/python.exe" -m nightshift'


def test_session_pattern_default_is_empty(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL)

    cfg = load_config(tmp_path)

    assert cfg.session_pattern == ""


def test_session_pattern_with_one_group_is_accepted(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + '\n[agent]\nsession_pattern = \'"id":"([^"]+)"\'\n')

    cfg = load_config(tmp_path)

    assert cfg.session_pattern == '"id":"([^"]+)"'


def test_session_pattern_that_does_not_compile_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + '\n[agent]\nsession_pattern = "([a"\n')

    with pytest.raises(ConfigError, match=r"invalid value for 'agent\.session_pattern'"):
        load_config(tmp_path)


def test_session_pattern_without_group_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + '\n[agent]\nsession_pattern = "running"\n')

    with pytest.raises(ConfigError, match=r"invalid value for 'agent\.session_pattern'"):
        load_config(tmp_path)


def test_session_pattern_with_two_groups_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + '\n[agent]\nsession_pattern = "(a)(b)"\n')

    with pytest.raises(ConfigError, match=r"invalid value for 'agent\.session_pattern'"):
        load_config(tmp_path)


def test_session_pattern_not_a_string_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + "\n[agent]\nsession_pattern = 5\n")

    with pytest.raises(ConfigError, match=r"wrong type for 'agent\.session_pattern'"):
        load_config(tmp_path)


def test_stop_with_session_placeholder_but_no_pattern_is_rejected(tmp_path: Path) -> None:
    _write(
        tmp_path,
        MINIMAL + '\n[agent]\nstop = ["lms", "history", "delete", "--session-id", "{session}"]\n',
    )

    with pytest.raises(ConfigError, match=r"'agent\.stop' uses \{session\} but 'agent\.session_pattern' is not set"):
        load_config(tmp_path)


def test_stop_with_session_placeholder_and_pattern_loads(tmp_path: Path) -> None:
    _write(
        tmp_path,
        MINIMAL
        + '\n[agent]\nsession_pattern = \'"id":"([^"]+)"\'\n'
        + 'stop = ["lms", "history", "delete", "--session-id", "{session}"]\n',
    )

    cfg = load_config(tmp_path)

    assert cfg.stop == ["lms", "history", "delete", "--session-id", "{session}"]
    assert cfg.session_pattern == '"id":"([^"]+)"'


def test_stop_without_session_placeholder_and_no_pattern_loads(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + '\n[agent]\nstop = ["lms", "server", "stop"]\n')

    cfg = load_config(tmp_path)

    assert cfg.stop == ["lms", "server", "stop"]
    assert cfg.session_pattern == ""


def test_stop_settings_defaults_when_absent(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL)

    cfg = load_config(tmp_path)

    assert cfg.stop_settle_seconds == 60
    assert cfg.stop_fallback == []


def test_both_new_stop_settings_load_from_file(tmp_path: Path) -> None:
    _write(
        tmp_path,
        MINIMAL + '\n[agent]\nstop = ["lms", "stop"]\nstop_settle_seconds = 5\n'
        'stop_fallback = ["lms", "unload", "--all", "and", "reload"]\n',
    )

    cfg = load_config(tmp_path)

    assert cfg.stop == ["lms", "stop"]
    assert cfg.stop_settle_seconds == 5
    assert cfg.stop_fallback == ["lms", "unload", "--all", "and", "reload"]


def test_stop_settle_seconds_zero_is_accepted(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + "\n[agent]\nstop_settle_seconds = 0\n")

    cfg = load_config(tmp_path)

    assert cfg.stop_settle_seconds == 0


def test_negative_stop_settle_seconds_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + "\n[agent]\nstop_settle_seconds = -1\n")

    with pytest.raises(
        ConfigError, match=r"invalid value for 'agent\.stop_settle_seconds': must be at least 0"
    ):
        load_config(tmp_path)


def test_stop_fallback_with_session_placeholder_is_rejected(tmp_path: Path) -> None:
    _write(
        tmp_path,
        MINIMAL + '\n[agent]\nsession_pattern = \'"id":"([^"]+)"\'\n'
        'stop_fallback = ["lms", "history", "delete", "--session-id", "{session}"]\n',
    )

    with pytest.raises(
        ConfigError,
        match=r"'agent\.stop_fallback' cannot use \{session\}: the session is already gone when it runs",
    ):
        load_config(tmp_path)


def test_stop_fallback_wrong_type_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + "\n[agent]\nstop_fallback = \"lms stop\"\n")

    with pytest.raises(ConfigError, match=r"wrong type for 'agent\.stop_fallback'"):
        load_config(tmp_path)


def test_stop_settle_seconds_wrong_type_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + "\n[agent]\nstop_settle_seconds = \"60\"\n")

    with pytest.raises(ConfigError, match=r"wrong type for 'agent\.stop_settle_seconds'"):
        load_config(tmp_path)


def test_status_retry_polls_zero_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + "\n[agent]\nstatus_retry_polls = 0\n")
    with pytest.raises(ConfigError, match=r"invalid value for 'agent\.status_retry_polls'"):
        load_config(tmp_path)


def test_launch_backoff_seconds_zero_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + "\n[agent]\nlaunch_backoff_seconds = 0\n")
    with pytest.raises(ConfigError, match=r"invalid value for 'agent\.launch_backoff_seconds'"):
        load_config(tmp_path)


def test_max_launch_failures_zero_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + "\n[agent]\nmax_launch_failures = 0\n")
    with pytest.raises(ConfigError, match=r"invalid value for 'agent\.max_launch_failures'"):
        load_config(tmp_path)


def test_negative_item_minutes_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + "\n[agent]\nitem_minutes = -1\n")
    with pytest.raises(ConfigError, match=r"invalid value for 'agent\.item_minutes'"):
        load_config(tmp_path)


def test_item_minutes_zero_is_allowed(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + "\n[agent]\nitem_minutes = 0\n")
    cfg = load_config(tmp_path)
    assert cfg.item_minutes == 0


def test_launch_ok_codes_list_is_parsed(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + "\n[agent]\nlaunch_ok_codes = [0, 1]\n")
    cfg = load_config(tmp_path)
    assert cfg.launch_ok_codes == [0, 1]


def test_launch_ok_codes_not_a_list_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + "\n[agent]\nlaunch_ok_codes = 1\n")
    with pytest.raises(ConfigError, match=r"wrong type for 'agent\.launch_ok_codes'"):
        load_config(tmp_path)


def test_launch_ok_codes_with_non_integer_is_rejected(tmp_path: Path) -> None:
    _write(
        tmp_path,
        MINIMAL
        + """
[agent]
launch_ok_codes = [0, "1"]
""",
    )
    with pytest.raises(ConfigError, match=r"wrong type for 'agent\.launch_ok_codes'"):
        load_config(tmp_path)


def test_idle_ignore_replaced_in_run_toml(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + '\n[agent]\nidle_ignore = ["*.lcov", "scratch/*"]\n')
    cfg = load_config(tmp_path)
    assert cfg.idle_ignore == ["*.lcov", "scratch/*"]


def test_idle_ignore_empty_list_ignores_nothing(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + "\n[agent]\nidle_ignore = []\n")
    cfg = load_config(tmp_path)
    assert cfg.idle_ignore == []


def test_idle_ignore_not_a_list_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + '\n[agent]\nidle_ignore = "*.log"\n')
    with pytest.raises(ConfigError, match=r"wrong type for 'agent\.idle_ignore'"):
        load_config(tmp_path)


def test_idle_ignore_with_non_string_is_rejected(tmp_path: Path) -> None:
    _write(
        tmp_path,
        MINIMAL
        + """
[agent]
idle_ignore = ["*.log", 1]
""",
    )
    with pytest.raises(ConfigError, match=r"wrong type for 'agent\.idle_ignore'"):
        load_config(tmp_path)


def test_unknown_top_level_key(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + "\n[extra]\nfoo = 1\n")
    with pytest.raises(ConfigError, match="unknown key 'extra'"):
        load_config(tmp_path)


def test_unknown_section_key(tmp_path: Path) -> None:
    _write(tmp_path, '[run]\nname = "demo"\nrepo = "."\nbranchh = "x"\n\n[check]\ntest = ["x"]')
    with pytest.raises(ConfigError, match=r"unknown key 'run\.branchh'"):
        load_config(tmp_path)


def test_section_must_be_a_table(tmp_path: Path) -> None:
    _write(tmp_path, 'run = 5\n[check]\ntest = ["x"]')
    with pytest.raises(ConfigError, match="wrong type for 'run': expected a table"):
        load_config(tmp_path)


def test_config_error_is_a_value_error() -> None:
    assert issubclass(ConfigError, ValueError)
def test_hold_defaults_to_none(tmp_path: Path) -> None:
    """A run.toml without a hold key parses exactly as before and cfg.hold is None."""
    _write(tmp_path, MINIMAL)
    assert load_config(tmp_path).hold is None


def test_hold_relative_path_resolves_against_the_run_dir(tmp_path: Path) -> None:
    _write(
        tmp_path,
        '[run]\nname = "demo"\nrepo = "."\nhold = "hold"\n\n[check]\ntest = ["pytest", "-q"]',
    )
    assert load_config(tmp_path).hold == (tmp_path / "hold").resolve()


def test_hold_absolute_path_is_kept_as_given(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere" / "nightshift-hold"
    _write(
        tmp_path,
        f'[run]\nname = "demo"\nrepo = "."\nhold = "{target.as_posix()}"\n\n[check]\ntest = ["pytest", "-q"]',
    )
    assert load_config(tmp_path).hold == target.resolve()


def test_block_defaults_to_empty(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL)

    cfg = load_config(tmp_path)

    assert cfg.block == []


def test_block_pairs_load_from_file(tmp_path: Path) -> None:
    _write(
        tmp_path,
        MINIMAL + "\n[agent]\nblock = [['\\bsecretword\\b', 'the word is not for the agent']]\n",
    )

    cfg = load_config(tmp_path)

    assert cfg.block == [["\\bsecretword\\b", "the word is not for the agent"]]


def test_block_pattern_that_does_not_compile_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + "\n[agent]\nblock = [['[', 'oops']]\n")

    with pytest.raises(ConfigError, match=r"invalid value for 'agent\.block':"):
        load_config(tmp_path)


def test_block_pair_with_an_empty_part_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + "\n[agent]\nblock = [['x', '']]\n")

    with pytest.raises(ConfigError, match=r"wrong type for 'agent\.block\[0\]'"):
        load_config(tmp_path)


def test_block_that_is_not_a_list_of_pairs_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, MINIMAL + '\n[agent]\nblock = "nope"\n')

    with pytest.raises(ConfigError, match=r"wrong type for 'agent\.block'"):
        load_config(tmp_path)

