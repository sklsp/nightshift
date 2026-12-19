"""The command rules of the nightshift guard: a verdict on a shell command before the agent runs it.

Ported from the hook written after 2026-12-19, when Qwen ended every python program on the PC to get rid of one hanging
test run. A text filter, not a sandbox: it stops the mistakes an agent makes, not someone who wants to get around it.
Standard library only and nothing from nightshift: this runs before every command, so it must start fast."""

import json
import re
import subprocess
from collections.abc import Iterator, Sequence
from pathlib import Path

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


def blocked_count(run_dir: Path) -> int:
    """How many blocked agent calls .gate/blocked.jsonl holds; 0 when the log is absent or cannot be read."""
    path = run_dir / ".gate" / "blocked.jsonl"
    if not path.is_file():
        return 0
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return 0
    return sum(1 for line in lines if line.strip())


# --- installing the hook file: what a repo needs for Cline to ask this guard before every command ---

GUARD_MARKER = "nightshift guard"  # sits in the first line of PreToolUse.py; a file without it belongs to someone else
RUN_DIR_LINE = re.compile(r"^RUN_DIR\s*=\s*(.+?)\s*$", re.M)


class GuardError(Exception):
    """A guard hook file could not be read, written or judged."""


def hook_path(repo: Path) -> Path:
    """The one PreToolUse.py path a repo's command guard lives at."""
    return repo / ".cline" / "hooks" / "PreToolUse.py"


def _hook_text(run_dir: Path) -> str:
    """The whole text of the PreToolUse.py that answers for run_dir.

    The first line carries GUARD_MARKER so install and remove can tell this file from one someone else wrote. Cline runs
    the file with its own python, which the hook reaches as sys.executable (absolute by contract), so the child always
    uses the interpreter that started it; stdin goes through untouched and whatever the child prints is the answer. When
    the program cannot start at all the hook says so by cancelling: a guard that passes everything through is no
    guard."""
    return "\n".join([
        f"# {GUARD_MARKER}: written by `nightshift guard`; it judges one command payload before Cline runs it.",
        "import json",
        "import subprocess",
        "import sys",
        "",
        "# The run whose rules answer here; retarget reads this line back.",
        f"RUN_DIR = {json.dumps(run_dir.resolve().as_posix())}",
        "",
        "try:",
        '    subprocess.run([sys.executable, "-m", "nightshift", "guard-hook", RUN_DIR])',
        "except Exception as exc:  # no guard means no commands: refuse instead of passing anything through",
        '    print(json.dumps({"cancel": True, "errorMessage": f"the nightshift guard cannot start: {exc}"}))',
        "",
    ])


def _is_ours(path: Path) -> bool:
    """True when the first line of a hook file carries GUARD_MARKER; an absent or unreadable file is not ours."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    return bool(lines) and GUARD_MARKER in lines[0]


def installed_hook(repo: Path) -> Path | None:
    """This repo's guard file when one carries the marker; None when there is none or it belongs to someone else."""
    path = hook_path(repo)
    return path if _is_ours(path) else None


def install(repo: Path, run_dir: Path) -> Path:
    """Write repo's PreToolUse.py so it answers for run_dir and keep the folder out of git status; returns the path.

    A file that exists without the marker belongs to someone else: GuardError says so and nothing is written."""
    path = hook_path(repo)
    if path.is_file() and not _is_ours(path):
        raise GuardError(f"{path} is not from nightshift; not changed")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_hook_text(run_dir), encoding="utf-8", newline="\n")
    except OSError as exc:
        raise GuardError(f"cannot write {path}: {exc}") from exc
    _ignore_in_git(repo)
    return path


def uninstall(repo: Path) -> bool:
    """Delete repo's guard file when it carries the marker; True when one was removed, False when there was none.

    A file without the marker belongs to someone else and stays as it is."""
    path = hook_path(repo)
    if not path.is_file():
        return False
    if not _is_ours(path):
        raise GuardError(f"{path} is not from nightshift; not changed")
    path.unlink()
    return True


def retarget(repo: Path, run_dir: Path) -> bool:
    """Point an installed guard file at run_dir; True only when it was rewritten for this run.

    No hook means nothing to do and a file without the marker stays as it is."""
    path = hook_path(repo)
    if not _is_ours(path):
        return False
    named = None
    try:
        match = RUN_DIR_LINE.search(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        match = None
    if match is not None:
        try:
            named = Path(json.loads(match.group(1)))
        except ValueError:
            named = None
    same = named is not None and named.as_posix().lower() == run_dir.resolve().as_posix().lower()
    if same:
        return False
    install(repo, run_dir)
    return True


def _ignore_in_git(repo: Path) -> bool:
    """Add .cline/hooks/ to the repo's info/exclude so Cline's hook folder stays out of git status; True on success.

    The path comes from `git rev-parse --git-path` so a worktree lands in its own git dir; a repo whose git cannot
    answer simply skips this step, because the hook file itself is what makes the guard work."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-path", "info/exclude"], cwd=repo, capture_output=True, text=True, check=False
        )
    except OSError:  # no git on this machine
        return False
    if result.returncode != 0 or not result.stdout.strip():
        return False
    exclude = Path(result.stdout.strip())
    if not exclude.is_absolute():
        exclude = repo / exclude
    try:
        current = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
    except (OSError, UnicodeDecodeError):
        return False
    if any(line.strip() == ".cline/hooks/" for line in current.splitlines()):
        return True  # already there; installing again must not add a second copy
    try:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8") as handle:
            handle.write("\n" if current and not current.endswith(("\n", "\r")) else "")
            handle.write(".cline/hooks/\n")
    except OSError:
        return False
    return True
