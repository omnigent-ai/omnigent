"""Factory role modes remain explicit across creation, reports and restarts."""

from typing import Any
from unittest.mock import Mock

import pytest

from omnigent.errors import OmnigentError
from omnigent.factory.role_launch import (
    require_role_launch_flags,
    role_codex_report_args,
    role_permission_args,
    role_relaunch_args,
)
from omnigent.native.native_coding_agents import NATIVE_CODING_AGENTS
from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
)

ROLE = {PROJECT_IDENTITY_LABEL_KEY: "reviewer"}
_ROLE_MODES = {"claude-native": "default", "pi-native": "ask"}


@pytest.mark.parametrize("mode", [None, "default", "normal"])
@pytest.mark.parametrize(
    ("harness", "expected_mode"),
    [("codex-native", "approve-for-me"), ("claude-native", "default"), ("pi-native", "ask")],
)
def test_role_defaults_keep_approval_review(
    harness: str, mode: str | None, expected_mode: str
) -> None:
    expected = PERMISSION_LAUNCH_ARGS[harness][expected_mode]
    assert role_permission_args(harness, mode) == expected
    assert role_relaunch_args(harness, ROLE, None) == expected


@pytest.mark.parametrize(
    ("mode", "expected_mode"),
    [
        (None, "ask-for-approval"),
        ("ask-for-approval", "ask-for-approval"),
        ("approve-for-me", "approve-for-me"),
    ],
)
def test_a_genie_role_keeps_an_explicit_flag(mode: str | None, expected_mode: str) -> None:
    """Genie runs with full access without its flag, so a role never relaunches flagless."""
    expected = PERMISSION_LAUNCH_ARGS["genie"][expected_mode]
    assert role_permission_args("genie", mode) == expected
    assert role_relaunch_args("genie", ROLE, expected) == expected
    assert (
        role_relaunch_args("genie", ROLE, None)
        == PERMISSION_LAUNCH_ARGS["genie"]["ask-for-approval"]
    )
    with pytest.raises(OmnigentError, match="skips approval"):
        role_permission_args("genie", "full-access")


@pytest.mark.parametrize("mode", ["ask-for-approval", "approve-for-me", "read-only"])
def test_explicit_codex_role_modes_survive_relaunch(mode: str) -> None:
    expected = PERMISSION_LAUNCH_ARGS["codex-native"][mode]
    assert role_permission_args("codex-native", mode) == expected
    assert role_relaunch_args("codex-native", ROLE, expected) == expected


# Pi's default is covered with the others that keep approval review.
@pytest.mark.parametrize(
    "harness", [agent.harness for agent in NATIVE_CODING_AGENTS if agent.harness != "pi-native"]
)
def test_native_default_is_explicit_or_refused(harness: str) -> None:
    if harness in {"claude-native", "codex-native"}:
        args = role_permission_args(harness, None)
        assert args
        assert role_relaunch_args(harness, ROLE, args) == args
        assert role_relaunch_args(harness, ROLE, None) == args
    else:
        with pytest.raises(OmnigentError, match="explicit"):
            role_permission_args(harness, None)
        with pytest.raises(OmnigentError, match="explicit"):
            role_relaunch_args(harness, ROLE, None)


@pytest.mark.parametrize(
    ("harness", "mode"),
    [
        ("claude-native", "acceptEdits"),
        ("codex-native", "read-only"),
        ("cursor-native", "ask"),
        ("devin-native", "smart"),
        ("pi-native", "ask"),
    ],
)
def test_stored_safe_modes_round_trip(harness: str, mode: str) -> None:
    args = role_permission_args(harness, mode)
    assert args == PERMISSION_LAUNCH_ARGS[harness][mode]
    assert role_relaunch_args(harness, ROLE, args) == args


@pytest.mark.parametrize(
    "flag", ["--yes", "--auto-approve", "--trust-all-tools", "--plugin-dir", "--agents"]
)
@pytest.mark.parametrize("role", [ROLE, {ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1"}])
def test_user_flags_are_refused_at_start_and_relaunch(flag: str, role: dict[str, str]) -> None:
    with pytest.raises(OmnigentError, match="launch args"):
        require_role_launch_flags([flag])
    for harness in ("claude-native", "pi-native"):
        safe_args = PERMISSION_LAUNCH_ARGS[harness][_ROLE_MODES[harness]]
        with pytest.raises(OmnigentError, match="launch args"):
            role_relaunch_args(harness, role, [*safe_args, flag])
    assert role_relaunch_args("claude-native", {}, [flag]) == [flag]


def test_custom_codex_profiles_are_not_assumed_safe() -> None:
    with pytest.raises(OmnigentError, match="launch args"):
        role_codex_report_args(
            ROLE, ["-c", 'default_permissions="custom"', "-c", 'approval_policy="on-request"']
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["claude-native", "codex-native"])
@pytest.mark.parametrize("role", [ROLE, {ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1"}])
async def test_rejected_permission_reports_write_nothing(
    harness: str, role: dict[str, str]
) -> None:
    from omnigent.entities.conversation import Conversation
    from omnigent.server.routes._sessions.helpers import (
        _persist_external_codex_approval_mode_change,
        _persist_external_permission_mode_change,
    )
    from omnigent.server.schemas import SessionEventInput

    args = role_permission_args(harness, None)
    session = Conversation(
        id="role-session",
        created_at=1,
        updated_at=1,
        root_conversation_id="role-session",
        agent_id="agent",
        labels=role,
        terminal_launch_args=args,
    )
    store = Mock()
    if harness == "claude-native":
        persist = _persist_external_permission_mode_change
        event = SessionEventInput(
            type="external_permission_mode_change",
            data={
                "permission_mode": "bypassPermissions",
                "initial_observation": False,
            },
        )
    else:
        persist = _persist_external_codex_approval_mode_change
        event = SessionEventInput(
            type="external_codex_approval_mode_change",
            data={
                "approval_mode": "full-access",
                "terminal_launch_args": ["--sandbox", "danger-full-access"],
            },
        )
    with pytest.raises(OmnigentError, match="skips approval"):
        await persist(session.id, session, event, store)
    assert store.mock_calls == []
    assert role_relaunch_args(harness, ROLE, session.terminal_launch_args) == args


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,profile,reviewer",
    [
        ("ask-for-approval", False, "user"),
        ("approve-for-me", False, "auto_review"),
        ("read-only", False, None),
        ("read-only", False, "user"),
        (None, False, None),
        ("ask-for-approval", True, "user"),
        ("approve-for-me", True, "auto_review"),
        ("read-only", True, None),
        ("read-only", True, "user"),
        (None, True, None),
    ],
)
async def test_codex_reports_persist_explicit_role_permissions(
    mode: str | None, profile: bool, reviewer: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.entities.conversation import Conversation
    from omnigent.harnesses.codex_native.forwarder import _codex_terminal_launch_args_from_settings
    from omnigent.server.routes._sessions.helpers import (
        _persist_external_codex_approval_mode_change,
    )
    from omnigent.server.schemas import SessionEventInput

    settings = {
        "approvalPolicy": "on-request",
        "sandboxPolicy": {"type": "read-only" if mode == "read-only" else "workspace-write"},
    }
    if reviewer is not None:
        settings["approvalsReviewer"] = reviewer
    if profile:
        settings["activePermissionProfile"] = {
            "id": ":read-only" if mode == "read-only" else ":workspace",
            "extends": None,
        }
    report = _codex_terminal_launch_args_from_settings(settings)
    session = Conversation(
        id="role-session",
        created_at=1,
        updated_at=1,
        root_conversation_id="role-session",
        agent_id="agent",
        labels=ROLE,
        terminal_launch_args=[],
    )
    from omnigent.server.routes._sessions import helpers
    from omnigent.server.routes._sessions.common import _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY

    store = Mock()
    publish = Mock()
    monkeypatch.setattr(helpers, "_publish_codex_approval_mode", publish)
    data: dict[str, Any] = {"terminal_launch_args": report}
    if mode is not None:
        data["approval_mode"] = mode
    await _persist_external_codex_approval_mode_change(
        session.id,
        session,
        SessionEventInput(type="external_codex_approval_mode_change", data=data),
        store,
    )
    store.update_conversation.assert_called_once_with(
        session.id,
        terminal_launch_args=role_permission_args("codex-native", mode or "ask-for-approval"),
    )
    if mode is None:
        store.set_labels.assert_not_called()
        publish.assert_not_called()
    else:
        store.set_labels.assert_called_once_with(
            session.id, {_CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY: mode}
        )
        publish.assert_called_once_with(session.id, mode)
