"""Tests for the nightshift command line interface."""

import io
import json
import os
import shutil
import subprocess
import sys
import tomllib
from datetime import datetime
from pathlib import Path

import pytest

import nightshift.cli as cli_module
from nightshift.cli import main
from nightshift.config import load_config


def _make_run(tmp_path: Path, repo: Path, test: list[str] | None = None) -> Path:
    """Create a run dir whose config points at repo with prefix N."""
    if test is None:
        test = ["pytest"]
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    # json.dumps, not repr: a Python repr is single-quoted, and TOML single-quoted
    # strings are literal, so backslashes in Windows paths would survive unescaped.
    (run_dir / "run.toml").write_text(
        f'[run]\nname = "st"\nrepo = "{repo.as_posix()}"\nprefix = "N"\n[check]\ntest = {json.dumps(test)}\n',
        encoding="utf-8",
    )
    return run_dir


def _queue_run(base: Path, repo: Path, n: int) -> Path:
    """Create a minimal numbered run dir for queue tests; supervise is always faked."""
    run_dir = base / f"run{n}"
    run_dir.mkdir()
    (run_dir / "run.toml").write_text(
        f'[run]\nname = "st"\nrepo = "{repo.as_posix()}"\nprefix = "N"\n[check]\ntest = ["pytest"]\n',
        encoding="utf-8",
    )
    return run_dir


def _git(repo: Path, *args: str) -> None:
    """Run one git command in repo and fail the test when it errors."""
    result = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"


def test_status_prints_progress_gate_and_commits(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("x", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "first commit")

    run_dir = _make_run(tmp_path, repo)
    (repo / "PROGRESS-st.md").write_text(
        "- [x] N1. first item\n- [ ] N2. second item BLOCKED\n- [ ] N3. third item\n", encoding="utf-8"
    )
    gate_dir = run_dir / ".gate"
    gate_dir.mkdir()
    (gate_dir / "log").write_text("collected 1 item\n= 1 passed in 0.01s =\n", encoding="utf-8")
    (gate_dir / "done").write_text("0\n", encoding="utf-8")

    assert main(["status", str(run_dir)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "st: 1/3 done"
    assert "blocked: N2" in lines
    assert "next: N3 third item" in lines
    assert "last gate: exit 0: 1 passed in 0.01s" in lines
    assert any(line.endswith(" first commit") for line in lines)


def test_status_without_progress_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)

    assert main(["status", str(run_dir)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "st: 0/0 done"
    assert "blocked: none" in lines
    assert "next: none" in lines
    assert "last gate: none" in lines
    assert lines[-1].startswith("commits:")


def test_status_notes_the_hold_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """status prints an on-hold line only while the hold file exists; unset or absent stay silent."""
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)
    hold = tmp_path / "hold"

    assert main(["status", str(run_dir)]) == 0  # no hold configured: no line at all
    lines = capsys.readouterr().out.splitlines()
    assert not any("on hold" in line for line in lines)

    toml_path = run_dir / "run.toml"
    text = toml_path.read_text(encoding="utf-8")
    toml_path.write_text(text.replace("[check]", f'hold = "{hold.as_posix()}"\n[check]'), encoding="utf-8")

    assert main(["status", str(run_dir)]) == 0  # hold set but absent: still no line
    lines = capsys.readouterr().out.splitlines()
    assert not any("on hold" in line for line in lines)

    hold.write_text("claimed by another program\n", encoding="utf-8")
    assert main(["status", str(run_dir)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert f"on hold: {hold.resolve()}" in lines

    # --json carries the same fact as the "hold" key: the path while it exists, null when absent.
    toml_path.write_text(
        text.replace("[check]", 'hold = ""\n[check]'), encoding="utf-8"
    )
    assert main(["status", str(run_dir), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["hold"] is None

    toml_path.write_text(
        text.replace("[check]", f'hold = "{hold.as_posix()}"\n[check]'), encoding="utf-8"
    )
    assert main(["status", str(run_dir), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["hold"] == str(hold.resolve())


def _write_copy(run_dir: Path, text: str) -> Path:
    """Write .gate/progress.md in run dir and return its path."""
    gate_dir = run_dir / ".gate"
    gate_dir.mkdir()
    copy = gate_dir / "progress.md"
    copy.write_text(text, encoding="utf-8")
    return copy


def test_status_reads_a_finished_gate_copy(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """finish refreshes the .gate copy before cleanup takes the repo file; status still counts it."""
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)
    _write_copy(run_dir, "- [x] N1. first item\n- [x] N2. second item\n")

    assert main(["status", str(run_dir)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "st: 2/2 done (finished)"
    assert "blocked: none" in lines
    assert "next: none" in lines

    # --json carries the same numbers, marked as coming from the copy
    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["from_copy"] is True
    assert payload["total"] == 2
    assert payload["done"] == [1, 2]


def test_status_reads_a_half_finished_gate_copy(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A run that stopped before finishing leaves a copy; status counts it and says the file is missing."""
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)
    _write_copy(run_dir, "- [x] N1. first item\n- [ ] N2. second item\n")

    assert main(["status", str(run_dir)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "st: 1/2 done (progress file missing)"
    assert "next: N2 second item" in lines

    # --json carries the same numbers and the next item, marked as coming from the copy
    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["from_copy"] is True
    assert payload["next_item"] == 2


def test_status_prefers_the_repo_file_over_a_stale_copy(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The repo file wins whenever both are there; a stale copy never overrides live counts."""
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)
    (repo / "PROGRESS-st.md").write_text("- [x] N1. first item\n- [ ] N2. second item\n", encoding="utf-8")
    # a copy from an older, fully ticked version of the same run: it must be ignored entirely
    _write_copy(run_dir, "- [x] N1. first item\n- [x] N2. second item\n- [x] N3. third item\n")

    assert main(["status", str(run_dir)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "st: 1/2 done"  # no suffix: the numbers come from the repo file

    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["from_copy"] is False
    assert payload["total"] == 2


def test_status_json_with_progress(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("x", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "first commit")

    run_dir = _make_run(tmp_path, repo)
    (repo / "PROGRESS-st.md").write_text(
        "- [x] N1. first item\n- [ ] N2. second item BLOCKED\n- [ ] N3. third item\n", encoding="utf-8"
    )
    gate_dir = run_dir / ".gate"
    gate_dir.mkdir()
    (gate_dir / "log").write_text("collected 1 item\n= 1 passed in 0.01s =\n", encoding="utf-8")
    (gate_dir / "done").write_text("0\n", encoding="utf-8")

    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {
        "name",
        "total",
        "done",
        "blocked",
        "next_item",
        "next_title",
        "current_minutes",
        "gate",
        "commits",
        "events",
        "left_untracked",
        "supervisor_running",
        "repo_lock_run",
        "updated",
        "hold",
        # W2: the JSON carries the same numbers as text plus from_copy, true only when they come
        # from .gate/progress.md because cleanup removed the repo progress file
        "from_copy",
    }
    assert payload["name"] == "st"
    assert payload["total"] == 3
    assert payload["done"] == [1]
    assert payload["blocked"] == [2]
    assert payload["next_item"] == 3
    assert payload["next_title"] == "third item"
    assert payload["gate"] == "pass"
    commits = payload["commits"]
    assert len(commits) == 1
    assert commits[0]["subject"] == "first commit"
    assert len(commits[0]["hash"]) > 0
    assert payload["events"] == []
    assert payload["current_minutes"] is None
    # no lock file and no event lines: the supervisor is not running and nothing was updated
    assert payload["supervisor_running"] is False
    assert payload["updated"] is None
    # run.toml sets no hold: the key is present and null, text mode prints nothing extra
    assert payload["hold"] is None


def test_status_json_fresh_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)

    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {
        "name",
        "total",
        "done",
        "blocked",
        "next_item",
        "next_title",
        "current_minutes",
        "gate",
        "commits",
        "events",
        "left_untracked",
        "supervisor_running",
        "repo_lock_run",
        "updated",
        "hold",
        # W2: same key as every other status --json payload; false here because no repo file and no copy exist
        "from_copy",
    }
    assert payload["name"] == "st"
    assert payload["total"] == 0
    assert payload["done"] == []
    assert payload["blocked"] == []
    assert payload["next_item"] is None
    assert payload["next_title"] is None
    assert payload["gate"] == "none"
    assert payload["commits"] == []
    assert payload["current_minutes"] is None
    assert payload["events"] == []
    # no lock file and no event lines: the supervisor is not running and nothing was updated
    assert payload["supervisor_running"] is False
    assert payload["repo_lock_run"] is None
    assert payload["updated"] is None
    # run.toml sets no hold: the key is present and null
    assert payload["hold"] is None
    # neither a repo file nor a copy exists here, so the numbers are empty and not from a copy
    assert payload["from_copy"] is False


def _dead_pid() -> int:
    """Return the pid of a process that has already exited, like the lock tests in test_finish.py."""
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def test_status_reports_this_runs_own_live_supervisor_as_running(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A live lock naming this run dir must report running in text and JSON."""
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    run_dir = _make_run(tmp_path, repo)
    # A live lock naming THIS run dir; the pid is this test process, so it is alive.
    (repo / ".git" / "nightshift-supervise.lock").write_text(
        json.dumps({"pid": os.getpid(), "run": str(run_dir)}), encoding="utf-8"
    )

    assert main(["status", str(run_dir)]) == 0
    out = capsys.readouterr().out
    # This run's own lock is the running case.
    assert "supervisor: running" in out

    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["supervisor_running"] is True
    # The holder's path, exactly as the lock file names it.
    assert payload["repo_lock_run"] == str(run_dir)


def test_status_reports_another_runs_live_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A live lock from another run must name that run and report supervisor_running false with repo_lock_run set."""
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    other_run = tmp_path / "other-run"
    other_run.mkdir()
    run_dir = _make_run(tmp_path, repo)
    # A live lock naming a different run dir; the pid is this test process, so it is alive.
    (repo / ".git" / "nightshift-supervise.lock").write_text(
        json.dumps({"pid": os.getpid(), "run": str(other_run)}), encoding="utf-8"
    )

    assert main(["status", str(run_dir)]) == 0
    out = capsys.readouterr().out
    # The other run's path must appear in the supervisor line.
    assert f"supervisor: not running (the repo is locked by another run: {other_run})" in out

    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["supervisor_running"] is False
    assert payload["repo_lock_run"] == str(other_run)


def test_status_json_repo_lock_run_is_null_without_a_live_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no live lock the JSON must report repo_lock_run null and supervisor_running false."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    run_dir = _make_run(tmp_path, repo)

    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["supervisor_running"] is False
    assert payload["repo_lock_run"] is None


def test_status_reports_an_old_lock_as_running(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An old lock without a run key must report running (the safe answer) and repo_lock_run null."""
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    run_dir = _make_run(tmp_path, repo)
    # An old nightshift wrote a lock with no run key; the pid is this test process, so it is alive.
    (repo / ".git" / "nightshift-supervise.lock").write_text(
        json.dumps({"pid": os.getpid()}), encoding="utf-8"
    )

    assert main(["status", str(run_dir)]) == 0
    out = capsys.readouterr().out
    # The safe answer is to say running rather than guess wrongly.
    assert "supervisor: running" in out

    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["supervisor_running"] is True
    # An unknown holder has no path to name.
    assert payload["repo_lock_run"] is None


def test_status_reports_a_dead_pid_as_not_running(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A lock whose pid is dead must report not running and repo_lock_run null."""
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    other_run = tmp_path / "other-run"
    other_run.mkdir()
    run_dir = _make_run(tmp_path, repo)
    # A lock with a dead pid; it counts as no live lock.
    (repo / ".git" / "nightshift-supervise.lock").write_text(
        json.dumps({"pid": _dead_pid(), "run": str(other_run)}), encoding="utf-8"
    )

    assert main(["status", str(run_dir)]) == 0
    out = capsys.readouterr().out
    # Exact line: a dead pid must not produce a locked-by-another-run line.
    lines = out.splitlines()
    assert "supervisor: not running" in lines

    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["supervisor_running"] is False
    assert payload["repo_lock_run"] is None


def test_version_flag_prints_version_and_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])
    assert excinfo.value.code == 0
    assert "nightshift 0.37.0" in capsys.readouterr().out


def test_gate_start_and_wait_via_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    fast = [sys.executable, "-c", "pass"]
    run_dir = _make_run(tmp_path, repo, test=fast)
    assert main(["gate", "start", str(run_dir)]) == 0
    out = capsys.readouterr().out
    assert "GATE STARTED" in out
    assert f"nightshift gate wait {run_dir} 1" in out
    # the child finishes at once; wait blocks until done, then reports no summary line
    assert main(["gate", "wait", str(run_dir), "1"]) == 1
    out = capsys.readouterr().out
    assert "no pytest summary line" in out


def test_gate_start_passes_extra_args_after_double_dash(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    fast = [sys.executable, "-c", "pass"]
    run_dir = _make_run(tmp_path, repo, test=fast)
    assert main(["gate", "start", str(run_dir), "--", "--durations=25"]) == 0
    capsys.readouterr()
    mode_lines = (run_dir / ".gate" / "mode").read_text(encoding="utf-8").splitlines()
    assert mode_lines[1] == f"{fast[0]} -c pass --durations=25"


def test_gate_start_without_double_dash_keeps_the_test_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    fast = [sys.executable, "-c", "pass"]
    run_dir = _make_run(tmp_path, repo, test=fast)
    assert main(["gate", "start", str(run_dir)]) == 0
    capsys.readouterr()
    mode_lines = (run_dir / ".gate" / "mode").read_text(encoding="utf-8").splitlines()
    assert mode_lines[1] == f"{fast[0]} -c pass"


def test_gate_file_via_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    fast = [sys.executable, "-c", "pass"]
    run_dir = _make_run(tmp_path, repo, test=fast)
    assert main(["gate", "file", str(run_dir), "tests/test_x.py", "nightshift.x"]) == 0
    out = capsys.readouterr().out
    assert "GATE STARTED" in out


def test_gate_with_missing_config_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    assert main(["gate", "wait", str(empty), "1"]) == 1
    err = capsys.readouterr().err
    assert "error:" in err


def test_no_command_prints_help_and_returns_two(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    assert "usage:" in capsys.readouterr().out


def test_init_then_build_works_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run_dir = tmp_path / "run"
    assert main(["init", str(run_dir)]) == 0
    init_out = capsys.readouterr().out
    assert (run_dir / "run.toml").is_file()
    assert (run_dir / "items.md").is_file()
    assert "run.toml" in init_out
    assert "items.md" in init_out

    assert main(["build", str(run_dir)]) == 0
    build_out = capsys.readouterr().out
    for name in ("00-start.md", "item-01.md", "item-02.md", "checklist.txt"):
        assert (run_dir / name).is_file()
        assert any(name in line for line in build_out.splitlines())


def test_init_refuses_existing_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run_dir = tmp_path / "run"
    assert main(["init", str(run_dir)]) == 0
    capsys.readouterr()
    assert main(["init", str(run_dir)]) == 1
    err = capsys.readouterr().err
    assert "error:" in err
    assert "already exists" in err


def _make_old_run(base: Path) -> Path:
    """Create a finished-looking run dir with comments, to copy from with init --from."""
    old = base / "old-run"
    old.mkdir()
    (old / "run.toml").write_text(
        "# copied from the last run\n"
        "[run]\n"
        'name = "old"   # short id for PROGRESS-<name>.md\n'
        'repo = ".."\n'
        'branch = "feature-old"  # keep me out of main\n'
        'prefix = "N"\n'
        '# templates = "../shared/templates"\n'
        "[check]\n"
        'test = ["pytest"]\n',
        encoding="utf-8",
    )
    (old / "items.md").write_text(
        "# Items\n\n## first item\nDo the old thing.\nMore detail line.\n\n## second item\nDo another old thing.\n",
        encoding="utf-8",
    )
    return old


def test_init_from_replaces_name_and_branch_keeps_comments(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old = _make_old_run(tmp_path)
    new_dir = tmp_path / "new-run"
    assert main(["init", str(new_dir), "--from", str(old), "--name", "fresh", "--branch", "main"]) == 0
    out = capsys.readouterr().out
    assert "run.toml" in out and "items.md" in out
    expected = (
        "# copied from the last run\n"
        "[run]\n"
        'name = "fresh"   # short id for PROGRESS-<name>.md\n'
        'repo = ".."\n'
        'branch = "main"  # keep me out of main\n'
        'prefix = "N"\n'
        '# templates = "../shared/templates"\n'
        "[check]\n"
        'test = ["pytest"]\n'
    )
    assert (new_dir / "run.toml").read_text(encoding="utf-8") == expected


def test_init_from_without_flags_keeps_run_toml_byte_for_byte(tmp_path: Path) -> None:
    old = _make_old_run(tmp_path)
    new_dir = tmp_path / "new-run"
    assert main(["init", str(new_dir), "--from", str(old)]) == 0
    assert (new_dir / "run.toml").read_text(encoding="utf-8") == (old / "run.toml").read_text(encoding="utf-8")


def test_init_from_adds_missing_branch_after_name(tmp_path: Path) -> None:
    old = tmp_path / "old-run"
    old.mkdir()
    (old / "run.toml").write_text('[run]\nname = "old"\nrepo = ".."\n[check]\ntest = ["pytest"]\n', encoding="utf-8")
    new_dir = tmp_path / "new-run"
    assert main(["init", str(new_dir), "--from", str(old), "--branch", "main"]) == 0
    lines = (new_dir / "run.toml").read_text(encoding="utf-8").splitlines()
    name_at = next(i for i, line in enumerate(lines) if line.startswith("name"))
    assert lines[name_at + 1] == 'branch = "main"'


def test_init_from_replaces_base_keeps_comments(tmp_path: Path) -> None:
    old = tmp_path / "old-run"
    old.mkdir()
    (old / "run.toml").write_text(
        "[run]\n"
        'name = "old"\n'
        'branch = "feature-old"\n'
        'base = "origin/old-main"  # keep me out of main\n'
        '[check]\ntest = ["pytest"]\n',
        encoding="utf-8",
    )
    new_dir = tmp_path / "new-run"
    assert main(["init", str(new_dir), "--from", str(old), "--base", "origin/main"]) == 0
    expected = (
        "[run]\n"
        'name = "old"\n'
        'branch = "feature-old"\n'
        'base = "origin/main"  # keep me out of main\n'
        '[check]\ntest = ["pytest"]\n'
    )
    assert (new_dir / "run.toml").read_text(encoding="utf-8") == expected


def test_init_from_adds_missing_base_after_branch(tmp_path: Path) -> None:
    old = tmp_path / "old-run"
    old.mkdir()
    (old / "run.toml").write_text(
        '[run]\nname = "old"\nbranch = "feature-old"\nrepo = ".."\n[check]\ntest = ["pytest"]\n', encoding="utf-8"
    )
    new_dir = tmp_path / "new-run"
    assert main(["init", str(new_dir), "--from", str(old), "--base", "origin/main"]) == 0
    lines = (new_dir / "run.toml").read_text(encoding="utf-8").splitlines()
    branch_at = next(i for i, line in enumerate(lines) if line.startswith("branch"))
    assert lines[branch_at + 1] == 'base = "origin/main"'


def test_init_from_rewrites_relative_templates_for_non_sibling(tmp_path: Path) -> None:
    templates = tmp_path / "shared" / "templates"
    templates.mkdir(parents=True)
    old = tmp_path / "old-run"
    old.mkdir()
    (old / "run.toml").write_text(
        '[run]\nname = "old"\nrepo = ".."\ntemplates = "../shared/templates"\n[check]\ntest = ["pytest"]\n',
        encoding="utf-8",
    )
    new_dir = tmp_path / "elsewhere" / "new-run"
    assert main(["init", str(new_dir), "--from", str(old)]) == 0
    data = tomllib.loads((new_dir / "run.toml").read_text(encoding="utf-8"))
    value = data["run"]["templates"]
    assert not Path(value).is_absolute()
    assert (new_dir / value).resolve() == templates.resolve()


def test_init_from_writes_skeleton_items(tmp_path: Path) -> None:
    old = _make_old_run(tmp_path)
    new_dir = tmp_path / "new-run"
    assert main(["init", str(new_dir), "--from", str(old)]) == 0
    text = (new_dir / "items.md").read_text(encoding="utf-8")
    assert text.count("\n## ") == 1
    assert "Do the old thing." not in text and "second item" not in text


def test_init_from_refuses_existing_run_toml(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    new_dir = tmp_path / "new-run"
    new_dir.mkdir()
    (new_dir / "run.toml").write_text("[run]\n", encoding="utf-8")
    assert main(["init", str(new_dir), "--from", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "error:" in err and "run.toml" in err


def test_init_from_refuses_existing_items_md(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    new_dir = tmp_path / "new-run"
    new_dir.mkdir()
    (new_dir / "items.md").write_text("# Items\n", encoding="utf-8")
    assert main(["init", str(new_dir), "--from", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "error:" in err and "items.md" in err


def test_init_from_missing_old_config_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old = tmp_path / "old"
    old.mkdir()
    (old / "items.md").write_text("# Items\n", encoding="utf-8")
    assert main(["init", str(tmp_path / "new"), "--from", str(old)]) == 1
    err = capsys.readouterr().err
    assert "error:" in err and "no run.toml" in err


def test_init_name_without_from_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["init", str(tmp_path / "new"), "--name", "x"]) == 1
    err = capsys.readouterr().err
    assert "error:" in err and "only work with --from" in err


def test_init_base_without_from_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["init", str(tmp_path / "new"), "--base", "origin/main"]) == 1
    err = capsys.readouterr().err
    assert "error:" in err and "only work with --from" in err


def test_init_example_test_command_has_no_q(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    assert main(["init", str(run_dir)]) == 0
    data = tomllib.loads((run_dir / "run.toml").read_text(encoding="utf-8"))
    # the example must not add -q when the project pytest config already sets it (docs/LESSONS.md)
    assert data["check"]["test"] == ["pytest"]


def test_init_example_contains_commented_templates_key(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    assert main(["init", str(run_dir)]) == 0
    text = (run_dir / "run.toml").read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if "templates" in line]
    assert len(lines) == 1
    assert lines[0].startswith("# templates = ")
    data = tomllib.loads(text)
    assert "templates" not in data["run"]


def test_init_example_contains_commented_launch_ok_codes_key(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    assert main(["init", str(run_dir)]) == 0
    text = (run_dir / "run.toml").read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if "launch_ok_codes" in line]
    assert len(lines) == 1
    assert lines[0].startswith("# launch_ok_codes = ")
    data = tomllib.loads(text)
    assert "launch_ok_codes" not in data["agent"]


def test_init_example_contains_commented_idle_ignore_key(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    assert main(["init", str(run_dir)]) == 0
    text = (run_dir / "run.toml").read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if "idle_ignore" in line]
    assert len(lines) == 1
    assert lines[0].startswith("# idle_ignore = ")
    data = tomllib.loads(text)
    assert "idle_ignore" not in data["agent"]


def test_init_example_contains_commented_protect_key(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    assert main(["init", str(run_dir)]) == 0
    text = (run_dir / "run.toml").read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if "protect" in line]
    assert len(lines) == 1
    assert lines[0].startswith("# protect = ")
    data = tomllib.loads(text)
    assert "protect" not in data["run"]


def test_build_reports_bad_config_on_stderr(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "run.toml").write_text(
        '[run]\nname = "bad name"\nrepo = "."\n[check]\ntest = ["pytest"]\n', encoding="utf-8"
    )
    assert main(["build", str(run_dir)]) == 1
    err = capsys.readouterr().err
    assert "error:" in err
    assert "run.name" in err


def _write_events(run_dir: Path, lines: list[str]) -> None:
    """Write .gate/supervise.jsonl with the given raw lines."""
    gate_dir = run_dir / ".gate"
    gate_dir.mkdir(exist_ok=True)
    (gate_dir / "supervise.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _seven_event_lines() -> list[str]:
    """Seven supervisor event lines, one per minute from 23:00."""
    return [json.dumps({"t": f"2026-11-15T23:{i:02d}:00", "msg": f"event {i + 1}"}) for i in range(7)]


def test_status_prints_last_five_supervisor_events(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)
    _write_events(run_dir, _seven_event_lines())

    assert main(["status", str(run_dir)]) == 0
    lines = capsys.readouterr().out.splitlines()
    # Of the seven events only the last five show, after everything status printed before.
    assert lines[-6:] == [
        "Supervisor:",
        "  23:02:00 event 3",
        "  23:03:00 event 4",
        "  23:04:00 event 5",
        "  23:05:00 event 6",
        "  23:06:00 event 7",
    ]


def test_status_json_includes_last_five_supervisor_events(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)
    _write_events(run_dir, _seven_event_lines())

    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["events"] == [
        {"t": "2026-11-15T23:02:00", "msg": "event 3"},
        {"t": "2026-11-15T23:03:00", "msg": "event 4"},
        {"t": "2026-11-15T23:04:00", "msg": "event 5"},
        {"t": "2026-11-15T23:05:00", "msg": "event 6"},
        {"t": "2026-11-15T23:06:00", "msg": "event 7"},
    ]
    # no lock file but events exist: not running, updated is the last event's time
    assert payload["supervisor_running"] is False
    assert payload["updated"] == "2026-11-15T23:06:00"


def _write_live_lock(repo: Path, run_dir: Path) -> None:
    """Write a supervisor lock carrying our own pid so it counts as live."""
    (repo / ".git" / "nightshift-supervise.lock").write_text(
        json.dumps({"pid": os.getpid(), "run": str(run_dir)}), encoding="utf-8"
    )


def test_status_json_reports_supervisor_running_and_updated(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    run_dir = _make_run(tmp_path, repo)
    _write_live_lock(repo, run_dir)
    _write_events(run_dir, _seven_event_lines())

    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["supervisor_running"] is True
    # updated is the time of the last event line, not the first
    assert payload["updated"] == "2026-11-15T23:06:00"


def test_status_json_reports_supervisor_not_running_and_updated_null(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)

    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["supervisor_running"] is False
    assert payload["updated"] is None


def test_status_text_reports_supervisor_state(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    run_dir = _make_run(tmp_path, repo)

    assert main(["status", str(run_dir)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "supervisor: not running" in lines

    _write_live_lock(repo, run_dir)
    assert main(["status", str(run_dir)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "supervisor: running" in lines


def test_status_without_events_prints_nothing_extra(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)

    assert main(["status", str(run_dir)]) == 0
    out = capsys.readouterr().out
    assert "Supervisor:" not in out

    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["events"] == []


def _event_lines(msgs: list[str]) -> list[str]:
    """Supervisor event lines with one fixed timestamp, for note-parsing tests."""
    return [json.dumps({"t": "2026-11-15T23:10:00", "msg": msg}) for msg in msgs]


def test_status_text_shows_the_left_untracked_note_of_the_last_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)
    _write_events(
        run_dir,
        _event_lines(
            [
                "launched the agent (exit 0)",
                "left untracked: scratch_out.txt",
                "supervisor stops: all items done",
            ]
        ),
    )

    assert main(["status", str(run_dir)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "left untracked: scratch_out.txt" in lines


def test_status_json_lists_the_left_untracked_paths(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)
    _write_events(
        run_dir,
        _event_lines(["left untracked: scratch_out.txt", "supervisor stops: all items done"]),
    )

    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["left_untracked"] == ["scratch_out.txt"]


def test_status_shows_no_note_when_the_last_run_logged_none(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)
    _write_events(run_dir, _event_lines(["launched the agent (exit 0)", "supervisor stops: all items done"]))

    assert main(["status", str(run_dir)]) == 0
    out = capsys.readouterr().out
    assert "left untracked" not in out

    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["left_untracked"] == []


def test_status_ignores_the_note_of_an_earlier_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)
    # the note belongs to a run that ended before the last one; it must not resurface
    _write_events(
        run_dir,
        _event_lines(
            [
                "left untracked: old_scratch.txt",
                "supervisor stops: all items done",
                "supervisor stops: crashed: boom",
            ]
        ),
    )

    assert main(["status", str(run_dir)]) == 0
    lines = capsys.readouterr().out.splitlines()
    # the audit trail still lists every event; only the dedicated note line must be absent here
    assert "left untracked: old_scratch.txt" not in lines

    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["left_untracked"] == []


def test_status_json_drops_the_more_tail_and_keeps_five_paths(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)
    note_msg = "left untracked: a.txt, b.txt, c.txt (and 2 more)"
    _write_events(run_dir, _event_lines([note_msg, "supervisor stops: agent stuck"]))

    assert main(["status", str(run_dir)]) == 0
    lines = capsys.readouterr().out.splitlines()
    # the text output shows the line exactly as it was logged, tail included
    assert note_msg in lines

    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["left_untracked"] == ["a.txt", "b.txt", "c.txt"]


def test_status_skips_bad_supervisor_event_lines(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)
    lines = _seven_event_lines()
    lines[2] = "{not json"
    _write_events(run_dir, lines)

    assert main(["status", str(run_dir)]) == 0
    out_lines = capsys.readouterr().out.splitlines()
    # The bad line is skipped; of the six good events only the last five show.
    assert out_lines[-6:] == [
        "Supervisor:",
        "  23:01:00 event 2",
        "  23:03:00 event 4",
        "  23:04:00 event 5",
        "  23:05:00 event 6",
        "  23:06:00 event 7",
    ]


def _make_doctor_run(tmp_path: Path, repo: Path, branch: str | None) -> Path:
    """Create a run dir that passes every doctor check except possibly the branch one."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    toml = f'[run]\nname = "st"\nrepo = "{repo.as_posix()}"\nprefix = "N"\n'
    if branch is not None:
        toml += f'branch = "{branch}"\n'
    # json.dumps, not repr: a Python repr is single-quoted, and TOML single-quoted
    # strings are literal, so backslashes in Windows paths would survive unescaped.
    toml += f"[check]\ntest = {json.dumps([sys.executable])}\n"
    (run_dir / "run.toml").write_text(toml, encoding="utf-8")
    (run_dir / "items.md").write_text("# Items\n\n## first item\nDo the thing and tick it.\n", encoding="utf-8")
    return run_dir


def test_doctor_reports_branch_ok(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "checkout", "-q", "-b", "main")

    run_dir = _make_doctor_run(tmp_path, repo, branch="main")

    assert main(["doctor", str(run_dir)]) == 0
    out = capsys.readouterr().out
    assert "ok: branch" in out


def test_doctor_reports_branch_problem(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "checkout", "-q", "-b", "feature")

    run_dir = _make_doctor_run(tmp_path, repo, branch="main")

    assert main(["doctor", str(run_dir)]) == 1
    out = capsys.readouterr().out
    assert "problem: branch: repo is on branch feature, this run needs main" in out


def test_doctor_skips_branch_check_when_unset(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")

    run_dir = _make_doctor_run(tmp_path, repo, branch=None)

    assert main(["doctor", str(run_dir)]) == 0
    out = capsys.readouterr().out
    assert "ok: branch" not in out
    assert "problem: branch" not in out


def test_make_doctor_run_writes_the_test_command_toml_safe(tmp_path: Path) -> None:
    """The written run.toml loads back to exactly sys.executable, on Windows too."""
    repo = tmp_path / "repo"
    repo.mkdir()

    run_dir = _make_doctor_run(tmp_path, repo, branch=None)

    config = load_config(run_dir)
    assert config.test[0] == sys.executable


def test_queue_runs_every_run_when_all_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    first = _queue_run(tmp_path, repo, 1)
    second = _queue_run(tmp_path, repo, 2)
    ran: list[Path] = []

    def fake_supervise(config: object, run_dir: Path) -> int:
        ran.append(run_dir)
        return 0

    monkeypatch.setattr(cli_module, "supervise", fake_supervise)

    assert main(["queue", str(first), str(second)]) == 0
    out = capsys.readouterr().out.splitlines()
    assert ran == [first, second]
    assert out[-3:] == [
        f"queue: {first} finished with 0",
        f"queue: {second} finished with 0",
        "queue: all 2 runs finished",
    ]


def test_queue_stops_at_the_first_failed_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    first = _queue_run(tmp_path, repo, 1)
    second = _queue_run(tmp_path, repo, 2)
    third = _queue_run(tmp_path, repo, 3)
    codes = iter([0, 1])
    ran: list[Path] = []

    def fake_supervise(config: object, run_dir: Path) -> int:
        ran.append(run_dir)
        return next(codes)

    monkeypatch.setattr(cli_module, "supervise", fake_supervise)

    assert main(["queue", str(first), str(second), str(third)]) == 1
    out = capsys.readouterr().out.splitlines()
    assert ran == [first, second]
    assert out[-2:] == [
        f"queue: {first} finished with 0",
        f"queue: {second} finished with 1",
    ]
    assert "all 3 runs finished" not in out


def test_queue_missing_run_dir_stops_before_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    first = _queue_run(tmp_path, repo, 1)
    missing = tmp_path / "nope"
    ran: list[Path] = []

    def fake_supervise(config: object, run_dir: Path) -> int:
        ran.append(run_dir)
        return 0

    monkeypatch.setattr(cli_module, "supervise", fake_supervise)

    assert main(["queue", str(first), str(missing)]) == 2
    err = capsys.readouterr().err
    assert not ran
    assert f"error: {missing} does not exist or has no run.toml" in err


def _write_supervisor_events(run_dir: Path, *messages: str) -> None:
    """Write .gate/supervise.jsonl with one event per message for the --after wait to read."""
    gate = run_dir / ".gate"
    gate.mkdir()
    lines = "".join(
        json.dumps({"t": "2026-12-19T10:00:00", "msg": message}) + "\n" for message in messages
    )
    (gate / "supervise.jsonl").write_text(lines, encoding="utf-8")


def test_queue_after_starts_when_the_run_ended_all_items_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The clean stop line prints 'ended, starting' and queue supervises on without waiting."""
    repo = tmp_path / "repo"
    repo.mkdir()
    after = _queue_run(tmp_path, repo, 9)
    first = _queue_run(tmp_path, repo, 1)
    _write_supervisor_events(after, "agent launched", "supervisor stops: all items done")
    ran: list[Path] = []

    def fake_supervise(config: object, run_dir: Path) -> int:
        ran.append(run_dir)
        return 0

    monkeypatch.setattr(cli_module, "supervisor_lock_holder_run", lambda _repo: None)
    monkeypatch.setattr(cli_module, "supervise", fake_supervise)

    waits: list[float] = []

    def record_wait(seconds: float) -> None:
        waits.append(seconds)

    assert cli_module._queue([first], after=after, sleep=record_wait) == 0
    out = capsys.readouterr().out.splitlines()
    assert f"queue: {after} ended, starting" in out
    assert ran == [first]
    # no live lock and the stop line is there on the first read: queue never sleeps at all
    assert waits == []


def test_queue_after_waits_while_a_live_supervisor_holds_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A live lock on the repo means queue keeps waiting, one 20 second look at a time."""
    repo = tmp_path / "repo"
    repo.mkdir()
    after = _queue_run(tmp_path, repo, 9)
    first = _queue_run(tmp_path, repo, 1)
    _write_supervisor_events(after, "supervisor stops: all items done")
    holders: list[str | None] = [str(after), None]

    def fake_holder(_repo: Path) -> str | None:
        return holders.pop(0)

    ran: list[Path] = []

    def fake_supervise(config: object, run_dir: Path) -> int:
        ran.append(run_dir)
        return 0

    monkeypatch.setattr(cli_module, "supervisor_lock_holder_run", fake_holder)
    monkeypatch.setattr(cli_module, "supervise", fake_supervise)

    waits: list[float] = []

    def record_wait(seconds: float) -> None:
        waits.append(seconds)

    assert cli_module._queue([first], after=after, sleep=record_wait) == 0
    out = capsys.readouterr().out.splitlines()
    assert f"queue: {after} ended, starting" in out
    assert ran == [first]
    # one wait for the lock to go away, then the stop line is already there: exactly one sleep
    assert waits == [20.0]


def test_queue_after_other_stop_reason_starts_anyway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Any other stop reason is printed as it stands and queue starts anyway."""
    repo = tmp_path / "repo"
    repo.mkdir()
    after = _queue_run(tmp_path, repo, 9)
    first = _queue_run(tmp_path, repo, 1)
    _write_supervisor_events(after, "agent launched", "supervisor stops: crashed: RuntimeError: boom")
    ran: list[Path] = []

    def fake_supervise(config: object, run_dir: Path) -> int:
        ran.append(run_dir)
        return 0

    monkeypatch.setattr(cli_module, "supervisor_lock_holder_run", lambda _repo: None)
    monkeypatch.setattr(cli_module, "supervise", fake_supervise)

    waits: list[float] = []

    def record_wait(seconds: float) -> None:
        waits.append(seconds)

    assert cli_module._queue([first], after=after, sleep=record_wait) == 0
    out = capsys.readouterr().out.splitlines()
    assert f"queue: {after} ended with: crashed: RuntimeError: boom; starting anyway" in out
    assert ran == [first]


def test_queue_after_without_a_stop_line_starts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A killed run (last event is not a stop line) and a run that never started both end in code 2."""
    repo = tmp_path / "repo"
    repo.mkdir()
    after = _queue_run(tmp_path, repo, 9)
    never_started = _queue_run(tmp_path, repo, 10)
    first = _queue_run(tmp_path, repo, 1)
    _write_supervisor_events(after, "agent launched")  # killed mid-run: no stop line ever lands
    ran: list[Path] = []

    def fake_supervise(config: object, run_dir: Path) -> int:
        ran.append(run_dir)
        return 0

    monkeypatch.setattr(cli_module, "supervisor_lock_holder_run", lambda _repo: None)
    monkeypatch.setattr(cli_module, "supervise", fake_supervise)

    waits: list[float] = []

    def record_wait(seconds: float) -> None:
        waits.append(seconds)

    assert cli_module._queue([first], after=after, sleep=record_wait) == 2
    err = capsys.readouterr().err
    assert f"queue: {after} has no running supervisor and no stop line; nothing started" in err
    # the second look happened once per call and found nothing new both times
    assert waits == [20.0]

    # a run dir with no .gate at all (never started) takes the same road
    assert cli_module._queue([first], after=never_started, sleep=record_wait) == 2
    err = capsys.readouterr().err
    assert f"queue: {never_started} has no running supervisor and no stop line; nothing started" in err
    assert waits == [20.0, 20.0]
    assert not ran


def test_queue_after_second_look_finds_a_late_stop_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A supervisor that just ended may write its stop line after the lock is gone; queue looks once more."""
    repo = tmp_path / "repo"
    repo.mkdir()
    after = _queue_run(tmp_path, repo, 9)
    first = _queue_run(tmp_path, repo, 1)
    reads = {"count": 0}

    def late_events(_run_dir: Path) -> list[dict[str, str]]:
        reads["count"] += 1
        if reads["count"] == 1:
            return [{"t": "2026-12-19T10:00:00", "msg": "agent launched"}]
        return [
            {"t": "2026-12-19T10:00:00", "msg": "agent launched"},
            {"t": "2026-12-19T10:00:00", "msg": "supervisor stops: all items done"},
        ]

    ran: list[Path] = []

    def fake_supervise(config: object, run_dir: Path) -> int:
        ran.append(run_dir)
        return 0

    monkeypatch.setattr(cli_module, "supervisor_lock_holder_run", lambda _repo: None)
    monkeypatch.setattr(cli_module, "read_supervisor_events", late_events)
    monkeypatch.setattr(cli_module, "supervise", fake_supervise)

    waits: list[float] = []

    def record_wait(seconds: float) -> None:
        waits.append(seconds)

    assert cli_module._queue([first], after=after, sleep=record_wait) == 0
    out = capsys.readouterr().out.splitlines()
    assert f"queue: {after} ended, starting" in out
    assert ran == [first]
    # one wait for the late stop line; no lock wait because the lock was already gone
    assert waits == [20.0]


def test_queue_after_missing_run_dir_stops_before_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A wrong --after directory is checked like the others, before any waiting or supervising."""
    repo = tmp_path / "repo"
    repo.mkdir()
    first = _queue_run(tmp_path, repo, 1)
    missing = tmp_path / "nope"
    empty = tmp_path / "empty"
    empty.mkdir()
    ran: list[Path] = []

    def fake_supervise(config: object, run_dir: Path) -> int:
        ran.append(run_dir)
        return 0

    monkeypatch.setattr(cli_module, "supervise", fake_supervise)

    assert main(["queue", "--after", str(missing), str(first)]) == 2
    err = capsys.readouterr().err
    assert not ran
    assert f"error: {missing} does not exist or has no run.toml" in err

    # a directory without run.toml fails the same check
    assert main(["queue", "--after", str(empty), str(first)]) == 2
    err = capsys.readouterr().err
    assert not ran
    assert f"error: {empty} does not exist or has no run.toml" in err


def test_queue_after_argument_reaches_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The --after argument of the CLI reaches _wait_for_after with the run dir before anything supervises."""
    repo = tmp_path / "repo"
    repo.mkdir()
    after = _queue_run(tmp_path, repo, 9)
    first = _queue_run(tmp_path, repo, 1)
    seen: list[Path] = []

    def fake_wait(run_dir: Path, *, sleep: object) -> int:
        seen.append(run_dir)
        return 0

    ran: list[Path] = []

    def fake_supervise(config: object, run_dir: Path) -> int:
        ran.append(run_dir)
        return 0

    monkeypatch.setattr(cli_module, "_wait_for_after", fake_wait)
    monkeypatch.setattr(cli_module, "supervise", fake_supervise)

    assert main(["queue", "--after", str(after), str(first)]) == 0
    assert seen == [after]
    assert ran == [first]


def test_queue_without_after_never_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without --after the queue behaves exactly as before and its sleep is never called."""
    repo = tmp_path / "repo"
    repo.mkdir()
    first = _queue_run(tmp_path, repo, 1)
    second = _queue_run(tmp_path, repo, 2)
    ran: list[Path] = []

    def fake_supervise(config: object, run_dir: Path) -> int:
        ran.append(run_dir)
        return 0

    monkeypatch.setattr(cli_module, "supervise", fake_supervise)

    def no_wait(seconds: float) -> None:
        raise AssertionError("queue waited although --after was not given")

    assert cli_module._queue([first, second], sleep=no_wait) == 0
    out = capsys.readouterr().out.splitlines()
    assert ran == [first, second]
    assert out[-3:] == [
        f"queue: {first} finished with 0",
        f"queue: {second} finished with 0",
        "queue: all 2 runs finished",
    ]


def _unblock_run(tmp_path: Path) -> tuple[Path, Path]:
    """A git repo plus a run dir whose progress file has one blocked item."""
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("x\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    (repo / "PROGRESS-st.md").write_text(
        "- [x] N1. first item\n- [ ] N2. second item BLOCKED\n- [ ] N3. third item\n", encoding="utf-8"
    )
    run_dir = _make_run(tmp_path, repo)
    return repo, run_dir


def test_unblock_removes_the_marker_and_prints_the_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, run_dir = _unblock_run(tmp_path)

    assert main(["unblock", str(run_dir), "N2"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == ["- [ ] N2. second item"]
    lines = (repo / "PROGRESS-st.md").read_text(encoding="utf-8").splitlines()
    assert "- [ ] N2. second item" in lines
    assert "- [x] N1. first item" in lines
    assert "- [ ] N3. third item" in lines


def test_unblock_accepts_a_bare_number(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _repo, run_dir = _unblock_run(tmp_path)

    assert main(["unblock", str(run_dir), "2"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == ["- [ ] N2. second item"]


def test_unblock_refuses_while_a_live_supervisor_holds_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, run_dir = _unblock_run(tmp_path)
    lock_file = repo / ".git" / "nightshift-supervise.lock"
    lock_file.write_text(json.dumps({"pid": os.getpid(), "run": str(run_dir)}), encoding="utf-8")

    assert main(["unblock", str(run_dir), "N2"]) == 1
    err = capsys.readouterr().err
    assert "a live supervisor holds the repo lock; refusing to unblock" in err
    lines = (repo / "PROGRESS-st.md").read_text(encoding="utf-8").splitlines()
    assert "- [ ] N2. second item BLOCKED" in lines


def test_unblock_missing_progress_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, run_dir = _unblock_run(tmp_path)
    (repo / "PROGRESS-st.md").unlink()

    assert main(["unblock", str(run_dir), "N2"]) == 1
    captured = capsys.readouterr()
    # One line of error and nothing else: no traceback, nothing on stdout.
    assert len(captured.err.splitlines()) == 1
    assert "PROGRESS-st.md is missing" in captured.err
    assert captured.out == ""


def test_unblock_item_not_on_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _repo, run_dir = _unblock_run(tmp_path)

    assert main(["unblock", str(run_dir), "N9"]) == 1
    err = capsys.readouterr().err
    assert "item N9 is not on PROGRESS-st.md" in err


def test_unblock_item_not_blocked(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _repo, run_dir = _unblock_run(tmp_path)

    assert main(["unblock", str(run_dir), "N3"]) == 1
    err = capsys.readouterr().err
    assert "item N3 is not marked BLOCKED" in err


@pytest.mark.parametrize("item", ["nope", "abc", "S"])
def test_unblock_bad_item_argument(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], item: str
) -> None:
    _repo, run_dir = _unblock_run(tmp_path)

    assert main(["unblock", str(run_dir), item]) == 1
    err = capsys.readouterr().err
    lines = err.splitlines()
    assert len(lines) == 1
    assert "item must be a number" in lines[0]


@pytest.mark.parametrize(
    "command", ["build", "supervise", "report", "commits", "review", "finish", "status", "unblock"]
)
def test_broken_run_toml_gives_one_error_line_and_exit_1(
    command: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A run dir whose run.toml is not valid TOML: every command exits 1 with exactly one stderr line."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    # Not valid TOML: the table header never closes and the value is unquoted.
    (run_dir / "run.toml").write_text("[run\nname = broken\n", encoding="utf-8")

    argv = [command, str(run_dir)]
    if command == "unblock":
        argv.append("N1")
    assert main(argv) == 1
    captured = capsys.readouterr()
    lines = captured.err.splitlines()
    # Exactly one line, starting with error:, and no traceback anywhere.
    assert len(lines) == 1
    assert lines[0].startswith("error:")
    assert "Traceback" not in captured.err + captured.out


@pytest.mark.parametrize("command", ["build", "commits", "review", "report"])
def test_items_file_without_any_item_gives_one_error_line_and_exit_1(
    command: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The commands that read items refuse an items.md with no items the same way."""
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)
    # A valid file with no '## ' headers: parse_items finds nothing to number.
    (run_dir / "items.md").write_text("# Items\n", encoding="utf-8")

    assert main([command, str(run_dir)]) == 1
    captured = capsys.readouterr()
    lines = captured.err.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("error:")
    assert "Traceback" not in captured.err + captured.out


def test_report_out_to_missing_parent_dir_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """report --out to a path whose parent folder does not exist exits 1 with 'error: could not write'."""
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("x", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "first commit")

    run_dir = _make_run(tmp_path, repo)
    (run_dir / "items.md").write_text(
        "# Items\n\n## first item\nDo the thing and tick it.\n", encoding="utf-8"
    )

    out_path = tmp_path / "missing-folder" / "report.md"
    assert main(["report", str(run_dir), "--out", str(out_path)]) == 1
    captured = capsys.readouterr()
    lines = captured.err.splitlines()
    # The report itself built fine; only the write failed, as one error line.
    assert len(lines) == 1
    assert lines[0].startswith("error: could not write")


@pytest.mark.parametrize("name", ["run.toml", "items.md"])
def test_init_refuses_existing_file_and_leaves_it_unchanged(
    name: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """init into a run dir that already has run.toml or items.md exits 1 and never touches the file."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    original = "# keep me exactly as written\n"
    (run_dir / name).write_text(original, encoding="utf-8")

    assert main(["init", str(run_dir)]) == 1
    err = capsys.readouterr().err
    lines = err.splitlines()
    assert len(lines) == 1
    assert "already exists" in lines[0]
    assert (run_dir / name).read_text(encoding="utf-8") == original


def test_init_onto_a_path_that_is_a_file_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """init onto a path that is a file exits 1 with 'is not a directory'."""
    target = tmp_path / "file.txt"
    target.write_text("x", encoding="utf-8")

    assert main(["init", str(target)]) == 1
    err = capsys.readouterr().err
    lines = err.splitlines()
    assert len(lines) == 1
    assert "is not a directory" in lines[0]


def _no_git(monkeypatch: pytest.MonkeyPatch, result: subprocess.CompletedProcess[str]) -> None:
    """Make cli's run_git return one fixed result."""
    monkeypatch.setattr(cli_module, "run_git", lambda repo, *args, **kwargs: result)


def test_repo_check_is_none_when_git_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_repo_check answers None (git missing) when run_git raises FileNotFoundError."""

    def boom(repo: object, *args: str) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError()

    monkeypatch.setattr(cli_module, "run_git", boom)
    assert cli_module._repo_check(tmp_path) is None


def test_branch_check_says_install_git_when_it_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_branch_check answers (False, 'install git or put it on PATH') when run_git raises."""

    def boom(repo: object, *args: str) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError()

    monkeypatch.setattr(cli_module, "run_git", boom)
    assert cli_module._branch_check(tmp_path, "main") == (False, "install git or put it on PATH")


def test_commit_dicts_is_none_when_run_git_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_commit_dicts answers None when run_git raises FileNotFoundError."""

    def boom(repo: object, *args: str) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError()

    monkeypatch.setattr(cli_module, "run_git", boom)
    assert cli_module._commit_dicts(tmp_path) is None


@pytest.mark.parametrize(
    "result",
    [
        subprocess.CompletedProcess(["git"], 128, "", "fatal: not a git repository"),
        subprocess.CompletedProcess(["git"], 0, "", ""),
        subprocess.CompletedProcess(["git"], 0, "\n\n", ""),
    ],
)
def test_commit_dicts_is_empty_for_failed_or_empty_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result: subprocess.CompletedProcess[str]
) -> None:
    """_commit_dicts answers [] for a failed git log (exit 128) or empty output."""
    _no_git(monkeypatch, result)
    assert cli_module._commit_dicts(tmp_path) == []


@pytest.mark.parametrize(
    ("commits", "expected"),
    [
        (None, "commits: skipped (git not on PATH)\n"),
        ([], "commits: none\n"),
    ],
)
def test_print_commits_notes_for_missing_or_empty_history(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    commits: list[dict[str, str]] | None,
    expected: str,
) -> None:
    """_print_commits prints the skipped note for None and 'commits: none' for []."""
    monkeypatch.setattr(cli_module, "_commit_dicts", lambda repo: commits)
    cli_module._print_commits(Path("repo"))
    assert capsys.readouterr().out == expected


def test_commits_command_skips_when_git_not_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """commits on a valid run dir with shutil.which('git') patched to None notes the skip and exits 0."""
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)
    (run_dir / "items.md").write_text(
        "# Items\n\n## first item\nDo the thing and tick it.\n", encoding="utf-8"
    )
    monkeypatch.setattr(shutil, "which", lambda name: None)

    assert main(["commits", str(run_dir)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == ["note: skipped because git is not on PATH"]


def test_rewrite_templates_line_leaves_unchanged_lines_alone(tmp_path: Path) -> None:
    """An empty or absolute templates value, and a line without templates, come back unchanged."""
    from_dir = tmp_path / "old"
    run_dir = tmp_path / "new"
    abs_value = (tmp_path / "abs").as_posix()
    lines = (
        'templates = ""\n',
        f'templates = "{abs_value}"\n',
        'name = "st"\n',
        "not a templates line\n",
    )
    for line in lines:
        assert cli_module._rewrite_templates_line(line, from_dir, run_dir) == line


def test_rewrite_templates_line_repoints_a_relative_value(tmp_path: Path) -> None:
    """A relative templates value is re-pointed from the old dir to the new one, keeping comment and ending."""
    from_dir = tmp_path / "old"
    run_dir = tmp_path / "new"
    line = 'templates = "shared/tpl"  # keep in sync\r\n'

    rewritten = cli_module._rewrite_templates_line(line, from_dir, run_dir)

    assert rewritten == 'templates = "../old/shared/tpl"  # keep in sync\r\n'


def test_review_survives_a_console_that_cannot_show_the_subjects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """main() re-points a cp1252 stdout at utf-8, so subjects holding U+2603 or a BOM print as-is."""
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("root\n", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "first commit")

    # One item commit whose subject holds characters cp1252 cannot show...
    (repo / "b.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "N1: café \u2603 snowman")
    # ...and one whose subject hides behind a byte-order mark; since B2 strips the mark when subjects are
    # read, review counts it as a non-prefix commit and warns about "bom note" rather than crashing on cp1252.
    (repo / "c.txt").write_text("two\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "\ufeffbom note")

    run_dir = _make_run(tmp_path, repo)
    (run_dir / "items.md").write_text("# Items\n\n## café \u2603 snowman\nDo the thing.\n", encoding="utf-8")

    buffer = io.BytesIO()
    console = io.TextIOWrapper(buffer, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", console)

    assert main(["review", str(run_dir)]) == 0
    console.flush()
    text = buffer.getvalue().decode("utf-8")
    # The matched item commit rendered its block header; the BOM subject is read without its mark, so the
    # non-item-commit warning quotes "bom note" and the cp1252 console survived it all.
    assert "N1 café \u2603 snowman (" in text
    assert '"bom note" does not start with the run prefix N' in text


def test_commit_dicts_strips_a_leading_byte_order_mark(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-q"], ["config", "user.name", "t"], ["config", "user.email", "t@t"]):
        subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True)
    subprocess.run(
        ["git", "commit", "-q", "--allow-empty", "-m", "\ufeffbom note"], cwd=repo, capture_output=True, check=True
    )

    commits = cli_module._commit_dicts(repo)

    assert commits is not None and len(commits) == 1
    # the mark comes off once when the subject is read; what remains is the plain text behind it
    assert commits[0]["subject"] == "bom note"


def _run_guard_hook(
    run_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: str,
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, str, str]:
    """Feed one hook payload on stdin to main and return the exit code with stdout and stderr."""
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    code = main(["guard-hook", str(run_dir)])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _hook_payload(command: str) -> str:
    """One execute_command hook payload as JSON text, the shape Cline sends on stdin."""
    return json.dumps({"tool_call": {"name": "execute_command", "input": {"commands": [command]}}})


def test_guard_hook_blocks_a_forbidden_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)

    code, out, _err = _run_guard_hook(run_dir, monkeypatch, _hook_payload("git push origin main"), capsys)

    assert code == 0
    answer = json.loads(out.strip())
    assert "git push is not for the agent" in str(answer["blocked"])


def test_guard_hook_lets_a_plain_command_go_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)

    code, out, _err = _run_guard_hook(run_dir, monkeypatch, _hook_payload("echo hello"), capsys)

    assert code == 0
    assert out.strip() == '{"cancel": false}'
    assert not (run_dir / ".gate" / "blocked.jsonl").exists()


def test_guard_hook_applies_a_pattern_from_agent_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)
    (run_dir / "run.toml").write_text(
        (run_dir / "run.toml").read_text(encoding="utf-8")
        + "\n[agent]\nblock = [['\\bsecretword\\b', 'the word is not for the agent']]\n",
        encoding="utf-8",
    )

    code, out, _err = _run_guard_hook(run_dir, monkeypatch, _hook_payload("echo secretword"), capsys)

    assert code == 0
    answer = json.loads(out.strip())
    assert "the word is not for the agent" in str(answer["blocked"])


def test_guard_hook_broken_payload_is_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)

    for payload in ("not json at all", "", "[1, 2]"):
        code, out, _err = _run_guard_hook(run_dir, monkeypatch, payload, capsys)

        assert code == 0
        answer = json.loads(out)
        assert answer["cancel"] is True
        assert answer["errorMessage"].startswith("the nightshift guard could not judge this command: ")


def test_guard_hook_still_blocks_when_run_toml_is_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)
    (run_dir / "run.toml").write_text("[run\nname broken", encoding="utf-8")

    code, out, _err = _run_guard_hook(run_dir, monkeypatch, _hook_payload("git push origin main"), capsys)

    assert code == 0
    answer = json.loads(out.strip())
    assert "git push is not for the agent" in str(answer["blocked"])


def test_guard_hook_log_file_cuts_the_command_at_2000_characters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = _make_run(tmp_path, repo)

    _run_guard_hook(run_dir, monkeypatch, _hook_payload("git push"), capsys)
    long_command = "git push " + "x" * 3000
    _run_guard_hook(run_dir, monkeypatch, _hook_payload(long_command), capsys)

    lines = (run_dir / ".gate" / "blocked.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    entries = [json.loads(line) for line in lines]
    assert all(set(entry) == {"t", "why", "command"} for entry in entries)
    datetime.fromisoformat(str(entries[0]["t"]))
    assert entries[1]["command"] == long_command[:2000]


# --- guard install/remove from the command line, and what doctor and status say about it ---


def test_guard_install_prints_the_hook_path_and_remove_deletes_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    run_dir = _make_run(tmp_path, repo)
    hook = repo / ".cline" / "hooks" / "PreToolUse.py"

    assert main(["guard", str(run_dir)]) == 0
    out = capsys.readouterr().out.strip()
    assert Path(out.splitlines()[-1]) == hook and hook.is_file()

    assert main(["guard", str(run_dir), "--remove"]) == 0
    assert not hook.exists()

    assert main(["guard", str(run_dir), "--remove"]) == 0  # removing twice is quiet, not an error
    assert "no guard hook at" in capsys.readouterr().out


def test_guard_refuses_a_hook_file_that_is_not_ours(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    hook = repo / ".cline" / "hooks" / "PreToolUse.py"
    hook.parent.mkdir(parents=True)
    hook.write_text("# hand written\n", encoding="utf-8")
    run_dir = _make_run(tmp_path, repo)

    assert main(["guard", str(run_dir)]) == 1
    assert "not from nightshift" in capsys.readouterr().err
    assert hook.read_text(encoding="utf-8") == "# hand written\n"


def test_guard_with_a_missing_run_dir_exits_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["guard", str(tmp_path / "nope")]) == 1


def test_doctor_notes_the_guard_hook(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    run_dir = _make_doctor_run(tmp_path, repo, branch=None)

    assert main(["doctor", str(run_dir)]) == 0
    out = capsys.readouterr().out
    assert "note guard: not installed" in out  # the note names how to fix it without failing the run

    assert main(["guard", str(run_dir)]) == 0
    capsys.readouterr()
    assert main(["doctor", str(run_dir)]) == 0
    hook = repo / ".cline" / "hooks" / "PreToolUse.py"
    assert f"ok   guard: {hook}" in capsys.readouterr().out


def test_status_prints_the_blocked_count_only_when_there_is_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    run_dir = _make_run(tmp_path, repo)

    assert main(["status", str(run_dir)]) == 0
    assert "blocked commands:" not in capsys.readouterr().out  # a quiet log is not news

    gate = run_dir / ".gate"
    gate.mkdir()
    (gate / "blocked.jsonl").write_text('{"command": "git push"}\n', encoding="utf-8")

    assert main(["status", str(run_dir)]) == 0
    assert "blocked commands: 1" in capsys.readouterr().out
