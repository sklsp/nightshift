"""Print what each item commit of a run changed, with warning lines under each block."""

import ast
import re
from collections import Counter
from pathlib import Path

from nightshift.commits import changed_files, resolve_base
from nightshift.config import RunConfig, load_config
from nightshift.git import commit_log, run_git
from nightshift.guard import blocked_count
from nightshift.items import Item, load_items


def build_review(run_dir: Path) -> str:
    """Return the review text of one run: a block per item commit, warning lines and the blocked-call count."""
    config = load_config(run_dir)
    items = load_items(run_dir)
    text = "\n".join(review_lines(config, items))
    blocked = blocked_count(run_dir)
    if blocked:  # .gate/blocked.jsonl is often absent entirely; only a count above zero earns a line
        text += f"\nblocked commands: {blocked}"
    return text + "\n"


def review_lines(config: RunConfig, items: list[Item]) -> list[str]:
    """Return the review lines of one run in item order; warnings follow their block.

    After the per-item blocks, one warning line per commit whose subject starts with neither the run prefix
    (<prefix><number>:) nor chore:.
    """
    base = resolve_base(config)
    commits = commit_log(config.repo, base=base, tip=_tip(config)) if base is not None else []
    by_number: dict[int, str] = {}
    pattern = re.compile(rf"^{re.escape(config.prefix)}(\d+): ")
    for found_hash, _, subject in commits:
        match = pattern.match(subject)
        if match is not None and int(match.group(1)) not in by_number:
            by_number[int(match.group(1))] = found_hash
    lines: list[str] = []
    for item in items:
        marker = f"{config.prefix}{item.number}"
        commit_hash = by_number.get(item.number)
        if commit_hash is None:
            lines.append(f"{marker} {item.title}: no commit")
        else:
            lines.extend(_block(config, item, commit_hash))
    for found_hash, _, subject in commits:
        if pattern.match(subject) is None and not subject.startswith("chore:"):
            lines.append(f'warning: {found_hash} "{subject}" does not start with the run prefix {config.prefix}')
    return lines


def item_warnings(config: RunConfig, commit_hash: str) -> list[str]:
    """Return the plain warning texts of one item commit, in review order; empty when clean."""
    paths = changed_files(config.repo, commit_hash)
    per_file = _test_counts(config.repo, commit_hash, paths)
    return _warnings_for(config, commit_hash, paths, per_file)


def _tip(config: RunConfig) -> str:
    """The run's branch when it exists in the repo, else HEAD (the report's tip rule)."""
    if config.branch and run_git(
        config.repo, "rev-parse", "--verify", "--quiet", f"{config.branch}^{{commit}}"
    ).returncode == 0:
        return config.branch
    return "HEAD"


def _block(config: RunConfig, item: Item, commit_hash: str) -> list[str]:
    """Return the review block of one item commit: header, files line, tests line and warnings."""
    marker = f"{config.prefix}{item.number}"
    paths = changed_files(config.repo, commit_hash)
    added, removed = _numstat(config.repo, commit_hash)
    lines = [f"{marker} {item.title} ({commit_hash})"]
    files_line = f"  files: {len(paths)} (+{added} -{removed})"
    if paths:
        files_line += "  " + ", ".join(paths)
    lines.append(files_line)
    per_file = _test_counts(config.repo, commit_hash, paths)
    before = sum(count[0] for count in per_file.values())
    after = sum(count[1] for count in per_file.values())
    lines.append(f"  tests: {before} -> {after}")
    lines.extend(f"  ! {warning}" for warning in _warnings_for(config, commit_hash, paths, per_file))
    # the subject was read without its mark; check the raw one for a leading U+FEFF
    raw = run_git(config.repo, "show", "-s", "--format=%s", commit_hash)
    if raw.returncode == 0 and raw.stdout.startswith("\ufeff"):
        lines.append("  ! subject starts with a byte-order mark (U+FEFF)")
    return lines


def _numstat(repo: Path, commit_hash: str) -> tuple[int, int]:
    """Return the total added and removed lines of one commit from git show --numstat."""
    result = run_git(repo, "show", "--numstat", commit_hash)
    if result.returncode != 0:
        return (0, 0)
    added = 0
    removed = 0
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        added += int(parts[0]) if parts[0].isdigit() else 0
        removed += int(parts[1]) if parts[1].isdigit() else 0
    return (added, removed)


_JS_TEST_SUFFIXES = (".test.js", ".test.mjs", ".test.cjs", ".test.ts", ".spec.js", ".spec.mjs", ".spec.ts")
_JS_TEST_STARTS = ("test(", "it(", "test.only(", "it.only(", "test.skip(", "it.skip(")


def _test_files(paths: list[str]) -> list[str]:
    """The changed files that are test files: python's test_*.py and js/ts .test.* or .spec.* in any folder."""
    return [path for path in paths if _is_test_file(path)]


def _is_test_file(path: str) -> bool:
    """True when the path is a python test file or a javascript/typescript test file."""
    if path.endswith(".py") and path.rsplit("/", 1)[-1].startswith("test_"):
        return True
    return any(path.endswith(suffix) for suffix in _JS_TEST_SUFFIXES)


def _count_tests(repo: Path, revision: str, path: str) -> int:
    """Count the test lines of one file at one revision; a missing file counts 0.

    Python counts 'def test' and 'async def test'; JavaScript and TypeScript count lines whose first token is
    test(, it( or their .only/.skip forms, template-literal or quoted names alike. It stays a line count with no
    parser: tests generated in a loop count as one line."""
    result = run_git(repo, "show", f"{revision}:{path}")
    if result.returncode != 0:
        return 0
    if path.endswith(".py"):
        return sum(1 for line in result.stdout.splitlines() if _is_python_test_line(line))
    return sum(1 for line in result.stdout.splitlines() if _is_js_test_line(line))


def _is_python_test_line(line: str) -> bool:
    """True when the line starts a python test function, sync or async."""
    stripped = line.lstrip()
    return stripped.startswith("def test") or stripped.startswith("async def test")


def _is_js_test_line(line: str) -> bool:
    """True when the first token of the line is a javascript/typescript test call."""
    stripped = line.lstrip()
    return any(stripped.startswith(token) for token in _JS_TEST_STARTS)


def _test_counts(repo: Path, commit_hash: str, paths: list[str]) -> dict[str, tuple[int, int]]:
    """Return per-file test counts before and after one commit for its changed test files."""
    counts: dict[str, tuple[int, int]] = {}
    for path in _test_files(paths):
        counts[path] = (_count_tests(repo, f"{commit_hash}~1", path), _count_tests(repo, commit_hash, path))
    return counts


_PY_TEST_NAME = re.compile(r"(?:async )?def\s+(\w+)")
_JS_TEST_NAME = re.compile("""(?:test|it)(?:\\.only|\\.skip)?\\(\\s*(['"`])(.*?)\\1""")


def _test_names(repo: Path, revision: str, path: str) -> set[str]:
    """Return the test names of one file at one revision; a missing file gives an empty set.

    Python takes the name after 'def ' or 'async def ', up to the '('; javascript and typescript take
    the first plain string argument (single, double or backtick quotes) and skip lines that have no
    plain string, so loop generated tests contribute no name.
    """
    result = run_git(repo, "show", f"{revision}:{path}")
    if result.returncode != 0:
        return set()
    names: set[str] = set()
    for line in result.stdout.splitlines():
        stripped = line.lstrip()
        if path.endswith(".py"):
            match = _PY_TEST_NAME.match(stripped) if _is_python_test_line(line) else None
            if match is not None:
                names.add(match.group(1))
        elif _is_js_test_line(line):
            match = _JS_TEST_NAME.match(stripped)
            if match is not None:
                names.add(match.group(2))
    return names


def _removed_warnings(repo: Path, commit_hash: str, path: str) -> list[str]:
    """Return 'removes test ...' warnings for the test names a file lost between commit~1 and commit.

    A deleted file loses all its names; a renamed test (old name gone, new name added) is reported as
    removed so the reviewer decides. At most five names get their own line, the rest collapse into one.
    """
    gone = sorted(_test_names(repo, f"{commit_hash}~1", path) - _test_names(repo, commit_hash, path))
    warnings = [f"removes test {name} from {path}" for name in gone[:5]]
    extra = len(gone) - 5
    if extra > 0:
        warnings.append(f"removes {extra} more tests from {path}")
    return warnings


def _file_source(repo: Path, revision: str, path: str) -> str | None:
    """Return the text of one file at one revision; a missing file gives None."""
    result = run_git(repo, "show", f"{revision}:{path}")
    if result.returncode != 0:
        return None
    return result.stdout


def _raises_like(call: ast.Call) -> bool:
    """True when the called name ends in raises or warns, as in pytest.raises."""
    name = call.func.id if isinstance(call.func, ast.Name) else getattr(call.func, "attr", "")
    return name.endswith("raises") or name.endswith("warns")


def _expectations(source: str) -> dict[str, list[str]]:
    """Return the check texts of every test function in python source; {} when it does not parse.

    The key is the name of each 'test...' function (sync or async, also inside classes); the value the
    ast.unparse text of every assert in it plus every call whose name ends in raises or warns, as in
    pytest.raises. When two functions share a name their texts go together under that name. A SyntaxError
    or ValueError gives {} so an unparsable file yields no warnings and no crash.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return {}
    expectations: dict[str, list[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("test"):
            continue
        texts = [
            ast.unparse(child)
            for child in ast.walk(node)
            if isinstance(child, ast.Assert) or (isinstance(child, ast.Call) and _raises_like(child))
        ]
        expectations.setdefault(node.name, []).extend(texts)
    return expectations


_JS_CHECK_STARTS = ("assert", "expect(", "await assert", "await expect")


def _js_expectations(source: str) -> dict[str, list[str]]:
    """Return the check texts of every named js/ts test in source; a line scan, no parser.

    A test starts at a line for which _is_js_test_line is true and that has a plain name (_JS_TEST_NAME);
    it runs to the next such line or the end of the file. Inside it, a check starts at a line whose
    stripped text starts with "assert", "expect(", "await assert" or "await expect"; it takes that line
    and the following ones until the count of "(" minus ")" is 0 or lower, at most 60 lines. The text is
    all of it with every run of whitespace replaced by one space, outer spaces trimmed and a trailing ";"
    removed, so re-indenting changes nothing. When two tests share a name their texts go together under that
    name.
    """
    lines = source.splitlines()
    starts = [i for i, line in enumerate(lines) if _is_js_test_line(line) and _JS_TEST_NAME.match(line.lstrip())]
    expectations: dict[str, list[str]] = {}
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(lines)
        name_match = _JS_TEST_NAME.match(lines[start].lstrip())
        if name_match is None:
            continue
        name = name_match.group(2)
        texts: list[str] = []
        index = start
        while index < end:
            stripped = lines[index].lstrip()
            if not any(stripped.startswith(token) for token in _JS_CHECK_STARTS):
                index += 1
                continue
            taken = [lines[index]]
            balance = taken[0].count("(") - taken[0].count(")")
            while balance > 0 and len(taken) < 60 and index + 1 < end:
                index += 1
                taken.append(lines[index])
                balance += lines[index].count("(") - lines[index].count(")")
            text = re.sub(r"\s+", " ", "\n".join(taken)).strip()
            if text.endswith(";"):
                text = text[:-1]
            texts.append(text)
            index += 1
        expectations.setdefault(name, []).extend(texts)
    return expectations


def _changed_expectation_warnings(repo: Path, commit_hash: str, path: str) -> list[str]:
    """Return 'changes what <name> expects ...' warnings for checks a test lost between the revisions.

    Only names present in BOTH versions count; a removed or renamed test is already reported by the
    removes-test warning and is not reported twice here. Counter subtraction, so a text used twice and
    kept once counts as one gone check: a test that only gains checks gives nothing. A missing file at
    either revision gives no warnings. At most five names get their own line, the rest collapse into one.
    """
    old_source = _file_source(repo, f"{commit_hash}~1", path)
    new_source = _file_source(repo, commit_hash, path)
    if old_source is None or new_source is None:
        return []
    extractor = _expectations if path.endswith(".py") else _js_expectations
    old = extractor(old_source)
    new = extractor(new_source)
    counts: dict[str, int] = {}
    for name in sorted(set(old) & set(new)):
        gone = Counter(old[name]) - Counter(new[name])
        total = sum(gone.values())
        if total > 0:
            counts[name] = total
    names = sorted(counts)
    warnings: list[str] = []
    for name in names[:5]:
        gone_count = counts[name]
        unit = "check" if gone_count == 1 else "checks"
        warnings.append(f"changes what {name} expects in {path} ({gone_count} {unit} gone)")
    extra = len(names) - 5
    if extra > 0:
        warnings.append(f"changes what {extra} more tests expect in {path}")
    return warnings


def _warnings_for(
    config: RunConfig, commit_hash: str, paths: list[str], per_file: dict[str, tuple[int, int]]
) -> list[str]:
    """Return the plain warning texts of one commit's changed files; empty when clean."""
    warnings: list[str] = []
    warnings.extend(
        f"touches protected {path}" for path in paths if any(path.startswith(prefix) for prefix in config.protect)
    )
    for path, (before, after) in per_file.items():
        if after < before:
            warnings.append(f"fewer tests in {path} ({before} -> {after})")
        warnings.extend(_removed_warnings(config.repo, commit_hash, path))
        warnings.extend(_changed_expectation_warnings(config.repo, commit_hash, path))
    if len(paths) > 15:
        warnings.append(f"more than 15 files ({len(paths)})")
    return warnings
