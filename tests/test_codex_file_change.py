"""Transcript output for Codex file changes says whether the change applied."""

from __future__ import annotations

import pytest

from omnigent.harnesses.codex_file_change import file_change_failed, file_change_output

_CHANGES = [
    {"path": "/repo/new.py", "kind": {"type": "add"}},
    {"path": "/repo/old.py", "kind": {"type": "delete"}},
    {"path": "/repo/other.py", "kind": {}},
    {"path": None, "kind": {"type": "add"}},
    "not a change",
]


@pytest.mark.parametrize(
    ("status", "first_line", "failed"),
    [
        ("completed", "File change applied.", False),
        ("failed", "Error: File change ended with status failed.", True),
        ("declined", "Error: File change ended with status declined.", True),
        ("inProgress", None, False),
        (None, None, False),
    ],
)
def test_file_change_output_leads_with_its_status(
    status: str | None, first_line: str | None, failed: bool
) -> None:
    output = file_change_output({"type": "fileChange", "status": status, "changes": _CHANGES})
    summaries = ["add /repo/new.py", "delete /repo/old.py", "change /repo/other.py"]
    assert output.split("\n") == ([first_line] if first_line else []) + summaries
    assert file_change_failed({"status": status}) is failed
