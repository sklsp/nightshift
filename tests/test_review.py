"""Tests for the nightshift review command."""

import shutil
import subprocess
from pathlib import Path

import pytest

from nightshift.cli import main


def _git(repo: Path, *args: str) -> None:
    """Run one git command in repo and fail the test when it errors."""
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"


def _short_hash(repo: Path, ref: str) -> str:
    """Return the short hash of one revision in repo."""
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--short", ref], capture_output=True, text=True, stdin=subprocess.DEVNULL
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _run_dir(tmp_path: Path, items_md: str, protect: list[str] | None = None) -> tuple[Path, Path]:
    """Create a fresh git repo on main and a run dir pointing at it; return (repo, run_dir)."""
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "review@example.com")
    _git(repo, "config", "user.name", "Review Test")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    protect_line = ""
    if protect is not None:
        values = ", ".join(f'"{value}"' for value in protect)
        protect_line = f"protect = [{values}]\n"
    (run_dir / "run.toml").write_text(
        f'[run]\nname = "rev"\nrepo = "{repo.as_posix()}"\nprefix = "Q"\n{protect_line}[check]\ntest = []\n',
        encoding="utf-8",
    )
    (run_dir / "items.md").write_text(items_md, encoding="utf-8")
    return repo, run_dir


def _commit(repo: Path, files: dict[str, str], subject: str) -> None:
    """Write the given files into repo and commit them with the given subject."""
    for name, content in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "--", *files)
    _git(repo, "commit", "-q", "-m", subject, "-m", "1 passed in 0.1s")


_ONE_ITEM = "# Items\n\n## first item\nDo the first thing.\n"

_TWO_ITEMS = (
    "# Items\n\n## first item\nDo the first thing.\n\n## second item\nDo the second thing.\n"
)


def test_review_prints_the_exact_block(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"src/app.py": "x = 1\ny = 2\nz = 3\n"}, "root: initial import")
    _commit(
        repo,
        {
            "src/app.py": "x = 1\ny = 2\nz = 3\nw = 4\nv = 5\n",
            "tests/test_app.py": "def test_one():\n    assert 1 == 1\n\n\ndef test_two():\n    assert 2 == 2\n",
        },
        "Q1: first item",
    )
    commit_hash = _short_hash(repo, "HEAD")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({commit_hash})\n"
        "  files: 2 (+8 -0)  src/app.py, tests/test_app.py\n"
        "  tests: 0 -> 2\n"
    )


def test_review_warns_when_tests_shrink(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    three_tests = "def test_one():\n    pass\n\n\ndef test_two():\n    pass\n\n\ndef test_three():\n    pass\n"
    two_tests = "def test_one():\n    pass\n\n\ndef test_two():\n    pass\n"
    _commit(repo, {"tests/test_app.py": three_tests}, "root: initial import")
    _commit(repo, {"tests/test_app.py": two_tests}, "Q1: first item")
    commit_hash = _short_hash(repo, "HEAD")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({commit_hash})\n"
        "  files: 1 (+0 -4)  tests/test_app.py\n"
        "  tests: 3 -> 2\n"
        "  ! fewer tests in tests/test_app.py (3 -> 2)\n"
        "  ! removes test test_three from tests/test_app.py\n"
    )


def test_review_warns_on_protected_paths(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM, protect=[".github/"])
    _commit(repo, {"src/app.py": "x = 1\n"}, "root: initial import")
    _commit(repo, {".github/ci.yml": "jobs: {}\n"}, "Q1: first item")
    commit_hash = _short_hash(repo, "HEAD")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({commit_hash})\n"
        "  files: 1 (+1 -0)  .github/ci.yml\n"
        "  tests: 0 -> 0\n"
        "  ! touches protected .github/ci.yml\n"
    )


def test_review_warns_on_many_files(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    names = [f"file{i:02d}.txt" for i in range(16)]
    _commit(repo, {"seed.txt": "start\n"}, "root: initial import")
    _commit(repo, {name: f"{i}\n" for i, name in enumerate(names)}, "Q1: first item")
    commit_hash = _short_hash(repo, "HEAD")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({commit_hash})\n"
        f"  files: 16 (+16 -0)  {', '.join(names)}\n"
        "  tests: 0 -> 0\n"
        "  ! more than 15 files (16)\n"
    )


def test_review_says_no_commit_for_missing_items(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, run_dir = _run_dir(tmp_path, _TWO_ITEMS)
    _commit(repo, {"src/app.py": "x = 1\n"}, "root: initial import")
    _commit(repo, {"src/app.py": "x = 2\n"}, "Q1: first item")
    commit_hash = _short_hash(repo, "HEAD")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({commit_hash})\n"
        "  files: 1 (+1 -1)  src/app.py\n"
        "  tests: 0 -> 0\n"
        "Q2 second item: no commit\n"
    )


def test_review_warns_on_commits_without_run_prefix(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"src/app.py": "x = 1\n"}, "root: initial import")
    _commit(repo, {"src/app.py": "x = 2\n"}, "Q1: first item")
    q1_hash = _short_hash(repo, "HEAD")
    _commit(repo, {"src/app.py": "x = 3\n"}, "L2: stray work")
    l2_hash = _short_hash(repo, "HEAD")
    _commit(repo, {"src/app.py": "x = 4\n"}, "M3: more stray")
    m3_hash = _short_hash(repo, "HEAD")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({q1_hash})\n"
        "  files: 1 (+1 -1)  src/app.py\n"
        "  tests: 0 -> 0\n"
        f'warning: {m3_hash} "M3: more stray" does not start with the run prefix Q\n'
        f'warning: {l2_hash} "L2: stray work" does not start with the run prefix Q\n'
    )


def test_review_allows_chore_commits(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"src/app.py": "x = 1\n"}, "root: initial import")
    _commit(repo, {"src/app.py": "x = 2\n"}, "Q1: first item")
    q1_hash = _short_hash(repo, "HEAD")
    _commit(repo, {"src/app.py": "x = 3\n"}, "chore: tidy up")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({q1_hash})\n"
        "  files: 1 (+1 -1)  src/app.py\n"
        "  tests: 0 -> 0\n"
    )


def test_review_warns_when_javascript_tests_shrink(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    five_tests = (
        "test('one', () => {})\n"
        "it('two', () => {})\n"
        "test.only('three', () => {})\n"
        "it.skip('four', () => {})\n"
        "test(`five`, () => {})\n"
    )
    three_tests = (
        "test('one', () => {})\n"
        "it('two', () => {})\n"
        "test.only('three', () => {})\n"
    )
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/app.test.mjs": five_tests}, "root: initial import")
    _commit(repo, {"tests/app.test.mjs": three_tests}, "Q1: first item")
    commit_hash = _short_hash(repo, "HEAD")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({commit_hash})\n"
        "  files: 1 (+0 -2)  tests/app.test.mjs\n"
        "  tests: 5 -> 3\n"
        "  ! fewer tests in tests/app.test.mjs (5 -> 3)\n"
        "  ! removes test five from tests/app.test.mjs\n"
        "  ! removes test four from tests/app.test.mjs\n"
    )


def test_review_counts_async_python_tests(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    two_async = "async def test_one():\n    pass\n\n\nasync def test_two():\n    pass\n"
    one_async = "async def test_one():\n    pass\n"
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/test_app.py": two_async}, "root: initial import")
    _commit(repo, {"tests/test_app.py": one_async}, "Q1: first item")
    commit_hash = _short_hash(repo, "HEAD")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({commit_hash})\n"
        "  files: 1 (+0 -4)  tests/test_app.py\n"
        "  tests: 2 -> 1\n"
        "  ! fewer tests in tests/test_app.py (2 -> 1)\n"
        "  ! removes test test_two from tests/test_app.py\n"
    )


def test_review_ignores_non_test_javascript_files(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    five_calls = "test('a')\ntest('b')\ntest('c')\ntest('d')\ntest('e')\n"
    three_calls = "test('a')\ntest('b')\ntest('c')\n"
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"src/util.mjs": five_calls}, "root: initial import")
    _commit(repo, {"src/util.mjs": three_calls}, "Q1: first item")
    commit_hash = _short_hash(repo, "HEAD")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({commit_hash})\n"
        "  files: 1 (+0 -2)  src/util.mjs\n"
        "  tests: 0 -> 0\n"
    )


def test_review_counts_loop_generated_tests_once(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Documented limit of the line count: one loop body with a test( line counts as one test.
    loop_body = "for (const name of names) {\n  test(name, () => {})\n}\n"
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/app.test.mjs": loop_body}, "root: initial import")
    _git(repo, "rm", "-q", "--", "tests/app.test.mjs")
    _git(repo, "commit", "-q", "-m", "Q1: first item", "-m", "1 passed in 0.1s")
    commit_hash = _short_hash(repo, "HEAD")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({commit_hash})\n"
        "  files: 1 (+0 -3)  tests/app.test.mjs\n"
        "  tests: 1 -> 0\n"
        "  ! fewer tests in tests/app.test.mjs (1 -> 0)\n"
    )


def test_review_tip_falls_back_to_head_when_config_branch_does_not_exist(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # run.toml names a branch that does not exist in the repo; _tip must fall back to HEAD so the
    # item commits on the current branch still show up
    from nightshift.config import load_config
    from nightshift.review import _tip

    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    # name a branch that does not exist in the repo; _tip must fall back to HEAD so the item
    # commits on the current branch still show up
    (run_dir / "run.toml").write_text(
        f'[run]\nname = "rev"\nrepo = "{repo.as_posix()}"\nbranch = "ghost-branch"\nprefix = "Q"\n[check]\ntest = []\n',
        encoding="utf-8",
    )
    config = load_config(run_dir)

    assert _tip(config) == "HEAD"

    # and end to end the block still renders from HEAD's history
    _commit(repo, {"src/app.py": "x = 1\n"}, "root: initial import")
    _commit(repo, {"src/app.py": "x = 2\n", "tests/test_app.py": "def test_one():\n    pass\n"}, "Q1: first item")
    commit_hash = _short_hash(repo, "HEAD")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({commit_hash})\n"
        "  files: 2 (+3 -1)  src/app.py, tests/test_app.py\n"
        "  tests: 0 -> 1\n"
    )


def test_review_numstat_is_zero_when_git_show_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # a git show that fails (returncode 128, like a missing object) must not break the review;
    # _numstat answers (0, 0) instead of raising or guessing
    import subprocess

    from nightshift import review as review_module

    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"src/app.py": "x = 1\ny = 2\n"}, "root: initial import")
    _commit(repo, {"src/app.py": "x = 3\n"}, "Q1: first item")
    commit_hash = _short_hash(repo, "HEAD")

    from nightshift.git import run_git as real_run_git

    def fake_run_git(repo_path: Path, *args: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "show":
            return subprocess.CompletedProcess(list(args), 128, "", "fatal: bad revision")
        return real_run_git(repo_path, *args, timeout=timeout)

    monkeypatch.setattr(review_module, "run_git", fake_run_git)

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({commit_hash})\n"
        "  files: 1 (+0 -0)  src/app.py\n"
        "  tests: 0 -> 0\n"
    )


def test_review_names_a_removed_test_even_when_the_count_grows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # a commit that removes test_a and adds test_b and test_c must warn about test_a by name;
    # the count alone goes up, so only the names catch this removal
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/test_x.py": "def test_a():\n    pass\n"}, "root: initial import")
    _commit(
        repo,
        {
            "tests/test_x.py": (
                "async def test_b():\n    pass\n\n\ndef test_c():\n    pass\n"
            )
        },
        "Q1: first item",
    )
    commit_hash = _short_hash(repo, "HEAD")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({commit_hash})\n"
        "  files: 1 (+5 -1)  tests/test_x.py\n"
        "  tests: 1 -> 2\n"
        "  ! removes test test_a from tests/test_x.py\n"
    )


def test_review_gives_no_warning_when_only_tests_are_added(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/test_x.py": "def test_one():\n    pass\n"}, "root: initial import")
    _commit(
        repo,
        {"tests/test_x.py": "def test_one():\n    pass\n\n\ndef test_two():\n    pass\n"},
        "Q1: first item",
    )
    commit_hash = _short_hash(repo, "HEAD")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({commit_hash})\n"
        "  files: 1 (+4 -0)  tests/test_x.py\n"
        "  tests: 1 -> 2\n"
    )


def test_review_names_the_tests_of_a_deleted_test_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # a deleted file gives the warnings for all its tests; async def names too
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(
        repo,
        {"tests/test_x.py": "def test_alpha():\n    pass\n\n\nasync def test_beta():\n    pass\n"},
        "root: initial import",
    )
    _git(repo, "rm", "-q", "--", "tests/test_x.py")
    _git(repo, "commit", "-q", "-m", "Q1: first item", "-m", "1 passed in 0.1s")
    commit_hash = _short_hash(repo, "HEAD")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({commit_hash})\n"
        "  files: 1 (+0 -6)  tests/test_x.py\n"
        "  tests: 2 -> 0\n"
        "  ! fewer tests in tests/test_x.py (2 -> 0)\n"
        "  ! removes test test_alpha from tests/test_x.py\n"
        "  ! removes test test_beta from tests/test_x.py\n"
    )


def test_review_caps_removed_test_names_at_five_lines(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seven = "".join(f"def test_{n:02d}():\n    pass\n\n\n" for n in range(1, 8))
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/test_x.py": seven}, "root: initial import")
    _git(repo, "rm", "-q", "--", "tests/test_x.py")
    _git(repo, "commit", "-q", "-m", "Q1: first item", "-m", "1 passed in 0.1s")
    commit_hash = _short_hash(repo, "HEAD")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({commit_hash})\n"
        "  files: 1 (+0 -28)  tests/test_x.py\n"
        "  tests: 7 -> 0\n"
        "  ! fewer tests in tests/test_x.py (7 -> 0)\n"
        "  ! removes test test_01 from tests/test_x.py\n"
        "  ! removes test test_02 from tests/test_x.py\n"
        "  ! removes test test_03 from tests/test_x.py\n"
        "  ! removes test test_04 from tests/test_x.py\n"
        "  ! removes test test_05 from tests/test_x.py\n"
        "  ! removes 2 more tests from tests/test_x.py\n"
    )


def test_review_warns_when_a_javascript_test_is_renamed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # a renamed test (old name gone, new name added) is reported as removed; the reviewer decides.
    # double and single quotes both count as plain strings
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/app.test.ts": 'it("old", () => {})\n'}, "root: initial import")
    _commit(repo, {"tests/app.test.ts": "it('new', () => {})\n"}, "Q1: first item")
    commit_hash = _short_hash(repo, "HEAD")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({commit_hash})\n"
        "  files: 1 (+1 -1)  tests/app.test.ts\n"
        "  tests: 1 -> 1\n"
        "  ! removes test old from tests/app.test.ts\n"
    )


def test_review_tip_is_the_run_branch_when_it_exists(tmp_path: Path) -> None:
    # the healthy side of the fallback above: a branch that exists is used as the tip, not HEAD
    from nightshift.config import load_config
    from nightshift.review import _tip

    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"src/app.py": "x = 1\n"}, "root: initial import")
    subprocess.run(["git", "-C", str(repo), "branch", "run-b"], check=True, capture_output=True)
    (run_dir / "run.toml").write_text(
        f'[run]\nname = "rev"\nrepo = "{repo.as_posix()}"\nbranch = "run-b"\nprefix = "Q"\n[check]\ntest = []\n',
        encoding="utf-8",
    )
    assert _tip(load_config(run_dir)) == "run-b"


def test_review_counts_a_subject_behind_a_byte_order_mark_as_the_item_commit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"src/app.py": "x = 1\n"}, "root: initial import")
    # the subject starts with U+FEFF; it must still count as Q1's commit and gain the review warning
    _commit(repo, {"src/app.py": "x = 1\ny = 2\nz = 3\n"}, "\ufeffQ1: first item")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({_short_hash(repo, 'HEAD')})\n"
        "  files: 1 (+2 -0)  src/app.py\n"
        "  tests: 0 -> 0\n"
        "  ! subject starts with a byte-order mark (U+FEFF)\n"
    )


def test_review_gives_no_byte_order_mark_warning_to_a_plain_subject(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"src/app.py": "x = 1\n"}, "root: initial import")
    _commit(repo, {"src/app.py": "x = 1\ny = 2\nz = 3\n"}, "Q1: first item")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert "byte-order mark" not in out


def test_review_names_a_test_whose_expectation_changed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # one assert changed inside a kept test; the reviewer must see which expectation moved
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/test_app.py": "def test_one():\n    assert x == 1\n"}, "root: initial import")
    _commit(repo, {"tests/test_app.py": "def test_one():\n    assert x == 2\n"}, "Q1: first item")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({_short_hash(repo, 'HEAD')})\n"
        "  files: 1 (+1 -1)  tests/test_app.py\n"
        "  tests: 1 -> 1\n"
        "  ! changes what test_one expects in tests/test_app.py (1 check gone)\n"
    )


def test_review_names_a_multiline_list_assert_where_one_element_changed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # a list spread over several lines; changing one element still counts as one gone check
    old = "def test_list():\n    assert items == [\n        1,\n        2,\n        3,\n    ]\n"
    new = "def test_list():\n    assert items == [\n        1,\n        9,\n        3,\n    ]\n"
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/test_app.py": old}, "root: initial import")
    _commit(repo, {"tests/test_app.py": new}, "Q1: first item")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({_short_hash(repo, 'HEAD')})\n"
        "  files: 1 (+1 -1)  tests/test_app.py\n"
        "  tests: 1 -> 1\n"
        "  ! changes what test_list expects in tests/test_app.py (1 check gone)\n"
    )


def test_review_names_a_changed_pytest_raises_match(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # a pytest.raises(match=) call is an expectation too; loosening the match must be named
    old = 'import pytest\n\n\ndef test_raises():\n    with pytest.raises(ValueError, match="bad"):\n        pass\n'
    new = 'import pytest\n\n\ndef test_raises():\n    with pytest.raises(ValueError, match="worse"):\n        pass\n'
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/test_app.py": old}, "root: initial import")
    _commit(repo, {"tests/test_app.py": new}, "Q1: first item")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({_short_hash(repo, 'HEAD')})\n"
        "  files: 1 (+1 -1)  tests/test_app.py\n"
        "  tests: 1 -> 1\n"
        "  ! changes what test_raises expects in tests/test_app.py (1 check gone)\n"
    )


def test_review_gives_no_warning_when_a_test_only_gains_an_assert(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # adding a check keeps every old expectation; nothing is gone so nothing warns
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/test_app.py": "def test_one():\n    assert x == 1\n"}, "root: initial import")
    _commit(
        repo,
        {"tests/test_app.py": "def test_one():\n    assert x == 1\n    assert y == 2\n"},
        "Q1: first item",
    )

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({_short_hash(repo, 'HEAD')})\n"
        "  files: 1 (+1 -0)  tests/test_app.py\n"
        "  tests: 1 -> 1\n"
    )


def test_review_gives_no_warning_when_a_test_is_only_reformatted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # the same check spread over more lines plus a comment; unparsed text stays equal so no warning
    old = "def test_one():\n    assert x == 1 and y == 2\n"
    new = (
        "def test_one():\n"
        "    # a comment that changed nothing about the check\n"
        "    assert (\n"
        "        x == 1\n"
        "        and y == 2\n"
        "    )\n"
    )
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/test_app.py": old}, "root: initial import")
    _commit(repo, {"tests/test_app.py": new}, "Q1: first item")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({_short_hash(repo, 'HEAD')})\n"
        "  files: 1 (+5 -1)  tests/test_app.py\n"
        "  tests: 1 -> 1\n"
    )


def test_review_names_changed_expectations_in_async_and_class_tests(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # async def and methods of a class are tests too; both changes warn, sorted by name
    old = (
        "class TestThing:\n"
        "    def test_method(self):\n"
        "        assert self.value == 1\n"
        "\n"
        "\n"
        "async def test_async():\n"
        "    assert await fetch() == 2\n"
    )
    new = (
        "class TestThing:\n"
        "    def test_method(self):\n"
        "        assert self.value == 5\n"
        "\n"
        "\n"
        "async def test_async():\n"
        "    assert await fetch() == 6\n"
    )
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/test_app.py": old}, "root: initial import")
    _commit(repo, {"tests/test_app.py": new}, "Q1: first item")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({_short_hash(repo, 'HEAD')})\n"
        "  files: 1 (+2 -2)  tests/test_app.py\n"
        "  tests: 2 -> 2\n"
        "  ! changes what test_async expects in tests/test_app.py (1 check gone)\n"
        "  ! changes what test_method expects in tests/test_app.py (1 check gone)\n"
    )


def test_review_caps_changed_expectation_names_at_five_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # seven kept tests each lose one check; five get their own line and two collapse into one
    old = "".join(f"def test_{n:02d}():\n    assert x == {n}\n\n\n" for n in range(1, 8))
    new = "".join(f"def test_{n:02d}():\n    assert x == {n * 10}\n\n\n" for n in range(1, 8))
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/test_app.py": old}, "root: initial import")
    _commit(repo, {"tests/test_app.py": new}, "Q1: first item")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({_short_hash(repo, 'HEAD')})\n"
        "  files: 1 (+7 -7)  tests/test_app.py\n"
        "  tests: 7 -> 7\n"
        "  ! changes what test_01 expects in tests/test_app.py (1 check gone)\n"
        "  ! changes what test_02 expects in tests/test_app.py (1 check gone)\n"
        "  ! changes what test_03 expects in tests/test_app.py (1 check gone)\n"
        "  ! changes what test_04 expects in tests/test_app.py (1 check gone)\n"
        "  ! changes what test_05 expects in tests/test_app.py (1 check gone)\n"
        "  ! changes what 2 more tests expect in tests/test_app.py\n"
    )


def test_review_gives_no_warning_for_a_file_that_does_not_parse(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # the new version is broken python; _expectations gives {} so there is no crash and no warning
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/test_app.py": "def test_one():\n    assert x == 1\n"}, "root: initial import")
    _commit(repo, {"tests/test_app.py": "def test_one(:\n    assert x == 1\n"}, "Q1: first item")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({_short_hash(repo, 'HEAD')})\n"
        "  files: 1 (+1 -1)  tests/test_app.py\n"
        "  tests: 1 -> 1\n"
    )


def test_review_gives_no_expectation_warning_for_a_new_test_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # a brand new test file has no old version; there is nothing to compare so no warning
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"src/app.py": "x = 1\n"}, "root: initial import")
    _commit(
        repo,
        {"tests/test_app.py": "def test_one():\n    assert x == 1\n"},
        "Q1: first item",
    )

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({_short_hash(repo, 'HEAD')})\n"
        "  files: 1 (+2 -0)  tests/test_app.py\n"
        "  tests: 0 -> 1\n"
    )


def test_expectations_merges_duplicate_names_and_rejects_broken_source() -> None:
    # two functions share a name; their texts go together under that name, and broken source gives {}
    from nightshift.review import _expectations

    source = "def test_same():\n    assert x == 1\n\n\nclass C:\n    def test_same(self):\n        assert y == 2\n"
    assert _expectations(source) == {"test_same": ["assert x == 1", "assert y == 2"]}
    assert _expectations("def (:") == {}


def test_review_names_a_changed_js_assert_equal(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # a node:test file whose assert.equal changed must warn by the test name
    old = "import { test } from 'node:test'\ntest('adds', () => {\n  assert.equal(add(1), 2)\n})\n"
    new = "import { test } from 'node:test'\ntest('adds', () => {\n  assert.equal(add(1), 3)\n})\n"
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/app.test.mjs": old}, "root: initial import")
    _commit(repo, {"tests/app.test.mjs": new}, "Q1: first item")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({_short_hash(repo, 'HEAD')})\n"
        "  files: 1 (+1 -1)  tests/app.test.mjs\n"
        "  tests: 1 -> 1\n"
        "  ! changes what adds expects in tests/app.test.mjs (1 check gone)\n"
    )


def test_review_names_a_changed_typescript_expect_to_be(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # a .spec.ts file whose expect(...).toBe changed must warn by the it name
    old = "it('renders', () => {\n  expect(view.count()).toBe(1)\n})\n"
    new = "it('renders', () => {\n  expect(view.count()).toBe(2)\n})\n"
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/view.spec.ts": old}, "root: initial import")
    _commit(repo, {"tests/view.spec.ts": new}, "Q1: first item")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({_short_hash(repo, 'HEAD')})\n"
        "  files: 1 (+1 -1)  tests/view.spec.ts\n"
        "  tests: 1 -> 1\n"
        "  ! changes what renders expects in tests/view.spec.ts (1 check gone)\n"
    )


def test_review_names_a_js_check_spread_over_lines_where_one_value_changed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # one check over three lines with unbalanced parentheses; changing a value is still one gone check
    old = "it('spans', () => {\n  expect(\n    normalize(raw)\n  ).toBe(42)\n})\n"
    new = "it('spans', () => {\n  expect(\n    normalize(raw)\n  ).toBe(43)\n})\n"
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/app.test.mjs": old}, "root: initial import")
    _commit(repo, {"tests/app.test.mjs": new}, "Q1: first item")

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({_short_hash(repo, 'HEAD')})\n"
        "  files: 1 (+1 -1)  tests/app.test.mjs\n"
        "  tests: 1 -> 1\n"
        "  ! changes what spans expects in tests/app.test.mjs (1 check gone)\n"
    )


def test_review_gives_no_js_warning_when_a_test_only_gains_a_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # adding a second check keeps every old text; nothing is gone so nothing warns
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/app.test.mjs": "it('gains', () => {\n  assert.equal(a, 1)\n})\n"}, "root: initial import")
    _commit(
        repo,
        {"tests/app.test.mjs": "it('gains', () => {\n  assert.equal(a, 1)\n  expect(b).toBe(2)\n})\n"},
        "Q1: first item",
    )

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({_short_hash(repo, 'HEAD')})\n"
        "  files: 1 (+1 -0)  tests/app.test.mjs\n"
        "  tests: 1 -> 1\n"
    )


def test_review_gives_no_js_warning_when_a_check_is_only_reindented(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # the check text collapses whitespace runs, so a pure re-indent changes nothing
    repo, run_dir = _run_dir(tmp_path, _ONE_ITEM)
    _commit(repo, {"tests/app.test.mjs": "it('same', () => {\n  assert.equal(x, 1)\n})\n"}, "root: initial import")
    _commit(
        repo,
        {"tests/app.test.mjs": "it('same', () => {\n      assert.equal(x, 1)\n})\n"},
        "Q1: first item",
    )

    code = main(["review", str(run_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        f"Q1 first item ({_short_hash(repo, 'HEAD')})\n"
        "  files: 1 (+1 -1)  tests/app.test.mjs\n"
        "  tests: 1 -> 1\n"
    )


def test_js_expectations_collapses_whitespace_and_joins_balanced_lines() -> None:
    # the line scan directly: one check over three lines, whitespace collapsed, trailing ";" gone
    from nightshift.review import _js_expectations

    source = "test('spans', () => {\n  expect(\n    normalize(raw)\n  ).toBe(42);\n})\n"
    assert _js_expectations(source) == {"spans": ["expect( normalize(raw) ).toBe(42)"]}
