"""Server-written turns on sessions without a managed host: saved once, delivered in order,
with the session access projects confer."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.host_registry import HostRegistry
from omnigent.server.permissions import project_session_levels
from omnigent.server.schemas import SessionEventInput
from omnigent.server.startup_inputs import (
    ManagedStartupInputs,
    StartupInputContext,
    deliver_turn,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

RUNNER = "runner-1"


async def _settled(inputs: ManagedStartupInputs) -> None:
    for _ in range(200):
        if not inputs._drains:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the session's inputs were never drained")


@pytest.mark.asyncio
@pytest.mark.parametrize("host_id", [None, "e" * 32], ids=["no-host", "reconnecting-host"])
async def test_a_turn_is_saved_once_and_delivered_in_order_where_its_runner_is(
    db_uri: str,
    host_id: str | None,
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(
        agent_id=uuid.uuid4().hex,
        runner_id=RUNNER,
        host_id=host_id,
        workspace="/workspace" if host_id else None,
    )
    inputs = ManagedStartupInputs(conversations, HostRegistry())
    sent: list[str] = []

    async def dispatch(
        context: StartupInputContext, session_id: str, event: SessionEventInput
    ) -> dict[str, bool | str]:
        assert await context.claim(conversations, session_id)
        sent.append(event.data["content"][0]["text"])
        return {"queued": True}

    inputs.dispatch = dispatch
    elsewhere = SimpleNamespace(state=SimpleNamespace(tunnel_registry={}))
    here = SimpleNamespace(state=SimpleNamespace(tunnel_registry={RUNNER: object()}))
    first, second = "a" * 32, "b" * 32
    # A server without the session's runner saves nothing.
    assert (
        await deliver_turn(elsewhere, inputs, session, "One", user_id=None, stable_id=first)
        is None
    )
    assert conversations.list_pending_inputs(session.id) == []
    try:
        for text, stable_id in (("One", first), ("One, retried", first), ("Two", second)):
            assert await deliver_turn(
                here, inputs, session, text, user_id=None, stable_id=stable_id
            )
        await _settled(inputs)
        assert await deliver_turn(elsewhere, inputs, session, "One", user_id=None, stable_id=first)
    finally:
        await inputs.shutdown()
    assert sent == ["One", "Two"]
    assert conversations.list_pending_inputs(session.id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic", [None, "ticket_update"])
async def test_an_undeliverable_automatic_turn_is_dropped_quietly(
    db_uri: str, automatic: str | None
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(agent_id=uuid.uuid4().hex, runner_id=RUNNER)
    inputs = ManagedStartupInputs(conversations, HostRegistry())

    async def refuse(*_args: Any) -> dict[str, bool | str]:
        raise RuntimeError("the runner went away")

    inputs.dispatch = refuse
    app = SimpleNamespace(state=SimpleNamespace(tunnel_registry={RUNNER: object()}))
    try:
        assert await deliver_turn(
            app, inputs, session, "Update", user_id=None, stable_id="c" * 32, automatic=automatic
        )
        await _settled(inputs)
    finally:
        await inputs.shutdown()
    left = conversations.list_pending_inputs(session.id)
    errors = [item for item in conversations.list_items(session.id).data if item.type == "error"]
    # A turn a person's words are in stays as undelivered; an automatic one goes.
    assert [item.status for item in left] == ([] if automatic else ["failed"])
    assert len(errors) == (0 if automatic else 1)


class _Projects:
    """Project session access that gives *member* Editor access to every session."""

    def __init__(self, member: str) -> None:
        self.member = member

    def session_levels(self, user_id: str | None, sessions: Any) -> dict[str, int]:
        return {session.id: LEVEL_EDIT for session in sessions} if user_id == self.member else {}

    def shares_input(self, user_id: str, session: Any) -> bool:
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize("projects", [False, True])
async def test_saved_inputs_are_delivered_with_the_access_projects_confer(
    db_uri: str, projects: bool
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(agent_id=uuid.uuid4().hex, runner_id=RUNNER)
    inputs = ManagedStartupInputs(conversations, HostRegistry())
    if projects:
        inputs.session_access = _Projects("editor@example.com")
    seen: list[tuple[str | None, dict[str, int]]] = []

    async def dispatch(
        context: StartupInputContext, session_id: str, event: SessionEventInput
    ) -> dict[str, bool | str]:
        assert await context.claim(conversations, session_id)
        seen.append((context.user_id, project_session_levels(context.user_id, [session])))
        return {"queued": True}

    inputs.dispatch = dispatch
    app = SimpleNamespace(state=SimpleNamespace(tunnel_registry={RUNNER: object()}))
    try:
        assert await deliver_turn(
            app, inputs, session, "Hi", user_id="editor@example.com", stable_id="d" * 32
        )
        await _settled(inputs)
    finally:
        await inputs.shutdown()
    # The turn is the member's own, with the session access their project gives them.
    levels = {session.id: LEVEL_EDIT} if projects else {}
    assert seen == [("editor@example.com", levels)]
