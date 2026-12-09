"""Launch policy for uploaded role specifications and their request metadata."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import runtime as runtime_module
from omnigent.factory.agent_rules import require_spec_keeps_approval, role_spec_launch_args
from omnigent.factory.runtime import FactoryRuntime
from omnigent.spec import AgentSpec, ExecutorSpec
from omnigent.stores.conversation_store import (
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    CREATED_BY_SESSION_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
    ROLE_CONTINUED_FROM_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    ConversationStore,
)
from omnigent.stores.project_store.access import DefaultProjectAccessProvider


@pytest.mark.parametrize(
    ("harness", "mode", "labels", "launch_args", "allowed"),
    [
        ("claude-native", "plan", {}, None, True),
        ("claude-native", "bypassPermissions", {}, None, False),
        ("claude-native", "plan", {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"}, None, False),
        ("claude-native", "plan", {}, ["--extra-option"], False),
        ("cursor", None, {}, None, False),
        ("cursor", "", {}, None, False),
        ("cursor", "auto", {}, None, False),
        ("cursor", "unknown", {}, None, False),
        ("cursor", "ask", {}, None, True),
        ("claude-sdk", None, {}, None, False),
        ("claude-sdk", "auto", {}, None, False),
        ("claude-sdk", "default", {}, None, True),
        ("claude-sdk", "acceptEdits", {}, None, True),
        ("claude-sdk", "plan", {}, None, True),
        ("claude-sdk", "unknown", {}, None, False),
        ("claude-sdk", ["default"], {}, None, False),
        ("claude-sdk", {}, {}, None, False),
        ("codex", "default", {}, None, False),
        ("kimi", None, {}, None, False),
        ("antigravity", None, {}, None, False),
        ("omnigent", None, {}, None, False),
        ("open-responses", None, {}, None, False),
        ("databricks", None, {}, None, False),
        ("acp", None, {}, None, True),
        ("acp", "auto", {}, None, True),
        ("acp", "bypassPermissions", {}, None, False),
        ("acp:example", None, {}, None, True),
        ("grok", None, {}, None, True),
        ("jcode", None, {}, None, True),
        ("copilot", None, {}, None, True),
        ("goose", None, {}, None, True),
        ("qwen", None, {}, None, True),
        ("pi", None, {}, None, True),
        ("hermes", None, {}, None, True),
        ("openai-agents-sdk", None, {}, None, True),
    ],
)
def test_uploaded_role_launch_settings_are_validated_together(
    harness: str,
    mode: object,
    labels: dict[str, str],
    launch_args: list[str] | None,
    allowed: bool,
) -> None:
    config: dict[str, object] = {"harness": harness}
    if mode is not None:
        config["permission_mode"] = mode
    spec = AgentSpec(
        spec_version=1,
        name="worker",
        executor=ExecutorSpec(type="omnigent", config=config),
    )
    if allowed:
        expected = ["--permission-mode", "plan"] if harness == "claude-native" else None
        assert role_spec_launch_args(spec, labels, launch_args, "This role's child") == expected
    else:
        with pytest.raises(OmnigentError) as rejected:
            role_spec_launch_args(spec, labels, launch_args, "This role's child")
        assert rejected.value.code == ErrorCode.INVALID_INPUT


@pytest.mark.parametrize("sub_agent", [False, True])
@pytest.mark.parametrize(
    ("harness", "mode", "allowed"),
    [
        ("cursor", None, False),
        ("cursor", "ask", True),
        ("claude-sdk", None, False),
        ("claude-sdk", "default", True),
        ("codex", "default", False),
    ],
)
@pytest.mark.parametrize("harness_source", ["executor-type", "session-override"])
def test_role_sdk_permission_uses_the_effective_harness(
    harness_source: str, harness: str, mode: str | None, allowed: bool, sub_agent: bool
) -> None:
    config = {} if mode is None else {"permission_mode": mode}
    effective = AgentSpec(
        spec_version=1,
        name="worker",
        executor=ExecutorSpec(
            type=harness if harness_source == "executor-type" else "claude-native",
            config=config,
        ),
    )
    spec = (
        AgentSpec(
            spec_version=1,
            name="parent",
            executor=ExecutorSpec(type="claude-native"),
            sub_agents=[effective],
        )
        if sub_agent
        else effective
    )
    override = harness if harness_source == "session-override" else None
    if allowed:
        assert (
            require_spec_keeps_approval(
                spec,
                "This role",
                sub_agent_name="worker" if sub_agent else None,
                harness_override=override,
            )
            is effective
        )
    else:
        with pytest.raises(OmnigentError) as rejected:
            require_spec_keeps_approval(
                spec,
                "This role",
                sub_agent_name="worker" if sub_agent else None,
                harness_override=override,
            )
        assert rejected.value.code == ErrorCode.INVALID_INPUT


def _message_runtime(sessions: dict[str, Conversation]) -> FactoryRuntime:
    conversations = Mock(spec=ConversationStore)
    conversations.get_conversation.side_effect = lambda session_id, **_: sessions.get(session_id)
    return FactoryRuntime(
        "sqlite://",
        enabled_for=lambda owner: True,
        access_provider=DefaultProjectAccessProvider(),
        conversation_store=conversations,
        session_owner=lambda session: "owner",
    )


def _sessions(*names: str) -> dict[str, Conversation]:
    return {
        name: Conversation(
            id=name, root_conversation_id=name, created_at=0, updated_at=0, project_id="project"
        )
        for name in names
    }


@pytest.mark.parametrize("restricted", [False, True])
def test_a_worker_whose_creator_is_gone_messages_unless_it_is_in_a_roles_lineage(
    restricted: bool,
) -> None:
    """An ordinary worker outlives its creator; one a role's side chat started carries
    the role's approval label, so its unreadable ancestry still refuses."""
    sessions = _sessions("worker", "other")
    sessions["worker"].labels[CREATED_BY_SESSION_LABEL_KEY] = "deleted-creator"
    if restricted:
        sessions["worker"].labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] = "1"
    runtime = _message_runtime(sessions)
    if restricted:
        with pytest.raises(OmnigentError) as refused:
            runtime.require_message_target("worker", "other")
        assert refused.value.code == ErrorCode.FORBIDDEN
    else:
        runtime.require_message_target("worker", "other")


def test_a_side_chat_of_a_helper_under_a_role_side_chat_may_message_the_role() -> None:
    """role -> side chat -> its execution helper -> a side chat of the helper."""
    sessions = _sessions("role", "side", "helper", "helper_side", "other")
    sessions["role"].labels[PROJECT_IDENTITY_LABEL_KEY] = "identity"
    sessions["helper"].parent_conversation_id = "side"
    for name, source in (("side", "role"), ("helper_side", "helper")):
        sessions[name].labels[SIDE_CHAT_SOURCE_LABEL_KEY] = source
    for name in ("side", "helper", "helper_side"):
        sessions[name].labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] = "1"
    runtime = _message_runtime(sessions)
    runtime.require_message_target("helper_side", "role")
    for target in ("helper", "side", "other"):
        with pytest.raises(OmnigentError, match="role's own session, role;"):
            runtime.require_message_target("helper_side", target)


@pytest.mark.parametrize("root_holds_role", [True, False])
def test_a_nested_side_chat_may_message_only_the_role_it_came_from(root_holds_role: bool) -> None:
    """Forks inherit the approval label, so the target is the role up the chain."""
    sessions = _sessions("role", "side", "nested", "other")
    if root_holds_role:
        sessions["role"].labels[PROJECT_IDENTITY_LABEL_KEY] = "identity"
    for name, source in (("side", "role"), ("nested", "side")):
        sessions[name].labels[SIDE_CHAT_SOURCE_LABEL_KEY] = source
        sessions[name].labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] = "1"
    runtime = _message_runtime(sessions)
    for target in ("side", "other") if root_holds_role else ("role", "side", "other"):
        with pytest.raises(OmnigentError, match="role's own session") as refused:
            runtime.require_message_target("nested", target)
        assert refused.value.code == ErrorCode.FORBIDDEN
    if root_holds_role:
        runtime.require_message_target("nested", "role")
        runtime.require_message_target("side", "role")
        with pytest.raises(OmnigentError, match="role's own session, role;"):
            runtime.require_coordination("nested", "Editing stages")


@pytest.mark.parametrize(
    ("replaced", "refused"),
    [
        ("side-helper", True),
        ("deleted-side-helper", True),
        ("role-helper", False),
        ("role", False),
        ("deleted-role", False),
    ],
)
def test_a_cleared_chat_keeps_the_role_limits_of_the_chat_it_replaced(
    replaced: str, refused: bool
) -> None:
    """role -> side chat -> execution helper; a /clear's replacement links only to its source."""
    sessions = _sessions("role", "side", "side_helper", "role_helper", "replacement", "other")
    sessions["role"].labels[PROJECT_IDENTITY_LABEL_KEY] = "identity"
    sessions["side"].labels[SIDE_CHAT_SOURCE_LABEL_KEY] = "role"
    sessions["side_helper"].parent_conversation_id = "side"
    sessions["role_helper"].parent_conversation_id = "role"
    for name in ("role", "side", "side_helper", "role_helper", "replacement"):
        sessions[name].labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] = "1"
    source = replaced.removeprefix("deleted-").replace("-", "_")
    sessions["replacement"].labels[ROLE_CONTINUED_FROM_LABEL_KEY] = source
    if source == "role":
        sessions["replacement"].labels[PROJECT_IDENTITY_LABEL_KEY] = "identity"
    if replaced.startswith("deleted-"):
        del sessions[source]
    runtime = _message_runtime(sessions)
    checks = (
        lambda: runtime.require_coordination("replacement", "Editing stages"),
        lambda: runtime.require_role_lineage_limits("replacement", "Changing automations"),
        lambda: runtime.require_message_target("replacement", "other"),
    )
    for check in checks:
        if refused:
            with pytest.raises(OmnigentError) as refusal:
                check()
            assert refusal.value.code == ErrorCode.FORBIDDEN
        else:
            check()
    if replaced == "side-helper":
        # Like the helper it replaced, it may still ask the role.
        runtime.require_message_target("replacement", "role")
        with pytest.raises(OmnigentError, match="role's own session, role;"):
            runtime.require_coordination("replacement", "Editing stages")


@pytest.mark.parametrize(
    ("lineage", "allowed"),
    [
        ("ordinary", True),
        ("ordinary-cross-project", True),
        ("role-own", True),
        ("role-worker", True),
        ("diamond", True),
        ("independent-side-descendant", False),
        ("cross-project-side-descendant", False),
        ("restricted-parent", False),
        ("restricted-side-source", False),
        ("cycle", False),
        ("depth-limit", False),
        ("missing-creator", False),
        ("foreign-creator", False),
    ],
)
def test_role_coordination_checks_bounded_creation_provenance(
    monkeypatch: pytest.MonkeyPatch, lineage: str, allowed: bool
) -> None:
    sessions = {
        name: Conversation(
            id=name, root_conversation_id=name, created_at=0, updated_at=0, project_id="project"
        )
        for name in ("role", "side", "ordinary", "worker", "descendant")
    }
    owners = dict.fromkeys(sessions, "owner")
    sessions["role"].labels[PROJECT_IDENTITY_LABEL_KEY] = "identity"
    sessions["side"].labels[SIDE_CHAT_SOURCE_LABEL_KEY] = "role"
    sessions["worker"].labels[CREATED_BY_SESSION_LABEL_KEY] = "ordinary"
    sessions["descendant"].labels[CREATED_BY_SESSION_LABEL_KEY] = "worker"
    source_id = "descendant"
    if lineage == "ordinary-cross-project":
        sessions["worker"].project_id = "other-project"
    elif lineage == "role-own":
        source_id = "role"
    elif lineage == "role-worker":
        sessions["worker"].labels[CREATED_BY_SESSION_LABEL_KEY] = "role"
    elif lineage in ("independent-side-descendant", "cross-project-side-descendant"):
        sessions["worker"].labels[CREATED_BY_SESSION_LABEL_KEY] = "side"
        # A separate parent must not conceal immutable creator provenance.
        sessions["worker"].parent_conversation_id = "ordinary"
        if lineage == "cross-project-side-descendant":
            sessions["worker"].project_id = "other-project"
    elif lineage == "restricted-parent":
        sessions["worker"].parent_conversation_id = "side"
    elif lineage == "restricted-side-source":
        sessions["worker"].side_chat_parent_id = "ordinary"
        sessions["worker"].labels[SIDE_CHAT_SOURCE_LABEL_KEY] = "side"
    elif lineage == "diamond":
        sessions["descendant"].parent_conversation_id = "ordinary"
    elif lineage == "cycle":
        sessions["ordinary"].labels[CREATED_BY_SESSION_LABEL_KEY] = "descendant"
    elif lineage == "depth-limit":
        monkeypatch.setattr(runtime_module, "_ROLE_LINEAGE_MAX", 2)
    elif lineage == "missing-creator":
        del sessions["ordinary"]
    elif lineage == "foreign-creator":
        owners["ordinary"] = "other-owner"
    conversations = Mock(spec=ConversationStore)
    conversations.get_conversation.side_effect = lambda session_id, **_: sessions.get(session_id)
    runtime = FactoryRuntime(
        "sqlite://",
        enabled_for=lambda owner: True,
        access_provider=DefaultProjectAccessProvider(),
        conversation_store=conversations,
        session_owner=lambda session: owners[session.id],
    )
    runtime.require_coordination(None, "Editing stages")
    conversations.get_conversation.assert_not_called()
    if allowed:
        runtime.require_coordination(source_id, "Editing stages")
    else:
        with pytest.raises(OmnigentError) as refused:
            runtime.require_coordination(source_id, "Editing stages")
        assert refused.value.code == ErrorCode.FORBIDDEN
    reads = [call.args[0] for call in conversations.get_conversation.call_args_list]
    assert len(reads) == len(set(reads)) <= runtime_module._ROLE_LINEAGE_MAX
