"""Stage edits and ticket attachments hand their recorded events to the write's push."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import httpx
import pytest

from omnigent.factory.runtime import TicketActivityChange
from omnigent.factory.ticket_store import NOTIFICATION_PENDING
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.github_attachments import solid_png
from tests.server.routes.test_factory_board_reads import ALICE, BOB, Board, _grant
from tests.server.routes.test_factory_board_reads import board as board
from tests.server.routes.test_factory_file_routes import _created, _upload
from tests.server.routes.test_factory_identity_sessions import client_for as client_for
from tests.server.routes.test_factory_intake import _file
from tests.server.test_factory_access import AS_ALICE
from tests.server.test_factory_tools import _call
from tests.server.test_server_plane import _project_with_lead_session
from tests.server.test_server_plane import plane_app as plane_app

pytestmark = pytest.mark.asyncio


class _Push:
    """Records each write's changes, as the push receives them after the response."""

    def __init__(self) -> None:
        self.changes: list[TicketActivityChange] = []

    async def after_write(self, changes: list[TicketActivityChange]) -> None:
        self.changes.extend(changes)

    def kinds(self, ticket_id: str) -> list[str]:
        return [
            event.kind
            for change in self.changes
            if change.ticket_id == ticket_id
            for event in change.events
        ]


async def _ticket(client: httpx.AsyncClient, project_id: str) -> dict[str, Any]:
    created = await client.post(
        f"/v1/projects/{project_id}/tickets", json={"title": "Fix login"}, headers=AS_ALICE
    )
    assert created.status_code < 300, created.text
    return created.json()


async def test_a_stage_edit_pushes_its_moved_tickets_updates(plane_app, db_uri: str) -> None:
    """The real push plans a moved ticket's ``updated`` event before the response returns.

    A push given an event without its workspace fails and leaves it pending, so this checks
    the event's state, not only that the push was called.
    """
    app = plane_app("all")
    project_id, _lead = _project_with_lead_session(db_uri, app.state.factory)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        ticket = await _ticket(client, project_id)
        view = await client.get(f"/v1/projects/{project_id}/factory", headers=AS_ALICE)
        assert view.status_code == 200, view.text
        stages = view.json()["stages"]["stages"]
        removed = ticket["stage_id"]
        kept = [stage for stage in stages if stage["id"] != removed]
        target = next(stage["id"] for stage in kept if not stage.get("is_complete"))
        edited = await client.put(
            f"/v1/projects/{project_id}/factory/stages",
            json={"stages": kept, "moves": {removed: target}},
            headers=AS_ALICE,
        )
    assert edited.status_code == 200, edited.text
    # Background tasks finish before the response returns.
    events = app.state.factory.tickets.list_events(project_id, ticket["id"]).items
    [moved] = [event for event in events if event.kind == "updated"]
    assert moved.payload["reason"] == "stage_removed"
    assert moved.workspace_id is not None
    assert moved.notification_state != NOTIFICATION_PENDING


async def test_a_stage_edit_that_moves_nothing_pushes_nothing(plane_app, db_uri: str) -> None:
    app = plane_app("all")
    project_id, _lead = _project_with_lead_session(db_uri, app.state.factory)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        view = await client.get(f"/v1/projects/{project_id}/factory", headers=AS_ALICE)
        stages = view.json()["stages"]["stages"]
        push = _Push()
        app.state.factory_push = push
        edited = await client.put(
            f"/v1/projects/{project_id}/factory/stages",
            json={"stages": stages},
            headers=AS_ALICE,
        )
    assert edited.status_code == 200, edited.text
    assert push.changes == []


@pytest.mark.parametrize("route", ["attachments", "attachments/images/v1"])
async def test_a_ticket_attachment_pushes_its_output_event(
    plane_app, db_uri: str, route: str
) -> None:
    app = plane_app("all")
    project_id, _lead = _project_with_lead_session(db_uri, app.state.factory)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        ticket = await _ticket(client, project_id)
        push = _Push()
        app.state.factory_push = push
        url = f"/v1/projects/{project_id}/tickets/{ticket['id']}/{route}"
        _created(await _upload(client, url, "shot.png", solid_png(4, 4, (1, 2, 3)), "image/png"))
        # A project file without a ticket records no ticket event, so nothing is pushed.
        _created(await _upload(client, f"/v1/projects/{project_id}/files"))
    assert push.kinds(ticket["id"]) == ["output"]
    assert {change.ticket_id for change in push.changes} == {ticket["id"]}


@pytest.mark.parametrize("transport", ["http", "mcp"])
async def test_a_ticket_filed_from_another_project_is_handed_to_the_push(
    board: Board, db_uri: str, transport: str
) -> None:
    """Intake, over its route or as a Factory tool, pushes the ticket it files."""
    _grant(db_uri, board.target, BOB, ALICE, LEVEL_EDIT)
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_labels(board.session_id, {_TURN_ACTOR_LABEL: ALICE})
    source = conversations.get_conversation(board.agent[ORCHESTRATION_SOURCE_HEADER])
    push = _Push()
    board.client._transport.app.state.factory_push = push
    failed, receipt = await _file(board, source, board.agent, transport, ALICE)
    assert not failed, receipt
    assert [
        (change.project_id, change.ticket_id, [event.kind for event in change.events])
        for change in push.changes
    ] == [(board.target, receipt["id"], ["created"])]


async def test_a_factory_tool_that_writes_nothing_pushes_nothing(board: Board) -> None:
    push = _Push()
    board.client._transport.app.state.factory_push = push
    failed, listed = await _call(board.client, board.agent, "ticket_list")
    assert not failed, listed
    assert push.changes == []


async def test_a_cancelled_tool_call_still_pushes_a_write_that_commits_after(
    board: Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tool write still in its worker when the call is cancelled is pushed once it commits."""
    push = _Push()
    board.client._transport.app.state.factory_push = push
    store = board.factory.tickets
    create = store.create_ticket_recording
    started, release = threading.Event(), threading.Event()

    def slow_create(*args: Any, **kwargs: Any) -> Any:
        started.set()
        assert release.wait(10)
        return create(*args, **kwargs)

    monkeypatch.setattr(store, "create_ticket_recording", slow_create)
    call = asyncio.create_task(_call(board.client, board.agent, "ticket_create", title="Late"))
    assert await asyncio.to_thread(started.wait, 10)
    call.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert [[event.kind for event in change.events] for change in push.changes] == [["created"]]
