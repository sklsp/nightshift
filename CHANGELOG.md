# Changelog

## Unreleased

## [0.37.0] - 2026-12-19

- guard rules: new src/nightshift/guard.py judges a shell command before it runs (`verdict`, `decide`): ending programs by name or in bulk, stopping the PC or a service, git push, work throwing commands (reset --hard, clean -f, stash drop), gh pr create/merge/delete, online deploys and disk wiping are blocked with their reason; stopping by pid stays allowed. Standard library only, so it starts fast as every command passes through it
- guard-hook: new `nightshift guard-hook <run dir>` reads one JSON payload from stdin and prints one line of decision JSON; new key agent.block in run.toml adds a run's own [pattern, reason] rules on top; every block is appended to `<run dir>/.gate/blocked.jsonl`, and a broken payload or unreadable run.toml never lets everything through silently
- installing: `nightshift guard <run dir>` writes `<repo>/.cline/hooks/PreToolUse.py` (marker line, sys.executable, cancel when it cannot start) and keeps `.cline/hooks/` out of git via the repo's info/exclude; --remove deletes only nightshift's own file; supervise re-points an installed hook at its run ("guard: now for this run"); doctor prints "ok guard:" or a note naming the command, and status and review print "blocked commands: <n>" when the log has any
- docs and version: README.md gains a "Command guard" section, docs/ARCHITECTURE.md and docs/LESSONS.md name `nightshift guard <run dir>`, and the version is 0.37.0

## [0.36.0] - 2026-12-19

- hold file: new setting run.hold names a file another program creates while it needs the machine; supervise does not launch while it exists, stops a running session when it appears, and ends with exit code 3 so the run can be picked up later; doctor and status show it
- finished runs: finish refreshes .gate/progress.md before it drops the progress file, and status reads that copy when the repo file is gone ("3/3 done (finished)", or "(progress file missing)" for a run that stopped halfway); --json has from_copy
- queue: new --after <run dir> flag makes the queue wait for that run's supervisor to end before supervising its own runs, so two supervisors never drive one repo at once; while a live holder holds the repo lock it looks again every 20 seconds, then reads the last event of .gate/supervise.jsonl: "supervisor stops: all items done" prints "ended, starting", any other stop reason is printed as it stands and queue starts anyway, and a run with no running supervisor that left no stop line (killed or never started) gets one more look 20 seconds later before the queue exits with code 2 without supervising anything; --after goes through the same "does not exist or has no run.toml" check as the queued dirs
- tests: eight new tests in tests/test_cli.py for the flag (the three endings, waiting on a live lock, the second look finding a late stop line, argument wiring from the CLI, a wrong directory stopping before anything and unchanged behaviour without --after), plus the version assertion bumped to 0.36.0

## [0.35.0] - 2026-12-19

- review: python tests now warn by name when an item commit keeps a test but changes what it checks ("changes what <name> expects in <path>", N check gone), because loosening or rewriting an assertion can hide a broken change behind the same test count
- review: javascript and typescript test files get the same warning through a line scan (no parser): tests are found by their declaration lines, each check is grouped under its test name with parentheses kept balanced across lines, and re-indenting alone never warns; README.md and docs/ARCHITECTURE.md describe both warnings
- agent rules, docs and version: one new rule in the start template ("never rewrite what a test expects unless the item says so"), docs/LESSONS.md gains the lesson about an agent making a failing test pass by rewriting it, and the version is 0.35.0

## [0.34.0] - 2026-12-19

- config and agent: two new settings under [agent]: stop_settle_seconds (default 60), how long the repo must stay unchanged after agent.stop before a stop counts as worked, and stop_fallback, an optional command that ends the agent for certain ({session} is rejected at load time); agent.stop_fallback runs it once when set
- supervise: every stop ask goes through _stop_agent, which watches HEAD plus status (filtered by agent.idle_ignore like the idle clock) until it stays unchanged for stop_settle_seconds; the first change is logged once and runs agent.stop_fallback once when one is set, ten windows at most end the watch with "the repo is still changing after the stop; going on anyway"
- doctor and docs: doctor prints one note line when agent.stop is set but agent.stop_fallback is not ("note stop_fallback: not set; ..."), or "ok   stop_fallback: <the command>" when both are set, without ever changing the exit code; docs/LESSONS.md, docs/ARCHITECTURE.md and README describe the check

## [0.33.1] - 2026-12-19

- console and subjects: the CLI never crashes on characters a Windows console cannot display, reconfiguring stdout to UTF-8 with errors=replace at startup; commit_log, read_commits and the status commit list strip a leading U+FEFF from every subject once when reading it, so a BOM-prefixed commit counts as its item's commit in review, report, history and commits, and review adds "subject starts with a byte-order mark (U+FEFF)" to that commit's block

## [0.33.0] - 2026-12-16

- review and docs: an item commit that removes tests now warns by name ("removes test <name> from <path>", five names per file plus one "removes N more tests" line), because a count cannot see a test swapped for another, and README and docs/ARCHITECTURE.md describe the warning

## [0.32.0] - 2026-12-16

- supervise and status: git.untracked lists the ?? paths of porcelain status (None when git cannot answer) and a supervisor run logs one "left untracked: <paths>" line right before its final stop line for files that appeared while it worked; status shows that note in text and as left_untracked with --json

## [0.31.12] - 2026-12-16

- history, report and review: tests for the remaining skip paths, no behaviour change: a run dir with a broken run.toml gets its own error row and is left out of the total; subjects without a valid item marker are not item commits; a recorded item commit is not listed again as extra; a CommitError from the warning check is skipped; review's tip is the run branch when it exists and HEAD otherwise; a failing git show counts as no change
- commits and agent: tests for the remaining error paths, no behaviour change: changed_files raises CommitError "git diff-tree failed: <stderr>" when git exits non-zero instead of passing silently as "no files changed"; commit_report returns [] when no range base can be resolved; last_launch_output_line reads only the lines after the LAST "# " header (an older entry's body never leaks in), strips ANSI escapes and gives None for a log of headers and blank lines alone; stop with an empty agent.stop spawns no process at all

## [0.31.11] - 2026-12-16

- supervise: tests for the supervisor lock, no behaviour change: an unreadable lock is replaced with a log line, a lock held by a live supervisor makes a second one refuse and stays untouched, a dead holder's lock is replaced, a failed lock write removes its temp file and raises, _lock_holder_pid reads a plain pid or gives None, alive() on POSIX maps os.kill's errors
- supervise: tests for atomic writes and git failures, no behaviour change: _atomic_write removes its temp file and re-raises when the rename raises OSError while the target keeps its old content; mark_item_blocked returns False and leaves the progress file untouched when the write fails (a normal call returns True and marks only that item); uncommitted_paths gives [] when run_git raises OSError

## [0.31.10] - 2026-12-16

- cli error paths: tests for a broken run dir and missing git, no behaviour change: every command on a run.toml that is not valid TOML exits 1 with exactly one "error:" line and no traceback; build, commits, review and report refuse an items.md without any item the same way; report --out to a path whose parent folder does not exist ends in "error: could not write"; init refuses an existing run.toml or items.md (leaving it untouched) and a target that is a file
- cli git helpers: tests for git missing, no behaviour change: _repo_check gives None when run_git raises FileNotFoundError; _branch_check then says "install git or put it on PATH"; _commit_dicts gives None (FileNotFoundError) or [] (exit 128, empty output); _print_commits prints the skipped note and "commits: none" for those; commits notes the skip and exits 0 when git is not on PATH; _rewrite_templates_line leaves an empty or absolute value and a line without templates alone, re-points a relative one keeping comment and line ending

## [0.31.9] - 2026-12-16

- finish and git helpers: tests for git failures, no behaviour change: finish returns 1 with "git status failed: <stderr>", "git rm failed: ..." or "git commit failed: ..." and keeps the progress file (each test fails exactly one git call); on OSError or exit 128 current_branch gives "", git_dir and fingerprint give None, commit_log gives [] and content_changed returns every path given (the safe side)

## [0.31.8] - 2026-12-16

- gate: tests for the gate states, no behaviour change: none, running, stale (aged log, no done), a log without a pytest summary line and an empty done file in state and last_gate_line; wait prints GATE STALE without sleeping and RUNNING with the last percent and the next poll number; _mode for a missing, empty, file and start mode file
- gate: tests for the detached wrapper, no behaviour change: _run and _main are covered in-process (the exit code reaches done, a command that cannot start gives 127 with its name on stderr, --cwd reaches the child) and _detach_kwargs covers both platforms

## [0.31.7] - 2026-12-10

- status: says running only for the run that holds the repo lock; a live lock from another run prints "supervisor: not running (the repo is locked by another run: <its path>)", an old lock without a run key still counts as running, and --json adds repo_lock_run with the holder's path or null

## [0.31.6] - 2026-12-10

- doctor: when agent.stop uses {session} and session_pattern matches nothing, doctor notes that this is normal before the run's first session instead of warning; a note only, the exit code stays the same

## [0.31.5] - 2026-12-10

- doctor: warns when check.test passes -q and the repo's pytest addopts (pyproject.toml, pytest.ini, tox.ini or setup.cfg) also adds -q; pytest -qq hides the summary line the gate reads. A warning only, the exit code stays the same

## [0.31.4] - 2026-12-02

- supervise, agent: the launch command's own stdout and stderr go to <run dir>/.gate/launch.log (ANSI colours stripped) instead of the supervisor's output; the main log gets "launched the agent (exit N)" and, only when the code is not in launch_ok_codes, "launch output: <last line>"

## [0.31.3] - 2026-12-02

- supervise: every exit logs one final "supervisor stops: <reason>" line; an unexpected exception is logged as "supervisor stops: crashed: ..." with its traceback and re-raised
- supervise: before an unfinished exit the agent is checked once more: a fatal exit stops a still-running session (or warns when no stop is configured), any other exit waits until the session ends, so no agent is left running behind the supervisor

## [0.31.2] - 2026-12-01

- supervise: a progress file that is briefly missing (the agent in the middle of a git operation) no longer crashes the supervisor when the item limit tries to block an item; it logs "could not block ..." once and tries again on the next poll
- supervise, unblock: the progress file is written atomically (temp file, then replace), so a crash cannot leave it truncated

## [0.31.1] - 2026-11-30

- supervise, finish: a tracked file whose only change against HEAD is its line endings (CRLF vs LF) no longer counts as uncommitted; the supervisor logs "ignored line-ending-only changes: ..." instead of asking a human to look

## [0.31.0] - 2026-11-24

- config: an agent.stop that uses {session} now needs agent.session_pattern set in run.toml; load_config names both keys when one is missing
- doctor: when agent.stop contains {session}, doctor runs the status command once and prints ok   stop would end session <id> for a matching id, or warns that session_pattern matches nothing (a warning, not a failure)

## [0.30.0] - 2026-11-24

- status: time on item now comes from this run's commits only (the same range report and review use), so a done-item marker on an older commit outside the range no longer sets the reference; the supervisor-event fallback stays
- review: after the per-item blocks, one warning line per commit in the run's range whose subject starts with neither <prefix><number>: nor chore:, e.g. warning: 5dc859a "L2: ..." does not start with the run prefix Q

## [0.29.0] - 2026-11-24

- agent: a stop command can name the running session; set agent.session_pattern to a regex with one group and put {session} in a stop argument, e.g. Cline's history delete --session-id {session}; without an id the stop is skipped instead of running with a literal placeholder

## [0.28.0] - 2026-11-24

- status: --json gains supervisor_running (true while a live supervisor holds the repo lock) and updated (the last event's time, null when there are none), and plain text adds one line saying whether the supervisor is running
- tests: the docs stay true about configuration; every key config.py accepts appears in README.md's config reference, and any run/check/agent key used in a fenced toml block of README.md or docs is one config.py accepts

## [0.27.0] - 2026-11-23

- review: test counts include JavaScript and TypeScript test files (.test.js, .test.mjs, .test.cjs, .test.ts, .spec.js, .spec.mjs, .spec.ts) next to Python's test_*.py; async def test counts too; README notes that JavaScript and TypeScript test files are counted

## [0.26.0] - 2026-11-23

- supervise: agent.idle_ignore defaults gain tmp-*, tmp_*, *-tmp*, .covtmp*, *cov*.txt and *probe* next to the existing patterns, and an untracked folder line now matches on the folder's own name; README config reference shows the new default list

## [0.25.0] - 2026-11-22

- supervise: untracked files matching agent.idle_ignore (lcov, coverage and tmp scratch by default) no longer reset the idle clock; tracked changes always count whatever their name

## [0.24.0] - 2026-11-22

- supervise: when a session looks stuck and no stop command is configured, the supervisor logs one line and keeps polling instead of waiting for the session to end, so item_minutes can still block it

## [0.23.0] - 2026-11-22

- unblock: new command removes the BLOCKED marker from one item's unticked line in PROGRESS-<name>.md and prints the rewritten line; it refuses with exit 1 while a live supervisor holds the repo lock or when the progress file is missing, the item is not on it, or it is not marked
- git: run_git decodes git output as UTF-8 with errors="replace", so file contents and commit messages no longer depend on the locale code page
- docs: README Track record now totals today's forty-eight runs across Iris, project B and nightshift itself (48 runs, 104/104 items, 27 h 4 min, 58 sessions, 7 warnings) and names the pre-supervisor-log runs that are not counted
- supervise: when every item is ticked but tracked files are still uncommitted (untracked lines and the progress file do not count), the supervisor launches exactly one more session to commit that work and returns 1 with a human-facing log line if it stays dirty

## [0.22.0] - 2026-11-21

- docs: LESSONS.md gets an "A stuck Cline session" section with the ordered recovery steps for a session stuck on an oversized context; README points at it from the Cline note
- typing: mypy strict now covers tests/ too ([tool.mypy] files = ["src", "tests"]); every test function, fake and fixture is annotated, and setuptools.* ignores missing stubs
- lint: ruff select gains PTH and RUF; every finding is fixed by hand with behaviour unchanged (Path methods for os calls, raw match= patterns with escaped metacharacters, underscore-prefixed unused unpacks)
- lint: ruff select gains RET and PERF; the seven findings are fixed by hand with behaviour unchanged, one loop keeps a noqa where it reads better
- template: start spec gains a never-push rule next to the never-kill-by-name one (no git push, no new remote branches); docs/LESSONS.md gets a Never push section with what happens when an agent pushes first
- tests: supervise gains coverage that a frozen repo is reported stuck even when agent.item_minutes is set, including which limit fires first and that an unreadable fingerprint does not reset the idle clock
- supervise: when the fingerprint changes after at least ten quiet minutes, the log says what changed (HEAD moved or up to three new and gone porcelain lines), so a quiet stretch followed by activity stays readable in the run log

## [0.21.0] - 2026-11-20

- supervise: agent.item_minutes caps how long one item may stay next; when it passes without a commit, the supervisor appends BLOCKED to its progress line and stops the agent once so the run moves on

## [0.20.0] - 2026-11-20

- finish: new command drops PROGRESS-<name>.md once every item is done or blocked and the supervisor has exited, refusing while another process holds the supervisor lock or any item is still open; README quick start and docs/LESSONS.md point at it
- init: --base sets base in the copied run.toml with --from, replacing an existing base line or inserting one after branch (or name) when there is none

## [0.19.0] - 2026-11-19

- supervise: records each item commit (short hash and unix time) as an event of its own in the supervisor log, so a run remembers its commits even when git no longer shows them as a separate range
- report and history: fall back to the recorded commits when the branch is already merged, so per-item times and the run time line still show after the merge
- README: one sentence in the report section that a supervised run remembers its item commits, so report and history still work after the branch is merged
- release: version 0.19.0 and this changelog

## [0.18.0] - 2026-11-19

- history: new command prints one row per run dir plus a total line across several runs, reusing report's numbers for items, run time, sessions and warnings; missing dirs are noted and skipped
- README: Track record section with the total line from eleven real runs on a second project
- release: version 0.18.0 and this changelog

## [0.17.2] - 2026-11-19

- template: start spec gains a rule that never kills processes by name (Stop-Process -Name python, taskkill /IM python.exe and pkill python all kill the supervisor and watch too); stop only what you started, by the pid you saved
- lessons: new "Never kill by name" section with what happened in an Iris run and the rule
- release: version 0.17.2 and this changelog

## [0.17.1] - 2026-11-19

- report: adds a Review section between run time and Supervisor with every warning review would print, prefixed by the item id; when there are none it says `- no warnings`, so a reader knows the check ran
- release: version 0.17.1 and this changelog

## [0.17.0] - 2026-11-19

- review: new command prints what each item commit changed: files with added and removed lines, test counts before and after the commit, and warning lines under each block (protected paths touched, fewer tests than before, more than 15 files); warnings never change the exit code
- report: shows the run's branch when it exists in the repo and falls back to HEAD otherwise
- commits: --base accepts any ref that resolves to a commit, not just branches
- release: version 0.17.0 and this changelog

## 0.16.1

- render: when [run] branch is unset and the repo folder does not exist, the start spec names main without calling git
- tests: supervise unit tests that are not about git pass fake git helpers instead of spawning about 66 real git calls per run
- release: version 0.16.1 and this changelog

## 0.16.0

- gate: start takes extra arguments for the test command after a literal -- (for example --durations=25); they apply to this one gate only and the rendered start spec shows the form
- report: reads progress through the .gate copy when cleanup removed the repo file, says 'progress file missing' instead of 0/0 when neither exists, and limits commits to the run's range so a later run reusing the prefix never shows up
- commits: new [run] base key names the range base as a branch or commit; when unset, merge-base with run.branch if it differs from the current branch, else main or master (or their origin copies) when present and not HEAD itself, else the first commit; documented in init's example and the README table
- release: version 0.16.0 and this changelog; all three fixes came from real Iris runs (findings 3 to 5)

## 0.15.0

- config: [run] protect lists path prefixes the agent must never touch; a non-list or a list with a non-string element is rejected at load time
- commits: each commit that touches a file under one of those prefixes gets an extra line naming the short hash and the protected path, in commit order
- render: when protect is set, the start spec gains a rule line listing the paths in backticks; ARCHITECTURE notes it
- init: writes the protect key commented out with an example in the sample run.toml; README's config table lists it
- release: version 0.15.0 and this changelog

## 0.14.0

- init: new --from copies an old run's run.toml and items.md into a fresh run dir, rewriting only the [run] name and branch lines when their flags are given (comments and every other line stay byte for byte) and re-pointing a relative templates path at the same folder from the new dir; without --name or --branch the copy is unchanged, and items.md starts as a skeleton with one empty section
- README: Quick start shows init --from in one line next to plain init and explains what it copies
- release: version 0.14.0 and this changelog

## 0.13.0

- tests: new test_end_to_end.py drives a real supervisor against the fake agent as a subprocess: it launches the agent, watches it commit three items in order and exits with code 0 when every item is ticked; README notes it under the architecture link
- supervise: an agent that finishes before any poll sees it running now ends its session normally instead of being counted as a failed start; found by the new end to end test
- release: version 0.13.0 and this changelog

## 0.12.3

- tests: new test_packaging.py builds a wheel of the repo through the PEP 517 hook without the network and checks it holds both templates, every module and an entry_points.txt with nightshift = nightshift.cli:main; setuptools joins the dev extras and .gitignore lists build/
- README: Install covers pip install from the git repository URL plus the editable dev install with [dev], and Quick start is at most eight commands (init, edit the two files, doctor, build, supervise, watch, report); a new test parses every quick start command against build_parser() so it stays real
- release: version 0.12.3 and this changelog

## 0.12.2

- docs: new docs/ARCHITECTURE.md explains how nightshift works inside from the code: the life of a run with a mermaid sequence diagram, one line per module, the supervisor's rules and why each exists, and the files a run leaves behind; README links it near the top
- release: version 0.12.2 and this changelog

## 0.12.1

- watch: when an item finishes, watch polls one last time before ending, so a commit made after progress finished (the final tick) is printed before the finished line
- supervise: new [agent] launch_ok_codes lists exit codes of the launch command that are not worth a log line; Cline exits with code 1 even when the session starts fine, and every other code is logged as before
- release: version 0.12.1 and this changelog; both fixes came from the first runs nightshift drove alone (two Iris runs on 2026-11-16)

## 0.12.0

- templates: a project can bring its own start.md and item.md; set templates in [run] to a directory relative to the run dir or an absolute path, any file you do not provide falls back to the built-in one, and an unknown placeholder raises a RenderError naming the template file and the placeholder
- doctor: reports a templates line when the key is set, rendering both templates into a temporary directory with the run's real items so a bad placeholder fails before build; a missing directory is reported too
- init: writes the templates key commented out in the example run.toml
- README: Your own templates section lists every placeholder of start.md and item.md
- release: version 0.12.0 and this changelog

## 0.11.0

- watch: new nightshift watch command prints new commits and supervisor events as they appear, ends with a finished line when the progress file is fully ticked and returns 0 on Ctrl+C; --once does one poll that prints what exists now (all events plus the last five commits)
- release: version 0.11.0 and this changelog

## 0.10.0

- report: ends with a Supervisor section holding the last five events from .gate/supervise.jsonl when it has entries, next to the per-item commit times and run time line
- status: shows how long the agent has been on its current item (on N2 for 2 h 38 min), counting up from the newest commit of a done item or, when there is none, from the first supervisor event; --json carries whole minutes under current_minutes
- release: version 0.10.0 and this changelog

## 0.9.1

- typing: mypy strict is on in pyproject.toml and CI runs mypy src after ruff; the injectable callables of supervise carry precise Callable types
- git: new nightshift.git module (run_git, current_branch, git_dir, fingerprint) replaces the duplicated git calls in supervise, cli, render and commits
- release: version 0.9.1 and this changelog; no behaviour change

## 0.9.0

- supervise: takes a per-repo lock in the git directory before it starts and refuses with exit code 2 while another process holds it, so only one supervisor can work on a repo at a time
- config: run.branch now defaults to empty; when set, supervise and doctor refuse to start unless the repo is on that branch, and commits resolves its base against it instead of main
- queue: new nightshift queue command supervises several run dirs back to back in order; it checks them all up front (a missing dir or one without run.toml stops with exit code 2), prints one finished line per run and returns the first non-zero code
- release: version 0.9.0 and this changelog

## 0.8.0

- supervise: appends one JSON object per poll event to .gate/supervise.jsonl, so a finished run leaves an audit trail of what the supervisor saw
- status: shows a Supervisor: section with the last five events from that log when it has entries, and --json carries them under an events key
- report: shows how long each item took from its commit times and a run time line from first to last item commit
- release: version 0.8.0 and this changelog

## 0.7.0

- agent: a failed status check is unknown, not stopped (is_running returns None instead of False when the command fails or times out)
- supervise: an unreadable status never ends a session; unknown polls are retried up to [agent] status_retry_polls before the session is treated as ended, and recovery is logged
- supervise: a failed agent launch is retried after a backoff that doubles each time (capped at 15 minutes) and never counts as an empty session; [agent] max_launch_failures consecutive failures end the run with exit code 2
- release: version 0.7.0 and this changelog; all three supervisor changes came from the second dogfood run (project B run 13), where Windows refused to start new processes for a while

## 0.6.0

- gate: wait exits with code 1 when the check fails and writes the result line to .gate/result.txt so a failed run is visible in scripts and logs
- render: item specs carry a WHEN DONE block (run the check until both pass, tick the item, commit) instead of a bare checklist line
- supervise: copies the progress file into .gate on every poll and reads that copy when cleanup removed the repo file, so a finished run stays finished
- release: version 0.6.0 and this changelog; all three fixes came from the first dogfood run (nightshift6)

## 0.5.0

- config: [run] command names the program the rendered spec tells the agent to run; every gate hint uses the same prefix, stored in .gate/ at start so wait prints what it was started with
- release: version 0.5.0 and this changelog

## 0.4.0

- gate: [check] pre runs any number of extra commands between lint and tests; the first one that fails stops the start
- supervise: fingerprints HEAD plus git status on every poll, reports a stuck agent when nothing changes for idle_minutes and runs [agent] stop to end the session
- cli: new commits command checks that each item has exactly one well-formed commit
- render: two more rules in the start file (keep the why; notes files are append-only)
- release: version 0.4.0 and this changelog

## 0.3.0

- cli: doctor names every check it runs and prints one ok or problem line per check
- cli: new report command that prints a markdown summary of a run for a pull request body, with the commit hash behind each item, the last gate line and --out to write to a file
- report: appends ## Bugs found and ## Ideas sections from BUGS.md and IDEAS.md in the run dir when they hold lines
- release: version 0.3.0 and this changelog

## 0.2.0

- render: spec files reference the run dir and repo with absolute paths
- render: tick lines in item specs use the configured prefix instead of T
- supervise: launch uses an absolute run dir path and a grace period before counting a session as empty
- repo: .gitattributes keeps checkouts on Windows at LF and .gitignore now lists .coverage
- cli: new doctor command that checks run.toml, items.md, the repo git work tree, required programs and timing hints
- gate: new gate clean removes the .gate folder; stale runs (log older than 120 s without a result) are reported instead of blocking forever
- cli: status --json prints the summary as one JSON object with keys name, total, done, blocked, next_item, next_title, gate and commits
- release: version 0.2.0 and this changelog

## 0.1.0

- init: create a run directory with example run.toml and items.md
- build: render 00-start.md, one spec file per item and checklist.txt from config plus items
- textlint: flag em dashes, en dashes and trailing whitespace in rendered files so specs stay dash-free
- progress: read PROGRESS files to track done, blocked and the next item
- gate start/wait/file: run checks detached so every call fits a 30 second command limit
- agent adapters: launch and status commands for local agents
- supervise: relaunch the agent when a session ends, with a restart limit
- status: one-screen summary of progress, last gate line and recent commits
- docs: README quickstart, config reference and docs/LESSONS.md
- example: bundled hello run used by the tests
- CI: GitHub Actions matrix (ubuntu and windows, Python 3.11 to 3.13) running ruff and pytest
