"""Tests for the command rules of the guard: every case of the original hook (minus the lms and conceptkit rules that
stay out) plus the extra rules a run can add."""

import pytest

from nightshift.guard import decide, texts, verdict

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
