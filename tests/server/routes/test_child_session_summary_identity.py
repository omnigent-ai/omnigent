"""Sub-agent type and model on child-session summaries.

Each harness records a child's agent type in a different place (the
``sub_agent_name`` column for Claude Code, OpenCode and Omnigent-spawned
children; labels for Codex and Antigravity), and its model as either a
harness report or a ``model_override``. ``ChildSessionSummary`` exposes both
under one ``agent_type`` / ``model`` pair, and leaves them ``None`` when the
harness reported nothing.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from omnigent.entities import Conversation
from omnigent.server.routes._sessions import helpers
from omnigent.server.routes._sessions.common import (
    _ACP_SUBAGENT_ID_LABEL_KEY,
    _ANTIGRAVITY_NATIVE_SUBAGENT_DISPLAY_FALLBACK,
    _ANTIGRAVITY_NATIVE_SUBAGENT_TYPE_LABEL_KEY,
    _ANTIGRAVITY_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE,
    _CLAUDE_NATIVE_AGENT_TYPE_LABEL_KEY,
    _CLAUDE_NATIVE_AGENT_TYPE_UNREPORTED_LABEL_KEY,
    _CLAUDE_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE,
    _CLAUDE_NATIVE_WRAPPER_LABEL_KEY,
    _CODEX_NATIVE_SUBAGENT_DISPLAY_FALLBACK,
    _CODEX_NATIVE_SUBAGENT_ROLE_LABEL_KEY,
    _CODEX_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE,
    _DEVIN_NATIVE_SUBAGENT_DISPLAY_FALLBACK,
    _DEVIN_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE,
)
from omnigent.server.routes._sessions.helpers import (
    _child_session_summary_from_conversation,
    _subagent_agent_type,
)
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


def _child(
    *,
    sub_agent_name: str | None = None,
    labels: dict[str, str] | None = None,
    model_override: str | None = None,
    reported_model: str | None = None,
    kind: str = "sub_agent",
) -> Conversation:
    """A sub-agent row with the given identity columns."""
    return Conversation(
        id="conv_child",
        created_at=100,
        updated_at=200,
        root_conversation_id="conv_parent",
        title="worker:child-task",
        kind=kind,
        parent_conversation_id="conv_parent",
        labels=labels or {},
        sub_agent_name=sub_agent_name,
        model_override=model_override,
        reported_model=reported_model,
    )


_CLAUDE_LABELS = {_CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _CLAUDE_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE}
_CODEX_LABELS = {_CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _CODEX_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE}
_UNTYPED_LABELS = {**_CLAUDE_LABELS, _CLAUDE_NATIVE_AGENT_TYPE_UNREPORTED_LABEL_KEY: "true"}
_ANTIGRAVITY_LABELS = {
    _CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _ANTIGRAVITY_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE
}


@pytest.mark.parametrize(
    ("conv", "expected"),
    [
        pytest.param(
            _child(sub_agent_name="general-purpose", labels=_CLAUDE_LABELS),
            "general-purpose",
            id="claude-task-agent-type",
        ),
        pytest.param(_child(sub_agent_name="summarizer"), "summarizer", id="omnigent-spec-name"),
        pytest.param(
            _child(
                sub_agent_name=_CODEX_NATIVE_SUBAGENT_DISPLAY_FALLBACK,
                labels={**_CODEX_LABELS, _CODEX_NATIVE_SUBAGENT_ROLE_LABEL_KEY: "explorer"},
            ),
            "explorer",
            id="codex-role-label",
        ),
        pytest.param(
            _child(sub_agent_name=_CODEX_NATIVE_SUBAGENT_DISPLAY_FALLBACK, labels=_CODEX_LABELS),
            None,
            id="codex-placeholder-is-not-a-type",
        ),
        pytest.param(
            _child(
                sub_agent_name="reviewer",
                labels={
                    **_ANTIGRAVITY_LABELS,
                    _ANTIGRAVITY_NATIVE_SUBAGENT_TYPE_LABEL_KEY: "research",
                },
            ),
            "research",
            id="antigravity-type-label",
        ),
        pytest.param(
            _child(
                sub_agent_name=_ANTIGRAVITY_NATIVE_SUBAGENT_DISPLAY_FALLBACK,
                labels=_ANTIGRAVITY_LABELS,
            ),
            None,
            id="antigravity-placeholder-is-not-a-type",
        ),
        pytest.param(
            _child(sub_agent_name="mathutils", labels={_ACP_SUBAGENT_ID_LABEL_KEY: "sa-1"}),
            None,
            id="acp-name-is-not-a-type",
        ),
        pytest.param(
            _child(
                sub_agent_name=_DEVIN_NATIVE_SUBAGENT_DISPLAY_FALLBACK,
                labels={
                    _CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _DEVIN_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE
                },
            ),
            None,
            id="devin-reports-no-type",
        ),
        pytest.param(
            _child(sub_agent_name="subagent", labels=_UNTYPED_LABELS),
            None,
            id="opencode-placeholder-is-not-a-type",
        ),
        pytest.param(
            _child(
                sub_agent_name="subagent",
                labels={**_UNTYPED_LABELS, _CLAUDE_NATIVE_AGENT_TYPE_LABEL_KEY: "explore"},
            ),
            "explore",
            id="opencode-type-reported-later",
        ),
        pytest.param(_child(sub_agent_name="  "), None, id="blank-name"),
        pytest.param(
            _child(sub_agent_name="summarizer", kind="default"), None, id="top-level-session"
        ),
    ],
)
def test_agent_type_per_harness(conv: Conversation, expected: str | None) -> None:
    """Each harness's recorded type surfaces as ``agent_type``; placeholders do not."""
    assert _subagent_agent_type(conv) == expected
    summary = _child_session_summary_from_conversation(conv, "conv_parent", None)
    assert summary.agent_type == (expected if conv.kind == "sub_agent" else None)


@pytest.mark.parametrize(
    ("model_override", "reported_model", "expected"),
    [
        pytest.param(None, "claude-haiku-4-5", "claude-haiku-4-5", id="harness-report"),
        pytest.param("gpt-5.4", "gpt-5.4-mini", "gpt-5.4-mini", id="report-beats-override"),
        pytest.param("claude-sonnet-4-5", None, "claude-sonnet-4-5", id="override-before-report"),
        pytest.param(
            "claude-sonnet-4-5", "<synthetic>", "claude-sonnet-4-5", id="synthetic-ignored"
        ),
        pytest.param(None, None, None, id="unknown"),
    ],
)
def test_effective_model(
    model_override: str | None, reported_model: str | None, expected: str | None
) -> None:
    """``model`` prefers the harness report, then the pinned or inherited override."""
    conv = _child(
        sub_agent_name="general-purpose",
        model_override=model_override,
        reported_model=reported_model,
    )
    summary = _child_session_summary_from_conversation(conv, "conv_parent", None)
    assert summary.model == expected
    # A plain override is not a routing decision.
    assert summary.routed_model is None


async def test_late_reported_type_replaces_a_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start flagged as a placeholder hides the type until a later start reports it."""
    from omnigent.server import subagent_activity

    events: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "omnigent.runtime.session_stream.publish",
        lambda _conversation_id, event: events.append(event),
    )
    activity: list[str] = []
    record_activity = subagent_activity.record_subagent_activity

    async def count_activity(child_id: str, phase: str, *args: Any, **kwargs: Any) -> None:
        activity.append(phase)
        await record_activity(child_id, phase, *args, **kwargs)

    monkeypatch.setattr(subagent_activity, "record_subagent_activity", count_activity)
    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'identity.db'}")
    parent = store.create_conversation(kind="default", agent_id="0123456789abcdef" * 2)

    async def start(data: dict[str, Any]) -> str:
        body = SessionEventInput(
            type="external_subagent_start",
            data={"subagent_id": "ses_child", "tool_use_id": "call_1", **data},
        )
        activity.clear()
        child_id = await helpers._persist_external_subagent_start(parent.id, parent, body, store)
        # Each start records the delegation exactly once.
        assert activity == ["delegated"]
        return child_id

    def created_events() -> list[str]:
        return [
            event["child_session_id"] for event in events if event["type"] == "session.created"
        ]

    child_id = await start(
        {"agent_type": "subagent", "description": "", "agent_type_reported": False}
    )
    assert _subagent_agent_type(store.get_conversation(child_id)) is None
    assert await start({"agent_type": "explore", "description": "Explore the repo"}) == child_id
    child = store.get_conversation(child_id)
    assert _subagent_agent_type(child) == "explore"
    assert helpers._claude_subagent_display_tool(child, child.labels) == "Explore the repo"
    # The rail heard about the child, then about its reported type.
    assert created_events() == [child_id, child_id]
    # A redelivered start changes nothing and does not republish.
    assert await start({"agent_type": "explore", "description": "Explore the repo"}) == child_id
    assert created_events() == [child_id, child_id]
