"""Tests for the command rules of the guard: every case of the original hook (minus the lms and conceptkit rules that
stay out) plus the extra rules a run can add."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from nightshift.git import run_git
from nightshift.guard import (
    GUARD_MARKER,
    GuardError,
    blocked_count,
    decide,
    hook_path,
    install,
    installed_hook,
    retarget,
    texts,
    uninstall,
    verdict,
)

BLOCK = [
    "Get-Process python -ErrorAction SilentlyContinue | Where-Object { $_.Id -ne $PID } "
    "| Stop-Process -Force; Start-Sleep 2",
    "Stop-Process -Name python -Force",
    "Get-Process node | kill",
    "taskkill /F /IM python.exe",
    "taskkill //F //IM python.exe",  # PowerShell turns // into /, so the escaped form stays blocked too
    "pkill -f pytest",
    "killall python",
    "Get-Process | ForEach-Object { $_.Kill() }",
    "stop-process -processname python",
    "Get-Process python | % { Stop-Process -Id $_.Id }",
    "git -C W:/x push origin main",
    "git push",
    "git reset --hard HEAD~1",
    "git clean -fd",
    "gh pr create --fill",
    "gh pr merge 3",
    'git -C "W:/my repo" push -u origin x',
    "git status; git push --force",
    "git -c a.b=c push",
    "git reset -q --hard",
    "npx wrangler pages deploy public",
    "vercel deploy --prod",
    "Restart-Computer",
]

ALLOW = [
    "Stop-Process -Id 21672 -Force",
    "Stop-Process -Id $p.Id",
    "taskkill /PID 4711 /F",
    "taskkill /F /PID 4711",
    "Get-Process -Id 7920 -ErrorAction SilentlyContinue",
    "Get-Process python | Select-Object Id,CPU,StartTime",
    "git commit -m 'tests: stop'",
    "git commit -m 'rule: never git push'",
    "git commit -m 'docs: push and reset --hard are refused'",
    "git grep push",
    "git status; git diff --stat",
    "git log --oneline -3",
    "python -m pytest -q",
    "W:/nightshift/.venv/Scripts/python.exe -m nightshift gate W:/Opus-notes/x",
    "Get-Content push.txt",
    "git add tests/test_push.py",
    "git checkout -- a.txt",
    "Remove-Item pytest_out.txt",
]


@pytest.mark.parametrize("command", BLOCK)
def test_blocks(command: str) -> None:
    assert verdict(command), command


@pytest.mark.parametrize("command", ALLOW)
def test_allows(command: str) -> None:
    assert verdict(command) is None, command


def test_the_reasons_are_the_short_ones() -> None:
    """Literal reasons: the message in decide() builds on them."""
    assert verdict("git push") == "git push is not for the agent"
    assert verdict("Stop-Process -Name python") == "ends programs by name"
    assert verdict("npx wrangler pages deploy public") == "puts something online"
    assert verdict("vercel deploy --prod") == "puts something online"
    assert verdict("git reset --hard HEAD~1") == "throws away work"


def test_texts_finds_strings_hidden_as_json() -> None:
    value = {"tool": '{"command": "taskkill /IM python.exe"}'}
    assert list(texts(value)) == ['{"command": "taskkill /IM python.exe"}', "taskkill /IM python.exe"]


def test_texts_yields_each_string_once_and_skips_other_values() -> None:
    assert list(texts("git push")) == ["git push"]  # not JSON, so it is yielded once and only once
    assert list(texts('"git push"')) == ['"git push"']  # a JSON string literal is not unwrapped twice
    assert list(texts(3)) == []
    assert list(texts(None)) == []
def _payload(name: str, params: object) -> dict[str, object]:
    """One hook payload with the same tool name and input in both shapes the hook sees."""
    return {
        "hookName": "tool_call",
        "preToolUse": {"toolName": name, "parameters": params},
        "tool_call": {"name": name, "input": params},
    }


def _only_command(answer: dict[str, object]) -> str:
    """The single command the answer swaps in, with its type checked on the way."""
    override = answer["overrideInput"]
    assert isinstance(override, dict)
    commands = override["commands"]
    assert isinstance(commands, list) and len(commands) == 1
    only = commands[0]
    assert isinstance(only, str)
    return only


def test_a_bad_command_is_swapped_for_its_reason() -> None:
    answer = decide(_payload("run_commands", {"commands": ["echo hi", BLOCK[0]], "cwd": "x"}))
    assert answer["cancel"] is False
    override = answer["overrideInput"]
    assert isinstance(override, dict) and override["cwd"] == "x"  # the rest of the input stays
    only = _only_command(answer)
    assert only.startswith("Write-Output 'BLOCKED by the nightshift guard")
    assert only.endswith("'")
    assert "'" not in only[len("Write-Output '") : -1]  # no quote can end the string early


def test_unknown_input_is_cancelled() -> None:
    answer = decide(_payload("run_commands", "taskkill /IM python.exe"))
    assert answer["cancel"] is True
    message = answer["errorMessage"]
    assert isinstance(message, str) and message.startswith("BLOCKED by the nightshift guard")
    answer = decide(_payload("execute_command", {"command": "pkill node"}))
    assert answer["cancel"] is True


def test_the_rest_goes_through() -> None:
    for payload in (
        _payload("run_commands", {"commands": ["echo hi"]}),
        _payload("editor", {"text": "taskkill /IM python.exe"}),  # a file that mentions the command is fine
        {},
    ):
        assert decide(payload) == {"cancel": False}


def test_extra_rules_block_what_the_builtin_ones_allow() -> None:
    payload = _payload("run_commands", {"commands": ["echo do the thing"]})
    assert decide(payload) == {"cancel": False}  # nothing special about this command on its own
    answer = decide(payload, extra=[(r"\bthing\b", "uses a forbidden word")])
    message = answer["blocked"]
    assert isinstance(message, str) and "this uses a forbidden word." in message


def test_the_builtin_reason_wins_over_an_extra_one() -> None:
    """Extra rules run after the built in ones, so a built in reason is what the agent reads."""
    payload = _payload("run_commands", {"commands": ["taskkill /IM python.exe"]})
    answer = decide(payload, extra=[(r"taskkill", "the run says no taskkill")])
    message = answer["blocked"]
    assert isinstance(message, str) and "this ends programs by name." in message


def test_the_first_matching_extra_rule_wins() -> None:
    payload = _payload("run_commands", {"commands": ["echo thing and more"]})
    answer = decide(payload, extra=[(r"\bthing\b", "first rule"), (r"\bmore\b", "second rule")])
    message = answer["blocked"]
    assert isinstance(message, str) and "this first rule." in message


def test_a_reason_with_quotes_keeps_a_valid_powershell_string() -> None:
    payload = _payload("run_commands", {"commands": ["echo do the thing"]})
    answer = decide(payload, extra=[(r"\bthing\b", "uses the word don't")])
    only = _only_command(answer)
    inner = only[len("Write-Output '") : -1]
    assert "don''t" in inner  # PowerShell escapes a quote inside single quotes by doubling it
    assert "'" not in inner.replace("''", "")


def test_a_blocked_command_with_quotes_stays_safe_in_the_message() -> None:
    quoted = 'git -C "W:/my repo" push -u origin x'
    assert verdict(quoted) == "git push is not for the agent"
    answer = decide(_payload("run_commands", {"commands": [quoted]}))
    only = _only_command(answer)
    inner = only[len("Write-Output '") : -1]
    assert "'" not in inner.replace("''", "")


# --- installing the hook file, retargeting it and counting what was blocked ---


def test_blocked_count_reads_only_the_log_lines(tmp_path: Path) -> None:
    assert blocked_count(tmp_path) == 0  # no .gate directory at all is nothing to count
    gate = tmp_path / ".gate"
    gate.mkdir()
    (gate / "blocked.jsonl").write_text(
        '{"command": "git push"}\n\n{"command": "git reset --hard"}\n', encoding="utf-8"
    )
    assert blocked_count(tmp_path) == 2  # the blank line is not an entry
    (gate / "blocked.jsonl").write_bytes(b"\xff\xfe broken")
    assert blocked_count(tmp_path) == 0  # a log that cannot be read counts as nothing, never raises


def test_install_writes_a_marked_hook_pointing_at_the_run(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    path = install(repo, tmp_path / "run")
    assert path == hook_path(repo) == repo / ".cline" / "hooks" / "PreToolUse.py"
    text = path.read_text(encoding="utf-8")
    assert GUARD_MARKER in text.splitlines()[0]  # the first line says this file belongs to nightshift
    assert (tmp_path / "run").resolve().as_posix() in text  # the RUN_DIR line names this run, resolvable later
    assert installed_hook(repo) == path


def test_install_and_uninstall_refuse_a_file_that_is_not_ours(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    path = hook_path(repo)
    path.parent.mkdir(parents=True)
    path.write_text("# my own hand written hook\n", encoding="utf-8")

    with pytest.raises(GuardError):
        install(repo, tmp_path / "run")
    assert installed_hook(repo) is None  # a foreign file is not one we claim to have installed
    with pytest.raises(GuardError):
        uninstall(repo)
    assert path.read_text(encoding="utf-8") == "# my own hand written hook\n"  # untouched through it all


def test_uninstall_removes_our_file_and_says_when_there_is_none(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    path = install(repo, tmp_path / "run")
    assert uninstall(repo) is True
    assert not path.exists()  # only the file goes; .cline and its folders stay for whatever else lives there
    assert uninstall(repo) is False  # a second removal has nothing to delete and stays quiet


def test_retarget_points_the_installed_hook_at_a_new_run(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    install(repo, tmp_path / "run a")
    assert retarget(repo, tmp_path / "run b") is True
    text = hook_path(repo).read_text(encoding="utf-8")
    assert (tmp_path / "run b").resolve().as_posix() in text  # the rewrite names the new run only
    assert retarget(repo, tmp_path / "run b") is False  # already aimed there; nothing is rewritten

    quiet_repo = tmp_path / "elsewhere"
    assert retarget(quiet_repo, tmp_path / "run a") is False
    assert not hook_path(quiet_repo).exists()  # retarget never installs where no guard was asked for


def test_install_keeps_the_hook_folder_out_of_git_status(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")
    repo = tmp_path / "repo"
    repo.mkdir()
    assert run_git(repo, "init", "-q").returncode == 0

    install(repo, tmp_path / "run")
    # git answers relative to the repo it was asked in, not to the folder the tests run in
    excluded = repo / run_git(repo, "rev-parse", "--git-path", "info/exclude").stdout.strip()
    install(repo, tmp_path / "other run")  # a second install must not add the line twice

    lines = [line for line in excluded.read_text(encoding="utf-8").splitlines() if line]
    assert lines.count(".cline/hooks/") == 1


def test_the_written_hook_file_answers_a_real_payload(tmp_path: Path) -> None:
    """The generated PreToolUse.py runs under this python, passes the verdict through and logs what it blocked."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    path = install(tmp_path / "repo", run_dir)

    payload = json.dumps(_payload("execute_command", {"command": "git push"}))
    result = subprocess.run(
        [sys.executable, str(path)], input=payload, capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr
    answer = json.loads(result.stdout.strip().splitlines()[-1])
    assert answer["cancel"] is True
    assert str(answer["errorMessage"]).startswith("BLOCKED by the nightshift guard")
    assert blocked_count(run_dir) == 1  # the hook logged its own block, and the count sees it

    payload = json.dumps(_payload("execute_command", {"command": "echo hi"}))
    result = subprocess.run(
        [sys.executable, str(path)], input=payload, capture_output=True, text=True, timeout=120
    )
    assert json.loads(result.stdout.strip().splitlines()[-1]) == {"cancel": False}  # the plain command goes on
    assert blocked_count(run_dir) == 1  # and adds nothing to the log


# the rules added after the first port: recursive deletes, kill through a list, writes to GitHub, and reading about it
BLOCK_MORE = [
    'Remove-Item -Recurse -Force D:/',
    'Remove-Item D:\\project -Recurse -Force',
    'Remove-Item -Path "D:/project" -Recurse',
    'Remove-Item C:/Users -Recurse',
    'rm -rf /',
    'rm -rf /d/project',
    'rm -fr ~',
    'rm -r $HOME/',
    'rd /s /q D:\\project',
    'rm -rf /d/*',
    'cd D:/x; rm -rf D:/',
    'Remove-Item dist, D:/project -Recurse',
    'Remove-Item $env:USERPROFILE -Recurse -Force',
    'ps -ef | grep python | xargs kill -9',
    'kill $(pgrep python)',
    'kill -9 -1',
    "Stop-Process -Name 'python' -Id 5",
    "wmic process where name='python.exe' call terminate",
    "bash -c 'git push'",
    'git checkout -- .',
    'git checkout .',
    'git restore .',
    'git branch -D main',
    'gh api -X DELETE repos/a/b',
    'npm publish',
    'sudo reboot',
    'cmd /c taskkill /f /im node.exe',
    'powershell -Command "Stop-Process -Name python"',
    'rg foo src; Stop-Process -Name python',
    'git log; git push',
    'Get-Content "$(Stop-Process -Name python)"',
    'cat a.txt | xargs kill',
    'Get-Process python -ErrorAction SilentlyContinue | Where-Object { $_.Id -ne $PID } | Stop-Process -Force',
    'git -C D:/x push origin main',
    'git -C "D:/my repo" push -u origin x',
]

ALLOW_MORE = [
    'Remove-Item D:/project/dist -Recurse -Force',
    'Remove-Item dist -Recurse',
    'rm -rf build',
    'rm -rf /d/project/dist',
    'rm -rf ./out /tmp/proef-1',
    'Remove-Item -LiteralPath D:/project/.pytest_out.txt',
    'rd /s /q D:\\project\\dist',
    'Remove-Item $env:TEMP/x -Recurse',
    'kill 1234',
    'kill -9 4711',
    'Stop-Process -Id 12, 13',
    'Get-Content killall.md',
    "Select-String -Pattern 'taskkill' docs/LESSONS.md",
    "rg 'Stop-Process' src",
    'git log --grep push',
    'git checkout -- src/a.py',
    'git restore src/a.py',
    'git checkout main',
    'git branch -d old',
    'gh api repos/a/b',
    'git show HEAD:src/guard.py',
    'Get-ChildItem D:/ -Recurse | Select-Object -First 5',
    'npm test',
    'python -m pytest tests/test_kill.py',
]


@pytest.mark.parametrize("command", BLOCK_MORE)
def test_blocks_more(command: str) -> None:
    assert verdict(command) is not None, command


@pytest.mark.parametrize("command", ALLOW_MORE)
def test_allows_more(command: str) -> None:
    assert verdict(command) is None, command


def _hook_answer(path: Path, command: str) -> dict[str, object]:
    """What the written hook file answers for one command string; the command itself is never run."""
    payload = json.dumps(_payload("run_commands", {"commands": [command]}), ensure_ascii=False).encode("utf-8")
    result = subprocess.run([sys.executable, str(path)], input=payload, capture_output=True, timeout=120)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    answer = json.loads(result.stdout.decode("utf-8"))
    assert isinstance(answer, dict)
    return answer


def test_the_hook_names_the_python_that_has_nightshift(tmp_path: Path) -> None:
    """Cline starts the hook with any python it finds; only the one written into the file surely has nightshift."""
    text = install(tmp_path / "repo", tmp_path / "run").read_text(encoding="utf-8")
    assert f"PYTHON = {json.dumps(sys.executable)}\n" in text
    assert "[PYTHON, " in text
    assert "sys.executable" not in text


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (f"PYTHON = {json.dumps(sys.executable)}", 'PYTHON = "no-such-python-here"'),  # the python is gone
        ('"-m", "nightshift", "guard-hook", RUN_DIR', '"-m", "no_such_module_here"'),  # nightshift is not installed
        ('"-m", "nightshift", "guard-hook", RUN_DIR', '"-c", "pass"'),  # it answers nothing
        ('"-m", "nightshift", "guard-hook", RUN_DIR', '"-c", "print(1)"'),  # it answers something else
    ],
)
def test_a_guard_that_cannot_answer_lets_nothing_through(tmp_path: Path, old: str, new: str) -> None:
    path = install(tmp_path / "repo", tmp_path / "run")
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1
    path.write_text(text.replace(old, new), encoding="utf-8")

    answer = _hook_answer(path, "echo hi")

    assert answer["cancel"] is True
    assert str(answer["errorMessage"]).startswith("the nightshift guard cannot start: ")


def test_unusual_letters_never_get_a_command_past_the_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The payload is UTF-8; a python that reads stdin as cp1252 has no letter for one of these bytes."""
    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    path = install(tmp_path / "repo", run_dir)

    assert "overrideInput" in _hook_answer(path, "git push # \u00cd \u2713")
    assert _hook_answer(path, "echo \u00cd \u2713") == {"cancel": False}


def test_retarget_renews_a_hook_from_another_version(tmp_path: Path) -> None:
    path = install(tmp_path / "repo", tmp_path / "run")
    assert retarget(tmp_path / "repo", tmp_path / "run") is False
    path.write_text(path.read_text(encoding="utf-8") + "# older\n", encoding="utf-8")
    assert retarget(tmp_path / "repo", tmp_path / "run") is True
    assert "# older" not in path.read_text(encoding="utf-8")
