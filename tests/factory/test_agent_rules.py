"""Launch policy for uploaded role specifications and their request metadata."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import runtime as runtime_module
from omnigent.factory.agent_rules import role_spec_launch_args
from omnigent.factory.runtime import FactoryRuntime
from omnigent.spec import AgentSpec, ExecutorSpec
from omnigent.stores.conversation_store import (
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    CREATED_BY_SESSION_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    ConversationStore,
)
from omnigent.stores.project_store.access import DefaultProjectAccessProvider


@pytest.mark.parametrize(
    ("mode", "labels", "launch_args", "allowed"),
    [
        ("plan", {}, None, True),
        ("bypassPermissions", {}, None, False),
        ("plan", {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"}, None, False),
        ("plan", {}, ["--extra-option"], False),
    ],
)
def test_uploaded_role_launch_settings_are_validated_together(
    mode: str, labels: dict[str, str], launch_args: list[str] | None, allowed: bool
) -> None:
    spec = AgentSpec(
        spec_version=1,
        name="worker",
        executor=ExecutorSpec(
            type="omnigent", config={"harness": "claude-native", "permission_mode": mode}
        ),
    )
    if allowed:
        assert role_spec_launch_args(spec, labels, launch_args, "This role's child") == [
            "--permission-mode",
            "plan",
        ]
    else:
        with pytest.raises(OmnigentError) as rejected:
            role_spec_launch_args(spec, labels, launch_args, "This role's child")
        assert rejected.value.code == ErrorCode.INVALID_INPUT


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
    conversations.get_conversation.side_effect = sessions.get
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
