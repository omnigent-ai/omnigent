"""
Server-side wake delivery for the sub-agent block notifier.

These tests exercise the *server* half of the feature —
:func:`omnigent.server.routes.sessions.configure_subagent_block_notifier`
plus the ``_wake_parent_for_blocked_child`` delivery it wires — driven
through the real
:func:`omnigent.runtime.pending_elicitations.record_publish` chokepoint
(the single point every elicitation publish funnels through). Only the
two boundaries the wake *reuses* are stubbed: ``_get_runner_client``
(runner resolution) and ``_dispatch_session_event_to_runner`` (the
existing, separately-tested forward). What is asserted is purely the new
code: that a child block resolves the parent, formats a ``[System: …]``
message, and delivers it to the parent session — and that it is a no-op
when no runner is bound (so it can never desync store/harness state).

A real :class:`SqlAlchemyConversationStore` is used (no mocked
``get_conversation``) so the parent-resolve path is the production one.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from omnigent.entities.conversation import Conversation
from omnigent.runtime import pending_elicitations, subagent_block_notifier
from omnigent.server.routes import sessions as sessions_module
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)


async def _instant_sleep(_seconds: float) -> None:
    """
    No-op stand-in for the notifier's ``_sleep`` retry backoff.

    Patched over :func:`omnigent.runtime.subagent_block_notifier._sleep`
    (the module's own helper, not the global ``asyncio.sleep``) so the
    bounded wake retry adds no real wall-clock wait in these tests.

    :param _seconds: Ignored backoff duration.
    :returns: None.
    """
    return


pytestmark = pytest.mark.asyncio


@dataclass
class _DispatchCall:
    """
    One captured ``_dispatch_session_event_to_runner`` invocation.

    :param session_id: Session the event was dispatched to.
    :param text: The ``input_text`` body the wake injected.
    :param agent_revision: The parent agent's bundle the wake named.
    """

    session_id: str
    text: str
    agent_revision: str | None = None


@pytest_asyncio.fixture
async def conv_store(tmp_path: Path) -> AsyncIterator[SqlAlchemyConversationStore]:
    """
    Per-test SQLite-backed conversation store.

    :param tmp_path: Pytest-provided unique temp directory.
    :returns: A store backed by a fresh SQLite file.
    """
    db_path = tmp_path / "test.db"
    store = SqlAlchemyConversationStore(f"sqlite:///{db_path}")
    yield store


@pytest.fixture(autouse=True)
def _reset_pending_elicitations() -> None:
    """Drain the index + clear any registered observer between tests."""
    pending_elicitations.reset_for_tests()
    yield
    pending_elicitations.reset_for_tests()


@pytest.fixture(autouse=True)
def _instant_escalation(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Skip the escalation grace so wake delivery is immediate in tests.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    monkeypatch.setattr(subagent_block_notifier, "_escalation_sleep", _instant_sleep)


def _request_event(elicitation_id: str, message: str) -> dict[str, Any]:
    """
    Build a ``response.elicitation_request`` event dict.

    :param elicitation_id: Correlation id, e.g. ``"elicit_demo"``.
    :param message: Human-readable prompt embedded in ``params.message``.
    """
    return {
        "type": "response.elicitation_request",
        "elicitation_id": elicitation_id,
        "params": {"mode": "form", "message": message},
    }


async def test_record_publish_delivers_wake_message_to_parent(
    conv_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A child block delivers a ``[System: …]`` wake to its parent session.

    Drives the full server wiring: ``record_publish`` → observer →
    notifier → ``_wake_parent_for_blocked_child`` → dispatch. Asserts
    the dispatch targeted the *parent* (not the child) with a notice
    naming the child and carrying the approval reason.
    """
    parent_agent_id = "0123456789abcdef0123456789abcdef"
    parent = conv_store.create_conversation(
        kind="default", title="parent", agent_id=parent_agent_id
    )
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:demo", parent_conversation_id=parent.id
    )
    # The parent's agent was reinstalled since its last turn.
    agents = {parent_agent_id: type("Agent", (), {"bundle_location": f"{parent_agent_id}/v2"})()}
    agent_store = type("Agents", (), {"get": staticmethod(agents.get)})()

    delivered: list[_DispatchCall] = []
    fired = asyncio.Event()
    # Sentinel: only checked for non-None by the wake; the real dispatch
    # is stubbed so no transport is needed.
    sentinel_client = object()

    async def _fake_get_runner_client(session_id: str, runner_router: Any) -> object:
        return sentinel_client

    async def _record_dispatch(
        session_id: str,
        conv: Conversation,
        body: SessionEventInput,
        conversation_store: SqlAlchemyConversationStore,
        runner_client: object,
        *,
        agent_name: str | None = None,
        file_store: Any | None = None,
        artifact_store: Any | None = None,
        has_mcp_servers: bool = False,
        created_by: str | None = None,
        # The wake passes runner_router through; without it the stub
        # TypeErrors inside the notifier task and no wake lands.
        runner_router: Any | None = None,
        agent_revision: str | None = None,
        factory: Any | None = None,
    ) -> sessions_module._SessionEventDispatchResult:
        delivered.append(
            _DispatchCall(
                session_id=session_id,
                text=body.data["content"][0]["text"],
                agent_revision=agent_revision,
            )
        )
        fired.set()
        return sessions_module._SessionEventDispatchResult(item_id="item_wake", pending_id=None)

    monkeypatch.setattr(sessions_module, "_get_runner_client", _fake_get_runner_client)
    monkeypatch.setattr(sessions_module, "_dispatch_session_event_to_runner", _record_dispatch)

    uninstall = sessions_module.configure_subagent_block_notifier(
        conv_store, None, agent_store=agent_store
    )
    try:
        pending_elicitations.record_publish(
            child.id,
            _request_event("elicit_demo", "Codex wants to run 'git fetch'"),
        )
        # Deterministic: the recorder sets ``fired`` from inside the
        # dispatch, so this resolves exactly when the wake lands (the
        # timeout is only a stuck-test guard).
        await asyncio.wait_for(fired.wait(), timeout=2.0)

        # Exactly one wake, to the PARENT session (owner-scoped) — never the
        # child. A child target would mean the parent never learns of the block.
        assert len(delivered) == 1
        call = delivered[0]
        assert call.session_id == parent.id
        # The notice names the child + echoes the approval reason so the
        # parent agent can surface it without re-fetching the child.
        assert call.text.startswith("[System:")
        assert "codex/demo" in call.text
        assert "git fetch" in call.text
        # The wake names the parent's current bundle, so its runner drops a
        # spec cached before the reinstall.
        assert call.agent_revision == f"{parent_agent_id}/v2"

        # Resolving the block sends the woken parent a follow-up through
        # the same wiring, so it stops acting on the stale block notice.
        # The resolved event carries the human's verdict, as the server's
        # approval-dispatch path now publishes it.
        fired.clear()
        pending_elicitations.record_publish(
            child.id,
            {
                "type": "response.elicitation_resolved",
                "elicitation_id": "elicit_demo",
                "action": "decline",
            },
        )
        await asyncio.wait_for(fired.wait(), timeout=2.0)
    finally:
        uninstall()

    # 2 = block wake + resolution notice. 1 means the resolve never
    # reached the waiting handler and the parent dangles on the notice.
    assert len(delivered) == 2
    resolution = delivered[1]
    assert resolution.session_id == parent.id
    assert "codex/demo" in resolution.text
    assert "has been resolved" in resolution.text
    # The verdict rides the notice verbatim so the parent agent cannot
    # narrate an approval that did not happen.
    assert "(action: decline — NOT approved)" in resolution.text


async def test_record_publish_no_wake_when_no_runner_bound(
    conv_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    With no runner bound to the parent, the wake is a no-op (but retried).

    A message event for an unbound parent must NOT be dispatched —
    forwarding one would desync conversation store and harness state. The
    wake resolves the runner, sees ``None``, logs, and reports failure so
    the notifier releases its debounce. Because an unbound parent is the
    transient-miss case the notifier retries, the runner lookup runs once
    per attempt (``1 + _WAKE_RETRIES``) — and no attempt dispatches.
    """
    # No-op the backoff so the bounded retry doesn't add real wall-clock
    # sleeps (rule 14: patch the module's _sleep, not global asyncio.sleep).
    monkeypatch.setattr(subagent_block_notifier, "_sleep", _instant_sleep, raising=True)

    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:norunner", parent_conversation_id=parent.id
    )

    dispatched: list[str] = []
    lookups = 0
    expected_attempts = 1 + subagent_block_notifier._WAKE_RETRIES
    all_attempts_done = asyncio.Event()

    async def _no_runner_client(session_id: str, runner_router: Any) -> None:
        nonlocal lookups
        lookups += 1
        if lookups >= expected_attempts:
            all_attempts_done.set()
        return

    async def _record_dispatch(*args: Any, **kwargs: Any) -> None:
        dispatched.append("called")
        return

    monkeypatch.setattr(sessions_module, "_get_runner_client", _no_runner_client)
    monkeypatch.setattr(sessions_module, "_dispatch_session_event_to_runner", _record_dispatch)

    uninstall = sessions_module.configure_subagent_block_notifier(conv_store, None)
    try:
        pending_elicitations.record_publish(child.id, _request_event("elicit_norunner", "approve"))
        # Deterministic: the lookup stub sets the event on its final attempt,
        # so this resolves exactly when the retry loop exhausts (timeout is
        # only a stuck-test guard).
        await asyncio.wait_for(all_attempts_done.wait(), timeout=2.0)
        for _ in range(5):
            await asyncio.sleep(0)
    finally:
        uninstall()

    # No dispatch on any attempt: the unbound-parent branch dropped the wake
    # instead of forwarding an item the harness would never see. A non-empty
    # list would mean a None runner_client slipped past the guard.
    assert dispatched == []
    # The runner lookup ran once per bounded attempt — confirming the
    # server-layer retry actually re-tries the unroutable parent rather than
    # giving up after the first miss.
    assert lookups == expected_attempts


async def test_a_closed_session_refuses_a_users_synthetic_message(
    conv_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = conv_store.create_conversation(kind="default", title="session")
    conv_store.set_labels(session.id, {"omnigent.closed": "true"})
    dispatched: list[str] = []

    async def _record_dispatch(
        *args: Any, **kwargs: Any
    ) -> sessions_module._SessionEventDispatchResult:
        dispatched.append("called")
        return sessions_module._SessionEventDispatchResult(item_id="item", pending_id=None)

    monkeypatch.setattr(sessions_module, "_get_runner_client", lambda *_: _async_value(object()))
    monkeypatch.setattr(sessions_module, "_dispatch_session_event_to_runner", _record_dispatch)

    with pytest.raises(sessions_module.SyntheticMessageRefused, match="closed"):
        await sessions_module.deliver_synthetic_user_message(
            session.id,
            "alice submitted Booking form",
            created_by="alice@example.com",
            stable_id="ab" * 16,
            conversation_store=conv_store,
            runner_router=None,
            refuse_closed=True,
        )
    assert dispatched == []


async def _async_value(value: Any) -> Any:
    return value


async def test_a_wake_still_reaches_a_closed_parent(
    conv_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a user's input is refused by a closed session; a wake is a system notice."""
    parent = conv_store.create_conversation(kind="default", title="parent")
    conv_store.set_labels(parent.id, {"omnigent.closed": "true"})
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:demo", parent_conversation_id=parent.id
    )
    dispatched: list[str] = []

    async def _record_dispatch(
        session_id: str, *args: Any, **kwargs: Any
    ) -> sessions_module._SessionEventDispatchResult:
        dispatched.append(session_id)
        return sessions_module._SessionEventDispatchResult(item_id="item_wake", pending_id=None)

    monkeypatch.setattr(sessions_module, "_get_runner_client", lambda *_: _async_value(object()))
    monkeypatch.setattr(sessions_module, "_dispatch_session_event_to_runner", _record_dispatch)

    woken = await sessions_module._wake_parent_for_blocked_child(
        parent.id,
        child,
        "[System: child blocked]",
        conversation_store=conv_store,
        runner_router=None,
    )

    assert woken is True
    assert dispatched == [parent.id]


async def test_a_synthetic_message_a_native_terminal_cannot_start_for_is_not_delivered(
    conv_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real dispatch records the message as consumed, but nothing reached the agent."""
    from omnigent.entities import ErrorData
    from omnigent.server.routes._sessions import orchestration

    session = conv_store.create_conversation(kind="default", title="session")
    conv_store.set_labels(session.id, {"omnigent.wrapper": "codex-native-ui"})
    parent = conv_store.create_conversation(kind="default", title="parent")
    conv_store.set_labels(parent.id, {"omnigent.wrapper": "codex-native-ui"})
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:demo", parent_conversation_id=parent.id
    )
    failed = sessions_module._NativeTerminalEnsureOutcome(
        error=ErrorData(
            source="execution", code="native_terminal_start_failed", message="no terminal"
        )
    )
    monkeypatch.setattr(sessions_module, "_get_runner_client", lambda *_: _async_value(object()))
    monkeypatch.setattr(
        orchestration, "_ensure_native_terminal_ready", lambda *_, **__: _async_value(failed)
    )

    # The session recorded the message, so the caller learns a retry may add a copy.
    with pytest.raises(sessions_module.SyntheticMessageNotAccepted):
        await sessions_module.deliver_synthetic_user_message(
            session.id,
            "alice submitted Booking form",
            created_by="alice@example.com",
            stable_id="ab" * 16,
            conversation_store=conv_store,
            runner_router=None,
        )
    # A sub-agent wake keeps counting the recorded notice as handled, so a
    # parent whose terminal can't start isn't sent a copy on every retry.
    woken = await sessions_module._wake_parent_for_blocked_child(
        parent.id,
        child,
        "[System: child blocked]",
        conversation_store=conv_store,
        runner_router=None,
    )

    assert woken is True
    for session_id in (session.id, parent.id):
        items = conv_store.list_items(session_id).data
        assert [item.type for item in items] == ["message", "error"]


async def test_a_synthetic_message_whose_stable_id_names_another_authors_item_is_refused(
    conv_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retrying can't help: the stable id stays taken, so the conflict is final."""
    from omnigent.entities import MessageData, NewConversationItem

    session = conv_store.create_conversation(kind="default", title="session")
    conv_store.append(
        session.id,
        [
            NewConversationItem(
                type="message",
                response_id="turn_bob",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
                stable_id="ab" * 16,
                created_by="bob@example.com",
            )
        ],
    )
    monkeypatch.setattr(sessions_module, "_get_runner_client", lambda *_: _async_value(object()))

    with pytest.raises(sessions_module.SyntheticMessageRefused, match="another author"):
        await sessions_module.deliver_synthetic_user_message(
            session.id,
            "alice submitted Booking form",
            created_by="alice@example.com",
            stable_id="ab" * 16,
            conversation_store=conv_store,
            runner_router=None,
        )
