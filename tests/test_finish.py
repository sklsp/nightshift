"""Tests for dropping the progress file once a run is over."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from nightshift.cli import main
from nightshift.config import RunConfig
from nightshift.finish import run_finish
from nightshift.git import run_git as real_run_git
from nightshift.supervise import _LOCK_NAME, supervisor_lock_held, supervisor_lock_holder_run

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not on PATH")

_TICKED = "- [x] T1. first item (1 passed in 0.01s)\n- [x] T2. second item (2 passed in 0.01s)\n"
_PARTIAL = "- [x] T1. first item (1 passed in 0.01s)\n- [ ] T2. second item\n"


def _git(repo: Path, *args: str) -> str:
    """Run one git command in repo and return its stripped stdout."""
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _make_repo(tmp_path: Path, template: Path, progress_text: str | None = _TICKED) -> Path:
    """Create a repo on main with one tracked file and, when given, a committed progress file."""
    repo = tmp_path / "repo"
    shutil.copytree(template, repo)
    (repo / "file.txt").write_text("one\n", encoding="utf-8")
    if progress_text is not None:
        (repo / "PROGRESS-fin.md").write_text(progress_text, encoding="utf-8")
    _git(repo, "add", "file.txt")
    if progress_text is not None:
        _git(repo, "add", "PROGRESS-fin.md")
    _git(repo, "commit", "-q", "-m", "root: initial import")
    return repo


def _config(tmp_path: Path, branch: str = "") -> RunConfig:
    """Build a config for the temp repo named fin."""
    return RunConfig(name="fin", repo=tmp_path / "repo", test=["true"], branch=branch)


def _dead_pid() -> int:
    """Return the pid of a process that has already exited."""
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def test_supervisor_lock_held_true_for_a_live_pid(tmp_path: Path) -> None:
    (tmp_path / _LOCK_NAME).write_text(json.dumps({"pid": os.getpid(), "run": "/run"}), encoding="utf-8")
    assert supervisor_lock_held(tmp_path, git_dir=lambda repo: tmp_path) is True


def test_supervisor_lock_held_false_for_a_dead_pid(tmp_path: Path) -> None:
    (tmp_path / _LOCK_NAME).write_text(json.dumps({"pid": _dead_pid(), "run": "/run"}), encoding="utf-8")
    assert supervisor_lock_held(tmp_path, git_dir=lambda repo: tmp_path) is False


def test_supervisor_lock_held_false_for_an_unreadable_lock(tmp_path: Path) -> None:
    (tmp_path / _LOCK_NAME).write_text("not json", encoding="utf-8")
    assert supervisor_lock_held(tmp_path, git_dir=lambda repo: tmp_path) is False


def test_supervisor_lock_held_false_without_a_git_dir(tmp_path: Path) -> None:
    assert supervisor_lock_held(tmp_path) is False


def _write_lock(repo: Path, payload: dict[str, object]) -> None:
    (repo / _LOCK_NAME).write_text(json.dumps(payload), encoding="utf-8")


def test_supervisor_lock_holder_run_returns_the_run_key_for_a_live_pid(tmp_path: Path) -> None:
    """A live lock with a run key returns that run path, not a bool."""
    _write_lock(tmp_path, {"pid": os.getpid(), "run": "/runs/mine"})
    assert supervisor_lock_holder_run(tmp_path, git_dir=lambda repo: tmp_path) == "/runs/mine"


def test_supervisor_lock_holder_run_returns_empty_string_for_an_old_lock(tmp_path: Path) -> None:
    """An old lock with no run key returns "" so callers can say running rather than guess wrongly."""
    _write_lock(tmp_path, {"pid": os.getpid()})
    assert supervisor_lock_holder_run(tmp_path, git_dir=lambda repo: tmp_path) == ""


def test_supervisor_lock_holder_run_returns_none_for_a_dead_pid(tmp_path: Path) -> None:
    """A dead pid means no live holder; return None."""
    _write_lock(tmp_path, {"pid": _dead_pid(), "run": "/runs/gone"})
    assert supervisor_lock_holder_run(tmp_path, git_dir=lambda repo: tmp_path) is None


def test_supervisor_lock_holder_run_returns_none_without_a_git_dir(tmp_path: Path) -> None:
    """No .git means no lock to read; return None."""
    assert supervisor_lock_holder_run(tmp_path) is None


def test_finish_drops_the_file_and_commits(
    tmp_path: Path, git_template: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo(tmp_path, git_template)
    before = _git(repo, "rev-parse", "HEAD")

    assert run_finish(_config(tmp_path)) == 0
    out = capsys.readouterr().out.strip()

    assert not (repo / "PROGRESS-fin.md").exists()
    after = _git(repo, "rev-parse", "HEAD")
    assert after != before
    assert _git(repo, "rev-list", "--count", f"{before}..{after}") == "1"
    assert out == after
    assert _git(repo, "log", "-1", "--format=%s") == "chore: drop the fin progress file"


def test_finish_accepts_the_run_branch_when_it_matches(
    tmp_path: Path, git_template: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo(tmp_path, git_template)
    _git(repo, "checkout", "-q", "-b", "nightshift-27")

    assert run_finish(_config(tmp_path, branch="nightshift-27")) == 0
    capsys.readouterr()
    assert not (repo / "PROGRESS-fin.md").exists()


def test_finish_refuses_while_a_live_supervisor_holds_the_lock(
    tmp_path: Path, git_template: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo(tmp_path, git_template)
    (repo / ".git" / _LOCK_NAME).write_text(json.dumps({"pid": os.getpid(), "run": "/run"}), encoding="utf-8")

    assert run_finish(_config(tmp_path)) == 1
    err = capsys.readouterr().err
    assert "a live supervisor holds the repo lock; refusing to finish" in err
    assert (repo / "PROGRESS-fin.md").is_file()


def test_finish_ignores_a_stale_supervisor_lock(tmp_path: Path, git_template: Path) -> None:
    repo = _make_repo(tmp_path, git_template)
    (repo / ".git" / _LOCK_NAME).write_text(json.dumps({"pid": _dead_pid(), "run": "/run"}), encoding="utf-8")

    assert run_finish(_config(tmp_path)) == 0
    assert not (repo / "PROGRESS-fin.md").exists()


def test_finish_refuses_when_an_item_is_not_ticked(
    tmp_path: Path, git_template: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo(tmp_path, git_template, progress_text=_PARTIAL)

    assert run_finish(_config(tmp_path)) == 1
    err = capsys.readouterr().err
    assert "not every item is ticked or blocked (T2); refusing to finish" in err
    assert (repo / "PROGRESS-fin.md").is_file()


def test_finish_refuses_with_uncommitted_changes_to_tracked_files(
    tmp_path: Path, git_template: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo(tmp_path, git_template)
    (repo / "file.txt").write_text("one\ntwo\n", encoding="utf-8")

    assert run_finish(_config(tmp_path)) == 1
    err = capsys.readouterr().err
    assert "the repo has uncommitted changes to tracked files; refusing to finish" in err
    assert (repo / "PROGRESS-fin.md").is_file()


def test_untracked_files_do_not_block_finish(tmp_path: Path, git_template: Path) -> None:
    repo = _make_repo(tmp_path, git_template)
    (repo / "stray.txt").write_text("x\n", encoding="utf-8")

    assert run_finish(_config(tmp_path)) == 0
    assert not (repo / "PROGRESS-fin.md").exists()


def test_finish_ignores_line_ending_only_changes(tmp_path: Path, git_template: Path) -> None:
    repo = _make_repo(tmp_path, git_template)
    (repo / "file.txt").write_bytes(b"one\ntwo\n")  # known LF bytes, committed below
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "-m", "M1: set known line endings")
    (repo / "file.txt").write_bytes(b"one\r\ntwo\r\n")  # CRLF endings only

    assert run_finish(_config(tmp_path)) == 0
    assert not (repo / "PROGRESS-fin.md").exists()


def test_finish_refuses_on_the_wrong_branch(
    tmp_path: Path, git_template: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo(tmp_path, git_template)

    assert run_finish(_config(tmp_path, branch="nightshift-27")) == 1
    err = capsys.readouterr().err
    assert "repo is on branch main, this run needs nightshift-27; refusing to finish" in err
    assert (repo / "PROGRESS-fin.md").is_file()


def test_finish_when_the_file_is_already_gone(
    tmp_path: Path, git_template: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo(tmp_path, git_template, progress_text=None)
    before = _git(repo, "rev-parse", "HEAD")

    assert run_finish(_config(tmp_path)) == 0
    out = capsys.readouterr().out
    assert "PROGRESS-fin.md already gone; nothing to do" in out
    assert _git(repo, "rev-parse", "HEAD") == before


def _fail_one_git_call(monkeypatch: pytest.MonkeyPatch, fail_args: tuple[str, ...], stderr: str) -> None:
    """Wrap nightshift.finish's run_git so only calls starting with fail_args fail; the rest go to real git.

    Failing exactly one call proves that finish refuses at its own step instead of an earlier or later one.
    """

    def fake(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        if args[: len(fail_args)] == fail_args:
            return subprocess.CompletedProcess(["git", *args], 128, "", stderr)
        return real_run_git(repo, *args)

    monkeypatch.setattr("nightshift.finish.run_git", fake)


def test_finish_refuses_when_git_status_fails(
    tmp_path: Path, git_template: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path, git_template)
    _fail_one_git_call(monkeypatch, ("--no-optional-locks", "status"), "fatal: simulated status failure")

    assert run_finish(_config(tmp_path)) == 1
    err = capsys.readouterr().err
    assert err == "git status failed: fatal: simulated status failure\n"
    assert (repo / "PROGRESS-fin.md").is_file()


def test_finish_refuses_when_git_rm_fails(
    tmp_path: Path, git_template: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path, git_template)
    _fail_one_git_call(monkeypatch, ("rm", "-q"), "fatal: simulated rm failure")

    assert run_finish(_config(tmp_path)) == 1
    err = capsys.readouterr().err
    assert err == "git rm failed: fatal: simulated rm failure\n"
    assert (repo / "PROGRESS-fin.md").is_file()


def test_finish_refuses_when_git_commit_fails(
    tmp_path: Path, git_template: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path, git_template)
    before = _git(repo, "rev-parse", "HEAD")
    _fail_one_git_call(monkeypatch, ("commit",), "fatal: simulated commit failure")

    assert run_finish(_config(tmp_path)) == 1
    err = capsys.readouterr().err
    assert err == "git commit failed: fatal: simulated commit failure\n"
    assert _git(repo, "rev-parse", "HEAD") == before


def test_finish_refreshes_the_gate_copy_before_removing_the_file(
    tmp_path: Path, git_template: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """With a run dir given, the .gate copy holds the complete progress after finish removes it."""
    repo = _make_repo(tmp_path, git_template)

    assert run_finish(_config(tmp_path), tmp_path / "run") == 0

    copy = tmp_path / "run" / ".gate" / "progress.md"
    assert not (repo / "PROGRESS-fin.md").exists()
    assert copy.read_text(encoding="utf-8") == _TICKED


def test_finish_then_status_reports_the_finished_run_from_the_copy(
    tmp_path: Path, git_template: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """After finish and cleanup take the repo file away, status counts from .gate/progress.md."""
    repo = _make_repo(tmp_path, git_template)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "run.toml").write_text(
        f'[run]\nname = "fin"\nrepo = "{repo.as_posix()}"\nprefix = "T"\n[check]\ntest = ["true"]\n',
        encoding="utf-8",
    )

    assert run_finish(_config(tmp_path), run_dir) == 0
    capsys.readouterr()

    assert main(["status", str(run_dir)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "fin: 2/2 done (finished)"

    # --json agrees and marks the numbers as coming from the copy
    assert main(["status", str(run_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["from_copy"] is True
    assert payload["total"] == 2


def test_finish_without_a_run_dir_leaves_no_copy(
    tmp_path: Path, git_template: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The run dir argument is optional; direct callers that omit it change nothing about the drop."""
    repo = _make_repo(tmp_path, git_template)

    assert run_finish(_config(tmp_path)) == 0

    assert not (repo / "PROGRESS-fin.md").exists()
    assert not (tmp_path / ".gate").exists()
