"""The command rules of the nightshift guard: a verdict on a shell command before the agent runs it.

Ported from the hook written after 2026-12-19, when Qwen ended every python program on the PC to get rid of one hanging
test run. A text filter, not a sandbox: it stops the mistakes an agent makes, not someone who wants to get around it.
Standard library only and nothing from nightshift: this runs before every command, so it must start fast."""

import json
import re
from collections.abc import Iterator, Sequence

# git, its own options, then the subcommand: a message may say push
GIT = r"(?:^|[;&|({\n])\s*git(?:\.exe)?(?:\s+(?:-[Cc]\s+(?:\"[^\"]*\"|\S+)|--\S+))*\s+"

RULES: list[tuple[str, str]] = [
    # ending programs by name, or everything a pipeline delivers; `Stop-Process -Id 123` and
    # `taskkill /PID 123` stay allowed
    (r"\b(?:Stop-Process|spps)\b(?![^;|\n]*-Id[\s:]+[\d$(])", "ends programs by name"),
    (r"\bkill\s+-(?:Name|ProcessName)\b", "ends programs by name"),
    (r"\btaskkill\b(?![^;|\n]*/PID\s+[\d$])", "ends programs by name"),
    # /IM ends every process of one image, so it never spares a single pid
    (r"\btaskkill\b[^;|\n]*/IM\b", "ends programs by name"),
    (r"\b(?:pkill|killall)\b", "ends programs by name"),
    (r"Get-Process\b[^;\n]*\|[^;\n]*(?:\bkill\b|\.Kill\(\)|Stop-Process|spps)", "ends every program in a list"),
    # the wmic part ends a process through Windows Management Instrumentation, which also sees no pid filter here
    (r"\.Kill\(\)|\.Terminate\(\)|Invoke-CimMethod[^;\n]*Terminate|\bwmic\b[^;\n]*\bdelete\b", "ends programs"),
    # spans newlines: agent code often splits this call over several lines
    (r"psutil\.process_iter[\s\S]*\.(?:kill|terminate)\(", "ends every program in a list"),
    # any shutdown switch is enough, on Windows and Linux alike
    (r"\b(?:Stop-Computer|Restart-Computer|Stop-Service|shutdown(?:\.exe)?\s+[/-])", "stops the PC or a service"),
    (GIT + r"push\b", "git push is not for the agent"),
    # --hard, a forced clean and a dropped stash all throw away work that exists nowhere else
    (GIT + r"(?:reset\s+(?:\S+\s+)*--hard|clean\s+-\w*f|stash\s+(?:drop|clear))", "throws away work"),
    (r"\bgh\s+(?:pr|release|repo)\s+(?:create|merge|delete|edit)\b", "pull requests are not for the agent"),
    # wrangler deploy and vercel --prod both put a build online; conceptkit stayed out, it fits one project only
    (r"\bwrangler\b[^;&|\n]*\bdeploy\b|\bvercel\b[^;&|\n]*--prod\b", "puts something online"),
    (r"\b(?:Format-Volume|Clear-Disk)\b|\bdiskpart\b", "touches disks"),
]

COMPILED: list[tuple[re.Pattern[str], str]] = [(re.compile(p, re.I), why) for p, why in RULES]


def verdict(command: str) -> str | None:
    """Return the reason to block this command, or None when it may go on."""
    for pattern, why in COMPILED:
        if pattern.search(command):
            return why
    return None


def _verdict_extra(command: str, extra: Sequence[tuple[str, str]]) -> str | None:
    """The reason from the run's own (pattern, reason) pairs, tried after the built in ones."""
    for pattern, why in extra:
        if re.search(pattern, command, re.I):
            return why
    return None


def texts(value: object) -> Iterator[str]:
    """Yield every string inside value, also the strings hidden as JSON text inside a string."""
    if isinstance(value, str):
        yield value
        try:
            inner = json.loads(value)
        except ValueError:
            return
        if not isinstance(inner, str):
            yield from texts(inner)
    elif isinstance(value, dict):
        for item in value.values():
            yield from texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from texts(item)


def _mapping(value: object) -> dict[str, object]:
    """One payload part as a mapping of strings to values, or an empty one when absent or shaped differently."""
    if isinstance(value, dict):
        return {str(key): item for key, item in value.items()}
    return {}


def refuse(message: str, original: object) -> dict[str, object]:
    """Swap the commands for one that only prints the reason, so the session goes on and the agent reads why. A cancel
    ends the whole session in Cline; it is the fallback for an input this function does not know."""
    if isinstance(original, dict) and "commands" in original:
        # a PowerShell single-quoted string escapes a quote by doubling it, so the message can never break out
        quoted = message.replace("'", "''")
        override = {**original, "commands": [f"Write-Output '{quoted}'"]}
        return {"cancel": False, "overrideInput": override, "blocked": message}
    return {"cancel": True, "errorMessage": message, "blocked": message}


def offending(payload: dict[str, object], extra: Sequence[tuple[str, str]] = ()) -> tuple[str, str] | None:
    """Return the (command text, reason) of the first rule this command hits, or None when it goes on. The hook uses
    this for its log line; decide answers with it."""
    tool = _mapping(payload.get("preToolUse"))
    call = _mapping(payload.get("tool_call"))
    name = str(tool.get("toolName") or call.get("name") or "")
    if "command" not in name.lower():  # only commands; writing a file that mentions such a command is fine
        return None
    for text in texts([tool.get("parameters"), call.get("input")]):
        why = verdict(text) or _verdict_extra(text, extra)
        if why:
            return text, why
    return None


def decide(payload: dict[str, object], extra: Sequence[tuple[str, str]] = ()) -> dict[str, object]:
    """Answer one hook payload with {"cancel": False} to go on, or the refusal that names the reason. Extra rules are
    more (pattern, reason) pairs from the run config, tried after the built in ones."""
    hit = offending(payload, extra=extra)
    if hit is None:
        return {"cancel": False}
    return refuse(
        "BLOCKED by the nightshift guard, nothing was executed: this "
        + hit[1]
        + ". Other programs on this PC are not yours. End only a process you started yourself, by its number: "
        "Stop-Process -Id <number>. If you cannot go on without this, write that in the progress file "
        "and go to the next item.",
        _mapping(payload.get("tool_call")).get("input"),
    )
