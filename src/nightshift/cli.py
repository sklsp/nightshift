"""Command line interface for nightshift."""

import argparse
import configparser
import json
import os
import re
import shutil
import sys
import time
import tomllib
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from nightshift import __version__
from nightshift.agent import AgentError, session_id, status_output
from nightshift.commits import CommitError, commit_report
from nightshift.config import ConfigError, RunConfig, load_config
from nightshift.finish import run_finish
from nightshift.gate import clean, file, last_gate_line, start, state, wait
from nightshift.git import run_git
from nightshift.guard import GuardError, blocked_count, decide, hook_path, install, installed_hook, offending, uninstall
from nightshift.history import history_lines
from nightshift.items import Item, ItemsError, load_items
from nightshift.progress import Progress, read_progress
from nightshift.render import RenderError, render_run
from nightshift.report import build_report, format_minutes
from nightshift.review import build_review
from nightshift.status import current_item_seconds
from nightshift.supervise import (
    gate_progress_path,
    read_supervisor_events,
    supervise,
    supervisor_lock_held,
    supervisor_lock_holder_run,
    unmark_item_blocked,
)
from nightshift.watch import watch

_EXAMPLE_RUN_TOML = """\
# nightshift run configuration. Every key is shown below; the required keys
# are name, repo and check.test, the rest fall back to their commented defaults.

[run]
name = "example"      # short id for PROGRESS-<name>.md and commit ids (letters, digits, dashes)
repo = ".."           # path to the repo root, relative to this run dir or absolute
# branch = ""         # when set, refuse to start unless the repo is on this branch
# base = ""           # range base for checks and report; default from branch, then main/master, else first commit
# prefix = "T"        # item id prefix: T1, T2, ...
# command = ["nightshift"]  # program the spec tells the agent to run; full path plus -m nightshift when not on PATH
# templates = ""      # directory of your own start.md / item.md templates, relative to this run dir or absolute
# protect = []        # path prefixes the agent must never touch, e.g. [".github/", "src/policy.py"]
# hold = ""           # file another program creates when it needs the machine; supervise exits 3 while it exists

[check]
test = ["pytest"]        # test command run from the repo root; no -q here, see "Never -q twice" in docs/LESSONS.md
# lint = []               # optional lint command before the tests, e.g. ["ruff", "check"]
# pre = []                # optional commands run after lint and before the tests (list of lists)
# min_passed = 1          # minimum passed tests for a green gate
# wait_seconds = 25       # how long one gate wait call may block
# timeout_hint_seconds = 30  # command limit the agent works under

[agent]
# launch = []                 # optional command to start the agent (supervisor)
# launch_ok_codes = [0]       # exit codes of the launch command that are not worth a log line
# status = []                 # optional command that prints agent status lines
# running_pattern = "running"  # substring in status output meaning the agent is alive
# poll_seconds = 30           # supervisor poll interval
# max_sessions = 20           # restart limit before giving up
# launch_grace_polls = 4      # polls to wait for a launched agent to report running
# status_retry_polls = 10     # unreadable status polls in a row before a session counts as ended
# launch_backoff_seconds = 60  # wait before relaunching a failed start; doubles, at most 900
# max_launch_failures = 6     # failed starts in a row before giving up with exit code 2
# block = []                  # extra guard-hook rules, each [pattern, reason], both non-empty strings
# idle_minutes = 60           # no commit and no file change this long means stuck
# idle_ignore = ["*.lcov", "*.coverage", ".coverage*", ".tmp_*", "*.tmp", "*.log"]
#               # untracked files matching these globs do not reset the idle clock; [] ignores nothing
# item_minutes = 0            # one item next this long without a commit gets BLOCKED; 0 means no limit
# stop = []                   # optional command run once when a session looks stuck
# stop_settle_seconds = 60    # how long the repo must stay unchanged after agent.stop
# stop_fallback = []          # optional command that ends the agent for certain; no {session} allowed
"""

_EXAMPLE_ITEMS_MD = """\
# Items for the example run

## first item
Do the first thing, commit it and tick it in PROGRESS-example.md.

## second item
Do the second thing, then send the final message described in 00-start.md.
"""

_ITEMS_SKELETON = """\
# Items

## first item
TODO: describe this item
"""

_RUN_KEY_LINE = re.compile(r"^(name|branch|base|templates)\s*=\s*(.+)$")


def build_parser() -> argparse.ArgumentParser:
    """Build the top level argument parser."""
    parser = argparse.ArgumentParser(
        prog="nightshift",
        description="Run a local LLM coding agent unattended.",
    )
    parser.add_argument("--version", action="version", version=f"nightshift {__version__}")
    subparsers = parser.add_subparsers(dest="command")

    init_parser = subparsers.add_parser(
        "init", help="create a run directory, optionally copying config from an old run"
    )
    init_parser.add_argument("run_dir", type=Path, help="path of the new run directory")
    init_parser.add_argument("--from", dest="from_dir", type=Path, default=None, metavar="OLD_RUN_DIR")
    init_parser.add_argument("--name", default=None, help="new name for the copied run (default: old name)")
    init_parser.add_argument("--branch", default=None, help="set branch in the copied run.toml")
    init_parser.add_argument("--base", default=None, help="set base in the copied run.toml")

    build_parser = subparsers.add_parser("build", help="render the spec files into the run directory")
    build_parser.add_argument("run_dir", type=Path, help="path of an existing run directory")

    supervise_parser = subparsers.add_parser(
        "supervise", help="relaunch the agent until every item is done or a stop condition hits"
    )
    supervise_parser.add_argument("run_dir", type=Path, help="path of an existing run directory")

    queue_parser = subparsers.add_parser("queue", help="supervise several run dirs back to back, in order")
    queue_parser.add_argument("run_dirs", nargs="+", type=Path, help="run directories, supervised in order")
    queue_parser.add_argument(
        "--after",
        type=Path,
        default=None,
        metavar="RUN_DIR",
        help="wait for this run's supervisor to end before supervising anything",
    )

    status_parser = subparsers.add_parser("status", help="print a one-screen summary of the run")
    status_parser.add_argument("run_dir", type=Path, help="path of an existing run directory")
    status_parser.add_argument("--json", action="store_true", help="print the summary as one JSON object")

    unblock_parser = subparsers.add_parser(
        "unblock", help="remove the BLOCKED marker from one item's line in the progress file"
    )
    unblock_parser.add_argument("run_dir", type=Path, help="path of an existing run directory")
    unblock_parser.add_argument("item", help="the item number, or prefix plus number like B1")

    watch_parser = subparsers.add_parser("watch", help="print new commits and supervisor events as they appear")
    watch_parser.add_argument("run_dir", type=Path, help="path of an existing run directory")
    watch_parser.add_argument(
        "--every", type=float, default=20.0, help="seconds between polls (default 20, at least 1)"
    )
    watch_parser.add_argument("--once", action="store_true", help="print what exists now and exit")

    doctor_parser = subparsers.add_parser("doctor", help="check that the run dir is ready for an unattended run")
    doctor_parser.add_argument("run_dir", type=Path, help="path of an existing run directory")

    report_parser = subparsers.add_parser("report", help="print a markdown summary of the run for a pull request body")
    report_parser.add_argument("run_dir", type=Path, help="path of an existing run directory")
    report_parser.add_argument(
        "--out", type=Path, default=None, help="write the summary to this file instead of stdout"
    )

    history_parser = subparsers.add_parser("history", help="print one row per run dir plus a total line")
    history_parser.add_argument("run_dirs", nargs="+", type=Path, help="run directories, printed in this order")

    commits_parser = subparsers.add_parser("commits", help="check that each item has exactly one well-formed commit")
    commits_parser.add_argument("run_dir", type=Path, help="path of an existing run directory")
    commits_parser.add_argument(
        "--base", default=None, help="ref to start the range at; default is the merge-base with run.branch"
    )

    review_parser = subparsers.add_parser(
        "review", help="print what each item commit changed, with warning lines under each block"
    )
    review_parser.add_argument("run_dir", type=Path, help="path of an existing run directory")

    finish_parser = subparsers.add_parser(
        "finish", help="drop the progress file once every item is done or blocked"
    )
    finish_parser.add_argument("run_dir", type=Path, help="path of an existing run directory")

    gate_parser = subparsers.add_parser("gate", help="run a check behind the detached gate")
    gate_sub = gate_parser.add_subparsers(dest="gate_command", required=True)
    gate_start = gate_sub.add_parser("start", help="run lint and pre checks, then start the test command detached")
    gate_start.add_argument("run_dir", type=Path, help="path of an existing run directory")
    gate_start.add_argument(
        "extra_args",
        nargs=argparse.REMAINDER,
        metavar="<extra args>",
        help="arguments after a literal -- are appended to the test command for this one gate only",
    )
    gate_wait = gate_sub.add_parser("wait", help="wait for the gated run and report pass or fail")
    gate_wait.add_argument("run_dir", type=Path, help="path of an existing run directory")
    gate_wait.add_argument("n", type=int, help="call number; use a new one on every call")
    gate_file = gate_sub.add_parser("file", help="start one test file with coverage of one module")
    gate_file.add_argument("run_dir", type=Path, help="path of an existing run directory")
    gate_file.add_argument("test_file", help="path to the test file, relative to the repo root")
    gate_file.add_argument("module", help="module name used for the coverage report line")
    gate_clean = gate_sub.add_parser("clean", help="delete <run dir>/.gate/ and print what it removed")
    gate_clean.add_argument("run_dir", type=Path, help="path of an existing run directory")

    hook_parser = subparsers.add_parser(
        "guard-hook", help="answer one Cline hook payload from stdin with the guard verdict"
    )
    hook_parser.add_argument("run_dir", type=Path, help="path of an existing run directory")

    guard_parser = subparsers.add_parser(
        "guard", help="install or remove this repo's command guard hook for one run"
    )
    guard_parser.add_argument("run_dir", type=Path, help="path of an existing run directory")
    guard_parser.add_argument("--remove", action="store_true", help="delete the installed hook file instead")

    return parser


def _force_utf8_output() -> None:
    """Point stdout and stderr at utf-8 with replacement errors when they support reconfigure.

    A Windows console may hand us a cp1252 or gbk stream, while item subjects hold characters those codecs
    lack; without this, review and report die mid-write. Streams without reconfigure (a test's StringIO)
    are left alone, hence the getattr guard."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and dispatch; return the process exit code."""
    _force_utf8_output()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "init":
        return _init(args.run_dir, from_dir=args.from_dir, name=args.name, branch=args.branch, base=args.base)
    if args.command == "build":
        return _build(args.run_dir)
    if args.command == "supervise":
        return _supervise(args.run_dir)
    if args.command == "queue":
        return _queue(args.run_dirs, after=args.after)
    if args.command == "status":
        return _status(args.run_dir, as_json=args.json)
    if args.command == "unblock":
        return _unblock(args.run_dir, args.item)
    if args.command == "watch":
        return _watch(args.run_dir, every=args.every, once=args.once)
    if args.command == "doctor":
        return _doctor(args.run_dir)
    if args.command == "report":
        return _report(args.run_dir, out=args.out)
    if args.command == "history":
        return _history(args.run_dirs)
    if args.command == "commits":
        return _commits(args.run_dir, base=args.base)
    if args.command == "review":
        return _review(args.run_dir)
    if args.command == "finish":
        return _finish(args.run_dir)
    if args.command == "gate":
        return _gate(args)
    if args.command == "guard-hook":
        return _guard_hook(args.run_dir)
    if args.command == "guard":
        return _guard(args.run_dir, remove=args.remove)
    parser.print_help()
    return 2


def _init(
    run_dir: Path,
    from_dir: Path | None = None,
    name: str | None = None,
    branch: str | None = None,
    base: str | None = None,
) -> int:
    """Create a new run directory with example files, or copy the config of an old run."""
    for path in (run_dir / "run.toml", run_dir / "items.md"):
        if path.exists():
            print(f"error: {path} already exists", file=sys.stderr)
            return 1
    if run_dir.exists() and not run_dir.is_dir():
        print(f"error: {run_dir} is not a directory", file=sys.stderr)
        return 1
    if from_dir is None:
        if name is not None or branch is not None or base is not None:
            print("error: --name, --branch and --base only work with --from", file=sys.stderr)
            return 1
        toml_text = _EXAMPLE_RUN_TOML
        items_text = _EXAMPLE_ITEMS_MD
    else:
        old_toml = from_dir / "run.toml"
        if not old_toml.is_file():
            print(f"error: {from_dir} has no run.toml", file=sys.stderr)
            return 1
        toml_text = _rewrite_run_toml(
            old_toml.read_text(encoding="utf-8"), from_dir, run_dir, name, branch, base
        )
        items_text = _ITEMS_SKELETON
    run_dir.mkdir(parents=True, exist_ok=True)
    toml_path = run_dir / "run.toml"
    items_path = run_dir / "items.md"
    toml_path.write_text(toml_text, encoding="utf-8", newline="\n")
    items_path.write_text(items_text, encoding="utf-8", newline="\n")
    print(toml_path)
    print(items_path)
    return 0


def _rewrite_run_toml(
    text: str, from_dir: Path, run_dir: Path, name: str | None, branch: str | None, base: str | None
) -> str:
    """Copy a run.toml for a fresh run; return the new text.

    Only the [run] name, branch and base lines change, and only when their flag is given;
    a relative templates path is re-pointed at the same folder from the new dir;
    every other line stays byte for byte.
    """
    newline = "\r\n" if "\r\n" in text else "\n"
    out: list[str] = []
    in_run = False
    run_header_index = -1
    name_index = -1
    branch_index = -1
    base_index = -1
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if re.match(r"^\[.+\]$", stripped):
            in_run = stripped == "[run]"
            if in_run:
                run_header_index = len(out)
            out.append(line)
            continue
        match = _RUN_KEY_LINE.match(stripped) if in_run else None
        key = match.group(1) if match else None
        if key == "name":
            name_index = len(out)
            out.append(_replace_value(line, "name", name) if name is not None else line)
        elif key in ("branch", "base"):
            value = branch if key == "branch" else base
            index = len(out)
            out.append(_replace_value(line, key, value) if value is not None else line)
            if key == "branch":
                branch_index = index
            else:
                base_index = index
        elif key == "templates":
            out.append(_rewrite_templates_line(line, from_dir, run_dir))
        else:
            out.append(line)
    anchor = name_index if name_index >= 0 else run_header_index
    branch_index = _ensure_run_key(out, "branch", branch, newline, branch_index, anchor)
    base_anchor = branch_index if branch_index >= 0 else anchor
    _ensure_run_key(out, "base", base, newline, base_index, base_anchor)
    return "".join(out)


def _ensure_run_key(
    out: list[str], key: str, value: str | None, newline: str, seen_index: int, anchor_index: int
) -> int:
    """Make sure the [run] block holds a `key = "value"` line; return its index in out.

    A line already present was replaced in place by the caller and is only reported here;
    a missing one is inserted after the anchor line, or at the end when there is no anchor.
    """
    if value is None or seen_index >= 0:
        return seen_index
    at = anchor_index + 1 if anchor_index >= 0 else len(out)
    out.insert(at, f'{key} = "{value}"{newline}')
    return at


def _replace_value(line: str, key: str, value: str) -> str:
    """Replace the string value of one run.toml key line, keeping indent and any trailing comment."""
    body = line.rstrip("\r\n")
    match = re.match(rf'^(\s*{key}\s*=\s*)".*?"(.*)$', body)
    if match is None:
        return line
    ending = line[len(body) :]
    return f'{match.group(1)}"{value}"{match.group(2)}{ending}'


def _rewrite_templates_line(line: str, from_dir: Path, run_dir: Path) -> str:
    """Re-point a relative templates path so it still resolves to the same folder from the new dir."""
    body = line.rstrip("\r\n")
    match = re.match(r'^(\s*templates\s*=\s*)"(.*?)"(.*)$', body)
    if match is None:
        return line
    old_value = match.group(2)
    if not old_value or Path(old_value).is_absolute():
        return line
    target = (from_dir / old_value).resolve()
    new_value = os.path.relpath(target, run_dir.resolve()).replace("\\", "/")
    if new_value == old_value:
        return line
    ending = line[len(body) :]
    return f'{match.group(1)}"{new_value}"{match.group(3)}{ending}'


def _build(run_dir: Path) -> int:
    """Load config and items, render into the run directory."""
    try:
        config = load_config(run_dir)
        items = load_items(run_dir)
        written = render_run(config, items, run_dir)
    except (ConfigError, ItemsError, RenderError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for path in written:
        print(path)
    return 0


def _supervise(run_dir: Path) -> int:
    """Load config and supervise the agent until every item is done."""
    try:
        config = load_config(run_dir)
        return supervise(config, run_dir)
    except (ConfigError, ItemsError, AgentError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


_AFTER_WAIT_SECONDS = 20.0
_STOP_LINE_PREFIX = "supervisor stops: "


def _last_event_is_stop_line(events: list[dict[str, str]]) -> bool:
    """True when the last supervisor event is a 'supervisor stops:' line."""
    return bool(events) and events[-1]["msg"].startswith(_STOP_LINE_PREFIX)


def _wait_for_after(run_dir: Path, *, sleep: Callable[[float], None] = time.sleep) -> int:
    """Wait until the --after run's supervisor has ended; 0 when queue may start, 2 when nothing can.

    While a live supervisor holds the lock of that run's repo, wait and look again every 20 seconds; any
    holder counts, because the runs queue supervises next would refuse to start over the same lock. When
    no live supervisor holds it, read the last supervisor event: "supervisor stops: all items done" is a
    clean end, any other stop reason ends that run but lets queue start anyway, and no stop line as the
    last event (killed, or never started) stops queue with code 2. A supervisor that just ended may write
    its last event a moment after the lock is gone, so before deciding on the third case wait once more
    and look again. sleep is an argument so tests never really wait.
    """
    try:
        config = load_config(run_dir)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    while supervisor_lock_holder_run(config.repo) is not None:
        sleep(_AFTER_WAIT_SECONDS)
    events = read_supervisor_events(run_dir)
    if not _last_event_is_stop_line(events):
        sleep(_AFTER_WAIT_SECONDS)
        events = read_supervisor_events(run_dir)
    last = events[-1]["msg"] if events else ""
    if last == f"{_STOP_LINE_PREFIX}all items done":
        print(f"queue: {run_dir} ended, starting", flush=True)
        return 0
    if last.startswith(_STOP_LINE_PREFIX):
        reason = last[len(_STOP_LINE_PREFIX):]
        print(f"queue: {run_dir} ended with: {reason}; starting anyway", flush=True)
        return 0
    print(
        f"queue: {run_dir} has no running supervisor and no stop line; nothing started",
        file=sys.stderr,
    )
    return 2


def _queue(run_dirs: list[Path], after: Path | None = None, sleep: Callable[[float], None] = time.sleep) -> int:
    """Supervise each run dir in order; stop at the first non-zero code.

    With --after, wait for that run's supervisor to end before anything starts, and give up when it left
    no running supervisor and no stop line. sleep is an argument so tests never really wait.
    """
    checked = ([after] if after is not None else []) + list(run_dirs)
    for run_dir in checked:
        if not run_dir.is_dir() or not (run_dir / "run.toml").is_file():
            print(f"error: {run_dir} does not exist or has no run.toml", file=sys.stderr)
            return 2
    if after is not None:
        code = _wait_for_after(after, sleep=sleep)
        if code != 0:
            return code
    for run_dir in run_dirs:
        code = _supervise(run_dir)
        print(f"queue: {run_dir} finished with {code}", flush=True)
        if code != 0:
            return code
    print(f"queue: all {len(run_dirs)} runs finished", flush=True)
    return 0


def _doctor(run_dir: Path) -> int:
    """Check that the run dir is ready for an unattended run; exit 1 on any problem."""
    problems = 0

    def report(check: str, ok: bool, problem: str = "") -> None:
        nonlocal problems
        if ok:
            print(f"ok: {check}")
        else:
            problems += 1
            print(f"problem: {check}: {problem}")

    config: RunConfig | None = None
    try:
        config = load_config(run_dir)
        report("run.toml", True)
    except ConfigError as exc:
        report("run.toml", False, str(exc))
    if config is None:
        return 1

    items: list[Item] | None = None
    try:
        items = load_items(run_dir)
        with TemporaryDirectory() as tmp:
            render_run(config, items, Path(tmp), run_dir=run_dir)
        report("items.md", True)
    except (ItemsError, RenderError) as exc:
        report("items.md", False, str(exc))

    if config.templates and items is not None:
        templates_dir = Path(config.templates)
        if not templates_dir.is_absolute():
            templates_dir = run_dir / templates_dir
        if not templates_dir.is_dir():
            report("templates", False, f"directory missing: {templates_dir}")
        else:
            try:
                with TemporaryDirectory() as tmp:
                    render_run(config, items, Path(tmp), run_dir=run_dir)
                report("templates", True)
            except RenderError as exc:
                report("templates", False, str(exc))

    repo_result = _repo_check(config.repo)
    if repo_result is None:
        print("note: skipped the git work tree check because git is not on PATH")
    else:
        ok, problem = repo_result
        report("repo", ok, problem)

    if config.branch:
        ok, problem = _branch_check(config.repo, config.branch)
        report("branch", ok, problem)

    for check, program in _program_checks(config):
        if shutil.which(program) is not None or Path(program).is_file():
            report(check, True)
        else:
            report(check, False, f"install {program} or put it on PATH")

    if config.status and any("{session}" in arg for arg in config.stop):
        output = status_output(config, quiet=True)
        raw = session_id(config, output) if output is not None else None
        session = raw.strip() if raw is not None else None
        if session:
            print(f"ok   stop would end session {session}")
        elif output is not None:
            print("note stop: session_pattern matches nothing in the status output yet; "
                  "that is normal before this run's first session (the newest session is another repo's); "
                  "run doctor again after the first launch to check it")

    # The fallback note never changes the exit code: a missing stop_fallback is a choice, not a problem.
    if config.stop:
        if not config.stop_fallback:
            print("note stop_fallback: not set; if agent.stop only removes the session from a list, "
                  "the agent can keep writing")
        else:
            print(f"ok   stop_fallback: {' '.join(config.stop_fallback)}")

    # Check for -q passed twice (check.test and repo pytest config addopts)
    test_args = config.test or []
    has_pytest = any(arg.endswith("pytest") or arg.endswith("pytest.exe") for arg in test_args) or \
                 ("-m" in test_args and "pytest" in test_args)

    if has_pytest:
        quiet_in_test = any(arg == "-q" or arg == "-qq" or arg == "--quiet" for arg in test_args)

        if quiet_in_test:
            # Look for pytest config files that might also set -q
            repo_path = Path(config.repo)
            addopts_file = _find_pytest_addopts_with_quiet(repo_path)

            if addopts_file is not None:
                msg = (f"warn test: -q is passed twice (check.test and {addopts_file.name} "
                       f"addopts); pytest -qq hides the summary line the gate reads, drop one")
                print(msg)

    if config.wait_seconds < config.timeout_hint_seconds:
        report("timing", True)
    else:
        report("timing", False, "lower check.wait_seconds below check.timeout_hint_seconds")

    # The hold note never changes the exit code either: an absent file is the normal state of a healthy run.
    if config.hold is not None:
        if config.hold.exists():
            print(f"note hold: {config.hold} is present; supervise will not start")
        else:
            print(f"ok   hold: {config.hold} (not present)")

    # The guard note never changes the exit code either: an uninstalled hook is a choice, not a problem. It names the
    # command that installs one so the answer sits next to the question.
    installed = installed_hook(config.repo)
    if installed is not None:
        print(f"ok   guard: {installed}")
    else:
        print("note guard: not installed; the agent can end any program on this computer "
              f"(nightshift guard {run_dir})")

    return 0 if problems == 0 else 1


def _find_pytest_addopts_with_quiet(repo: Path) -> Path | None:
    """The first pytest config file in repo whose addopts holds -q, -qq or --quiet; None when there is none.

    A missing, unreadable or broken file counts as "no -q": the doctor warns, it never crashes on this."""
    quiet = {"-q", "-qq", "--quiet"}
    for name, section in (("pyproject.toml", "tool.pytest.ini_options"), ("pytest.ini", "pytest"),
                          ("tox.ini", "pytest"), ("setup.cfg", "tool:pytest")):
        path = repo / name
        try:
            if name == "pyproject.toml":
                table = tomllib.loads(path.read_text(encoding="utf-8"))
                for part in section.split("."):
                    table = table.get(part, {})
                raw = table.get("addopts", "") if isinstance(table, dict) else ""
            else:
                parser = configparser.ConfigParser(interpolation=None)
                parser.read_string(path.read_text(encoding="utf-8"))
                raw = parser.get(section, "addopts", fallback="")
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, configparser.Error):
            continue
        parts = raw if isinstance(raw, list) else [raw]
        if quiet & {opt for part in parts if isinstance(part, str) for opt in part.split()}:
            return path
    return None


def _repo_check(repo: Path) -> tuple[bool, str] | None:
    """Check that repo exists and is a git work tree; return (ok, problem), or None when git is missing."""
    if not repo.is_dir():
        return False, f"create the repo folder {repo}"
    try:
        result = run_git(repo, "rev-parse", "--is-inside-work-tree")
    except FileNotFoundError:
        return None
    if result.returncode == 0 and result.stdout.strip() == "true":
        return True, ""
    return False, f"run git init in {repo}"


def _branch_check(repo: Path, wanted: str) -> tuple[bool, str]:
    """Check that repo sits on the branch named by the run; return (ok, problem)."""
    try:
        result = run_git(repo, "branch", "--show-current")
    except FileNotFoundError:
        return False, "install git or put it on PATH"
    actual = result.stdout.strip() if result.returncode == 0 else ""
    if actual == wanted:
        return True, ""
    return False, f"repo is on branch {actual}, this run needs {wanted}"


def _program_checks(config: RunConfig) -> list[tuple[str, str]]:
    """Pairs of (check name, program word) doctor must find on PATH."""
    checks: list[tuple[str, str]] = []
    if config.test:
        checks.append(("test command", config.test[0]))
    if config.lint:
        checks.append(("lint command", config.lint[0]))
    for index, command in enumerate(config.pre):
        if command:
            checks.append((f"pre check {index + 1}", command[0]))
    if config.launch:
        checks.append(("agent launch", config.launch[0]))
    if config.status:
        checks.append(("agent status", config.status[0]))
    return checks


def _report(run_dir: Path, out: Path | None = None) -> int:
    """Print the markdown summary of a run, or write it to out when given."""
    try:
        text = build_report(run_dir)
    except (ConfigError, ItemsError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if out is not None:
        try:
            out.write_text(text, encoding="utf-8", newline="\n")
        except OSError as exc:
            print(f"error: could not write {out}: {exc}", file=sys.stderr)
            return 1
        return 0
    sys.stdout.write(text)
    return 0


def _history(run_dirs: list[Path]) -> int:
    """Print one row per run dir plus a total line; missing dirs are noted and skipped."""
    for line in history_lines(run_dirs):
        print(line)
    return 0


def _commits(run_dir: Path, base: str | None = None) -> int:
    """Report commits that break the one-commit-per-item rule; exit 1 when any are found."""
    try:
        config = load_config(run_dir)
        items = load_items(run_dir)
    except (ConfigError, ItemsError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if shutil.which("git") is None:
        print("note: skipped because git is not on PATH")
        return 0
    try:
        lines = commit_report(config, items, base=base)
    except CommitError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for line in lines:
        print(line)
    return 0 if not lines else 1


def _review(run_dir: Path) -> int:
    """Print what each item commit changed; warnings never change the exit code."""
    try:
        text = build_review(run_dir)
    except (ConfigError, ItemsError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(text)
    return 0


def _finish(run_dir: Path) -> int:
    """Load config and drop the progress file once every item is done or blocked."""
    try:
        config = load_config(run_dir)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    # run_dir goes along so finish can refresh the .gate copy just before removing the repo file.
    return run_finish(config, run_dir)


def _gate(args: argparse.Namespace) -> int:
    """Run one gate subcommand against an existing run directory."""
    if args.gate_command == "clean":
        return clean(args.run_dir)
    try:
        config = load_config(args.run_dir)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.gate_command == "start":
        return start(config, args.run_dir, _strip_double_dash(args.extra_args))
    if args.gate_command == "wait":
        return wait(config, args.run_dir, args.n)
    return file(config, args.run_dir, args.test_file, args.module)


def _strip_double_dash(raw: list[str]) -> tuple[str, ...]:
    """Return the extra test arguments with a leading literal -- removed."""
    args = list(raw)
    if args and args[0] == "--":
        args = args[1:]
    return tuple(args)


def _print_supervisor_events(run_dir: Path) -> None:
    """Print the last five supervisor events as '  HH:MM:SS <msg>', or nothing when there are none."""
    events = read_supervisor_events(run_dir)[-5:]
    if not events:
        return
    print("Supervisor:")
    for event in events:
        time_part = event["t"].rsplit("T", 1)[-1]
        print(f"  {time_part} {event['msg']}")


_UNTRACKED_PREFIX = "left untracked: "


def _last_untracked_note(run_dir: Path) -> tuple[str, list[str]] | None:
    """Return (the logged line, its paths) for the newest note of the last run, or None.

    Every supervise run ends with a "supervisor stops:" line, so events after the previous-to-last
    such line belong to the last run; only those may carry a note worth showing again, an older
    run's note must not resurface. The logged message looks like "left untracked: a.txt, b.txt
    (and 2 more)": the "(and N more)" tail is stripped and the paths split back out for --json,
    while the text output shows the line as it was logged.
    """
    events = read_supervisor_events(run_dir)
    stops = [i for i, event in enumerate(events) if event["msg"].startswith("supervisor stops:")]
    start = stops[-2] + 1 if len(stops) >= 2 else 0
    note: str | None = None
    for event in events[start:]:
        if event["msg"].startswith(_UNTRACKED_PREFIX):
            note = event["msg"]
    if note is None:
        return None
    rest = re.sub(r" \(and \d+ more\)$", "", note[len(_UNTRACKED_PREFIX):])
    paths = [path for path in rest.split(", ") if path]
    return note, paths


def _supervisor_state(config: RunConfig, run_dir: Path) -> tuple[bool, str | None]:
    """Return (running, holder_path) for one lock read; the status text and JSON both use it.

    Running is true for this run's own lock and for an unknown-run (old) lock, which is the safe
    answer; another live run's lock is reported as not running with its path instead. Both paths are
    compared resolved and normcased so Windows case differences do not matter. finish and unblock
    keep using supervisor_lock_held: they must refuse while ANY supervisor holds the repo lock.
    holder_path is None with no live lock, "" for an unknown-run lock, otherwise the holder's path.
    """
    holder = supervisor_lock_holder_run(config.repo)
    if holder is None:
        return False, None
    if holder == "":
        # an old nightshift wrote no run key; say running rather than guess wrongly
        return True, ""
    try:
        same = os.path.normcase(os.path.realpath(holder)) == os.path.normcase(os.path.realpath(run_dir))
    except OSError:
        same = False
    if same:
        return True, holder
    return False, holder


def _status_supervisor_line(config: RunConfig, run_dir: Path) -> str:
    """Build the one supervisor line of status text from the lock read."""
    running, holder = _supervisor_state(config, run_dir)
    if running:
        return "supervisor: running"
    if holder is None:
        return "supervisor: not running"
    return f"supervisor: not running (the repo is locked by another run: {holder})"


def _status(run_dir: Path, as_json: bool = False) -> int:
    """Print a one-screen summary of the run and exit 0."""
    try:
        config = load_config(run_dir)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    progress_path = config.repo / f"PROGRESS-{config.name}.md"
    copy_path = gate_progress_path(run_dir)
    # cleanup takes the repo file away; the .gate copy finish refreshed last is what remains. The
    # repo file wins whenever both are there, so a stale copy can never override live counts.
    from_copy = not progress_path.is_file() and copy_path.is_file()
    source = copy_path if from_copy else progress_path
    progress = read_progress(source, config.prefix)
    if as_json:
        payload = _status_payload(run_dir, config, progress, source, from_copy)
        print(json.dumps(payload))
        return 0

    first_line = f"{config.name}: {len(progress.done)}/{progress.total} done"
    if from_copy:
        # the copy says whether cleanup caught a finished run or one stopped halfway
        first_line += " (finished)" if progress.finished else " (progress file missing)"
    print(first_line)
    if progress.blocked:
        print("blocked: " + ", ".join(f"{config.prefix}{n}" for n in progress.blocked))
    else:
        print("blocked: none")

    if progress.next_item is None:
        print("next: none")
    else:
        title = _next_title(source, config.prefix, progress.next_item)
        suffix = f" {title}" if title else ""
        print(f"next: {config.prefix}{progress.next_item}{suffix}")

    seconds = current_item_seconds(run_dir, config, progress)
    if progress.next_item is not None and seconds is not None:
        print(f"on {config.prefix}{progress.next_item} for {format_minutes(seconds)}")

    print(last_gate_line(run_dir))
    print(_status_supervisor_line(config, run_dir))

    # The blocked count speaks for itself; a quiet log is not news and stays silent.
    blocked = blocked_count(run_dir)
    if blocked:
        print(f"blocked commands: {blocked}")

    if config.hold is not None and config.hold.exists():
        print(f"on hold: {config.hold}")
    note = _last_untracked_note(run_dir)
    if note is not None:
        print(note[0])
    _print_commits(config.repo)
    _print_supervisor_events(run_dir)
    return 0


def _watch(run_dir: Path, every: float = 20.0, once: bool = False) -> int:
    """Load config and print new commits and supervisor events until the run is finished."""
    try:
        config = load_config(run_dir)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return watch(config, run_dir, every=every, once=once)


def _next_title(progress_path: Path, prefix: str, number: int) -> str | None:
    """Return the title of one item line from the progress file."""
    pattern = re.compile(rf"^- \[( |x|X)\] {re.escape(prefix)}{number}\. (.+)$")
    for line in progress_path.read_text(encoding="utf-8").splitlines():
        match = pattern.match(line.strip())
        if match:
            return match.group(2).strip()
    return None


def _status_payload(
    run_dir: Path, config: RunConfig, progress: Progress, source: Path, from_copy: bool
) -> dict[str, object]:
    """Build the JSON summary of one run; every key is always present.

    source is the file the numbers came from (the repo file, or its .gate copy); from_copy says which.
    """
    next_item = progress.next_item
    if next_item is None:
        next_title: str | None = None
    else:
        next_title = _next_title(source, config.prefix, next_item)
    seconds = current_item_seconds(run_dir, config, progress)
    events = read_supervisor_events(run_dir)
    _running, _holder = _supervisor_state(config, run_dir)
    untracked_note = _last_untracked_note(run_dir)
    return {
        "name": config.name,
        "total": progress.total,
        "done": list(progress.done),
        "blocked": list(progress.blocked),
        "next_item": next_item,
        "next_title": next_title,
        # whole minutes on the current item, same rounding as report.format_minutes
        "current_minutes": None if seconds is None else (seconds + 30) // 60,
        "gate": state(run_dir),
        "commits": _commit_dicts(config.repo) or [],
        "events": events[-5:],
        # paths of the last run's "left untracked:" note; empty when it logged none
        "left_untracked": [] if untracked_note is None else untracked_note[1],
        # true only for this run's own live lock and for an old lock that names no run (the safe
        # answer); repo_lock_run is the holder's path when a live supervisor holds the lock, null
        # with no live lock or an unknown-run lock; updated is the last event's time, null when
        # there are none
        "supervisor_running": _running,
        "repo_lock_run": _holder if _holder else None,
        "updated": None if not events else events[-1]["t"],
        # path of the hold file while it exists; null when run.hold is unset or the file is absent
        "hold": str(config.hold) if config.hold is not None and config.hold.exists() else None,
        # true only when the numbers come from .gate/progress.md because cleanup removed the repo file
        "from_copy": from_copy,
    }


def _commit_dicts(repo: Path) -> list[dict[str, str]] | None:
    """Return the last five commits of repo as {hash, subject}, or None when git is unavailable."""
    try:
        result = run_git(repo, "log", "-5", "--format=%h %s")
    except FileNotFoundError:
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return []
    commits = []
    for line in result.stdout.rstrip("\n").splitlines():
        commit_hash, _, subject = line.partition(" ")
        # a leading U+FEFF comes off here too so the mark never hides an item prefix on screen
        commits.append({"hash": commit_hash, "subject": subject.removeprefix("\ufeff")})
    return commits


def _print_commits(repo: Path) -> None:
    """Print the last five commit subjects of repo, or a note when that is impossible."""
    commits = _commit_dicts(repo)
    if commits is None:
        print("commits: skipped (git not on PATH)")
        return
    if not commits:
        print("commits: none")
        return
    for commit in commits:
        print(f"{commit['hash']} {commit['subject']}")


def _unblock(run_dir: Path, item: str) -> int:
    """Remove ' BLOCKED' from one item's unticked line and print the rewritten line.

    Refusals, in order (each exit 1 with one line): a live supervisor holds the repo lock, the
    progress file is missing, the item is not on it, or the item is not marked BLOCKED. The item
    argument is its number or prefix plus number; only the number selects the line.
    """
    try:
        config = load_config(run_dir)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    match = re.match(r"^([A-Za-z]+)?(\d+)$", item)
    if match is None or not match.group(2):
        print(f"error: item must be a number or prefix plus number, got '{item}'", file=sys.stderr)
        return 1
    number = int(match.group(2))
    progress_path = config.repo / f"PROGRESS-{config.name}.md"
    if supervisor_lock_held(config.repo):
        print("a live supervisor holds the repo lock; refusing to unblock", file=sys.stderr)
        return 1
    if not progress_path.is_file():
        print(f"{progress_path.name} is missing in {config.repo}; nothing to unblock", file=sys.stderr)
        return 1
    progress = read_progress(progress_path, config.prefix)
    if number not in progress.blocked:
        pattern = re.compile(rf"^- \[( |x|X)\] {re.escape(config.prefix)}{number}\. .+$")
        on_file = any(
            pattern.match(line.strip()) for line in progress_path.read_text(encoding="utf-8").splitlines()
        )
        if not on_file:
            print(f"item {config.prefix}{number} is not on {progress_path.name}", file=sys.stderr)
            return 1
        print(f"item {config.prefix}{number} is not marked BLOCKED", file=sys.stderr)
        return 1
    line = unmark_item_blocked(progress_path, config.prefix, number)
    if line is None:
        # read_progress saw the marker but the rewrite found none; report it as not blocked
        print(f"item {config.prefix}{number} is not marked BLOCKED", file=sys.stderr)
        return 1
    print(line)
    return 0


def _guard_hook(run_dir: Path) -> int:
    """Answer one Cline hook payload from stdin with decide(...), printed as one JSON line; always exit 0.

    A run.toml that cannot be read costs only the extra rules. Everything else that goes wrong is a refusal: Cline runs
    the command when a hook crashes, so a payload that is no JSON object, or any unexpected error, must answer cancel.
    The payload is UTF-8 whatever the code page of the console is."""
    try:
        extra: list[tuple[str, str]] = []
        try:
            extra = [(pattern, reason) for pattern, reason in load_config(run_dir).block]
        except ConfigError as error:
            print(f"guard-hook: {error}", file=sys.stderr)
        buffer = getattr(sys.stdin, "buffer", None)
        raw = buffer.read().decode("utf-8", "replace") if buffer is not None else sys.stdin.read()
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("the payload is not a JSON object")
        payload = {str(key): value for key, value in parsed.items()}
        answer = decide(payload, extra=extra)
        hit = offending(payload, extra=extra)
        if hit is not None:
            _log_blocked(run_dir, command_text=hit[0], why=hit[1])
    except Exception as error:
        answer = {"cancel": True, "errorMessage": f"the nightshift guard could not judge this command: {error}"}
    print(json.dumps(answer))
    return 0


def _log_blocked(run_dir: Path, command_text: str, why: str) -> None:
    """Append one blocked call to .gate/blocked.jsonl; a log that cannot be written never changes the answer."""
    entry = json.dumps(
        {
            "t": datetime.now().isoformat(timespec="seconds"),
            "why": why,
            "command": command_text[:2000],
        }
    )
    try:
        gate_dir = run_dir / ".gate"
        gate_dir.mkdir(exist_ok=True)
        with (gate_dir / "blocked.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(entry + "\n")
    except OSError:
        pass  # the answer is already printed; losing a log line must not become another failure here


def _guard(run_dir: Path, remove: bool) -> int:
    """Install this repo's command guard hook and print its path, or with --remove delete the file it wrote.

    The run dir supplies the repo to act on; install points Cline's PreToolUse.py at this run so every agent command in
    that repo is judged by these rules."""
    try:
        config = load_config(run_dir)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    repo = config.repo
    try:
        if remove:
            path = hook_path(repo)
            removed = uninstall(repo)
        else:
            path = install(repo, run_dir.resolve())
            removed = True
    except GuardError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not removed:
        # --remove found nothing to delete; an absent hook is the normal state of a repo that never had one.
        print(f"no guard hook at {path}")
        return 0
    print(path)
    return 0
