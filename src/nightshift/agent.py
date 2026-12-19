"""Launch and check on an external coding agent.

Example for the Cline CLI in run.toml ([agent] section):

    launch = ["cline-cli", "-z", "-c", "<repo>", "-P", "lmstudio", "-m", "<model>", "{message}"]
    status = ["cline-cli", "history", "--json", "--limit", "1"]
    running_pattern = '"status":"running"'

Note for Cline: the launch command may print "zen dispatch failed" while the session still starts;
nightshift does not treat launch output as failure.
"""

import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from nightshift.config import RunConfig

_STATUS_TIMEOUT_SECONDS = 10
# ANSI escape sequences (CSI): a launch command may print coloured text, and the logs must stay plain
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


class AgentError(ValueError):
    """The agent section of run.toml is missing or invalid."""


def _strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences so the logs stay plain text on every platform."""
    return _ANSI_RE.sub("", text)


def launch_log_path(run_dir: Path) -> Path:
    """Return the .gate file that collects the captured output of every agent launch."""
    return run_dir / ".gate" / "launch.log"


def append_launch_output(run_dir: Path, output: str) -> None:
    """Append one launch's captured output to .gate/launch.log under a timestamp header.

    The log is for reading the run afterwards; creating .gate or writing it may fail (a read-only
    machine), and that must never stop the supervisor, so every OSError is swallowed here.
    """
    try:
        path = launch_log_path(run_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().isoformat(timespec="seconds")
        text = _strip_ansi(output)
        if not text.endswith("\n"):
            text += "\n"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"# {stamp}\n{text}")
    except OSError:
        pass


def launch(config: RunConfig, message: str, *, run_dir: Path | None = None) -> int:
    """Run the configured launch command with every {message} replaced; return its exit code.

    The command's stdout and stderr are captured instead of passing through to this terminal; when
    run_dir is given they are appended to .gate/launch.log (see append_launch_output).
    """
    if not config.launch:
        raise AgentError("missing required key 'agent.launch'")
    command = [arg.replace("{message}", message) for arg in config.launch]
    result = subprocess.run(
        command, cwd=config.repo, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace"
    )
    if run_dir is not None:
        append_launch_output(run_dir, result.stdout + result.stderr)
    return result.returncode


def last_launch_output_line(run_dir: Path) -> str | None:
    """Return the last non-empty line of the newest entry in .gate/launch.log, or None when there is none.

    Entries start with a timestamp header line; headers are skipped so an empty launch does not report
    its own header as output. The file already holds ANSI-stripped text (append_launch_output).
    """
    try:
        lines = launch_log_path(run_dir).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    body_start = 0
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].startswith("# "):
            body_start = index + 1
            break
    for line in reversed(lines[body_start:]):
        if line.strip():
            return _strip_ansi(line).rstrip()
    return None


def format_exit_code(code: int) -> str:
    """Format an exit code, adding hex when it is above 0x7FFFFFFF or below zero."""
    if code > 0x7FFFFFFF or code < 0:
        return f"{code} (0x{code & 0xFFFFFFFF:08X})"
    return str(code)


def status_output(config: RunConfig, *, quiet: bool = False) -> str | None:
    """Run the status command and return its stdout, or None when the check failed."""
    if not config.status:
        raise AgentError("missing required key 'agent.status'")
    try:
        result = subprocess.run(
            list(config.status),
            cwd=config.repo,
            capture_output=True,
            text=True,
            timeout=_STATUS_TIMEOUT_SECONDS,
            stdin=subprocess.DEVNULL,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        if not quiet:
            print(f"agent status check failed: {exc}", file=sys.stderr)
        return None
    if result.returncode != 0:
        if not quiet:
            print(f"agent status command exited with code {format_exit_code(result.returncode)}", file=sys.stderr)
        return None
    return result.stdout


def is_running(config: RunConfig, *, quiet: bool = False) -> bool | None:
    """Return True when the status output matches, False when it does not, and None when the check failed."""
    output = status_output(config, quiet=quiet)
    if output is None:
        return None
    return re.search(config.running_pattern, output) is not None


def session_id(config: RunConfig, output: str) -> str | None:
    """Apply agent.session_pattern to one status output and return group 1 of the first match."""
    if not config.session_pattern:
        return None
    match = re.search(config.session_pattern, output)
    if match is None:
        return None
    return match.group(1)


def stop(config: RunConfig) -> None:
    """Run the configured stop command once, or do nothing when it is empty.

    When a stop argument holds {session} and agent.session_pattern is set, the status command runs
    once more and group 1 of its first match fills every placeholder; without an id the stop is
    skipped instead of running with a literal {session}. Without the placeholder the command runs
    exactly as before.
    """
    if not config.stop:
        return
    if any("{session}" in arg for arg in config.stop):
        if not config.session_pattern:
            print("stop command uses {session} but agent.session_pattern is not set; skipping stop", file=sys.stderr)
            return
        output = status_output(config, quiet=True)
        session = session_id(config, output) if output is not None else None
        if session is None:
            print("no session id found in status output; skipping stop", file=sys.stderr)
            return
        command = [arg.replace("{session}", session) for arg in config.stop]
    else:
        command = list(config.stop)
    subprocess.run(command, cwd=config.repo, stdin=subprocess.DEVNULL)


def stop_fallback(config: RunConfig) -> int | None:
    """Run the configured fallback stop command once and return its exit code.

    Returns None when agent.stop_fallback is empty. The session is already gone by the time this
    runs, so no {session} substitution happens here; config.py rejects such arguments at load time.
    A program that cannot start (OSError) prints one line to stderr and reports 127, the shell's
    own code for a command not found.
    """
    if not config.stop_fallback:
        return None
    try:
        result = subprocess.run(list(config.stop_fallback), cwd=config.repo, stdin=subprocess.DEVNULL)
    except OSError as exc:
        print(f"agent stop fallback failed to start: {exc}", file=sys.stderr)
        return 127
    return result.returncode
