"""Factory role modes remain explicit across creation, reports and restarts."""

import json
from typing import Any
from unittest.mock import Mock

import pytest

from omnigent.errors import OmnigentError
from omnigent.factory.role_launch import (
    ROLE_FRESH_UNSET,
    ROLE_PERMISSION_CONFIG_LABEL_KEY,
    ROLE_PERMISSION_MODE_LABEL_KEY,
    ROLE_PERMISSION_MODE_LABELS,
    UnsupportedRolePermissionMode,
    require_role_launch_flags,
    role_chosen_permission_mode,
    role_codex_report_args,
    role_create_permission_args,
    role_permission_args,
    role_permission_config_labels,
    role_permission_launch_labels,
    role_person_permission_choice,
    role_relaunch_args,
    role_saved_permission_mode,
    role_session_permission_args,
)
from omnigent.native.native_coding_agents import NATIVE_CODING_AGENTS
from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
)

ROLE = {PROJECT_IDENTITY_LABEL_KEY: "reviewer"}
_ROLE_MODES = {"claude-native": "default", "pi-native": "ask"}


@pytest.mark.parametrize(
    "harness,mode",
    [
        ("claude-native", "bypassPermissions"),
        ("claude-native", "dontAsk"),
        ("codex-native", "full-access"),
        ("codex-native", "bypass"),
        ("cursor-native", "yolo"),
        ("antigravity-native", "skip"),
        ("devin-native", "dangerous"),
    ],
)
def test_role_creation_refuses_approval_skipping_modes(harness: str, mode: str) -> None:
    with pytest.raises(OmnigentError, match="skips approval"):
        role_create_permission_args(harness, mode)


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
    "harness,role_mode,project_mode,expected,person_mode,person_at,role_at,chosen,spec_mode",
    [
        ("claude-native", "plan", "auto", "plan", None, None, None, "plan", None),
        ("claude-native", None, "plan", "plan", None, None, None, "plan", None),
        ("claude-native", None, None, "auto", None, None, None, None, None),
        (
            "claude-native",
            "bypassPermissions",
            "default",
            "default",
            None,
            None,
            None,
            "default",
            None,
        ),
        ("claude-native", "dontAsk", "plan", "plan", None, None, None, "plan", None),
        ("claude-native", None, "bypassPermissions", "auto", None, None, None, None, None),
        ("claude-native", "read-only", "default", None, None, None, None, None, None),
        (
            "codex-native",
            "full-access",
            "read-only",
            "read-only",
            None,
            None,
            None,
            "read-only",
            None,
        ),
        ("codex-native", None, "bypass", "approve-for-me", None, None, None, None, None),
        ("codex-native", "plan", None, None, None, None, None, None, None),
        (
            "codex-native",
            "default",
            "read-only",
            "approve-for-me",
            None,
            None,
            None,
            "approve-for-me",
            None,
        ),
        ("pi-native", None, None, "ask", None, None, None, None, None),
        ("claude-native", "plan", None, "auto", "auto", 20, 10, "auto", None),
        ("claude-native", "plan", None, "plan", "auto", 20, 30, "plan", None),
        (
            "codex-native",
            "read-only",
            None,
            "approve-for-me",
            "approve-for-me",
            40,
            30,
            "approve-for-me",
            None,
        ),
        ("claude-native", "plan", None, "plan", "bypassPermissions", 20, 10, "plan", None),
        ("claude-native", "plan", None, "plan", "auto", None, 10, "plan", None),
        ("claude-native", "plan", None, "plan", "auto", 20, None, "plan", None),
        ("claude-native", "plan", None, "plan", "auto", 2999999, 3000000, "plan", None),
        ("claude-native", "plan", None, "auto", "auto", 3000001, 3000000, "auto", None),
        ("claude-native", "plan", None, "plan", "auto", 70000001, 10, "plan", None),
        (
            "claude-native",
            "plan",
            None,
            "auto",
            {"mode": "auto", "at": 20, "fresh": "plan"},
            None,
            30,
            "auto",
            None,
        ),
        (
            "claude-native",
            "default",
            None,
            "default",
            {"mode": "auto", "at": 40, "fresh": "plan"},
            None,
            30,
            "default",
            None,
        ),
        (
            "claude-native",
            None,
            "default",
            "default",
            {"mode": "auto", "at": 40, "fresh": "plan"},
            None,
            30,
            "default",
            None,
        ),
        (
            "claude-native",
            "plan",
            None,
            "auto",
            {"mode": "auto", "at": 40, "fresh": "read-only"},
            None,
            30,
            "auto",
            None,
        ),
        (
            "claude-native",
            None,
            None,
            "auto",
            {"mode": "auto", "at": 40},
            None,
            30,
            "auto",
            "plan",
        ),
        pytest.param(
            "claude-native",
            None,
            None,
            "auto",
            {"mode": "auto", "at": 20, "fresh": ROLE_FRESH_UNSET},
            None,
            30,
            "auto",
            "plan",
            id="person-unset-tiers",
        ),
        pytest.param(
            "claude-native",
            None,
            "plan",
            "plan",
            {"mode": "auto", "at": 40, "fresh": ROLE_FRESH_UNSET},
            None,
            30,
            "plan",
            None,
            id="person-unset-project-now-plan",
        ),
        pytest.param(
            "claude-native",
            "plan",
            None,
            "plan",
            {"mode": "auto", "at": 40, "fresh": ROLE_FRESH_UNSET},
            None,
            30,
            "plan",
            None,
            id="person-unset-role-now-plan",
        ),
        ("claude-native", "read-only", None, "auto", "auto", 40, 30, "auto", None),
    ],
)
def test_role_saved_permission_mode(
    harness: str,
    role_mode: str | None,
    project_mode: str | None,
    expected: str | None,
    person_mode: str | dict[str, Any] | None,
    person_at: int | None,
    role_at: int | None,
    chosen: str | None,
    spec_mode: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("omnigent.factory.role_launch.now_epoch_us", lambda: 10_000_000)
    from omnigent.spec.types import AgentSpec, ExecutorSpec

    person = (
        person_mode if isinstance(person_mode, dict) else {"mode": person_mode, "at": person_at}
    )
    choice = role_person_permission_choice(
        {ROLE_PERMISSION_CONFIG_LABEL_KEY: json.dumps({"harness": harness, "person": person})}
    )
    spec = (
        AgentSpec(
            spec_version=1,
            name="pinned-role",
            executor=ExecutorSpec(
                type="omnigent", config={"harness": harness, "permission_mode": spec_mode}
            ),
        )
        if spec_mode is not None
        else None
    )
    if expected is None:
        with pytest.raises(UnsupportedRolePermissionMode):
            role_chosen_permission_mode(
                harness, role_mode, project_mode, person_choice=choice, role_changed_at=role_at
            )
        with pytest.raises(UnsupportedRolePermissionMode):
            role_saved_permission_mode(
                harness,
                role_mode,
                project_mode,
                spec=spec,
                person_choice=choice,
                role_changed_at=role_at,
            )
        return
    assert (
        role_chosen_permission_mode(
            harness, role_mode, project_mode, person_choice=choice, role_changed_at=role_at
        )
        == chosen
    )
    assert (
        role_saved_permission_mode(
            harness,
            role_mode,
            project_mode,
            spec=spec,
            person_choice=choice,
            role_changed_at=role_at,
        )
        == expected
    )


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


@pytest.mark.parametrize(
    "harness,initial,changed,role_expected",
    [
        ("claude-native", "plan", "auto", "plan"),
        ("claude-native", "default", "acceptEdits", "default"),
        ("claude-native", "auto", "default", "default"),
        ("claude-native", "plan", "default", "plan"),
        ("claude-native", "auto", "plan", "plan"),
        ("codex-native", "read-only", "approve-for-me", "read-only"),
        ("codex-native", "approve-for-me", "ask-for-approval", "ask-for-approval"),
        ("codex-native", "approve-for-me", "read-only", "read-only"),
    ],
)
@pytest.mark.parametrize("identity_role", [True, False])
@pytest.mark.parametrize("initial_observation", [True, False])
async def test_observed_role_permissions_persist_only_downgrades_across_reconnect(
    db_uri: str,
    harness: str,
    initial: str,
    changed: str,
    role_expected: str,
    identity_role: bool,
    initial_observation: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes._sessions.helpers import (
        _persist_external_codex_approval_mode_change,
        _persist_external_permission_mode_change,
    )
    from omnigent.server.schemas import SessionEventInput
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    store = SqlAlchemyConversationStore(db_uri)
    labels = (
        {
            **ROLE,
            **role_permission_config_labels(
                harness,
                initial,
                role_permission_args(harness, initial),
                person={"mode": "plan", "at": 1} if not initial_observation else None,
            ),
            ROLE_PERMISSION_MODE_LABELS[harness]: initial,
            ROLE_PERMISSION_MODE_LABEL_KEY: initial,
        }
        if identity_role
        else {}
    )
    session = store.create_conversation(
        terminal_launch_args=role_permission_args(harness, initial), labels=labels
    )
    if harness == "claude-native":
        persist = _persist_external_permission_mode_change
        event = SessionEventInput(
            type="external_permission_mode_change",
            # Approval cards and initial reports both reach this untrusted observation path.
            data={"permission_mode": changed, "initial_observation": initial_observation},
        )
    else:
        persist = _persist_external_codex_approval_mode_change
        event = SessionEventInput(
            type="external_codex_approval_mode_change", data={"approval_mode": changed}
        )
    await persist(session.id, session, event, store)
    resumed = store.get_conversation(session.id)
    assert resumed is not None
    expected = (
        role_expected
        if identity_role
        else (
            changed if harness == "claude-native" and changed in {"default", "plan"} else initial
        )
    )
    assert resumed.terminal_launch_args == role_permission_args(harness, expected)
    assert role_session_permission_args(harness, resumed.labels, resumed.terminal_launch_args) == (
        role_permission_args(harness, expected)
    )
    assert (ROLE_PERMISSION_CONFIG_LABEL_KEY in resumed.labels) == identity_role
    assert role_person_permission_choice(resumed.labels) == role_person_permission_choice(labels)
    if identity_role:
        assert resumed.labels[ROLE_PERMISSION_MODE_LABELS[harness]] == changed
        assert resumed.labels[ROLE_PERMISSION_MODE_LABEL_KEY] == changed

    # A stale Claude report cannot replace a later role mode selection.
    if harness == "claude-native":
        with pytest.raises(OmnigentError, match="stale mode"):
            await persist(session.id, session, event, store)

    if identity_role and harness == "codex-native" and changed == "ask-for-approval":
        from omnigent.factory import role_launch

        store.update_conversation_with_changes(
            session.id, terminal_launch_args=role_permission_args(harness, initial)
        )
        store.set_labels(
            session.id,
            {
                role_launch.ROLE_PERMISSION_MODE_LABELS[harness]: initial,
                ROLE_PERMISSION_MODE_LABEL_KEY: initial,
            },
        )
        snapshot = store.get_conversation(session.id)
        assert snapshot is not None
        owner_args = role_permission_args(harness, "read-only")
        observed = role_launch.role_observed_permission_args
        owner_committed = False

        def observe_then_owner_downgrades(
            observed_harness: str, labels: Any, args: list[str] | None, mode: str
        ) -> list[str] | None:
            nonlocal owner_committed
            narrowed = observed(observed_harness, labels, args, mode)
            # The owner's args-only commit happens after narrowing the stale snapshot.
            store.update_conversation_with_changes(session.id, terminal_launch_args=owner_args)
            owner_committed = True
            return narrowed

        with monkeypatch.context() as patch:
            patch.setattr(
                role_launch, "role_observed_permission_args", observe_then_owner_downgrades
            )
            await persist(session.id, snapshot, event, store)
        assert owner_committed
        resumed = store.get_conversation(session.id)
        assert resumed is not None
        assert resumed.terminal_launch_args == owner_args
        assert resumed.labels == snapshot.labels
        assert (
            role_session_permission_args(harness, resumed.labels, resumed.terminal_launch_args)
            == owner_args
        )


@pytest.mark.parametrize(
    "harness,mode",
    [("claude-native", "bypassPermissions"), ("codex-native", "full-access")],
)
def test_role_readback_cannot_bypass_launch_refusals(harness: str, mode: str) -> None:
    labels = {
        **ROLE,
        **role_permission_config_labels(harness, None, role_permission_args(harness, None)),
        ROLE_PERMISSION_MODE_LABEL_KEY: mode,
    }
    # Labels forged through an older replica never override validated launch args.
    assert role_session_permission_args(
        harness, labels, role_permission_args(harness, None)
    ) == role_permission_args(harness, None)
    labels[ROLE_PERMISSION_MODE_LABEL_KEY] = "unknown"
    with pytest.raises(OmnigentError, match="launch args"):
        role_session_permission_args(harness, labels, ["--plugin-dir", "/tmp/plugin"])


@pytest.mark.parametrize(
    "key",
    [
        ROLE_PERMISSION_CONFIG_LABEL_KEY,
        "Omnigent.Role_Permission_Config",
        ROLE_PERMISSION_MODE_LABEL_KEY,
    ],
)
def test_role_permission_provenance_is_server_owned(key: str) -> None:
    from omnigent.policy_label_guard import reject_policy_label_writes
    from omnigent.server.routes._sessions.helpers import _reject_server_reserved_label_seed

    with pytest.raises(OmnigentError, match="server-internal"):
        _reject_server_reserved_label_seed({key: "auto"})
    with pytest.raises(OmnigentError, match="server-internal"):
        reject_policy_label_writes([key])
    copied = {key: "auto", "user.label": "kept"}
    _reject_server_reserved_label_seed(copied, at_creation=True)
    assert copied == {"user.label": "kept"}


@pytest.mark.parametrize(
    "harness,configured,agent_default",
    [("claude-native", "auto", "plan"), ("codex-native", "read-only", "ask-for-approval")],
)
def test_clearing_role_mode_ignores_untrusted_recorded_default(
    harness: str, configured: str, agent_default: str
) -> None:
    from omnigent.entities import Conversation

    session = Conversation(
        id="role-session",
        root_conversation_id="role-session",
        created_at=1,
        updated_at=1,
        harness_override=harness,
        terminal_launch_args=role_permission_args(harness, configured),
        labels={
            **ROLE,
            **role_permission_config_labels(
                harness,
                configured,
                role_permission_args(harness, agent_default),
                person={"mode": configured, "at": 1},
            ),
            ROLE_PERMISSION_MODE_LABEL_KEY: configured,
        },
    )
    updates = role_permission_launch_labels(
        session, None, resolved_mode=role_saved_permission_mode(harness, None, None)
    )
    expected = role_permission_config_labels(
        harness,
        None,
        role_permission_args(harness, None),
        person={"mode": configured, "at": 1},
    )
    if harness == "claude-native":
        expected["omnigent.claude_native.launch_permission_mode"] = "auto"
    # The old default field cannot replace the next-start Factory harness default.
    assert updates == expected
    assert (
        role_session_permission_args(
            harness, {**session.labels, **updates}, session.terminal_launch_args
        )
        == session.terminal_launch_args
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
    if mode == "approve-for-me":
        store.update_conversation.assert_not_called()
        store.set_labels_if_match.assert_not_called()
    else:
        store.set_labels_if_match.assert_called_once_with(
            session.id,
            {},
            {},
            terminal_launch_args=role_permission_args("codex-native", mode or "ask-for-approval"),
            expected_terminal_launch_args=[],
        )
        store.update_conversation.assert_not_called()
    if mode is None:
        store.set_labels.assert_not_called()
        publish.assert_not_called()
    else:
        store.set_labels.assert_called_once_with(
            session.id,
            {
                _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY: mode,
                ROLE_PERMISSION_MODE_LABEL_KEY: mode,
            },
        )
        publish.assert_called_once_with(session.id, mode)


@pytest.mark.parametrize(
    "harness,stored,configured,forged",
    [
        ("claude-native", "plan", "auto", "auto"),
        ("codex-native", "read-only", "approve-for-me", "approve-for-me"),
    ],
)
@pytest.mark.parametrize(
    "record",
    [
        "invalid",
        pytest.param("[" * 2000 + "0" + "]" * 2000, id="nested-json"),
        "null",
        "[]",
        '{"harness": []}',
        '{"harness": "claude-native", "person": {"mode": "auto", "at": true}}',
        '{"harness": "codex-native", "person": {"mode": 1, "at": 1}}',
        '{"harness": "foreign", "configured_mode": "auto", "default_mode": "bypass"}',
        '{"harness": "claude-native", "configured_mode": "acceptEdits", "default_mode": "auto"}',
        '{"harness": "codex-native", "configured_mode": "ask-for-approval", '
        '"default_mode": "approve-for-me"}',
    ],
)
def test_forged_permission_provenance_never_selects_mode_or_breaks_init(
    harness: str, stored: str, configured: str, forged: str, record: str
) -> None:
    from omnigent.entities import Conversation

    args = role_permission_args(harness, stored)
    session = Conversation(
        id="role-session",
        root_conversation_id="role-session",
        created_at=1,
        updated_at=1,
        harness_override=harness,
        terminal_launch_args=args,
        labels={
            **ROLE,
            ROLE_PERMISSION_CONFIG_LABEL_KEY: record,
            ROLE_PERMISSION_MODE_LABEL_KEY: forged,
        },
    )
    assert role_person_permission_choice(session.labels) is None
    updates = role_permission_launch_labels(
        session, configured, resolved_mode=role_saved_permission_mode(harness, configured, None)
    )
    expected = role_permission_config_labels(
        harness, configured, role_permission_args(harness, None)
    )
    if harness == "claude-native":
        expected["omnigent.claude_native.launch_permission_mode"] = configured
    assert updates == expected
    assert role_session_permission_args(harness, session.labels, args) == args
