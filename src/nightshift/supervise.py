"""Supervise an agent: relaunch it when a session ends until every item is done.

A stuck detector exists because of a real failure: one session spent hours
re-reading the same files after its context was compacted, writing nothing.
While the agent runs, the supervisor fingerprints the repo (HEAD plus git
status) on every poll; if it does not change for idle_minutes the session is
reported as stuck and, when configured, stopped.

Only one supervisor may run per repo: before its first poll, supervise takes
a lock file in the repo's git directory. A live pid in an existing lock means
another supervisor is running and this one refuses to start; a dead pid means
a crash left the lock behind and it is removed and taken over.

Every logged line is also appended to .gate/supervise.jsonl with a timestamp,
so a run stays readable after the fact. When an item gets ticked, its commit
(short hash and unix time) is recorded as an event of its own, so the run's
commits stay known even when git no longer shows them as a separate range.

Every exit ends with exactly one "supervisor stops:" line naming the reason.
An unfinished exit checks the agent once more first: a fatal exit (launch
failures exhausted or an unexpected crash) stops a still-running session or
warns that it may keep running, and any other unfinished exit keeps polling
until the agent stops so no session is left behind.

Every stop the supervisor asks for goes through _stop_agent(): after asking, HEAD plus status,
filtered by agent.idle_ignore like the idle clock, must stay unchanged for agent.stop_settle_seconds
before anything else happens. Quiet means done with no log line; the first change is logged and runs
agent.stop_fallback once when one is configured; at most ten windows are waited so a session that
keeps writing can never block the run for ever; an empty config.stop or stop_settle_seconds of 0
settles right away.
"""

import contextlib
import ctypes
import fnmatch
import json
import os
import re
import shutil
import sys
import time
import traceback
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from nightshift import agent, git, guard
from nightshift.commits import find_commit, run_commits
from nightshift.config import RunConfig
from nightshift.items import load_items
from nightshift.progress import Progress, read_progress

_LOCK_NAME = "nightshift-supervise.lock"
_PROCESS_QUERY_INFORMATION = 0x1000
_STILL_ACTIVE = 259
# a fingerprint change after this much quiet time gets its own log line, so the run stays readable
_CHANGE_QUIET_MINUTES = 10


def _log(message: str) -> None:
    """Print one supervisor line and flush it so a redirected log file fills in at once."""
    print(message, flush=True)


def gate_progress_path(run_dir: Path) -> Path:
    """Return the .gate copy of one run's progress file, kept when cleanup removes the repo file."""
    return run_dir / ".gate" / "progress.md"


def refresh_progress_copy(progress_file: Path, run_dir: Path) -> None:
    """Copy the repo progress file into .gate so a finished run stays finished if cleanup removes it.

    finish calls this just before dropping the repo file, so the copy is complete when later readers,
    status among them, fall back to it.
    """
    target = gate_progress_path(run_dir)
    if not progress_file.is_file():
        return
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(progress_file, target)
    except OSError:
        # The copy is a fallback for later reads; an unwritable .gate must never stop the supervisor.
        pass


def read_run_progress(progress_file: Path, prefix: str, run_dir: Path, log: Callable[[str], None] = _log) -> Progress:
    """Read progress from the repo file; when cleanup removed it, read the .gate copy instead."""
    if progress_file.is_file():
        return read_progress(progress_file, prefix)
    fallback = gate_progress_path(run_dir)
    if fallback.is_file():
        log("repo progress file missing; reading the .gate copy")
        return read_progress(fallback, prefix)
    return read_progress(progress_file, prefix)


def _atomic_write(path: Path, text: str) -> None:
    """Write text over path atomically: a temp file in the same folder, then replace it over the old name.

    The final step is an atomic rename (os.replace under the hood), so a crash mid-write can never
    leave a truncated progress file behind; on failure the temp file is removed.
    """
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_text(text, encoding="utf-8")
        tmp_path.replace(path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def mark_item_blocked(progress_file: Path, prefix: str, number: int) -> bool:
    """Append ' BLOCKED' to one item's unticked line in place, keeping the rest of the line.

    A line that already carries the marker is left alone so an item is never blocked twice.
    Returns True when the file was written and False when it is missing or cannot be read or
    written (OSError); it never raises for that, so a briefly missing progress file can never
    kill the supervisor. The write is atomic: a temp file in the same folder is replaced over
    the old name, so a crash can never leave a truncated progress file behind.
    """
    try:
        lines = progress_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    pattern = re.compile(rf"^- \[ \] {re.escape(prefix)}{number}\. .+$")
    for index, line in enumerate(lines):
        stripped = line.strip()
        if pattern.match(stripped) and not stripped.endswith(" BLOCKED"):
            lines[index] = f"{stripped} BLOCKED"
            break
    try:
        _atomic_write(progress_file, "\n".join(lines) + "\n")
    except OSError:
        return False
    return True


def unmark_item_blocked(progress_file: Path, prefix: str, number: int) -> str | None:
    """Remove ' BLOCKED' from one item's unticked line in place and return the rewritten line.

    The inverse of mark_item_blocked: a line without the marker (or no such line at all) is left
    untouched on disk and returns None, so an unblocked or missing item changes nothing.
    The write is atomic: a temp file in the same folder is replaced over the old name, so a crash
    can never leave a truncated progress file behind.
    """
    lines = progress_file.read_text(encoding="utf-8").splitlines()
    pattern = re.compile(rf"^- \[ \] {re.escape(prefix)}{number}\. .+$")
    for index, line in enumerate(lines):
        stripped = line.strip()
        if pattern.match(stripped) and stripped.endswith(" BLOCKED"):
            lines[index] = stripped[: -len(" BLOCKED")]
            _atomic_write(progress_file, "\n".join(lines) + "\n")
            return lines[index]
    return None


def _pid_alive(pid: int) -> bool:
    """Return True when a process with this pid is running on this machine."""
    if sys.platform == "win32":
        # os.kill would terminate the process on Windows, so ask kernel32 instead.
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = ctypes.c_void_p
        # explicit argtypes: without them ctypes passes a Python int as a C int, which a 64-bit handle overflows
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(_PROCESS_QUERY_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _lock_path(repo: Path, git_dir: Callable[[Path], Path | None]) -> Path | None:
    """Return the supervisor lock file inside repo's git dir, or None when there is no git dir."""
    directory = git_dir(repo)
    if directory is None:
        return None
    return directory / _LOCK_NAME


def _take_lock(lock_path: Path, run_dir: Path, log: Callable[[str], None], alive: Callable[[int], bool]) -> bool:
    """Write our pid and run into the lock; return False when a live supervisor holds it."""
    if lock_path.is_file():
        try:
            data = json.loads(lock_path.read_text(encoding="utf-8"))
            other_pid = int(data["pid"])
            other_run = str(data.get("run", ""))
        except (OSError, TypeError, ValueError, KeyError):
            log("removing a stale supervisor lock (unreadable)")
        else:
            if alive(other_pid):
                log(f"another supervisor (pid {other_pid}) is running {other_run}; refusing to start")
                return False
            log(f"removing a stale supervisor lock (pid {other_pid})")
    payload = json.dumps({"pid": os.getpid(), "run": run_dir.resolve().as_posix()})
    tmp_path = lock_path.with_name(f"{lock_path.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        tmp_path.replace(lock_path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise
    return True


def _release_lock(lock_path: Path) -> None:
    """Remove the supervisor lock file, ignoring a missing one."""
    with contextlib.suppress(OSError):
        lock_path.unlink()


def supervisor_lock_held(
    repo: Path,
    *,
    alive: Callable[[int], bool] = _pid_alive,
    git_dir: Callable[[Path], Path | None] = git.git_dir,
) -> bool:
    """Return True when a live supervisor holds the lock in repo's git dir.

    A missing or unreadable lock counts as not held; supervise treats such a lock as stale and takes it over.
    """
    return supervisor_lock_holder_run(repo, alive=alive, git_dir=git_dir) is not None


def supervisor_lock_holder_run(
    repo: Path,
    *,
    alive: Callable[[int], bool] = _pid_alive,
    git_dir: Callable[[Path], Path | None] = git.git_dir,
) -> str | None:
    """Return the run path of a live lock holder in repo's git dir, or None when there is no live lock.

    Same rules as supervisor_lock_held: a missing, unreadable or dead-pid lock counts as not held.
    A live lock without a "run" key (written by an older nightshift) returns the empty string so
    callers can tell it apart from a holder that named its run; supervise writes the resolved path.
    """
    path = _lock_path(repo, git_dir)
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        pid = int(data["pid"])
        run = str(data.get("run", ""))
    except (OSError, TypeError, ValueError, KeyError):
        return None
    if not alive(pid):
        return None
    return run


def read_supervisor_events(run_dir: Path) -> list[dict[str, str]]:
    """Return every supervisor event from .gate/supervise.jsonl as {t, msg}, skipping bad lines."""
    path = run_dir / ".gate" / "supervise.jsonl"
    if not path.is_file():
        return []
    events: list[dict[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and "t" in event and "msg" in event:
            events.append({"t": str(event["t"]), "msg": str(event["msg"])})
    return events


def describe_repo_change(old_fp: str, new_fp: str) -> str:
    """Describe what a changed fingerprint means for the run log.

    A fingerprint is HEAD's hash plus git status --porcelain text (git.fingerprint), so a moved HEAD
    is reported as such and otherwise the porcelain lines that are new or gone are listed, at most
    three of them with the rest counted: after a quiet stretch the next reader must see what changed.
    """
    old_head, _, old_status = old_fp.partition("\n")
    new_head, _, new_status = new_fp.partition("\n")
    if old_head != new_head:
        return "HEAD moved"
    old_lines = [line for line in old_status.splitlines() if line]
    new_lines = [line for line in new_status.splitlines() if line]
    changed = [line for line in new_lines if line not in old_lines]
    changed += [line for line in old_lines if line not in new_lines]
    if not changed:
        return "the status text changed but no line is new or gone"
    shown = "; ".join(changed[:3])
    if len(changed) > 3:
        shown += f"; and {len(changed) - 3} more"
    return shown


def filter_idle_fingerprint(fp: str, ignore: list[str]) -> str:
    """Drop untracked porcelain lines whose path matches an idle_ignore pattern.

    The idle clock measures progress, not scratch output: a session that only writes coverage or log
    files must look frozen to it, while a new test file is real progress and cannot be ignored
    wholesale. Tracked files always count whatever their name; patterns are fnmatch globs tried
    against the file name and the whole repo-relative path (fnmatchcase keeps matching identical on
    Windows and Linux). An untracked folder line ends in "/", so its name is taken after stripping
    that slash, and a pattern still matches the folder's own name or the whole path. git.fingerprint
    stays untouched so every other reader sees the raw status.
    """
    head, _, status = fp.partition("\n")
    kept: list[str] = []
    for line in status.splitlines():
        if line and len(line) >= 4:
            path = line[3:].strip()
            # An untracked folder line ends in "/", which would leave an empty last part; strip it so
            # a pattern can match the folder's own name.
            name = path.rstrip("/").rsplit("/", 1)[-1]
            if line.startswith("??") and any(
                fnmatch.fnmatchcase(name, pattern) or fnmatch.fnmatchcase(path, pattern) for pattern in ignore
            ):
                continue
        kept.append(line)
    return head + "\n" + "".join(line + "\n" for line in kept)


def uncommitted_paths(
    repo: Path,
    ignore: tuple[str, ...] = (),
    log: Callable[[str], None] = _log,
) -> list[str]:
    """Return repo-relative paths with uncommitted changes to tracked files.

    Untracked lines (??) do not count and git that cannot answer counts as clean, so a directory
    that is not a repository never blocks the finish check. Paths in ignore are skipped; the
    supervisor passes its progress file because the agent edits it after every item. A change whose
    only difference from HEAD is line endings does not count either (git.content_changed decides);
    when some path was dropped for that reason, one log line names up to three of them.
    """
    try:
        # --no-optional-locks: this status must never take the index lock an agent commit needs
        result = git.run_git(repo, "--no-optional-locks", "status", "--porcelain")
    except OSError:
        return []
    if result.returncode != 0:
        return []
    candidates: list[str] = []
    for line in result.stdout.splitlines():
        if len(line) < 4 or line.startswith("??"):
            continue
        path = line[3:].strip()
        if path not in ignore:
            candidates.append(path)
    changed = git.content_changed(repo, candidates)
    kept = set(changed)
    ignored = [path for path in candidates if path not in kept]
    if ignored:
        log("ignored line-ending-only changes: " + "; ".join(ignored[:3]))
    return changed


def _lock_holder_pid(lock_path: Path) -> int | None:
    """Return the pid stored in a lock file, or None when it is missing or unreadable."""
    try:
        text = lock_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text.isdigit():
        return None
    return int(text)


def supervise(
    config: RunConfig,
    run_dir: Path,
    *,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.time,
    log: Callable[[str], None] = _log,
    fingerprint: Callable[[Path], str | None] = git.fingerprint,
    alive: Callable[[int], bool] = _pid_alive,
    git_dir: Callable[[Path], Path | None] = git.git_dir,
    untracked: Callable[[Path], set[str] | None] = git.untracked,
) -> int:
    """Relaunch the agent until every item is done or a stop condition hits."""
    total = len(load_items(run_dir))
    progress_path = config.repo / f"PROGRESS-{config.name}.md"
    message = (
        f"Read {(run_dir.resolve() / '00-start.md').as_posix()} and follow it. "
        f"Resume at the first item that is not ticked. "
        f"Do NOT call attempt_completion until item {total} is done."
    )

    event_path = run_dir / ".gate" / "supervise.jsonl"

    def _log_with_events(message: str) -> None:
        """Print one supervisor line and append it to .gate/supervise.jsonl so a run is readable afterwards."""
        log(message)
        try:
            event_path.parent.mkdir(parents=True, exist_ok=True)
            stamp = datetime.fromtimestamp(now()).isoformat(timespec="seconds")
            with event_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"t": stamp, "msg": message}) + "\n")
        except OSError:
            # The event log is only for reading the run afterwards; a broken .gate must never stop supervision.
            pass

    def _agent_running() -> bool:
        """One direct status check without poll bookkeeping; an unknown answer counts as not running."""
        return agent.is_running(config, quiet=True) is True

    def _wait_for_agent_to_stop() -> None:
        """Keep checking until the agent stops; used when giving up without killing its session."""
        while _agent_running():
            sleep(config.poll_seconds)

    def _stop_agent() -> None:
        """Ask for the stop once, then check that it worked before anything else happens.

        The agent can still be flushing when the stop command returns; those late writes are not new
        work but relaunching over them would race. So after every stop ask, watch HEAD plus status --
        taken with filter_idle_fingerprint like the idle clock -- and sleep min(10, stop_settle_seconds)
        seconds between comparisons: when the fingerprint stays the same for stop_settle_seconds in a
        row it is done, with no log line. A fingerprint of None counts as unchanged; without evidence
        of movement there is nothing to wait for. The first change logs what moved and runs
        agent.stop_fallback once (at most one fallback per call); the watch then continues from a fresh
        fingerprint, or says so and keeps watching when none is configured. Give up after ten times
        stop_settle_seconds in total so a session that keeps writing can never block the run for ever;
        an empty config.stop or settle seconds of 0 disables the wait entirely, exactly as before it
        existed. The watch only uses sleep, now and fingerprint: it never polls status.
        """
        agent.stop(config)
        if not config.stop or config.stop_settle_seconds <= 0:
            return

        def watched() -> str | None:
            fp = fingerprint(config.repo)
            if fp is None:
                return None
            return filter_idle_fingerprint(fp, config.idle_ignore)

        step = min(10.0, float(config.stop_settle_seconds))
        budget = float(config.stop_settle_seconds) * 10
        start = now()
        last_key = watched()
        changed_at = start
        first_change_done = False
        while True:
            sleep(step)
            key = watched()
            if key is not None and last_key is not None and key != last_key:
                previous = last_key
                last_key = key
                changed_at = now()
                # Only the first change gets words, and the fallback runs at most once per call.
                if not first_change_done:
                    first_change_done = True
                    _log_with_events(f"the agent still writes after the stop: {describe_repo_change(previous, key)}")
                    if config.stop_fallback:
                        code = agent.stop_fallback(config)
                        _log_with_events(f"ran the stop fallback (exit {code})")
                    else:
                        _log_with_events("no stop_fallback configured; waiting until the repo is quiet")
            elif now() - changed_at >= config.stop_settle_seconds:
                return  # unchanged for a whole window, or git stayed unable to answer: done.
            if now() - start >= budget:
                _log_with_events("the repo is still changing after the stop; going on anyway")
                return

    def _stop_leftover_agent() -> None:
        """One more status check before a fatal exit; stop the running session or warn about it."""
        output = agent.status_output(config, quiet=True)
        if output is None or re.search(config.running_pattern, output) is None:
            return
        session = agent.session_id(config, output)
        if config.stop:
            # The repo may still be flushing; a clean exit must not race the writes it leaves behind.
            _stop_agent()
            _log_with_events(f"stopped the agent session {session} before exiting")
        else:
            _log_with_events(f"agent may still be running: session {session}")

    # The untracked set at run start (after the branch and lock checks); None means no note can be made.
    untracked_start: set[str] | None = None

    def _stop_supervising(code: int, reason: str, *, finished: bool = False, fatal: bool = False) -> int:
        """Make sure no agent is left running, then log files it left behind plus the final 'supervisor stops:' line."""
        if not finished:
            if fatal:
                _stop_leftover_agent()
            else:
                _wait_for_agent_to_stop()
        # One note about what the agent left behind, right before the stop line. When either read is
        # None (git could not answer, or no snapshot was taken yet), say nothing rather than guess.
        if untracked_start is not None:
            fresh = untracked(config.repo)
            new_paths = sorted(fresh - untracked_start) if fresh is not None else []
            if new_paths:
                shown = ", ".join(new_paths[:5])
                more = f" (and {len(new_paths) - 5} more)" if len(new_paths) > 5 else ""
                _log_with_events(f"left untracked: {shown}{more}")
        _log_with_events(f"supervisor stops: {reason}")
        return code

    def _run() -> int:
        nonlocal untracked_start
        if config.branch:
            actual = git.current_branch(config.repo)
            if actual != config.branch:
                return _stop_supervising(2, f"repo is on branch {actual}, this run needs {config.branch}")

        lock_path = _lock_path(config.repo, git_dir)
        if lock_path is not None and not _take_lock(lock_path, run_dir, _log_with_events, alive):
            holder = _lock_holder_pid(lock_path)
            reason = f"lock held by pid {holder}" if holder is not None else "lock held by another supervisor"
            return _stop_supervising(2, reason)
        # A hook file an earlier run left behind would answer with that run's rules; whenever this repo already carries
        # a guard entry naming another run, point it at this one so the agent working now is the one being covered. No
        # hook, or a file that belongs to someone else: nothing changes.
        try:
            if guard.retarget(config.repo, run_dir):
                _log_with_events("guard: now for this run")
        except guard.GuardError as exc:
            _log_with_events(f"guard retarget failed: {exc}")
        try:
            # Snapshot for the "left untracked" note, taken once here after the branch and lock checks.
            untracked_start = untracked(config.repo)
            last_poll = now() - config.poll_seconds  # allow an immediate first check
            empty_streak = 0
            launch_failures = 0
            last_done = 0
            unknown_streak = 0
            recorded_items: set[int] = set()
            next_item_seen: int | None = None
            next_since = 0.0
            blocked_items: set[int] = set()
            mark_failures_logged: set[int] = set()

            def _status() -> bool | None:
                """Poll the agent once, at most every poll_seconds; log unknown streak boundaries."""
                nonlocal last_poll, unknown_streak
                wait_for = config.poll_seconds - (now() - last_poll)
                if wait_for > 0:
                    sleep(wait_for)
                last_poll = now()
                refresh_progress_copy(progress_path, run_dir)
                status = agent.is_running(config, quiet=unknown_streak > 0)
                if status is None:
                    unknown_streak += 1
                    if unknown_streak == config.status_retry_polls:
                        _log_with_events(
                            f"agent status unknown for {config.status_retry_polls} polls; treating the session as ended"
                        )
                elif unknown_streak > 0:
                    _log_with_events(f"agent status readable again after {unknown_streak} failed polls")
                    unknown_streak = 0
                return status

            def _status_gave_up() -> bool:
                """True when the unknown streak reached its cap and the session must end."""
                return unknown_streak >= config.status_retry_polls

            def _launch_session(message_text: str) -> int:
                """Launch one agent session; log its exit code, plus its output when the code is not ok.

                The captured launch output lives in .gate/launch.log (agent.launch); only its last
                non-empty line reaches the main log, and only for a failing exit code.
                """
                code = agent.launch(config, message_text, run_dir=run_dir)
                _log_with_events(f"launched the agent (exit {agent.format_exit_code(code)})")
                if code not in config.launch_ok_codes:
                    last_line = agent.last_launch_output_line(run_dir)
                    if last_line is not None:
                        _log_with_events(f"launch output: {last_line}")
                return code

            def _hold_stop() -> int | None:
                """Exit code 3 when the hold file is there, so no session launches over another program's claim.

                The supervisor only reads that file; creating and removing it belongs to whoever set the hold.
                """
                if config.hold is not None and config.hold.exists():
                    _log_with_events(f"hold file present: {config.hold}")
                    return _stop_supervising(3, "on hold, run supervise again when the file is gone")
                return None

            def _check_item_limit() -> None:
                """Block the current item when it has been next for item_minutes without a commit.

                The clock restarts whenever the progress file's next item changes, so an agent that
                finishes one item gets a fresh window on the next; 0 disables the limit entirely.
                When mark_item_blocked returns False (progress file missing or unwritable) the item is
                not blocked and the agent keeps running: one log line per item says so and the next
                poll tries again, so a briefly missing progress file never kills the supervisor.
                """
                nonlocal next_item_seen, next_since
                if config.item_minutes <= 0:
                    return
                progress = read_run_progress(progress_path, config.prefix, run_dir, _log_with_events)
                number = progress.next_item
                if number != next_item_seen:
                    next_item_seen = number
                    next_since = now()
                if number is None or number in blocked_items:
                    return
                if now() - next_since >= config.item_minutes * 60:
                    if mark_item_blocked(progress_path, config.prefix, number):
                        blocked_items.add(number)
                        _log_with_events(
                            f"item {config.prefix}{number} blocked by the supervisor after "
                            f"{config.item_minutes} minutes"
                        )
                        # The quiet watch runs only when a stop was actually asked for: with nothing to
                        # run there are no session writes to settle, and freezing the poll would stall
                        # every later item; an empty config.stop settles right away instead. Its first
                        # fingerprint is taken now, after the BLOCKED write above, so that write never
                        # counts as activity delaying the relaunch it enables.
                        _stop_agent()
                    elif number not in mark_failures_logged:
                        mark_failures_logged.add(number)
                        _log_with_events(
                            f"could not block {config.prefix}{number}: progress file missing; trying again next poll"
                        )

            for session in range(1, config.max_sessions + 1):
                if _status_gave_up():
                    unknown_streak = 0  # the session that gave up has ended; the next one gets a fresh budget
                status = _status()
                while status is None and not _status_gave_up():
                    status = _status()
                if status is False:
                    held = _hold_stop()
                    if held is not None:
                        return held
                    _launch_session(message)
                    started = False
                    for _poll in range(config.launch_grace_polls):
                        grace_status = _status()
                        if grace_status is True:
                            started = True
                            break
                        if grace_status is None and _status_gave_up():
                            break
                    if not started:
                        # A fast agent can finish before any poll sees it running; when every item is
                        # already done, "not running" means the session ended, not that the launch failed.
                        progress_snapshot = read_run_progress(
                            progress_path, config.prefix, run_dir, _log_with_events
                        )
                        finished_early = progress_snapshot.finished
                        if not finished_early:
                            _log_with_events("agent did not start")
                            launch_failures += 1
                            if launch_failures >= config.max_launch_failures:
                                return _stop_supervising(
                                    2, f"agent cannot be launched after {launch_failures} tries", fatal=True
                                )
                            sleep(min(config.launch_backoff_seconds * (2 ** (launch_failures - 1)), 900))
                            continue
                        _log_with_events("agent finished before any poll saw it running")
                    launch_failures = 0
                last_fp = None
                fp_since = now()
                stuck_reported = False
                while True:
                    status = _status()
                    if status is False or (status is None and _status_gave_up()):
                        break
                    if config.hold is not None and config.hold.exists():
                        # another program needs the machine now: stop this session cleanly, then end the run
                        _log_with_events(f"hold file appeared: {config.hold}")
                        _stop_agent()
                        return _stop_supervising(3, "on hold, run supervise again when the file is gone")
                    fp = fingerprint(config.repo)
                    if fp is not None:
                        # scratch files must not reset the idle clock; tracked changes always count, whatever their name
                        fp = filter_idle_fingerprint(fp, config.idle_ignore)
                    if fp is not None and fp != last_fp:
                        quiet_seconds = now() - fp_since
                        if last_fp is not None and quiet_seconds >= _CHANGE_QUIET_MINUTES * 60:
                            _log_with_events(
                                f"repo changed after {int(quiet_seconds // 60)} minutes quiet: "
                                f"{describe_repo_change(last_fp, fp)}"
                            )
                        last_fp = fp
                        fp_since = now()
                        stuck_reported = False
                    if fp is not None and not stuck_reported and now() - fp_since >= config.idle_minutes * 60:
                        _log_with_events(
                            f"agent looks stuck: no commit and no file change for {config.idle_minutes} minutes"
                        )
                        stuck_reported = True
                        if config.stop:
                            # Settle first so the next relaunch never races the session's last writes;
                            # the end-of-session wait below stays and only decides when to move on.
                            _stop_agent()
                            while True:
                                stop_status = _status()
                                if stop_status is False or (stop_status is None and _status_gave_up()):
                                    break
                        else:
                            # With no stop command there is nothing to run, so waiting for the session to end
                            # would only freeze the item limit; keep polling instead.
                            _log_with_events(
                                "no stop command configured; the session keeps running and the "
                                "supervisor keeps watching it"
                            )
                    _check_item_limit()
                progress = read_run_progress(progress_path, config.prefix, run_dir, _log_with_events)
                new_items = [number for number in progress.done if number not in recorded_items]
                if new_items:
                    commits = run_commits(config)
                    for number in new_items:
                        found = find_commit(commits, f"{config.prefix}{number}:")
                        if found is not None:
                            # only now is it recorded: an item ticked before its commit landed is tried again
                            # at the next session end instead of being skipped for good
                            recorded_items.add(number)
                            _log_with_events(f"item {config.prefix}{number} committed {found[0]} at {found[1]}")
                _log_with_events(
                    f"session {session} ended: {len(progress.done)}/{total} done, {len(progress.blocked)} blocked"
                )
                if progress.finished:
                    # A run that ends with work outside any commit looks done and is not, so one more
                    # session gets to commit it before the supervisor gives up on the tree.
                    dirty = uncommitted_paths(config.repo, ignore=(progress_path.name,), log=_log_with_events)
                    if not dirty:
                        return _stop_supervising(0, "all items done", finished=True)
                    _log_with_events(
                        "every item is ticked but the repo has uncommitted changes: " + "; ".join(dirty[:3])
                    )
                    commit_message = (
                        f"All items are ticked in {progress_path.name} but its work is not committed. "
                        f"Commit the work of the last ticked item now: stage only that item's files and "
                        f"{progress_path.name}, then stop."
                    )
                    held = _hold_stop()
                    if held is not None:
                        return held
                    _launch_session(commit_message)
                    # give the agent the same grace polls as a normal launch to show up as running, so a
                    # slow start is not mistaken for a session that already ended
                    for _poll in range(config.launch_grace_polls):
                        grace_status = _status()
                        if grace_status is True or (grace_status is None and _status_gave_up()):
                            break
                    while True:
                        status = _status()
                        if status is False or (status is None and _status_gave_up()):
                            break
                    dirty = uncommitted_paths(config.repo, ignore=(progress_path.name,), log=_log_with_events)
                    if not dirty:
                        return _stop_supervising(0, "all items done", finished=True)
                    return _stop_supervising(1, "still uncommitted after one more session")
                if len(progress.done) > last_done:
                    empty_streak = 0
                else:
                    empty_streak += 1
                last_done = len(progress.done)
                if empty_streak >= 3:
                    return _stop_supervising(1, "agent stuck, no new item done three times in a row")

            return _stop_supervising(1, f"stopped after {config.max_sessions} sessions without finishing")
        finally:
            if lock_path is not None:
                _release_lock(lock_path)

    try:
        return _run()
    except Exception as exc:
        log(traceback.format_exc())
        _stop_leftover_agent()
        _log_with_events(f"supervisor stops: crashed: {type(exc).__name__}: {exc}")
        raise
