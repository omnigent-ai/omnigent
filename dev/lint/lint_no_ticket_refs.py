"""Flag ticket and pull-request ids in comments.

Comments should describe the scenario the code handles. A ``#1646``,
``PR #12``, ``issue #3``, ``(#99)``, or ``fixes JIRA-123`` sends the next
reader to a tracker instead. Existing comments are grandfathered per file in
``ticket_ref_baseline.json``: a file may not exceed its count, and a file
below its count must lower the baseline.

Suppress an intentional mention with
``# custom-lint: disable=no-ticket-ref -- <reason>`` on that line
(``//`` or a block comment in JS/TS).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from dev.lint._comments import iter_comments, scanned_suffixes, suppressed_lines

RULE_NAME = "no-ticket-ref"
HINT = (
    "Describe the scenario the code handles. Do not cite a pull request, issue,\n"
    "or ticket id in a comment (for example `#1646`, `issue #12`, `fixes JIRA-123`).\n"
    "If the mention is the syntax a parser recognizes, add\n"
    "`# custom-lint: disable=no-ticket-ref -- <reason>` on that line.\n"
    "After removing a grandfathered mention, lower that file's count in\n"
    "dev/lint/ticket_ref_baseline.json."
)
BASELINE = Path(__file__).with_name("ticket_ref_baseline.json")
_SKIP_PARTS = ("omnigent/server/static/", "web/src/gen/")
_TICKET_REF = re.compile(
    r"(?i)(?:"
    r"\b(?:prs?|issues?|tickets?)\s+#\d+\b"
    r"|\b(?:fixes|closes|resolves|fix|close|resolve)\s+#\d+\b"
    r"|\(#\d+\)"
    # HTML/XML character references (`#9829;`) are not tracker ids.
    r"|(?<![A-Za-z0-9_])#\d{3,}\b(?!;)"
    r"|\b(?:fixes|closes|resolves)\s+[A-Z][A-Z0-9]+-\d+\b"
    r")"
)


def ticket_ref_lines(source: str, suffix: str) -> list[int]:
    """Return the lines of comments that cite a ticket or pull request."""
    disabled = suppressed_lines(source, suffix)
    lines: list[int] = []
    for start, text in iter_comments(source, suffix):
        for offset, part in enumerate(text.splitlines() or [text]):
            line = start + offset
            if RULE_NAME in disabled.get(line, ()) or not _TICKET_REF.search(part):
                continue
            lines.append(line)
    return lines


def compare_with_baseline(found: dict[str, list[int]], baseline: dict[str, int]) -> list[str]:
    """Report files above their grandfathered count, and files ready to lower it."""
    violations: list[str] = []
    for name, lines in sorted(found.items()):
        allowed = baseline.get(name, 0)
        if len(lines) > allowed:
            where = ", ".join(str(line) for line in lines)
            violations.append(
                f"{name}:{lines[0]}: {len(lines)} ticket reference(s) in comments "
                f"(lines {where}); {allowed} grandfathered"
            )
    for name, allowed in sorted(baseline.items()):
        remaining = len(found.get(name, []))
        if remaining < allowed:
            violations.append(
                f"{name}: {remaining} ticket reference(s) left but {allowed} grandfathered; "
                f"lower its count in {BASELINE.name}"
            )
    return violations


def collect() -> dict[str, list[int]]:
    """Map each tracked file that cites a ticket in a comment to those lines."""
    output = subprocess.check_output(["git", "ls-files", "-z"])
    found: dict[str, list[int]] = {}
    suffixes = scanned_suffixes()
    for name in filter(None, output.decode().split("\0")):
        suffix = Path(name).suffix
        if suffix not in suffixes or any(part in name for part in _SKIP_PARTS):
            continue
        try:
            source = Path(name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "#" not in source and "issue" not in source.lower():
            continue
        lines = ticket_ref_lines(source, suffix)
        if lines:
            found[name] = lines
    return found


def check() -> list[str]:
    """Compare ticket references in comments with the grandfathered baseline."""
    return compare_with_baseline(collect(), json.loads(BASELINE.read_text(encoding="utf-8")))


if __name__ == "__main__":
    found = check()
    for message in found:
        print(message)
    sys.exit(1 if found else 0)
