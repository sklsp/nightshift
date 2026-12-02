# Publishing checklist

Before you flip this repository public, check the following. This commit removed personal and machine details from every tracked file; git history was NOT rewritten, so older commits may still contain such details.

## What was cleaned in this commit

- The names of other private projects in README.md, CHANGELOG.md and docs/LESSONS.md are now "project B" (Iris is public and keeps its name).
- The dummy git identity email in tests/test_supervise.py is now an example.com address.
- New test that fails when a tracked file holds a drive path with a user name, an email outside the allow-list (example.com, example.org, noreply) or a key-like string: tests/test_no_personal_data.py.

## What may still be in older commits

Distinct strings found across all 207 existing commits (checked with `git log -p --all`); per the rule for this file only counts are listed here, never the strings themselves:

| Kind | Count |
| --- | --- |
| Windows drive paths | 2 |
| Email addresses other than example.com / example.org / noreply | 1 |
| Key-like strings (sk-, ghp_, re_, long hex or base64) | 0 |
| Phone numbers | 0 |
| LAN IP addresses | 0 |
| Names of other private projects | 3 |

## How to check for a specific string

    git log -p -S"the-string-you-are-looking-for" --all

Non-empty output means the string appears in older commits.

## The clean option

A fresh public repository from a squashed copy: archive this commit's tree (for example with `git archive`), initialize a new repository, make one "initial import" commit and push that. No old history, no personal details.
