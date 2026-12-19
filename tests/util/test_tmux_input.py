"""Tests for :mod:`omnigent.util.tmux_input`."""

from __future__ import annotations

import pytest

from omnigent.util.tmux_input import leave_pane_mode_before_send_keys


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (
            ("send-keys", "-t", "main", "Enter"),
            ("copy-mode", "-q", "-t", "main", ";", "send-keys", "-t", "main", "Enter"),
        ),
        (
            ("send-keys", "-l", "-t", "s:0.0", "--", "-t"),
            ("copy-mode", "-q", "-t", "s:0.0", ";", "send-keys", "-l", "-t", "s:0.0", "--", "-t"),
        ),
        (("send-keys", "Enter"), ("send-keys", "Enter")),
        (("capture-pane", "-p", "-t", "main"), ("capture-pane", "-p", "-t", "main")),
        ((), ()),
    ],
    ids=["keys", "literal-text", "no-target", "other-command", "empty"],
)
def test_leave_pane_mode_before_send_keys(
    args: tuple[str, ...], expected: tuple[str, ...]
) -> None:
    """Only a targeted ``send-keys`` first leaves the target pane's mode."""
    assert leave_pane_mode_before_send_keys(args) == expected
