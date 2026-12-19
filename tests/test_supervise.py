"""Tests for the supervise loop."""

import itertools
import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

import nightshift.agent as agent_module
import nightshift.git as git_module
import nightshift.guard as guard_module
import nightshift.supervise as supervise_module
from nightshift.cli import main
from nightshift.config import DEFAULT_IDLE_IGNORE, RunConfig
from nightshift.supervise import (
    _atomic_write,
    _lock_holder_pid,
    _pid_alive,
    _take_lock,
    describe_repo_change,
    filter_idle_fingerprint,
    mark_item_blocked,
    supervise,
    uncommitted_paths,
    unmark_item_blocked,
)


class Clock:
    """A fake clock whose sleep advances time by exactly the requested seconds."""

    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds
        self.sleeps.append(seconds)


_ITEMS_MD = """\
# Items for the supervise test

## first item
Do the first thing and tick it.

## second item
Do the second thing and tick it.
"""

_UNTICKED = "- [ ] T1. first item\n- [ ] T2. second item\n"
_TICKED = "- [x] T1. first item (1 passed in 0.01s)\n- [x] T2. second item (2 passed in 0.01s)\n"
_PARTIAL_TICKED = "- [x] T1. first item (1 passed in 0.01s)\n- [ ] T2. second item\n"




def _setup(
    tmp_path: Path,
    progress_text: str,
    max_sessions: int,
    *,
    idle_minutes: int = 60,
    item_minutes: int = 0,
    stop: list[str] | None = None,
    launch_backoff_seconds: int = 60,
    max_launch_failures: int = 6,
    branch: str = "",
) -> tuple[RunConfig, Path]:
    """Build a repo with a progress file and a run dir holding two items."""
    repo = tmp_path / "repo"
    run_dir = tmp_path / "run"
    repo.mkdir()
    run_dir.mkdir()
    (run_dir / "items.md").write_text(_ITEMS_MD, encoding="utf-8")
    (repo / "PROGRESS-sup.md").write_text(progress_text, encoding="utf-8")
    config = RunConfig(
        name="sup",
        repo=repo,
        test=[sys.executable, "-c", "print('1 passed in 0.01s')"],
        launch=["fake-launch"],
        status=["fake-status"],
        max_sessions=max_sessions,
        idle_minutes=idle_minutes,
        item_minutes=item_minutes,
        stop=list(stop or []),
        launch_backoff_seconds=launch_backoff_seconds,
        max_launch_failures=max_launch_failures,
        branch=branch,
    )
    return config, run_dir


def _expected_message(run_dir: Path) -> str:
    """The exact launch message for a two item run."""
    return (
        f"Read {run_dir.resolve().as_posix()}/00-start.md and follow it. "
        "Resume at the first item that is not ticked. "
        "Do NOT call attempt_completion until item 2 is done."
    )


def no_fingerprint(repo: Path) -> str | None:
    """Stand in for git.fingerprint where a test's repo is not a git repository."""
    return None


def no_git_dir(repo: Path) -> Path | None:
    """Stand in for git.git_dir where a test's repo is not a git repository."""
    return None


def test_supervise_finishes_when_progress_gets_ticked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    clock = Clock()
    calls = {"n": 0}
    launches: list[str] = []

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            (config.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] in (2, 3)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)

    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        launches.append(message)
        return 0

    monkeypatch.setattr(agent_module, "launch", fake_launch)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 0
    assert launches == [_expected_message(run_dir)]
    assert logs == [
        "launched the agent (exit 0)",
        "session 1 ended: 2/2 done, 0 blocked",
        "supervisor stops: all items done",
    ]


def test_supervise_points_an_installed_guard_hook_at_this_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A hook file an earlier run left behind would answer with that run's rules; supervise rewrites it once."""
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    hook = guard_module.install(config.repo, tmp_path / "other")  # a hook naming another run

    _agent_that_ticks_every_item(monkeypatch, config)

    logs: list[str] = []
    clock = Clock()
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 0
    assert logs[0] == "guard: now for this run"
    assert json.dumps(run_dir.resolve().as_posix()) in hook.read_text(encoding="utf-8")


def _scripted_untracked(results: list[set[str] | None]) -> Callable[[Path], set[str] | None]:
    """Stand in for git.untracked, returning each scripted result on the next call."""
    calls = {"n": 0}

    def untracked(repo: Path) -> set[str] | None:
        index = min(calls["n"], len(results) - 1)
        calls["n"] += 1
        return results[index]

    return untracked


def _agent_that_ticks_every_item(monkeypatch: pytest.MonkeyPatch, config: RunConfig) -> None:
    """The agent looks running for two polls and ticks every item at the third; then it has ended."""
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            (config.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] in (2, 3)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)


def test_supervise_notes_new_untracked_files_right_before_the_stop_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    clock = Clock()
    _agent_that_ticks_every_item(monkeypatch, config)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir,
        untracked=_scripted_untracked([{"inbox/"}, {"inbox/", "scratch_out.txt"}]),
    )

    assert code == 0
    # the note sits right before the stop line and nothing is logged after it
    assert logs == [
        "launched the agent (exit 0)",
        "session 1 ended: 2/2 done, 0 blocked",
        "left untracked: scratch_out.txt",
        "supervisor stops: all items done",
    ]


def test_supervise_no_untracked_note_when_nothing_new_appeared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    clock = Clock()
    _agent_that_ticks_every_item(monkeypatch, config)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir,
        untracked=_scripted_untracked([{"scratch_out.txt"}, {"scratch_out.txt"}]),
    )

    assert code == 0
    assert logs == [
        "launched the agent (exit 0)",
        "session 1 ended: 2/2 done, 0 blocked",
        "supervisor stops: all items done",
    ]


@pytest.mark.parametrize("results", [[None, {"scratch_out.txt"}], [{"inbox/"}, None]])
def test_supervise_no_untracked_note_when_either_read_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, results: list[set[str] | None]
) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    clock = Clock()
    _agent_that_ticks_every_item(monkeypatch, config)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir,
        untracked=_scripted_untracked(results),
    )

    assert code == 0
    assert logs == [
        "launched the agent (exit 0)",
        "session 1 ended: 2/2 done, 0 blocked",
        "supervisor stops: all items done",
    ]


def test_supervise_note_shows_the_first_five_of_many_new_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    clock = Clock()
    _agent_that_ticks_every_item(monkeypatch, config)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir,
        untracked=_scripted_untracked([set(), {"p1.txt", "p2.txt", "p3.txt", "p4.txt", "p5.txt", "p6.txt", "p7.txt"}]),
    )

    assert code == 0
    assert logs[-2] == "left untracked: p1.txt, p2.txt, p3.txt, p4.txt, p5.txt (and 2 more)"


def test_supervise_stops_at_max_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=2)
    clock = Clock()
    launches: list[str] = []

    monkeypatch.setattr(agent_module, "is_running", lambda cfg, quiet=False: False)

    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        launches.append(message)
        return 0

    monkeypatch.setattr(agent_module, "launch", fake_launch)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 1
    assert len(launches) == 2
    assert "stopped after 2 sessions" in logs[-1]


def test_supervise_stops_after_three_empty_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=10)
    clock = Clock()
    launches: list[str] = []
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool | None:
        # Each session starts (two failed polls then a running one) but never ticks an item.
        calls["n"] += 1
        return calls["n"] % 4 == 3

    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        launches.append(message)
        return 0

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", fake_launch)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 1
    # Three sessions ran and ended without progress; the fourth launch never happened.
    assert len(launches) == 3
    assert logs[-1] == "supervisor stops: agent stuck, no new item done three times in a row"


def test_supervise_does_not_launch_while_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=2)
    clock = Clock()
    events: list[str] = []
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        events.append("status")
        return calls["n"] <= 2

    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        events.append("launch")
        return 0

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", fake_launch)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 1
    assert events.count("launch") == 1
    # the first two status checks saw a running agent, so no relaunch happened then
    assert events.index("launch") > 2


def test_supervise_never_polls_faster_than_poll_seconds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=1)
    clock = Clock()
    times: list[float] = []
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        times.append(clock.time())
        return calls["n"] <= 2

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: None)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 1
    gaps = [b - a for a, b in itertools.pairwise(times)]
    # The very last poll is the shutdown confirmation right after the loop ended; it may follow the
    # previous check without a full interval. Every monitoring gap must respect poll_seconds.
    assert all(gap >= config.poll_seconds - 1e-9 for gap in gaps[:-1])


def test_grace_period_waits_for_agent_to_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 5:
            (config.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] in (4, 5)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 0
    assert logs == [
        "launched the agent (exit 0)",
        "session 1 ended: 2/2 done, 0 blocked",
        "supervisor stops: all items done",
    ]


def test_grace_period_logs_when_agent_never_starts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=2)
    clock = Clock()

    monkeypatch.setattr(agent_module, "is_running", lambda cfg, quiet=False: False)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 1
    # Every launch failed to start; the backoff doubled between sessions.
    assert logs.count("agent did not start") == 2
    assert clock.sleeps.count(60) == 1
    assert clock.sleeps.count(120) == 1


def test_fast_agent_that_finishes_before_any_poll_ends_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The agent never reports running: it finishes all the work before any poll sees it.
        calls["n"] += 1
        if calls["n"] == 3:
            (config.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return False

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 0
    # The finished work is treated as a normal session end: no relaunch and no backoff.
    assert "agent did not start" not in logs
    assert "session 1 ended: 2/2 done, 0 blocked" in logs
    assert logs[-1] == "supervisor stops: all items done"


def test_failed_start_backs_off_then_the_next_session_finishes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    clock = Clock()
    launches: list[str] = []
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool | None:
        calls["n"] += 1
        if calls["n"] == 8:
            (config.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] in (7, 8)

    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        launches.append(message)
        return 0

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", fake_launch)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 0
    # The first launch never came up and backed off; the second one finished the run.
    assert len(launches) == 2
    assert clock.sleeps.count(60) == 1


def test_repeated_failed_starts_end_with_exit_code_two(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=10)
    clock = Clock()
    launches: list[str] = []

    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        launches.append(message)
        return 0

    monkeypatch.setattr(agent_module, "is_running", lambda cfg, quiet=False: False)
    monkeypatch.setattr(agent_module, "launch", fake_launch)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 2
    # The default cap is six failed starts; the supervisor gives up and asks for a human.
    assert len(launches) == 6
    assert logs[-1] == "supervisor stops: agent cannot be launched after 6 tries"


def test_launch_code_in_ok_codes_is_logged_without_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    config = replace(config, launch_ok_codes=[0, 1])
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            (config.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] in (2, 3)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    # Cline exits with code 1 even when the session starts fine; [0, 1] keeps its output out of the log.
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 1)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 0
    # Every launch is logged with its exit code; an ok code adds no output line.
    assert logs == [
        "launched the agent (exit 1)",
        "session 1 ended: 2/2 done, 0 blocked",
        "supervisor stops: all items done",
    ]


def test_launch_code_outside_ok_codes_is_logged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            (config.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] in (2, 3)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    # The default ok codes are [0], so a launch that exits with code 1 is logged as before.
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 1)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 0
    # No .gate/launch.log exists (the fake launch writes none), so no output line follows.
    assert logs == ["launched the agent (exit 1)", "session 1 ended: 2/2 done, 0 blocked",
                    "supervisor stops: all items done"]


def test_launch_output_line_reaches_log_when_code_not_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            (config.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] in (2, 3)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)

    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        if run_dir is not None:
            agent_module.append_launch_output(run_dir, "\x1b[31mzen dispatch failed\x1b[0m\n")
        return 2

    monkeypatch.setattr(agent_module, "launch", fake_launch)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 0
    # The failing exit code pulls the last non-empty launch output line into the main log.
    assert logs[0] == "launched the agent (exit 2)"
    assert logs[1] == "launch output: zen dispatch failed"


def test_ok_launch_code_keeps_coloured_output_out_of_the_main_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    config = replace(config, launch_ok_codes=[0, 1])
    # The real agent.launch runs this command; it prints a coloured line and exits with code 1.
    config = replace(
        config,
        launch=[sys.executable, "-c", "import sys; print('\x1b[31mzen dispatch failed\x1b[0m'); sys.exit(1)"],
    )
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            (cfg.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] in (2, 3)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 0
    # An ok exit code keeps the launch output out of the main log entirely.
    assert logs == [
        "launched the agent (exit 1)",
        "session 1 ended: 2/2 done, 0 blocked",
        "supervisor stops: all items done",
    ]
    # The coloured line still lands in launch.log, stripped of its colour codes.
    text = (run_dir / ".gate" / "launch.log").read_text(encoding="utf-8")
    assert "zen dispatch failed" in text
    assert "\x1b[" not in text


def test_failing_launch_code_pulls_its_last_line_into_the_main_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    # The real agent.launch runs this command; it prints a coloured line and exits with code 2.
    config = replace(
        config,
        launch=[sys.executable, "-c", "import sys; print('\x1b[31mzen dispatch failed\x1b[0m'); sys.exit(2)"],
    )
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            (cfg.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] in (2, 3)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 0
    # The default ok codes are [0], so exit 2 is not ok and its last line reaches the main log.
    assert logs[0] == "launched the agent (exit 2)"
    assert logs[1] == "launch output: zen dispatch failed"


def test_launch_backoff_is_capped_at_fifteen_minutes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=10, launch_backoff_seconds=600, max_launch_failures=3)
    clock = Clock()

    monkeypatch.setattr(agent_module, "is_running", lambda cfg, quiet=False: False)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 2
    # The backoff doubles (600 then 1200) but never exceeds the fifteen minute cap.
    assert clock.sleeps.count(900) == 1
    assert all(s <= 900 for s in clock.sleeps)


def test_changing_fingerprint_never_triggers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5, idle_minutes=1)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 4:
            (config.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] <= 5

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    # A fingerprint that changes on every poll, even though the session runs
    # far longer than idle_minutes.
    def fingerprint(repo: Path) -> str:
        return f"fp-{calls['n']}"

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append, fingerprint=fingerprint,
        git_dir=no_git_dir
    )

    assert code == 0
    assert not any("agent looks stuck" in line for line in logs)


def test_unchanged_fingerprint_triggers_and_runs_stop_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5, idle_minutes=1, stop=["fake-stop"])
    clock = Clock()
    calls = {"n": 0}
    stops: list[RunConfig] = []

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        return calls["n"] <= 6

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    monkeypatch.setattr(agent_module, "stop", lambda cfg: stops.append(cfg))

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append, fingerprint=lambda repo: "same",
        git_dir=no_git_dir
    )

    assert code == 1
    # The stuck session was logged once and stopped exactly once...
    assert logs.count("agent looks stuck: no commit and no file change for 1 minutes") == 1
    assert len(stops) == 1
    # ...and every later launch failed to start, so the run ended at the session cap.
    assert logs[-1] == "supervisor stops: stopped after 5 sessions without finishing"


def test_unchanged_fingerprint_without_stop_only_logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=2, idle_minutes=1)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        return calls["n"] <= 4

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append, fingerprint=lambda repo: "same",
        git_dir=no_git_dir
    )

    assert code == 1
    # Without a stop command the supervisor only reports, says so once, and lets the session end.
    assert logs.count("agent looks stuck: no commit and no file change for 1 minutes") == 1
    assert (
        logs.count(
            "no stop command configured; the session keeps running and the supervisor keeps watching it"
        )
        == 1
    )
    assert "stopped after 2 sessions" in logs[-1]


def test_frozen_repo_is_reported_stuck_after_idle_minutes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=2, idle_minutes=1)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The agent keeps running the whole time while the repo stays frozen.
        calls["n"] += 1
        return calls["n"] <= 4

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    stop_times: list[float] = []
    monkeypatch.setattr(agent_module, "stop", lambda cfg: stop_times.append(clock.t))

    logs: list[str] = []
    stuck_at: list[float] = []

    def record(message: str) -> None:
        if message.startswith("agent looks stuck"):
            stuck_at.append(clock.t)
        logs.append(message)

    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=record, fingerprint=lambda repo: "same",
        git_dir=no_git_dir
    )

    assert code == 1
    # No stop command is configured, so nothing gets stopped; the idle clock starts at the first
    # readable fingerprint (t=30), so one minute is up at t=90 when the stuck line lands.
    assert stop_times == []
    assert stuck_at == [90.0]
    assert logs.count("agent looks stuck: no commit and no file change for 1 minutes") == 1


def test_stuck_without_stop_keeps_polling_until_the_item_limit_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=2, idle_minutes=1, item_minutes=2)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The agent keeps running on the first item while the repo stays frozen.
        calls["n"] += 1
        return calls["n"] <= 6

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    stops: list[RunConfig] = []
    monkeypatch.setattr(agent_module, "stop", lambda cfg: stops.append(cfg))

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append, fingerprint=lambda repo: "same",
        git_dir=no_git_dir
    )

    assert code == 1
    # With no stop command the stuck report does not wait for the session to end; it logs once and
    # keeps polling, so the item limit (two minutes) still blocks T1 at t=150.
    assert logs.count("agent looks stuck: no commit and no file change for 1 minutes") == 1
    assert (
        logs.count(
            "no stop command configured; the session keeps running and the supervisor keeps watching it"
        )
        == 1
    )
    assert logs.count("item T1 blocked by the supervisor after 2 minutes") == 1
    # The only stop call is the one from blocking T1, not from the stuck report.
    assert len(stops) == 1
    lines = (config.repo / "PROGRESS-sup.md").read_text(encoding="utf-8").splitlines()
    assert "- [ ] T1. first item BLOCKED" in lines


def test_item_limit_below_idle_blocks_the_item_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=2, idle_minutes=2, item_minutes=1, stop=["fake-stop"])
    config = replace(config, stop_settle_seconds=0)  # no watch after a stop: this test is about the two limits
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The agent keeps running on the first item while the repo stays frozen.
        calls["n"] += 1
        return calls["n"] <= 6

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    stops_at: list[float] = []
    monkeypatch.setattr(agent_module, "stop", lambda cfg: stops_at.append(clock.t))

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append, fingerprint=lambda repo: "same",
        git_dir=no_git_dir
    )

    assert code == 0
    # The item limit (one minute) fires before the idle limit (two minutes): T1 is blocked at t=90,
    # the stuck report lands at t=150, and T2 (next since t=120) hits its own one-minute window
    # on the poll after the stop-wait loop, so both items end up resolved.
    assert logs == [
        "item T1 blocked by the supervisor after 1 minutes",
        "agent looks stuck: no commit and no file change for 2 minutes",
        "item T2 blocked by the supervisor after 1 minutes",
        "session 1 ended: 0/2 done, 2 blocked",
        "supervisor stops: all items done",
    ]
    # One stop from each item block, one from the stuck report.
    assert stops_at == [90.0, 150.0, 180.0]
    lines = (config.repo / "PROGRESS-sup.md").read_text(encoding="utf-8").splitlines()
    assert "- [ ] T1. first item BLOCKED" in lines
    assert "- [ ] T2. second item BLOCKED" in lines


def test_item_limit_above_idle_reports_stuck_before_blocking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=2, idle_minutes=1, item_minutes=2, stop=["fake-stop"])
    config = replace(config, stop_settle_seconds=0)  # no watch after a stop: this test is about the two limits
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The agent keeps running on the first item while the repo stays frozen.
        calls["n"] += 1
        return calls["n"] <= 4

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    stops: list[RunConfig] = []
    monkeypatch.setattr(agent_module, "stop", lambda cfg: stops.append(cfg))

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append, fingerprint=lambda repo: "same",
        git_dir=no_git_dir
    )

    assert code == 1
    # The idle limit (one minute) fires before the item limit (two minutes), so nothing gets blocked.
    assert logs.count("agent looks stuck: no commit and no file change for 1 minutes") == 1
    assert not any("blocked by the supervisor" in line for line in logs)
    assert "BLOCKED" not in (config.repo / "PROGRESS-sup.md").read_text(encoding="utf-8")
    assert len(stops) == 1


def test_none_fingerprint_does_not_reset_the_idle_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=2, idle_minutes=1)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The agent keeps running while git fails on every other poll.
        calls["n"] += 1
        return calls["n"] <= 4

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    stop_times: list[float] = []
    monkeypatch.setattr(agent_module, "stop", lambda cfg: stop_times.append(clock.t))

    def fingerprint(repo: Path) -> str | None:
        # Odd polls stand in for a git failure; the readable ones never change.
        return "same" if calls["n"] % 2 == 0 else None

    logs: list[str] = []
    stuck_at: list[float] = []

    def record(message: str) -> None:
        if message.startswith("agent looks stuck"):
            stuck_at.append(clock.t)
        logs.append(message)

    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=record, fingerprint=fingerprint,
        git_dir=no_git_dir
    )

    assert code == 1
    # The failed polls must not restart the idle clock: one minute after the first readable
    # fingerprint (t=30) is t=90, and that is when the stuck line lands. No stop command is
    # configured, so nothing gets stopped.
    assert stop_times == []
    assert stuck_at == [90.0]
    assert logs.count("agent looks stuck: no commit and no file change for 1 minutes") == 1


def test_scratch_files_do_not_reset_the_idle_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=2, idle_minutes=1)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The agent keeps running the whole time while only scratch files appear.
        calls["n"] += 1
        return calls["n"] <= 4

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    def fingerprint(repo: Path) -> str:
        # After the first poll the agent writes coverage and a tmp file; both match idle_ignore.
        if clock.t < 60:
            return "aaa\n"
        return "aaa\n?? a.lcov\n?? .tmp_x\n"

    logs: list[str] = []
    stuck_at: list[float] = []

    def record(message: str) -> None:
        if message.startswith("agent looks stuck"):
            stuck_at.append(clock.t)
        logs.append(message)

    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=record, fingerprint=fingerprint,
        git_dir=no_git_dir
    )

    assert code == 1
    # The scratch lines are dropped before the idle comparison, so the clock keeps running from
    # the first readable fingerprint (t=30) and one minute is up at t=90.
    assert stuck_at == [90.0]
    assert logs.count("agent looks stuck: no commit and no file change for 1 minutes") == 1


def test_new_test_file_resets_the_idle_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5, idle_minutes=1)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The agent ticks both items when its new test file lands and ends one poll later.
        calls["n"] += 1
        if calls["n"] == 4:
            (config.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] <= 4

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    def fingerprint(repo: Path) -> str:
        # A new test file is real progress and must reset the idle clock.
        if clock.t < 60:
            return "aaa\n"
        return "aaa\n?? tests/test_new.py\n"

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append, fingerprint=fingerprint,
        git_dir=no_git_dir
    )

    assert code == 0
    # The change at t=60 resets the clock, so one minute is not up before the session ends.
    assert not any("agent looks stuck" in line for line in logs)


def test_tracked_log_file_change_resets_the_idle_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5, idle_minutes=1)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The agent ticks both items when the tracked file changes and ends one poll later.
        calls["n"] += 1
        if calls["n"] == 4:
            (config.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] <= 4

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    def fingerprint(repo: Path) -> str:
        # x.log is tracked, so its change counts even though *.log is in idle_ignore.
        if clock.t < 60:
            return "aaa\n"
        return "aaa\n M x.log\n"

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append, fingerprint=fingerprint,
        git_dir=no_git_dir
    )

    assert code == 0
    # Tracked files always count whatever their name, so the clock resets at t=60.
    assert not any("agent looks stuck" in line for line in logs)


def test_empty_idle_ignore_restores_the_old_behaviour(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=2, idle_minutes=1)
    config = replace(config, idle_ignore=[])
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The agent keeps running while only scratch files appear.
        calls["n"] += 1
        return calls["n"] <= 4

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    def fingerprint(repo: Path) -> str:
        if clock.t < 60:
            return "aaa\n"
        return "aaa\n?? a.lcov\n?? .tmp_x\n"

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append, fingerprint=fingerprint,
        git_dir=no_git_dir
    )

    assert code == 1
    # With idle_ignore = [] the scratch lines count as changes, so the clock resets at t=60 and one
    # minute is not up before the session ends: the old behaviour is restored.
    assert not any("agent looks stuck" in line for line in logs)
    assert logs[-1] == "supervisor stops: stopped after 2 sessions without finishing"


def test_repo_change_line_uses_the_filtered_view(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5, idle_minutes=90)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The agent ticks both items when the real file lands and keeps running one poll longer.
        calls["n"] += 1
        if calls["n"] == 142:
            (config.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] <= 143

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    def fingerprint(repo: Path) -> str:
        # Scratch files appear at once; the real file lands after seventy quiet minutes.
        if clock.t < 4230:
            return "aaa\n?? a.lcov\n"
        return "aaa\n?? a.lcov\n?? tests/test_new.py\n"

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append, fingerprint=fingerprint,
        git_dir=no_git_dir
    )

    assert code == 0
    # The scratch line is dropped from both fingerprints, so only the real file is reported.
    assert logs.count("repo changed after 70 minutes quiet: ?? tests/test_new.py") == 1
    assert not any("lcov" in line for line in logs)


def test_describe_repo_change_says_what_changed() -> None:
    # A moved HEAD is reported as such, whatever the status lines do.
    assert describe_repo_change("aaa\n M a.txt", "bbb\n?? b.txt") == "HEAD moved"
    # With the same HEAD, the porcelain lines that are new or gone are listed, new first.
    assert (
        describe_repo_change("aaa\n M a.txt\n?? b.txt", "aaa\n M a.txt\nM c.txt")
        == "M c.txt; ?? b.txt"
    )
    # More than three changed lines are cut to three with the rest counted.
    old = "aaa\n"
    new = "aaa\n M a.txt\n M b.txt\n?? c.txt\nA d.txt\nD e.txt\n"
    assert describe_repo_change(old, new) == " M a.txt;  M b.txt; ?? c.txt; and 2 more"
    # The same lines in another order still say something.
    assert describe_repo_change("aaa\n M a\n M b", "aaa\n M b\n M a") == (
        "the status text changed but no line is new or gone"
    )


def test_filter_idle_fingerprint_drops_matching_untracked_lines() -> None:
    fp = "aaa\n?? build/out.lcov\n?? .tmp_x\n?? tests/test_new.py\n M src/app.py\n?? notes.log\n"
    out = filter_idle_fingerprint(fp, DEFAULT_IDLE_IGNORE)
    # The lcov, tmp and log lines are gone; the new test file and the tracked change stay.
    assert out == "aaa\n?? tests/test_new.py\n M src/app.py\n"


def test_filter_idle_fingerprint_keeps_tracked_files_whatever_their_name() -> None:
    fp = "aaa\n M x.log\nM y.lcov\nD z.tmp\n?? w.log\n"
    out = filter_idle_fingerprint(fp, DEFAULT_IDLE_IGNORE)
    # Tracked changes always count; only the untracked log line is dropped.
    assert out == "aaa\n M x.log\nM y.lcov\nD z.tmp\n"


def test_filter_idle_fingerprint_matches_name_and_path() -> None:
    fp = "aaa\n?? scratch/keep.txt\n?? build/out.lcov\n?? keep.txt\n"
    # A bare name pattern matches the file name anywhere; a path pattern only its own prefix.
    assert filter_idle_fingerprint(fp, ["*.lcov"]) == "aaa\n?? scratch/keep.txt\n?? keep.txt\n"
    assert filter_idle_fingerprint(fp, ["scratch/*"]) == "aaa\n?? build/out.lcov\n?? keep.txt\n"


def test_filter_idle_fingerprint_empty_list_changes_nothing() -> None:
    fp = "aaa\n?? a.lcov\n M b.py\n"
    assert filter_idle_fingerprint(fp, []) == fp


def test_filter_idle_fingerprint_drops_new_scratch_names_with_defaults() -> None:
    # One line per added pattern; each must be dropped by DEFAULT_IDLE_IGNORE alone.
    fp = (
        "aaa\n"
        "?? tmp-v8cov5/\n"
        "?? tmp_notes.txt\n"
        "?? x-tmp-y\n"
        "?? .covtmp12345\n"
        "?? lcov-summary.txt\n"
        "?? probe.txt\n"
    )
    assert filter_idle_fingerprint(fp, DEFAULT_IDLE_IGNORE) == "aaa\n"


def test_filter_idle_fingerprint_keeps_real_new_tests_and_tracked_scratch_names() -> None:
    fp = "aaa\n?? tests/web/views-new.test.mjs\n M tmp-notes.txt\n"
    # The new test file is real progress; the tracked change counts even though its name matches
    # tmp-*.
    assert filter_idle_fingerprint(fp, DEFAULT_IDLE_IGNORE) == fp


def test_filter_idle_fingerprint_folder_line_matches_on_its_own_name() -> None:
    # The folder's own name matches tmp-* although the whole path does not start with it.
    assert filter_idle_fingerprint("aaa\n?? build/tmp-x/\n", ["tmp-*"]) == "aaa\n"
    # A folder whose own name does not match is kept.
    assert filter_idle_fingerprint("aaa\n?? build/keep/\n", ["tmp-*"]) == "aaa\n?? build/keep/\n"


def test_repo_change_after_a_quiet_stretch_is_logged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5, idle_minutes=90)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The agent ticks both items when the commit lands and keeps running one poll longer.
        calls["n"] += 1
        if calls["n"] == 142:
            (config.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] <= 143

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    # The repo is quiet for seventy minutes (HEAD aaa), then a commit lands and moves HEAD to bbb.
    def fingerprint(repo: Path) -> str:
        if clock.t < 4230:
            return "aaa\n M a.txt"
        return "bbb\n M a.txt"

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append, fingerprint=fingerprint,
        git_dir=no_git_dir
    )

    assert code == 0
    # The first readable fingerprint lands at t=30, so the change at t=4230 follows seventy quiet minutes.
    assert logs.count("repo changed after 70 minutes quiet: HEAD moved") == 1


def test_repo_change_before_ten_quiet_minutes_is_not_logged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The agent ticks both items when the commit lands and keeps running one poll longer.
        calls["n"] += 1
        if calls["n"] == 11:
            (config.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] <= 12

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    # The commit lands five minutes after the first readable fingerprint, below the ten minute mark.
    def fingerprint(repo: Path) -> str:
        if clock.t < 300:
            return "aaa\n M a.txt"
        return "bbb\n M a.txt"

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append, fingerprint=fingerprint,
        git_dir=no_git_dir
    )

    assert code == 0
    assert not any("repo changed" in line for line in logs)


class _FlushRecorder:
    """Stands in for stdout redirected to a file; records the content after every flush."""

    def __init__(self) -> None:
        self.content = ""
        self.snapshots: list[str] = []

    def write(self, text: str) -> int:
        self.content += text
        return len(text)

    def flush(self) -> None:
        self.snapshots.append(self.content)


def test_supervise_flushes_log_lines_through_main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    run_dir = tmp_path / "run"
    repo.mkdir()
    run_dir.mkdir()
    (run_dir / "items.md").write_text(_ITEMS_MD, encoding="utf-8")
    (repo / "PROGRESS-sup.md").write_text(_UNTICKED, encoding="utf-8")
    toml = f"""[run]
name = "sup"
repo = "{repo.as_posix()}"

[check]
test = [{sys.executable!r}, "-c", "print('1 passed in 0.01s')"]

[agent]
launch = ["fake-launch"]
status = ["fake-status"]
poll_seconds = 0
"""
    (run_dir / "run.toml").write_text(toml, encoding="utf-8")

    recorder = _FlushRecorder()
    monkeypatch.setattr(sys, "stdout", recorder)
    calls = {"n": 0}
    seen: list[str] = []

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 4:
            # We are still inside main(); the session one line must already be flushed.
            seen.extend(recorder.snapshots)
        if calls["n"] == 6:
            (cfg.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] in (2, 5)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    code = main(["supervise", str(run_dir)])

    assert code == 0
    # The session line reached the redirected stream while the process was still running.
    assert any("session 1 ended" in snapshot for snapshot in seen)


def test_supervise_copies_progress_to_gate_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            (cfg.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] in (2, 3)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 0
    copy = run_dir / ".gate" / "progress.md"
    assert copy.is_file()
    # The repo file was still there at session end, so it was read directly and the copy kept current.
    assert copy.read_text(encoding="utf-8") == _TICKED
    assert logs == [
        "launched the agent (exit 0)",
        "session 1 ended: 2/2 done, 0 blocked",
        "supervisor stops: all items done",
    ]


def test_supervise_uses_gate_copy_when_repo_progress_deleted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            (cfg.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        if calls["n"] == 4:
            # A normal cleanup step before merging removes the progress file.
            (cfg.repo / "PROGRESS-sup.md").unlink()
        return calls["n"] in (2, 3)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 0
    # The finished state survived the cleanup because the supervisor read its own copy.
    assert (run_dir / ".gate" / "progress.md").read_text(encoding="utf-8") == _TICKED
    assert logs.count("repo progress file missing; reading the .gate copy") == 1
    assert "session 1 ended: 2/2 done, 0 blocked" in logs
    assert logs[-1] == "supervisor stops: all items done"


def test_supervise_missing_progress_everywhere_means_not_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=2)
    (config.repo / "PROGRESS-sup.md").unlink()  # no repo file and no .gate copy yet
    clock = Clock()

    monkeypatch.setattr(agent_module, "is_running", lambda cfg, quiet=False: False)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 1
    # Nothing was copied because there was nothing to copy.
    assert not (run_dir / ".gate" / "progress.md").exists()
    for line in logs:
        if line.startswith("session"):
            assert "0/2 done" in line


def test_unknown_status_keeps_session_going_and_logs_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=1)
    clock = Clock()
    statuses = [None, None, True, False, False]  # the last one is consumed by the final wait for the agent to stop
    launches: list[str] = []

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool | None:
        return statuses.pop(0)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)

    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        launches.append(message)
        return 0

    monkeypatch.setattr(agent_module, "launch", fake_launch)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 1
    # The unknown polls did not end the session and did not trigger a launch; only the clean False ended it.
    assert launches == []
    assert statuses == []
    assert "agent status readable again after 2 failed polls" in logs
    assert not any("treating the session as ended" in line for line in logs)


def test_ten_unknown_statuses_end_the_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=1)
    clock = Clock()
    launches: list[str] = []

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool | None:
        return None

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)

    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        launches.append(message)
        return 0

    monkeypatch.setattr(agent_module, "launch", fake_launch)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 1
    assert launches == []
    assert logs.count("agent status unknown for 10 polls; treating the session as ended") == 1


def test_a_session_after_an_unknown_give_up_gets_a_fresh_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=2)
    clock = Clock()
    # Session 1: eleven unknowns end it. Session 2: running, one unknown, running again, then stopped.
    statuses = iter([None] * 11 + [True, None, True, False])

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool | None:
        return next(statuses, False)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    logs: list[str] = []
    supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    # Without the reset, session 2's first unknown poll would end it at once and never log the recovery.
    assert "agent status readable again after 1 failed polls" in logs


def test_finished_run_writes_a_timestamped_event_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool | None:
        calls["n"] += 1
        if calls["n"] == 4:
            (config.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return [None, None, True, False][calls["n"] - 1]

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 0
    events_path = run_dir / ".gate" / "supervise.jsonl"
    lines = events_path.read_text(encoding="utf-8").splitlines()
    # One event per logged line, in order; the stamps are the fake clock at each log call (polls of 30 s).
    stamp_60 = datetime.fromtimestamp(60).isoformat(timespec="seconds")
    stamp_90 = datetime.fromtimestamp(90).isoformat(timespec="seconds")
    assert [json.loads(line) for line in lines] == [
        {"t": stamp_60, "msg": "agent status readable again after 2 failed polls"},
        {"t": stamp_90, "msg": "session 1 ended: 2/2 done, 0 blocked"},
        {"t": stamp_90, "msg": "supervisor stops: all items done"},
    ]


def test_unwritable_gate_does_not_stop_the_supervisor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=1)
    (run_dir / ".gate").write_text("not a directory", encoding="utf-8")  # .gate as a file blocks every write into it
    clock = Clock()

    monkeypatch.setattr(agent_module, "is_running", lambda cfg, quiet=False: False)
    # The real launch runs and captures output; writing it to the blocked .gate must not raise.
    config = replace(config, launch=[sys.executable, "-c", "print('zen dispatch failed')"])

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 1
    # The supervisor kept running and logging even though .gate cannot hold the event log or the progress copy.
    assert "agent did not start" in logs
    assert logs[-1] == "supervisor stops: stopped after 1 sessions without finishing"


def _git_init(repo: Path) -> None:
    """Make repo a git repository so the supervisor lock has a home."""
    subprocess.run(
        ["git", "init", "-q"], cwd=repo, check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL
    )


def test_pid_alive_reports_the_current_process() -> None:
    assert _pid_alive(os.getpid())


def test_lock_exists_during_run_and_is_removed_after(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    _git_init(config.repo)
    lock_path = config.repo / ".git" / "nightshift-supervise.lock"
    clock = Clock()
    calls = {"n": 0}
    seen: dict[str, bool] = {}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            # We are still inside supervise(); the lock must be held right now.
            seen["during"] = lock_path.is_file()
            (cfg.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] in (2, 3)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    logs: list[str] = []
    code = supervise(config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append)

    assert code == 0
    assert seen["during"] is True
    assert not lock_path.exists()


def test_live_lock_refuses_to_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    _git_init(config.repo)
    other_pid = 4242  # any pid: the injected alive fake says it is running
    (config.repo / ".git" / "nightshift-supervise.lock").write_text(
        json.dumps({"pid": other_pid, "run": str(run_dir)}), encoding="utf-8"
    )
    clock = Clock()
    launches: list[str] = []

    monkeypatch.setattr(agent_module, "is_running", lambda cfg, quiet=False: False)

    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        launches.append(message)
        return 0

    monkeypatch.setattr(agent_module, "launch", fake_launch)

    logs: list[str] = []
    code = supervise(config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append, alive=lambda pid: True)

    assert code == 2
    # The supervisor must refuse before doing anything else.
    assert not launches
    assert logs == [
        f"another supervisor (pid {other_pid}) is running {run_dir!s}; refusing to start",
        # The lock file holds JSON, so no pid can be read from it; the reason stays generic.
        "supervisor stops: lock held by another supervisor",
    ]


def test_stale_lock_is_removed_and_taken_over(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    lock_path = config.repo / ".git" / "nightshift-supervise.lock"
    dead_pid = 4243  # any pid: the injected alive fake says it is gone
    _git_init(config.repo)
    lock_path.write_text(json.dumps({"pid": dead_pid, "run": str(run_dir)}), encoding="utf-8")
    clock = Clock()
    calls = {"n": 0}
    seen: dict[str, int] = {}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            # The stale lock must have been replaced with our own pid by now.
            seen["pid"] = json.loads(lock_path.read_text(encoding="utf-8"))["pid"]
            (cfg.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] in (2, 3)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    logs: list[str] = []
    code = supervise(config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append, alive=lambda pid: False)

    assert code == 0
    assert f"removing a stale supervisor lock (pid {dead_pid})" in logs
    assert seen["pid"] == os.getpid()


def test_take_lock_replaces_an_unreadable_lock(tmp_path: Path) -> None:
    """A lock that is not JSON, or JSON without a pid, counts as stale and gets replaced."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    lock_path = tmp_path / "nightshift-supervise.lock"

    for bad in ("not json", '{"run": "/some/run"}'):
        lock_path.write_text(bad, encoding="utf-8")
        logs: list[str] = []
        assert _take_lock(lock_path, run_dir, logs.append, lambda pid: True) is True
        assert logs == ["removing a stale supervisor lock (unreadable)"]
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        assert data["pid"] == os.getpid()
        assert data["run"] == run_dir.resolve().as_posix()


def test_take_lock_refuses_when_the_holder_is_alive(tmp_path: Path) -> None:
    """A lock whose pid is alive makes _take_lock return False and leaves the file exactly as it was."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    other_run = "/some/other/run"
    before = json.dumps({"pid": 4242, "run": other_run})
    lock_path = tmp_path / "nightshift-supervise.lock"
    lock_path.write_text(before, encoding="utf-8")

    logs: list[str] = []
    assert _take_lock(lock_path, run_dir, logs.append, lambda pid: True) is False
    assert logs == [f"another supervisor (pid 4242) is running {other_run}; refusing to start"]
    assert lock_path.read_text(encoding="utf-8") == before


def test_take_lock_replaces_a_dead_pid_lock(tmp_path: Path) -> None:
    """A lock whose pid is dead gets the '(pid N)' stale log line and the new lock holds us."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    lock_path = tmp_path / "nightshift-supervise.lock"
    lock_path.write_text(json.dumps({"pid": 4243, "run": str(run_dir)}), encoding="utf-8")

    logs: list[str] = []
    assert _take_lock(lock_path, run_dir, logs.append, lambda pid: False) is True
    assert logs == ["removing a stale supervisor lock (pid 4243)"]
    data = json.loads(lock_path.read_text(encoding="utf-8"))
    assert data["pid"] == os.getpid()
    assert data["run"] == run_dir.resolve().as_posix()


def test_take_lock_removes_the_tmp_file_when_replace_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When writing the new lock fails, the temp file is gone and the OSError propagates."""

    def failing_replace(self: Path, target: Path) -> None:
        raise OSError("replace failed")

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    lock_path = tmp_path / "nightshift-supervise.lock"

    monkeypatch.setattr(Path, "replace", failing_replace)
    with pytest.raises(OSError):
        _take_lock(lock_path, run_dir, lambda message: None, lambda pid: True)
    assert list(tmp_path.glob(f"{lock_path.name}.*.tmp")) == []


def test_lock_holder_pid_reads_a_plain_pid_file(tmp_path: Path) -> None:
    """_lock_holder_pid reads a plain pid file; anything unreadable gives None."""
    lock_path = tmp_path / "nightshift-supervise.lock"

    assert _lock_holder_pid(lock_path) is None  # missing file
    lock_path.write_text("abc", encoding="utf-8")
    assert _lock_holder_pid(lock_path) is None
    lock_path.write_text("123\n", encoding="utf-8")
    assert _lock_holder_pid(lock_path) == 123


def test_pid_alive_on_posix_maps_os_kill_results(monkeypatch: pytest.MonkeyPatch) -> None:
    """On POSIX, _pid_alive maps the os.kill outcome to True or False without ever killing anyone."""

    def no_such_process(pid: int, signal: int) -> None:
        raise ProcessLookupError

    def not_permitted(pid: int, signal: int) -> None:
        raise PermissionError

    def accepted(pid: int, signal: int) -> None:
        return None

    # The code checks sys.platform == "win32"; forcing another value enters the POSIX branch on any host.
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "kill", no_such_process)
    assert _pid_alive(4242) is False
    # A PermissionError means the pid exists but belongs to someone else.
    monkeypatch.setattr(os, "kill", not_permitted)
    assert _pid_alive(4243) is True
    monkeypatch.setattr(os, "kill", accepted)
    assert _pid_alive(4244) is True


def test_refuses_to_start_on_the_wrong_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5, branch="main")
    _git_init(config.repo)
    subprocess.run(
        ["git", "checkout", "-q", "-b", "feature"],
        cwd=config.repo,
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    clock = Clock()
    launches: list[str] = []

    monkeypatch.setattr(agent_module, "is_running", lambda cfg, quiet=False: False)

    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        launches.append(message)
        return 0

    monkeypatch.setattr(agent_module, "launch", fake_launch)

    logs: list[str] = []
    code = supervise(config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append)

    assert code == 2
    # The supervisor must refuse before taking the lock or launching anything.
    assert not launches
    assert not (config.repo / ".git" / "nightshift-supervise.lock").exists()
    assert logs == ["supervisor stops: repo is on branch feature, this run needs main"]


def test_starts_when_on_the_right_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5, branch="night")
    _git_init(config.repo)
    subprocess.run(
        ["git", "checkout", "-q", "-b", "night"],
        cwd=config.repo,
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            (config.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] in (2, 3)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    logs: list[str] = []
    code = supervise(config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append)

    assert code == 0
    assert logs == [
        "launched the agent (exit 0)",
        "session 1 ended: 2/2 done, 0 blocked",
        "supervisor stops: all items done",
    ]


def _git_commit(repo: Path, file_name: str, text: str, message: str) -> tuple[str, int]:
    """Commit one file in repo and return the commit's short hash and unix time."""
    (repo / file_name).write_text(text, encoding="utf-8")
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="nightshift test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="nightshift test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    subprocess.run(
        ["git", "add", file_name], cwd=repo, check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL
    )
    subprocess.run(
        ["git", "commit", "-q", "-m", message],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    result = subprocess.run(
        ["git", "log", "-1", "--format=%h %ct"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    short_hash, _, unix_time = result.stdout.strip().partition(" ")
    return short_hash, int(unix_time)


def _commit_bytes(repo: Path, file_name: str, data: bytes, message: str) -> None:
    """Commit one file with exact bytes so its line endings are the same on every platform."""
    (repo / file_name).write_bytes(data)
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="nightshift test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="nightshift test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    subprocess.run(
        ["git", "add", file_name],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        env=env,
    )
    subprocess.run(
        ["git", "commit", "-q", "-m", message],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )


def test_newly_ticked_items_record_their_commits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    _git_init(config.repo)
    # A base commit first: the run's range starts after it, so both item commits are inside.
    _git_commit(config.repo, "base.txt", "base", "chore: start")
    first_hash, first_time = _git_commit(
        config.repo, "one.txt", "one", f"{config.prefix}1: do the first thing"
    )
    second_hash, second_time = _git_commit(
        config.repo, "two.txt", "two", f"{config.prefix}2: do the second thing"
    )
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            (cfg.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] in (2, 3)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    logs: list[str] = []
    code = supervise(config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append)

    assert code == 0
    assert f"item {config.prefix}1 committed {first_hash} at {first_time}" in logs
    assert f"item {config.prefix}2 committed {second_hash} at {second_time}" in logs


def test_item_committed_before_the_run_is_not_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    _git_init(config.repo)
    # The item was committed before the run started: it is not in the run's range.
    _git_commit(config.repo, "one.txt", "one", f"{config.prefix}1: do the first thing")
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            (cfg.repo / "PROGRESS-sup.md").write_text(_PARTIAL_TICKED, encoding="utf-8")
        return calls["n"] in (2, 3)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    logs: list[str] = []
    code = supervise(config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append)

    assert code == 1
    # The pre-run commit is outside the range, so no item event may be logged for it.
    assert not any(f"item {config.prefix}1 committed" in line for line in logs)


def test_an_item_ticked_before_its_commit_is_recorded_once_the_commit_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    _git_init(config.repo)
    _git_commit(config.repo, "base.txt", "base", "chore: start")
    clock = Clock()
    calls = {"n": 0}
    hashes: dict[str, tuple[str, int]] = {}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        n = calls["n"]
        if n == 3:  # session 1 ends with T1 ticked but its commit not made yet
            (cfg.repo / "PROGRESS-sup.md").write_text(_PARTIAL_TICKED, encoding="utf-8")
        if n == 5:  # session 2: both commits land, then both are ticked
            hashes["1"] = _git_commit(cfg.repo, "one.txt", "one", f"{cfg.prefix}1: do the first thing")
            hashes["2"] = _git_commit(cfg.repo, "two.txt", "two", f"{cfg.prefix}2: do the second thing")
            (cfg.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return n in (2, 5)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    logs: list[str] = []
    code = supervise(config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append)

    assert code == 0
    first = [line for line in logs if line.startswith(f"item {config.prefix}1 committed")]
    assert first == [f"item {config.prefix}1 committed {hashes['1'][0]} at {hashes['1'][1]}"]


def test_no_item_limit_when_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=2)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The agent runs far longer than any limit would allow.
        calls["n"] += 1
        return calls["n"] <= 8

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    stops: list[RunConfig] = []
    monkeypatch.setattr(agent_module, "stop", lambda cfg: stops.append(cfg))

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 1
    progress_text = (config.repo / "PROGRESS-sup.md").read_text(encoding="utf-8")
    assert "BLOCKED" not in progress_text
    assert not any("blocked by the supervisor" in line for line in logs)
    assert stops == []


def test_item_past_the_limit_gets_blocked_and_logged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=3, item_minutes=1)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The agent keeps working on the first item until it has been next for a full minute.
        calls["n"] += 1
        return calls["n"] <= 5

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    stops: list[RunConfig] = []
    monkeypatch.setattr(agent_module, "stop", lambda cfg: stops.append(cfg))

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 1
    lines = (config.repo / "PROGRESS-sup.md").read_text(encoding="utf-8").splitlines()
    assert "- [ ] T1. first item BLOCKED" in lines
    assert "- [ ] T2. second item" in lines
    assert logs.count("item T1 blocked by the supervisor after 1 minutes") == 1


def test_item_clock_resets_when_the_next_item_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=1, item_minutes=1)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The first item is ticked mid-session; by the third poll a full minute has passed since
        # the run started, but only half of it on the second item. Without the reset the second
        # item would be blocked here.
        calls["n"] += 1
        if calls["n"] == 4:
            (cfg.repo / "PROGRESS-sup.md").write_text(_PARTIAL_TICKED, encoding="utf-8")
        return calls["n"] <= 5

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    stops: list[RunConfig] = []
    monkeypatch.setattr(agent_module, "stop", lambda cfg: stops.append(cfg))

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 1
    progress_text = (config.repo / "PROGRESS-sup.md").read_text(encoding="utf-8")
    assert "BLOCKED" not in progress_text
    assert not any("blocked by the supervisor" in line for line in logs)
    assert stops == []


def test_mark_item_blocked_appends_the_marker_once(tmp_path: Path) -> None:
    progress_file = tmp_path / "PROGRESS-T.md"
    progress_file.write_text(_UNTICKED, encoding="utf-8")
    mark_item_blocked(progress_file, "T", 1)
    lines = progress_file.read_text(encoding="utf-8").splitlines()
    assert "- [ ] T1. first item BLOCKED" in lines
    assert "- [ ] T2. second item" in lines
    # A second call must not double-mark the line.
    mark_item_blocked(progress_file, "T", 1)
    assert progress_file.read_text(encoding="utf-8").splitlines() == lines


def test_unmark_item_blocked_removes_the_marker(tmp_path: Path) -> None:
    progress_file = tmp_path / "PROGRESS-T.md"
    progress_file.write_text(_UNTICKED, encoding="utf-8")
    mark_item_blocked(progress_file, "T", 1)
    line = unmark_item_blocked(progress_file, "T", 1)
    assert line == "- [ ] T1. first item"
    lines = progress_file.read_text(encoding="utf-8").splitlines()
    assert "- [ ] T1. first item" in lines
    assert "- [ ] T2. second item" in lines


def test_unmark_item_blocked_leaves_an_unmarked_line_alone(tmp_path: Path) -> None:
    progress_file = tmp_path / "PROGRESS-T.md"
    progress_file.write_text(_UNTICKED, encoding="utf-8")
    assert unmark_item_blocked(progress_file, "T", 1) is None
    # A second call must not change the file either.
    assert unmark_item_blocked(progress_file, "T", 2) is None
    assert progress_file.read_text(encoding="utf-8").splitlines() == _UNTICKED.splitlines()


def test_unmark_item_blocked_missing_item_returns_none(tmp_path: Path) -> None:
    progress_file = tmp_path / "PROGRESS-T.md"
    progress_file.write_text(_UNTICKED, encoding="utf-8")
    assert unmark_item_blocked(progress_file, "T", 9) is None
    assert progress_file.read_text(encoding="utf-8").splitlines() == _UNTICKED.splitlines()


def test_mark_item_blocked_missing_file_returns_false_and_creates_nothing(tmp_path: Path) -> None:
    progress_file = tmp_path / "PROGRESS-T.md"
    assert mark_item_blocked(progress_file, "T", 1) is False
    # A missing file must not be created by the attempt, and no temp file may be left behind.
    assert list(tmp_path.iterdir()) == []


def test_mark_item_blocked_normal_file_returns_true_and_writes_the_marker(tmp_path: Path) -> None:
    progress_file = tmp_path / "PROGRESS-T.md"
    progress_file.write_text(_UNTICKED, encoding="utf-8")
    assert mark_item_blocked(progress_file, "T", 1) is True
    lines = progress_file.read_text(encoding="utf-8").splitlines()
    assert "- [ ] T1. first item BLOCKED" in lines
    assert "- [ ] T2. second item" in lines


def test_mark_and_unmark_leave_no_temp_file_behind(tmp_path: Path) -> None:
    progress_file = tmp_path / "PROGRESS-T.md"
    progress_file.write_text(_UNTICKED, encoding="utf-8")
    mark_item_blocked(progress_file, "T", 1)
    unmark_item_blocked(progress_file, "T", 1)
    leftovers = [path for path in tmp_path.iterdir() if path.name != "PROGRESS-T.md"]
    assert leftovers == []


def test_atomic_write_removes_the_tmp_file_when_replace_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the rename fails the temp file is removed and the OSError propagates; the target keeps its old content."""

    def failing_replace(self: Path, target: Path) -> None:
        raise OSError("replace failed")

    path = tmp_path / "progress.md"
    path.write_text("old", encoding="utf-8")

    monkeypatch.setattr(Path, "replace", failing_replace)
    with pytest.raises(OSError):
        _atomic_write(path, "new")
    assert path.read_text(encoding="utf-8") == "old"
    assert list(tmp_path.glob(f"{path.name}.*.tmp")) == []


def test_mark_item_blocked_write_failure_returns_false_and_leaves_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing write (here the rename raises OSError) gives False and leaves the progress file untouched."""

    def failing_replace(self: Path, target: Path) -> None:
        raise OSError("replace failed")

    progress_file = tmp_path / "PROGRESS-T.md"
    progress_file.write_text(_UNTICKED, encoding="utf-8")

    monkeypatch.setattr(Path, "replace", failing_replace)
    assert mark_item_blocked(progress_file, "T", 1) is False
    assert progress_file.read_text(encoding="utf-8") == _UNTICKED
    leftovers = [path for path in tmp_path.iterdir() if path.name != "PROGRESS-T.md"]
    assert leftovers == []


def test_item_limit_missing_progress_file_logs_once_and_blocks_when_it_comes_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=3, item_minutes=1)
    clock = Clock()
    calls = {"n": 0}
    progress_file = config.repo / "PROGRESS-sup.md"

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The agent keeps working on the first item. When the limit first fires (call 4) the
        # progress file is missing; it comes back at call 6, two failed polls later.
        calls["n"] += 1
        if calls["n"] == 2:
            progress_file.unlink()
        elif calls["n"] == 6:
            progress_file.write_text(_UNTICKED, encoding="utf-8")
        return calls["n"] <= 7

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    stops: list[RunConfig] = []
    monkeypatch.setattr(agent_module, "stop", lambda cfg: stops.append(cfg))

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 1
    # The missing file is reported once per item, not on every poll: the limit fires while the
    # file is gone at two consecutive polls but only the first failure is logged.
    assert logs.count("could not block T1: progress file missing; trying again next poll") == 1
    # Once the file is back the limit blocks as usual, with exactly one stop call.
    assert logs.count("item T1 blocked by the supervisor after 1 minutes") == 1
    assert len(stops) == 1
    lines = (config.repo / "PROGRESS-sup.md").read_text(encoding="utf-8").splitlines()
    assert "- [ ] T1. first item BLOCKED" in lines




def test_already_blocked_item_is_not_stopped_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    progress = "- [ ] T1. first item BLOCKED\n- [ ] T2. second item\n"
    config, run_dir = _setup(tmp_path, progress, max_sessions=5, item_minutes=1)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The agent works on the second item until it has been next for a full minute.
        calls["n"] += 1
        return calls["n"] <= 5

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    stops: list[RunConfig] = []
    monkeypatch.setattr(agent_module, "stop", lambda cfg: stops.append(cfg))

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    # Both items are resolved (one pre-blocked, one blocked by the supervisor), so the run ends.
    assert code == 0
    lines = (config.repo / "PROGRESS-sup.md").read_text(encoding="utf-8").splitlines()
    assert "- [ ] T1. first item BLOCKED" in lines
    assert "- [ ] T2. second item BLOCKED" in lines
    # Only the second item was blocked by the supervisor; the pre-blocked one is not touched.
    assert logs.count("item T2 blocked by the supervisor after 1 minutes") == 1
    assert len(stops) == 1

    assert len(stops) == 1




def test_a_done_item_is_never_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5, item_minutes=1)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The first item is ticked mid-session; the agent then stalls on the second one until it
        # passes the limit. More than a minute has passed since the run started when that happens.
        calls["n"] += 1
        if calls["n"] == 4:
            (cfg.repo / "PROGRESS-sup.md").write_text(_PARTIAL_TICKED, encoding="utf-8")
        return calls["n"] <= 6

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    stops: list[RunConfig] = []
    monkeypatch.setattr(agent_module, "stop", lambda cfg: stops.append(cfg))

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    # The second item is blocked and both items are resolved, so the run ends. Only the current
    # item carries the marker; the done first item keeps its line exactly as it was ticked.
    assert code == 0
    lines = (config.repo / "PROGRESS-sup.md").read_text(encoding="utf-8").splitlines()
    assert "- [x] T1. first item (1 passed in 0.01s)" in lines
    assert "- [ ] T2. second item BLOCKED" in lines
    assert logs.count("item T2 blocked by the supervisor after 1 minutes") == 1
    assert len(stops) == 1


def _git_dirty_repo(tmp_path: Path) -> tuple[RunConfig, Path]:
    """A real git repo with one committed tracked file plus a run dir holding two unticked items."""
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    _git_init(config.repo)
    _git_commit(config.repo, "one.txt", "one", "chore: start")
    return config, run_dir


def test_uncommitted_paths_lists_modified_tracked_files_only(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_init(repo)
    _git_commit(repo, "one.txt", "one", "T1: first item")
    (repo / "stray.txt").write_text("new", encoding="utf-8")  # untracked: does not count
    assert uncommitted_paths(repo) == []
    (repo / "one.txt").write_text("changed", encoding="utf-8")
    assert uncommitted_paths(repo) == ["one.txt"]


def test_uncommitted_paths_skips_ignored_paths_and_non_repos(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_init(repo)
    _git_commit(repo, "one.txt", "one", "T1: first item")
    # The progress file is committed with each item and edited after every one, so it never counts as dirty work.
    _git_commit(repo, "PROGRESS-sup.md", "- [ ] T1. first item\n", "T2: tick the progress file")
    (repo / "PROGRESS-sup.md").write_text("- [x] T1. first item\n", encoding="utf-8")
    (repo / "one.txt").write_text("changed", encoding="utf-8")
    assert uncommitted_paths(repo, ignore=("PROGRESS-sup.md",)) == ["one.txt"]
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "a.txt").write_text("x", encoding="utf-8")
    # git cannot answer in a directory that is not a repository; the finish check must count it clean.
    assert uncommitted_paths(plain) == []


def test_uncommitted_paths_ignores_line_ending_only_changes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_init(repo)
    _commit_bytes(repo, "one.txt", b"one\ntwo\n", "T1: first item")
    (repo / "one.txt").write_bytes(b"one\r\ntwo\r\n")  # same words, CRLF endings only
    logs: list[str] = []
    assert uncommitted_paths(repo, log=logs.append) == []
    assert logs == ["ignored line-ending-only changes: one.txt"]
    (repo / "one.txt").write_bytes(b"one\ntwo\nthree\n")  # a real content change counts again
    assert uncommitted_paths(repo, log=logs.append) == ["one.txt"]


def test_uncommitted_paths_logs_at_most_three_ignored_names(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_init(repo)
    for name in ("a.txt", "b.txt", "c.txt", "d.txt"):
        _commit_bytes(repo, name, b"one\ntwo\n", f"T1: add {name}")
    for name in ("a.txt", "b.txt", "c.txt", "d.txt"):
        (repo / name).write_bytes(b"one\r\ntwo\r\n")  # CRLF endings only
    logs: list[str] = []
    assert uncommitted_paths(repo, log=logs.append) == []
    assert logs == ["ignored line-ending-only changes: a.txt; b.txt; c.txt"]


def test_uncommitted_paths_returns_empty_when_run_git_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git that cannot answer (run_git raises OSError) counts as clean: an empty list and nothing logged."""

    def boom(repo: Path, *args: str) -> None:
        raise OSError("git exploded")

    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(git_module, "run_git", boom)
    logs: list[str] = []
    assert uncommitted_paths(repo, log=logs.append) == []
    assert logs == []


def test_finished_clean_repo_returns_zero_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _git_dirty_repo(tmp_path)
    clock = Clock()
    calls = {"n": 0}
    launches: list[str] = []

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            (cfg.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] in (2, 3)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        launches.append(message)
        return 0

    monkeypatch.setattr(agent_module, "launch", fake_launch)

    logs: list[str] = []
    code = supervise(config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append)

    # A clean finished tree ends the run at once; no extra session is launched.
    assert code == 0
    assert launches == [_expected_message(run_dir)]
    assert logs == [
        "launched the agent (exit 0)",
        "session 1 ended: 2/2 done, 0 blocked",
        "supervisor stops: all items done",
    ]


def test_finished_dirty_repo_gets_exactly_one_more_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _git_dirty_repo(tmp_path)
    (config.repo / "one.txt").write_text("changed", encoding="utf-8")  # ticked work left uncommitted
    clock = Clock()
    calls = {"n": 0}
    launches: list[str] = []

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            (cfg.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        if calls["n"] == 5:
            # The extra session commits the work of the last ticked item.
            _git_commit(cfg.repo, "one.txt", "changed", f"{cfg.prefix}1: first item")
        return calls["n"] in (2, 3, 5)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        launches.append(message)
        return 0

    monkeypatch.setattr(agent_module, "launch", fake_launch)

    logs: list[str] = []
    code = supervise(config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append)

    assert code == 0
    assert len(launches) == 2
    assert (
        launches[1]
        == "All items are ticked in PROGRESS-sup.md but its work is not committed. "
        "Commit the work of the last ticked item now: stage only that item's files and "
        "PROGRESS-sup.md, then stop."
    )
    assert logs == [
        "launched the agent (exit 0)",
        "session 1 ended: 2/2 done, 0 blocked",
        "every item is ticked but the repo has uncommitted changes: one.txt",
        "launched the agent (exit 0)",
        "supervisor stops: all items done",
    ]


def test_extra_session_that_starts_slowly_is_waited_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _git_dirty_repo(tmp_path)
    (config.repo / "one.txt").write_text("changed", encoding="utf-8")  # ticked work left uncommitted
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            (cfg.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        if calls["n"] == 6:
            _git_commit(cfg.repo, "one.txt", "changed", f"{cfg.prefix}1: first item")
        # poll 5 is the extra session not showing up yet: a slow start, not an ended session
        return calls["n"] in (2, 3, 6)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    logs: list[str] = []
    code = supervise(config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append)

    assert code == 0
    assert "still uncommitted after one more session; a human should look" not in logs


def test_still_dirty_after_extra_session_returns_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _git_dirty_repo(tmp_path)
    (config.repo / "one.txt").write_text("changed", encoding="utf-8")  # ticked work left uncommitted
    clock = Clock()
    calls = {"n": 0}
    launches: list[str] = []

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            (cfg.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] in (2, 3, 5)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        launches.append(message)
        return 0

    monkeypatch.setattr(agent_module, "launch", fake_launch)

    logs: list[str] = []
    code = supervise(config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append)

    # The extra session ran but committed nothing; the supervisor gives up with a human-facing line.
    assert code == 1
    assert len(launches) == 2
    assert logs[-1] == "supervisor stops: still uncommitted after one more session"


def test_untracked_file_alone_does_not_count_as_dirty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _git_dirty_repo(tmp_path)
    (config.repo / "stray.txt").write_text("new", encoding="utf-8")  # untracked only
    clock = Clock()
    calls = {"n": 0}
    launches: list[str] = []

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            (cfg.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        return calls["n"] in (2, 3)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        launches.append(message)
        return 0

    monkeypatch.setattr(agent_module, "launch", fake_launch)

    logs: list[str] = []
    code = supervise(config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append)

    # Untracked lines do not count as uncommitted work; the run ends at once with no extra session.
    assert code == 0
    assert launches == [_expected_message(run_dir)]
    assert logs == [
        "launched the agent (exit 0)",
        "session 1 ended: 2/2 done, 0 blocked",
        "supervisor stops: all items done",
    ]


# --- every exit path ends with one final "supervisor stops:" line ---------------


def test_crash_in_the_loop_logs_a_traceback_and_reraises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    clock = Clock()

    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        raise RuntimeError("boom")

    monkeypatch.setattr(agent_module, "launch", fake_launch)
    monkeypatch.setattr(agent_module, "is_running", lambda cfg, quiet=False: False)
    monkeypatch.setattr(agent_module, "status_output", lambda cfg, quiet=False: None)

    logs: list[str] = []
    with pytest.raises(RuntimeError, match="boom"):
        supervise(
            config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
            fingerprint=no_fingerprint, git_dir=no_git_dir
        )

    # The crash is logged with its traceback and the final line says why the supervisor stopped.
    assert any("Traceback (most recent call last):" in line for line in logs)
    assert any("RuntimeError: boom" in line for line in logs)
    assert logs[-1] == "supervisor stops: crashed: RuntimeError: boom"


# --- the hold file: another program claims the machine and supervise gets out of the way ----


def _hold_setup(tmp_path: Path, config: RunConfig) -> tuple[RunConfig, Path]:
    """A copy of config with a hold path inside tmp_path; the hold file itself is not created."""
    return replace(config, hold=tmp_path / "hold"), tmp_path / "hold"


def test_supervise_exits_at_once_when_the_hold_file_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another program already claimed the machine: supervise exits 3 before any session starts."""
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    config, hold = _hold_setup(tmp_path, config)
    hold.write_text("claimed by another program\n", encoding="utf-8")

    clock = Clock()
    launches: list[str] = []

    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        launches.append(message)
        return 0

    monkeypatch.setattr(agent_module, "is_running", lambda cfg, quiet=False: False)
    monkeypatch.setattr(agent_module, "launch", fake_launch)

    # A real lock directory so the run's supervisor lock is taken; it must be released on the way out.
    gitdir = tmp_path / "gitdir"
    gitdir.mkdir()
    taken_paths: list[Path] = []
    existed_after_take: list[bool] = []
    real_take_lock = supervise_module._take_lock

    def spy_take_lock(
        path: Path, rd: Path, log: Callable[[str], None], alive: Callable[[int], bool]
    ) -> bool:
        taken = real_take_lock(path, rd, log, alive)
        taken_paths.append(path)
        existed_after_take.append(path.is_file())
        return taken

    monkeypatch.setattr(supervise_module, "_take_lock", spy_take_lock)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=lambda repo: gitdir, untracked=lambda repo: set(),
    )

    assert code == 3
    assert launches == []  # no session ever started
    assert logs == [
        f"hold file present: {hold}",
        "supervisor stops: on hold, run supervise again when the file is gone",
    ]
    # The lock was taken for this run and released again before supervise returned.
    assert existed_after_take == [True]
    assert not taken_paths[0].exists()


def test_supervise_stops_a_running_session_when_the_hold_file_appears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hold file appears mid-session: agent.stop is called once and supervise exits 3."""
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)
    config, hold = _hold_setup(tmp_path, config)  # the hold file does not exist yet

    clock = Clock()
    launches: list[str] = []
    calls = {"n": 0}
    stopped = {"count": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        if stopped["count"]:
            return False  # after the stop command ran, the agent is gone
        calls["n"] += 1
        if calls["n"] == 1:
            return False  # top of the loop: nothing running yet, so a session launches
        hold.write_text("claimed by another program\n", encoding="utf-8")
        return True  # every later poll sees a live agent and a present hold file

    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        launches.append(message)
        return 0

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", fake_launch)
    monkeypatch.setattr(
        agent_module, "stop", lambda cfg: stopped.__setitem__("count", stopped["count"] + 1)
    )

    # A real lock directory and a spy on the lock so the test can see the lock released on the way out.
    gitdir = tmp_path / "gitdir"
    gitdir.mkdir()
    taken_paths: list[Path] = []
    real_take_lock = supervise_module._take_lock

    def spy_take_lock(
        path: Path, rd: Path, log: Callable[[str], None], alive: Callable[[int], bool]
    ) -> bool:
        taken = real_take_lock(path, rd, log, alive)
        taken_paths.append(path)
        return taken

    monkeypatch.setattr(supervise_module, "_take_lock", spy_take_lock)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=lambda repo: gitdir, untracked=lambda repo: set(),
    )

    assert code == 3
    assert launches == [_expected_message(run_dir)]
    assert stopped["count"] == 1  # agent.stop called exactly once
    assert logs == [
        "launched the agent (exit 0)",
        f"hold file appeared: {hold}",
        "supervisor stops: on hold, run supervise again when the file is gone",
    ]  # exactly one final line
    # The lock was taken for this run and released again before supervise returned.
    assert len(taken_paths) == 1
    assert not taken_paths[0].exists()


def test_supervise_does_not_start_a_second_session_while_the_hold_file_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hold file exists by the time a second session would start; supervise exits 3 instead."""
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5)  # two items: a second session would follow
    config, hold = _hold_setup(tmp_path, config)

    clock = Clock()
    launches: list[str] = []
    stopped = {"count": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        return False  # the agent never stays up; every poll sees it ended

    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        launches.append(message)
        hold.write_text("claimed by another program\n", encoding="utf-8")  # while session one wraps up
        return 0

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", fake_launch)
    monkeypatch.setattr(
        agent_module, "stop", lambda cfg: stopped.__setitem__("count", stopped["count"] + 1)
    )

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir, untracked=lambda repo: set(),
    )

    assert code == 3
    # Only session one launched; the second message found the hold file in place and stopped instead.
    assert launches == [_expected_message(run_dir)]
    # The agent already ended before the check ran, so there is no session left to stop: only a note.
    assert stopped["count"] == 0
    assert any(line.startswith(f"hold file present: {hold}") for line in logs)
    assert logs[-1] == "supervisor stops: on hold, run supervise again when the file is gone"


def test_fatal_exit_stops_a_running_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=10, stop=["fake-stop"])
    config = replace(config, session_pattern=r"session (\d+)")  # so the leftover check can name the session
    clock = Clock()
    stops: list[RunConfig] = []

    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        return 7  # outside the ok codes and never starts

    monkeypatch.setattr(agent_module, "launch", fake_launch)
    monkeypatch.setattr(agent_module, "is_running", lambda cfg, quiet=False: False)
    monkeypatch.setattr(agent_module, "status_output", lambda cfg, quiet=False: "session 42 running")
    monkeypatch.setattr(agent_module, "stop", lambda cfg: stops.append(cfg))

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 2
    # The still running session was stopped before the final line.
    assert len(stops) == 1
    assert "stopped the agent session 42 before exiting" in logs
    assert logs[-1] == "supervisor stops: agent cannot be launched after 6 tries"


def test_fatal_exit_without_stop_warns_that_the_agent_may_still_be_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=10)  # no stop command configured
    config = replace(config, session_pattern=r"session (\d+)")  # so the warning can name the session
    clock = Clock()

    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        return 7

    monkeypatch.setattr(agent_module, "launch", fake_launch)
    monkeypatch.setattr(agent_module, "is_running", lambda cfg, quiet=False: False)
    monkeypatch.setattr(agent_module, "status_output", lambda cfg, quiet=False: "session 42 running")

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 2
    # With no stop command there is nothing to run; the supervisor warns instead.
    assert "agent may still be running: session 42" in logs
    assert logs[-1] == "supervisor stops: agent cannot be launched after 6 tries"


def test_max_sessions_exit_keeps_polling_until_the_agent_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=2)
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # Sessions end on polls 2 and 4; afterwards the agent reports running until poll 7.
        calls["n"] += 1
        return calls["n"] not in (2, 4, 7)

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append,
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 1
    # The supervisor kept checking until the agent stopped before logging the final line.
    assert calls["n"] == 7
    assert logs[-1] == "supervisor stops: stopped after 2 sessions without finishing"


# --- the quiet watch after a stop ---------------------------------------------------------


def test_stop_watch_logs_one_change_line_and_runs_the_fallback_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=1, idle_minutes=1, stop=["fake-stop"])
    config = replace(config, stop_fallback=["fake-fallback"])
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        # The session ends on the first status poll after the watch returns.
        calls["n"] += 1
        return calls["n"] <= 4

    def scripted_fingerprint(repo: Path) -> str:
        # Frozen until t=120, one move at t=120 and a second silent move at t=160; quiet after that.
        if clock.t < 120:
            return "HEAD-1"
        if clock.t < 160:
            return "HEAD-2"
        return "HEAD-3"

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    stops_at: list[float] = []
    fallback_calls: list[RunConfig] = []
    monkeypatch.setattr(agent_module, "stop", lambda cfg: stops_at.append(clock.t))
    def fake_stop_fallback(cfg: RunConfig) -> int:
        fallback_calls.append(cfg)
        return 3

    monkeypatch.setattr(agent_module, "stop_fallback", fake_stop_fallback)

    stamped: list[tuple[float, str]] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=lambda m: stamped.append((clock.t, m)),
        fingerprint=scripted_fingerprint, git_dir=no_git_dir
    )

    assert code == 1
    # The idle limit stops the session at t=90; the watch samples every ten seconds. The first change
    # (t=120) gets its one line and runs agent.stop_fallback once with exit code 3; the second change
    # (t=160) logs nothing more, and a full quiet window after it ends the watch silently at t=220.
    # One last status poll thirty seconds later closes the session at t=250.
    assert stops_at == [90.0]
    assert fallback_calls == [config]
    assert stamped == [
        (90.0, "agent looks stuck: no commit and no file change for 1 minutes"),
        (120.0, "the agent still writes after the stop: HEAD moved"),
        (120.0, "ran the stop fallback (exit 3)"),
        (250.0, "session 1 ended: 0/2 done, 0 blocked"),
        (250.0, "supervisor stops: stopped after 1 sessions without finishing"),
    ]


def test_stop_watch_without_a_fallback_says_so_and_keeps_watching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=1, idle_minutes=1, stop=["fake-stop"])
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        return calls["n"] <= 4

    def scripted_fingerprint(repo: Path) -> str:
        # Frozen until t=120, then one move and quiet for the rest of the run.
        return "HEAD-1" if clock.t < 120 else "HEAD-2"

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    monkeypatch.setattr(agent_module, "stop", lambda cfg: None)
    fallback_calls: list[RunConfig] = []
    def fake_stop_fallback(cfg: RunConfig) -> int:
        fallback_calls.append(cfg)
        return 3

    monkeypatch.setattr(agent_module, "stop_fallback", fake_stop_fallback)

    stamped: list[tuple[float, str]] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=lambda m: stamped.append((clock.t, m)),
        fingerprint=scripted_fingerprint, git_dir=no_git_dir
    )

    assert code == 1
    # With no stop_fallback configured the change still gets its one line, followed by the notice that
    # there is nothing to run; the watch then keeps going and ends silently after one quiet window
    # (t=120 + 60 = t=180), and one last status poll closes the session at t=210. The empty config
    # means agent.stop_fallback is never called.
    assert fallback_calls == []
    assert stamped == [
        (90.0, "agent looks stuck: no commit and no file change for 1 minutes"),
        (120.0, "the agent still writes after the stop: HEAD moved"),
        (120.0, "no stop_fallback configured; waiting until the repo is quiet"),
        (210.0, "session 1 ended: 0/2 done, 0 blocked"),
        (210.0, "supervisor stops: stopped after 1 sessions without finishing"),
    ]


def test_stop_watch_gives_up_after_ten_windows_when_the_repo_never_settles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=1, idle_minutes=1, stop=["fake-stop"])
    config = replace(config, stop_fallback=["fake-fallback"])
    clock = Clock()
    calls = {"n": 0}
    counter = itertools.count(1)

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        return calls["n"] <= 4

    def scripted_fingerprint(repo: Path) -> str:
        # Frozen until t=100, then a different fingerprint on every single read.
        if clock.t < 100:
            return "HEAD-1"
        return f"WIP-{next(counter)}"

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    stops_at: list[float] = []
    fallback_calls: list[RunConfig] = []
    monkeypatch.setattr(agent_module, "stop", lambda cfg: stops_at.append(clock.t))
    def fake_stop_fallback(cfg: RunConfig) -> int:
        fallback_calls.append(cfg)
        return 3

    monkeypatch.setattr(agent_module, "stop_fallback", fake_stop_fallback)

    stamped: list[tuple[float, str]] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=lambda m: stamped.append((clock.t, m)),
        fingerprint=scripted_fingerprint, git_dir=no_git_dir
    )

    assert code == 1
    # The stop lands at t=90 and every ten-second sample differs from the last, so no window ever
    # completes. The first change (t=100) logs once and runs the fallback once; after a total of
    # ten windows (600 seconds) the watch gives up with its one line at t=690, and one last status
    # poll closes the run at t=720.
    assert stops_at == [90.0]
    assert len(fallback_calls) == 1  # never again, however many changes follow
    assert stamped == [
        (90.0, "agent looks stuck: no commit and no file change for 1 minutes"),
        (100.0, "the agent still writes after the stop: HEAD moved"),
        (100.0, "ran the stop fallback (exit 3)"),
        (690.0, "the repo is still changing after the stop; going on anyway"),
        (720.0, "session 1 ended: 0/2 done, 0 blocked"),
        (720.0, "supervisor stops: stopped after 1 sessions without finishing"),
    ]


def test_stop_watch_treats_an_unreadable_repo_as_quiet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(
        tmp_path, _UNTICKED, max_sessions=1, idle_minutes=60, item_minutes=1, stop=["fake-stop"]
    )
    clock = Clock()
    calls = {"n": 0}

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        calls["n"] += 1
        return calls["n"] <= 4

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    stops_at: list[float] = []
    monkeypatch.setattr(agent_module, "stop", lambda cfg: stops_at.append(clock.t))

    stamped: list[tuple[float, str]] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=lambda m: stamped.append((clock.t, m)),
        fingerprint=no_fingerprint, git_dir=no_git_dir
    )

    assert code == 1
    # The item limit blocks T1 at t=90 (its window opened on the first poll at t=30). During the watch
    # git stays unable to answer: a None fingerprint counts as unchanged, so without evidence of
    # movement there is nothing to wait for -- one silent settle window and the watch returns at 150.
    assert stops_at == [90.0]
    assert stamped == [
        (90.0, "item T1 blocked by the supervisor after 1 minutes"),
        (150.0, "session 1 ended: 0/2 done, 1 blocked"),
        (150.0, "supervisor stops: stopped after 1 sessions without finishing"),
    ]


@pytest.mark.parametrize(("stop", "settle"), [(["fake-stop"], 0), ([], 60)])
def test_no_stop_watch_when_it_is_off_or_there_is_no_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: list[str], settle: int
) -> None:
    """Settle seconds of 0 or an empty agent.stop: no extra sleep and no extra fingerprint, as before the watch."""
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=1, item_minutes=1, stop=stop)
    config = replace(config, stop_settle_seconds=settle)
    clock = Clock()
    polls = itertools.count(1)
    monkeypatch.setattr(agent_module, "is_running", lambda cfg, quiet=False: next(polls) <= 4)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    monkeypatch.setattr(agent_module, "stop", lambda cfg: None)
    reads: list[float] = []

    def counted(repo: Path) -> str:
        reads.append(clock.t)
        return f"HEAD-{len(reads)}"

    logs: list[str] = []
    supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append, fingerprint=counted, git_dir=no_git_dir
    )

    assert "item T1 blocked by the supervisor after 1 minutes" in logs
    assert set(clock.sleeps) == {30}
    assert reads == sorted(set(reads))  # never two reads at the same moment
    assert not any("after the stop" in line or "stop_fallback" in line for line in logs)


def test_a_fatal_exit_also_checks_that_the_stop_worked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=5, max_launch_failures=1, stop=["fake-stop"])
    config = replace(config, stop_fallback=["fake-fallback"], running_pattern="RUNNING", status=["fake-status"])
    clock = Clock()
    monkeypatch.setattr(agent_module, "is_running", lambda cfg, quiet=False: False)
    monkeypatch.setattr(agent_module, "status_output", lambda cfg, quiet=False: "RUNNING")
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    stopped: list[float] = []
    monkeypatch.setattr(agent_module, "stop", lambda cfg: stopped.append(clock.t))
    monkeypatch.setattr(agent_module, "stop_fallback", lambda cfg: 0)

    logs: list[str] = []
    code = supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append, git_dir=no_git_dir,
        fingerprint=lambda repo: "late write" if stopped and clock.t > stopped[0] else "quiet",
    )

    assert code == 2
    assert logs[-4:] == [
        "the agent still writes after the stop: HEAD moved",
        "ran the stop fallback (exit 0)",
        "stopped the agent session None before exiting",
        "supervisor stops: agent cannot be launched after 1 tries",
    ]


def test_stop_watch_ignores_scratch_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A log file that appears after the stop is scratch output, not an agent that still works."""
    config, run_dir = _setup(tmp_path, _UNTICKED, max_sessions=1, item_minutes=1, stop=["fake-stop"])
    clock = Clock()
    polls = itertools.count(1)
    monkeypatch.setattr(agent_module, "is_running", lambda cfg, quiet=False: next(polls) <= 4)
    monkeypatch.setattr(agent_module, "launch", lambda cfg, message, run_dir=None: 0)
    monkeypatch.setattr(agent_module, "stop", lambda cfg: None)

    logs: list[str] = []
    supervise(
        config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append, git_dir=no_git_dir,
        fingerprint=lambda repo: "HEAD\n?? run.log\n" if clock.t > 100 else "HEAD\n",
    )

    assert "item T1 blocked by the supervisor after 1 minutes" in logs
    assert not any("after the stop" in line for line in logs)


def test_the_hold_file_also_stops_the_extra_commit_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every item is ticked with work left uncommitted, and another program claims the machine: no extra session."""
    config, run_dir = _git_dirty_repo(tmp_path)
    config, hold = _hold_setup(tmp_path, config)
    (config.repo / "one.txt").write_text("changed", encoding="utf-8")
    clock = Clock()
    polls = itertools.count(1)
    launches: list[str] = []

    def fake_is_running(cfg: RunConfig, quiet: bool = False) -> bool:
        poll = next(polls)
        if poll == 3:
            (cfg.repo / "PROGRESS-sup.md").write_text(_TICKED, encoding="utf-8")
        if poll == 4:
            hold.write_text("claimed by another program\n", encoding="utf-8")  # the session has just ended
        return poll in (2, 3)

    def fake_launch(cfg: RunConfig, message: str, run_dir: Path | None = None) -> int:
        launches.append(message)
        return 0

    monkeypatch.setattr(agent_module, "is_running", fake_is_running)
    monkeypatch.setattr(agent_module, "launch", fake_launch)

    logs: list[str] = []
    code = supervise(config, run_dir, sleep=clock.sleep, now=clock.time, log=logs.append)

    assert code == 3
    assert launches == [_expected_message(run_dir)]
    assert logs[-3:] == [
        "every item is ticked but the repo has uncommitted changes: one.txt",
        f"hold file present: {hold}",
        "supervisor stops: on hold, run supervise again when the file is gone",
    ]
    assert (config.repo / "one.txt").read_text(encoding="utf-8") == "changed"
