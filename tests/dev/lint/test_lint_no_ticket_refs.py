"""Tests for ``dev/lint/lint_no_ticket_refs.py``."""

from __future__ import annotations

import dev.lint.lint_no_ticket_refs as lint

_PY = """\
def load(issue):
    # The retry budget is one day, then the tunnel drops (issue #1116).
    return issue

def syntax():
    # The parser captures a squash subject ending in a parenthesized number.
    text = "see issue #1116 and (#99)"  # not a comment
    return text

def allowed():
    # custom-lint: disable=no-ticket-ref -- this parser documents the (#1234) form
    return "(#1234)"
"""

_TS = """\
export const label = "#1234"; // a bare number is the tracker id #1500
const sample = "issue #1500";
// custom-lint: disable-next=no-ticket-ref -- syntax example
// `#15000` still links only a PR the session links.
const entity = 1; // mermaid writes #9829; which is not a tracker id
"""


def test_flags_tracker_ids_in_comments_only() -> None:
    assert lint.ticket_ref_lines(_PY, ".py") == [2]


def test_js_comments_ignore_strings_entities_and_suppressions() -> None:
    assert lint.ticket_ref_lines(_TS, ".ts") == [1]


def test_baseline_rejects_new_files_and_asks_to_lower_fixed_ones() -> None:
    found = {"web/new.ts": [3], "web/kept.ts": [5, 9], "web/fixed.ts": [2]}
    baseline = {"web/kept.ts": 2, "web/fixed.ts": 3}
    violations = lint.compare_with_baseline(found, baseline)
    assert [message.split(":", 1)[0] for message in violations] == [
        "web/new.ts",
        "web/fixed.ts",
    ]


def test_tree_matches_the_grandfathered_baseline() -> None:
    assert lint.check() == []
