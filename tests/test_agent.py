"""Tests for the agent launch and status adapters."""

import subprocess
import sys
from pathlib import Path

import pytest

from nightshift.agent import (
    AgentError,
    _strip_ansi,
    append_launch_output,
    format_exit_code,
    is_running,
    last_launch_output_line,
    launch,
    session_id,
    stop,
    stop_fallback,
)
from nightshift.config import RunConfig


def _config(
    tmp_path: Path,
    launch: list[str] | None = None,
    status: list[str] | None = None,
    pattern: str = "running",
    stop_command: list[str] | None = None,
    session_pattern: str = "",
) -> RunConfig:
    """Build a config whose repo and commands live under tmp_path."""
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return RunConfig(
        name="agent-test",
        repo=repo,
        test=[sys.executable, "-c", "print('1 passed in 0.01s')"],
        launch=list(launch or []),
        status=list(status or []),
        running_pattern=pattern,
        stop=list(stop_command or []),
        session_pattern=session_pattern,
    )


def test_launch_replaces_message_placeholder(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        launch=[
            sys.executable,
            "-c",
            "import sys; open('launched.txt', 'w').write(sys.argv[1] + '|' + sys.argv[2])",
            "{message}",
            "x-{message}-y",
        ],
    )

    assert launch(config, "hello") == 0

    assert (config.repo / "launched.txt").read_text(encoding="utf-8") == "hello|x-hello-y"


def test_launch_returns_nonzero_exit_code(tmp_path: Path) -> None:
    config = _config(tmp_path, launch=[sys.executable, "-c", "import sys; sys.exit(7)"])

    assert launch(config, "hello") == 7


def test_launch_captures_output_into_gate_log(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        launch=[
            sys.executable,
            "-c",
            "import sys; print('stdout line'); print('stderr line', file=sys.stderr)",
        ],
    )
    run_dir = tmp_path / "run"

    assert launch(config, "hello", run_dir=run_dir) == 0

    # Both streams are captured into the .gate log instead of passing through to this terminal.
    text = (run_dir / ".gate" / "launch.log").read_text(encoding="utf-8")
    assert "stdout line" in text
    assert "stderr line" in text


def test_launch_without_run_dir_writes_no_log(tmp_path: Path) -> None:
    config = _config(tmp_path, launch=[sys.executable, "-c", "print('hello')"])

    assert launch(config, "hello") == 0

    # Without a run directory nothing is captured; no .gate appears anywhere.
    assert list(tmp_path.glob(".gate")) == []


def test_launch_strips_ansi_from_captured_output(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        launch=[sys.executable, "-c", "print('\x1b[31mred text\x1b[0m')"],
    )
    run_dir = tmp_path / "run"

    assert launch(config, "hello", run_dir=run_dir) == 0

    text = (run_dir / ".gate" / "launch.log").read_text(encoding="utf-8")
    assert "\x1b[" not in text
    assert "red text" in text


def test_append_launch_output_appends_under_timestamp_header(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"

    append_launch_output(run_dir, "first\n")
    append_launch_output(run_dir, "second")  # no trailing newline; one is added

    lines = (run_dir / ".gate" / "launch.log").read_text(encoding="utf-8").splitlines()
    assert sum(line.startswith("# ") for line in lines) == 2
    assert "first" in lines and "second" in lines


def test_last_launch_output_line_returns_last_non_empty_body_line(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"

    append_launch_output(run_dir, "old entry\n")
    append_launch_output(run_dir, "\x1b[32mgreen\x1b[0m\n\n")  # trailing blank line is skipped

    assert last_launch_output_line(run_dir) == "green"


def test_last_launch_output_line_without_file_is_none(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"

    assert last_launch_output_line(run_dir) is None


def test_strip_ansi_removes_escape_sequences() -> None:
    assert _strip_ansi("\x1b[31mred\x1b[0m and \x1b[1mbold\x1b[22m") == "red and bold"


def test_is_running_matches_pattern(tmp_path: Path) -> None:
    payload = '{"sessions":[{"id":1,"status":"running"}]}'
    config = _config(
        tmp_path,
        status=[sys.executable, "-c", f"print({payload!r})"],
        pattern='"status":"running"',
    )

    assert is_running(config) is True


def test_is_running_no_match(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        status=[sys.executable, "-c", "print('agent status: idle')"],
    )

    assert is_running(config) is False


def test_failed_status_check_is_unknown(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = _config(
        tmp_path,
        status=[sys.executable, "-c", "import sys; sys.exit(3)"],
    )

    assert is_running(config) is None
    err = capsys.readouterr().err
    assert "agent status command exited with code 3" in err


def test_quiet_failed_status_prints_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = _config(
        tmp_path,
        status=[sys.executable, "-c", "import sys; sys.exit(3)"],
    )

    assert is_running(config, quiet=True) is None
    err = capsys.readouterr().err
    assert err == ""


def test_status_timeout_is_unknown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import nightshift.agent as agent_module

    monkeypatch.setattr(agent_module, "_STATUS_TIMEOUT_SECONDS", 0.2)
    config = _config(
        tmp_path,
        status=[sys.executable, "-c", "import time; time.sleep(5)"],
    )

    assert is_running(config) is None
    err = capsys.readouterr().err
    assert "agent" in err.lower()


def test_missing_executable_is_unknown(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = _config(
        tmp_path,
        status=[str(tmp_path / "no-such-agent")],
    )

    assert is_running(config) is None
    err = capsys.readouterr().err
    assert "agent" in err.lower()


def test_format_exit_code_adds_hex_only_for_large_or_negative_codes() -> None:
    assert format_exit_code(3) == "3"
    assert format_exit_code(0x7FFFFFFF) == "2147483647"
    assert format_exit_code(3221225794) == "3221225794 (0xC0000142)"
    assert format_exit_code(-1073741502) == "-1073741502 (0xC0000142)"


@pytest.mark.skipif(not sys.platform.startswith("win"), reason="POSIX truncates exit codes to 8 bits")
def test_exit_code_above_int32_prints_hex(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = _config(
        tmp_path,
        # ExitProcess takes the full 32-bit code; sys.exit with a value this large gives -1 on some Python builds
        status=[
            sys.executable,
            "-c",
            "import ctypes; k = ctypes.windll.kernel32; k.ExitProcess.argtypes = [ctypes.c_uint]; "
            "k.ExitProcess(3221225794)",
        ],
    )

    assert is_running(config) is None
    err = capsys.readouterr().err
    assert "agent status command exited with code 3221225794 (0xC0000142)" in err


def test_launch_missing_config_raises(tmp_path: Path) -> None:
    with pytest.raises(AgentError, match=r"agent\.launch"):
        launch(_config(tmp_path), "hello")


def test_status_missing_config_raises(tmp_path: Path) -> None:
    with pytest.raises(AgentError, match=r"agent\.status"):
        is_running(_config(tmp_path))


def test_session_id_returns_group_of_first_match(tmp_path: Path) -> None:
    config = _config(tmp_path, session_pattern=r'"id":"([^"]+)"')
    output = '{"sessions":[{"id":"abc-123","status":"running"},{"id":"zzz"}]}'

    assert session_id(config, output) == "abc-123"


def test_session_id_without_match_is_none(tmp_path: Path) -> None:
    config = _config(tmp_path, session_pattern=r'"id":"([^"]+)"')

    assert session_id(config, "agent status: idle") is None


def test_session_id_on_empty_output_is_none(tmp_path: Path) -> None:
    config = _config(tmp_path, session_pattern=r'"id":"([^"]+)"')

    assert session_id(config, "") is None


def test_session_id_without_pattern_is_none(tmp_path: Path) -> None:
    config = _config(tmp_path)

    assert session_id(config, '{"id":"abc-123"}') is None


def test_stop_fills_session_placeholder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        stdout = '{"id":"abc-123","status":"running"}' if list(command) == ["fake-status"] else ""
        return subprocess.CompletedProcess(args=command, returncode=0, stdout=stdout)

    monkeypatch.setattr(subprocess, "run", fake_run)
    config = _config(
        tmp_path,
        status=["fake-status"],
        stop_command=["fake-stop", "--session-id", "{session}"],
        session_pattern=r'"id":"([^"]+)"',
    )

    stop(config)

    assert calls == [["fake-status"], ["fake-stop", "--session-id", "abc-123"]]


def test_stop_skips_when_no_session_id_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        stdout = "agent status: idle" if list(command) == ["fake-status"] else ""
        return subprocess.CompletedProcess(args=command, returncode=0, stdout=stdout)

    monkeypatch.setattr(subprocess, "run", fake_run)
    config = _config(
        tmp_path,
        status=["fake-status"],
        stop_command=["fake-stop", "--session-id", "{session}"],
        session_pattern=r'"id":"([^"]+)"',
    )

    stop(config)

    # The status command ran once more but the stop never did: no literal {session} reaches a process.
    assert calls == [["fake-status"]]
    err = capsys.readouterr().err
    assert "skipping stop" in err


def test_stop_with_placeholder_but_no_pattern_skips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    config = _config(tmp_path, stop_command=["fake-stop", "--session-id", "{session}"])

    stop(config)

    assert calls == []
    err = capsys.readouterr().err
    assert "skipping stop" in err


def test_stop_without_placeholder_runs_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    config = _config(tmp_path, status=["fake-status"], stop_command=["fake-stop", "--now"])

    stop(config)

    # No {session} in the command: it runs as before and no extra status check happens.
    assert calls == [["fake-stop", "--now"]]


def test_last_launch_output_line_reads_after_the_last_header(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    log = run_dir / ".gate" / "launch.log"
    log.parent.mkdir(parents=True)
    # An older entry's body must not leak into the newest one: only lines after the LAST "# " header count,
    # ANSI escapes are removed and a blank final line is skipped.
    log.write_text(
        "# 2026-12-16T10:00:00\nold entry output\n# 2026-12-16T11:00:00\n\x1b[31mred text\x1b[0m\n   \n",
        encoding="utf-8",
    )

    assert last_launch_output_line(run_dir) == "red text"


def test_last_launch_output_line_headers_and_blank_lines_only_is_none(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    log = run_dir / ".gate" / "launch.log"
    log.parent.mkdir(parents=True)
    # Two entries that each printed nothing but a header and blank lines: there is no output line at all.
    log.write_text("# 2026-12-16T10:00:00\n\n# 2026-12-16T11:00:00\n   \n", encoding="utf-8")

    assert last_launch_output_line(run_dir) is None


def test_stop_with_empty_config_runs_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    config = _config(tmp_path, status=["fake-status"])  # stop stays empty

    stop(config)

    # A run without agent.stop must not spawn any process at all.
    assert calls == []


def test_stop_fallback_empty_config_returns_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    config = _config(tmp_path)  # stop_fallback stays empty

    assert stop_fallback(config) is None
    assert calls == []


def test_stop_fallback_returns_exit_code_and_runs_in_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[list[str], object]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append((list(command), kwargs.get("cwd")))
        return subprocess.CompletedProcess(args=command, returncode=4)

    monkeypatch.setattr(subprocess, "run", fake_run)
    config = _config(tmp_path)
    config_fallback = RunConfig(
        name=config.name,
        repo=config.repo,
        test=config.test,
        stop_fallback=["lms", "unload"],
    )

    assert stop_fallback(config_fallback) == 4
    # The command runs as configured (no {session} substitution exists) inside the repo.
    assert seen == [(["lms", "unload"], config.repo)]


def test_stop_fallback_real_command_exit_code(tmp_path: Path) -> None:
    config = RunConfig(
        name="agent-test",
        repo=tmp_path,
        test=[sys.executable, "-c", "print('1 passed in 0.01s')"],
        stop_fallback=[sys.executable, "-c", "import sys; sys.exit(7)"],
    )

    assert stop_fallback(config) == 7


def test_stop_fallback_missing_program_returns_127_and_one_stderr_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = RunConfig(
        name="agent-test",
        repo=tmp_path,
        test=[sys.executable, "-c", "print('1 passed in 0.01s')"],
        stop_fallback=["nightshift-no-such-program-xyz", "--flag"],
    )

    assert stop_fallback(config) == 127
    lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert len(lines) == 1
    assert "agent stop fallback failed to start" in lines[0]
