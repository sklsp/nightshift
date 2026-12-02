"""Tracked files must not hold personal or machine details (drive paths with a user name, real emails, keys)."""

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# This file holds the patterns and planted examples as strings, so it skips itself.
ALLOWED_FILES = {"tests/test_no_personal_data.py"}

DRIVE_USER_PATH = re.compile(r"\b[A-Za-z]:[\\/][^\"'\s]*Users[\\/][A-Za-z0-9_.\-]+")
EMAIL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._%+-]*@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
KEY_PATTERNS = [
    re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])ghp_[A-Za-z0-9]{16,}"),
    re.compile(r"(?<![A-Za-z0-9_])re_[A-Za-z0-9]{20,}"),
    re.compile(r"(?<![a-f0-9])[a-f0-9]{40,}(?![a-f0-9])"),
    re.compile(r"[A-Za-z0-9+/]{32,}={0,2}"),
]


def allowed_email(address: str) -> bool:
    local, domain = address.rsplit("@", 1)
    d = domain.lower()
    return (
        d.endswith("example.com")
        or d.endswith("example.org")
        or "noreply" in d
        or local == "noreply"
    )


def tracked_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files"], cwd=REPO, check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL
    ).stdout
    return [line for line in out.splitlines() if line]


def scan_line(line: str) -> list[str]:
    hits = [f"drive path with a user name: {m.group(0)!r}" for m in DRIVE_USER_PATH.finditer(line)]
    hits += [
        f"email address outside the allow-list: {m.group(0)!r}"
        for m in EMAIL.finditer(line)
        if not allowed_email(m.group(0))
    ]
    key_hits = [
        f"key-like string of length {len(m.group(0))}" for pattern in KEY_PATTERNS for m in pattern.finditer(line)
    ]
    return hits + key_hits


def test_no_personal_data_in_tracked_files() -> None:
    hits: list[str] = []
    for rel in tracked_files():
        if rel in ALLOWED_FILES:
            continue
        path = REPO / rel
        if not path.is_file():
            continue
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        hits += [f"{rel}:{i}: {hit}" for i, line in enumerate(lines, 1) for hit in scan_line(line)]
    assert not hits, "personal or machine details found:\n" + "\n".join(hits)


def test_drive_user_path_pattern_catches_planted_paths() -> None:
    assert DRIVE_USER_PATH.search(r'clone from "C:\Users\jdoe\work" first') is not None
    assert DRIVE_USER_PATH.search("W:/nightshift/.venv/Scripts/python.exe") is None


def test_email_allow_list() -> None:
    assert allowed_email("you@example.com")
    assert allowed_email("history@example.org")
    assert allowed_email("12345+someone@users.noreply.github.com")
    assert not allowed_email("jdoe@corp-mail.com")


def test_key_patterns_catch_planted_keys() -> None:
    fake_sk = "sk-" + "a1b2c3d4e5f6g7h8i9j0"
    fake_ghp = "ghp_" + "A1B2C3D4E5F6G7H8I9J0"
    assert KEY_PATTERNS[0].search(f"token {fake_sk} here") is not None
    assert KEY_PATTERNS[1].search(f"token {fake_ghp} here") is not None
    assert KEY_PATTERNS[3].search("sha " + "a1b2c3d4e5f6" * 5) is not None
