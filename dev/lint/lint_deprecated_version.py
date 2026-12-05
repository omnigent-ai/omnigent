"""Require a removal version on ``@deprecated`` comments.

A deprecation that does not name the release which removes it (``0.21`` or
``0.21.0``) cannot be cleaned up when that release ships. The version has to
sit in the same comment as the tag.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from dev.lint._comments import iter_comments, scanned_suffixes, suppressed_lines

RULE_NAME = "deprecated-version"
HINT = (
    "Name the release that removes the deprecated API in the same comment, for\n"
    "example `@deprecated, remove in 0.21.0`. Mention that version in the PR\n"
    "description too. Suppress a comment that is documenting the tag itself with\n"
    "`# custom-lint: disable=deprecated-version -- <reason>`."
)
_TAG = re.compile(r"@deprecated\b", re.IGNORECASE)
_VERSION = re.compile(r"(?<!\d)\d+\.\d+")


def missing_version_lines(source: str, suffix: str) -> list[int]:
    """Return lines whose ``@deprecated`` comment names no ``X.Y`` release."""
    disabled = suppressed_lines(source, suffix)
    lines: list[int] = []
    for start, text in iter_comments(source, suffix):
        if not _TAG.search(text) or _VERSION.search(text):
            continue
        line = start
        # Point at the line that actually carries the tag.
        for offset, part in enumerate(text.splitlines() or [text]):
            if _TAG.search(part):
                line = start + offset
                break
        if RULE_NAME in disabled.get(line, ()):
            continue
        lines.append(line)
    return lines


def check() -> list[str]:
    """Report ``@deprecated`` comments that do not name a removal version."""
    output = subprocess.check_output(["git", "ls-files", "-z"])
    violations: list[str] = []
    suffixes = scanned_suffixes()
    for name in filter(None, output.decode().split("\0")):
        suffix = Path(name).suffix
        if suffix not in suffixes:
            continue
        try:
            source = Path(name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "@deprecated" not in source.lower():
            continue
        for line in missing_version_lines(source, suffix):
            violations.append(
                f"{name}:{line}: @deprecated comment does not name a removal version"
            )
    return violations


if __name__ == "__main__":
    found = check()
    for message in found:
        print(message)
    sys.exit(1 if found else 0)
