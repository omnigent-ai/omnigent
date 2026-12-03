"""Factory launch defaults and the permission state reported by running Codex roles."""

from __future__ import annotations

import pytest

from omnigent.factory.role_launch import (
    role_codex_report_args,
    role_permission_args,
    role_relaunch_args,
)
from omnigent.harnesses.codex_native.forwarder import _codex_terminal_launch_args_from_settings
from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from omnigent.stores.conversation_store import ROLE_APPROVAL_REQUIRED_LABEL_KEY

ROLE_LABELS = {ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1"}


@pytest.mark.parametrize("mode", [None, "default", "normal"])
@pytest.mark.parametrize(
    ("harness", "expected_mode"),
    [("codex-native", "approve-for-me"), ("claude-native", "default")],
)
def test_role_defaults_keep_approval_review(
    harness: str, mode: str | None, expected_mode: str
) -> None:
    expected = PERMISSION_LAUNCH_ARGS[harness][expected_mode]
    assert role_permission_args(harness, mode) == expected
    assert role_relaunch_args(harness, ROLE_LABELS, None) == expected


@pytest.mark.parametrize("mode", ["ask-for-approval", "approve-for-me", "read-only"])
def test_explicit_codex_role_modes_survive_relaunch(mode: str) -> None:
    expected = PERMISSION_LAUNCH_ARGS["codex-native"][mode]
    assert role_permission_args("codex-native", mode) == expected
    assert role_relaunch_args("codex-native", ROLE_LABELS, expected) == expected


@pytest.mark.parametrize("profile", [False, True])
@pytest.mark.parametrize(
    ("sandbox", "reviewer", "expected_mode"),
    [
        ("workspace-write", None, "ask-for-approval"),
        ("workspace-write", "user", "ask-for-approval"),
        ("workspace-write", "auto_review", "approve-for-me"),
        ("read-only", None, "read-only"),
        ("read-only", "user", "read-only"),
    ],
)
def test_codex_reports_preserve_the_running_roles_permission_mode(
    profile: bool, sandbox: str, reviewer: str | None, expected_mode: str
) -> None:
    settings = {
        "approvalPolicy": "on-request",
        "sandboxPolicy": {"type": sandbox},
        "approvalsReviewer": reviewer,
    }
    if profile:
        settings["activePermissionProfile"] = {
            "id": ":workspace" if sandbox == "workspace-write" else ":read-only"
        }
    reported = _codex_terminal_launch_args_from_settings(settings)
    assert reported is not None
    assert (
        role_codex_report_args(ROLE_LABELS, reported)
        == PERMISSION_LAUNCH_ARGS["codex-native"][expected_mode]
    )
