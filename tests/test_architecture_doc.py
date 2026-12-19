"""Tests for docs/ARCHITECTURE.md staying true to the code."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOC_PATH = ROOT / "docs" / "ARCHITECTURE.md"
SRC_DIR = ROOT / "src" / "nightshift"


def _doc_text() -> str:
    """Read the architecture doc."""
    return DOC_PATH.read_text(encoding="utf-8")


def test_every_mentioned_module_exists() -> None:
    text = _doc_text()
    stems = re.findall(r"src/nightshift/([A-Za-z0-9_]+)\.py", text)
    assert stems, "the doc must name at least one module as src/nightshift/<name>.py"
    for stem in stems:
        assert (SRC_DIR / f"{stem}.py").is_file(), f"doc names a missing file: src/nightshift/{stem}.py"


def test_every_module_is_mentioned() -> None:
    text = _doc_text()
    skipped = {"__init__.py", "__main__.py"}
    for path in sorted(SRC_DIR.glob("*.py")):
        if path.name in skipped:
            continue
        assert f"{path.stem}.py" in text, f"the doc never mentions {path.name}"


def test_has_mermaid_sequence_diagram() -> None:
    text = _doc_text()
    assert "```mermaid" in text, "missing a ```mermaid block"
    assert re.search(r"^sequenceDiagram$", text, flags=re.MULTILINE) is not None


def test_no_em_or_en_dash() -> None:
    text = _doc_text()
    assert "\u2014" not in text, "em dash found in the doc"
    assert "\u2013" not in text, "en dash found in the doc"


def _defined_functions() -> set[str]:
    """Every function name defined in src/nightshift (including nested helpers)."""
    blob = "\n".join(path.read_text(encoding="utf-8") for path in sorted(SRC_DIR.glob("*.py")))
    return set(re.findall(r"\bdef ([A-Za-z_][A-Za-z0-9_]*)\s*\(", blob))


def _config_keys() -> set[str]:
    """The accepted run.toml keys and the RunConfig fields."""
    text = (SRC_DIR / "config.py").read_text(encoding="utf-8")
    return set(re.findall(r'"([a-z_][a-z0-9_]*)"\s*:', text)) | set(
        re.findall(r"^\s{4}([a-z_][a-z0-9_]*)\s*:", text, flags=re.MULTILINE)
    )


def _new_sections() -> str:
    """The doc lines that describe the 0.31.x supervisor behaviours."""
    starts = (
        "- **Item limit.**",
        "- **The stop line.**",
        "- **No agent left behind.**",
        "- **Uncommitted work at the end.**",
        "| `src/nightshift/git.py` |",
        "| `src/nightshift/supervise.py` |",
        "| `src/nightshift/finish.py` |",
    )
    return "\n".join(line for line in _doc_text().splitlines() if line.startswith(starts))


def test_doc_mentions_the_031_behaviours() -> None:
    """The doc still describes the line-ending rule, the block fallback, the stop contract and the agent check."""
    text = _doc_text()
    checks = (
        ("content_changed", "the line-ending rule"),
        ("mark_item_blocked", "blocking a stuck item by its progress line"),
        ("returns False", "the missing-progress fallback of mark_item_blocked"),
        ("next poll", "retrying the block on the next poll"),
        ('"supervisor stops:"', "the final stop line every exit logs"),
        ("_stop_leftover_agent", "stopping a still-running session before a fatal exit"),
        ("_wait_for_agent_to_stop", "waiting for the agent to end before an unfinished exit"),
        ("_stop_agent", "checking that a stop really ended the agent"),
    )
    for needle, what in checks:
        assert needle in text, f"docs/ARCHITECTURE.md no longer mentions {what}"


def test_new_text_cites_names_that_exist_in_source() -> None:
    """Every backticked name in the 0.31.x doc lines is a function or config key in src/nightshift."""
    known = _defined_functions() | _config_keys()
    cited = set(re.findall(r"`([a-z_][a-z0-9_]*)`", _new_sections()))
    missing = sorted(cited - known)
    assert not missing, f"the doc cites names that exist nowhere in src/nightshift: {missing}"
