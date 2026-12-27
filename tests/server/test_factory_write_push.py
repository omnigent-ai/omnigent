"""Stage edits and ticket attachments hand their recorded events to the write's push."""

from __future__ import annotations

import asyncio
import threading
import uuid
from typing import Any

import httpx
import pytest

from omnigent.factory.runtime import TicketActivityChange
from omnigent.factory.ticket_store import NOTIFICATION_PENDING
from tests._helpers.github_attachments import solid_png
from tests.server.routes.test_factory_board_reads import ALICE, Board
from tests.server.routes.test_factory_board_reads import board as board
from tests.server.routes.test_factory_file_routes import _created, _upload
from tests.server.routes.test_factory_identity_sessions import client_for as client_for
from tests.server.test_factory_access import AS_ALICE
from tests.server.test_factory_tools import _call
from tests.server.test_server_plane import _project_with_lead_session, _SessionPlane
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


async def _remove_ticket_stage(
    client: httpx.AsyncClient, project_id: str, ticket: dict[str, Any]
) -> None:
    """Remove *ticket*'s stage, moving it to another open stage."""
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


async def test_a_stage_edit_pushes_its_moved_tickets_updates(plane_app, db_uri: str) -> None:
    """The real push plans a moved ticket's ``updated`` event before the response returns,
    and the move reaches no ticket listener.

    A push given an event without its workspace fails and leaves it pending, so this checks
    the event's state, not only that the push was called. A stage edit can move hundreds of
    tickets, so its moves stay push-only, as they were before the push existed.
    """
    app = plane_app("all")
    project_id, _lead = _project_with_lead_session(db_uri, app.state.factory)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        ticket = await _ticket(client, project_id)
        heard: list[TicketActivityChange] = []
        stop = app.state.factory.on_ticket_events(heard.append)
        try:
            await _remove_ticket_stage(client, project_id, ticket)
        finally:
            stop()
    # Background tasks finish before the response returns.
    events = app.state.factory.tickets.list_events(project_id, ticket["id"]).items
    [moved] = [event for event in events if event.kind == "updated"]
    assert moved.payload["reason"] == "stage_removed"
    assert moved.workspace_id is not None
    assert moved.notification_state != NOTIFICATION_PENDING
    assert heard == []


async def test_a_stage_edit_records_no_ticket_automation(plane_app, db_uri: str) -> None:
    """With event triggers on and a ``ticket.updated`` automation, a stage edit's push still
    plans its move and records no automation occurrence. Here the ticket listener records
    occurrences; a push-only move doesn't reach it."""
    from omnigent.server.scheduled.session_triggers import EVENT_TRIGGER_RULE, invalidate_tasks
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    tasks.configure_dispatch(True)
    tasks.create(
        uuid.uuid4().hex,
        "watcher",
        "Review updated tickets.",
        EVENT_TRIGGER_RULE,
        ALICE,
        uuid.uuid4().hex,
        "UTC",
        host_id=uuid.uuid4().hex,
        session_mode="new",
        session_id=None,
        trigger_config={"provider": "omnigent", "events": ["ticket.updated"]},
    )
    invalidate_tasks()
    app = plane_app(
        "all",
        "factory,automations,automations_v2,session_triggers",
        scheduled_task_store=tasks,
    )
    delivery = _SessionPlane()
    app.state.turn_delivery = delivery
    project_id, _ = _project_with_lead_session(db_uri, app.state.factory)
    recorded: list[Any] = []
    original = tasks.record_event_runs

    def spy(task, **kwargs):
        recorded.append(kwargs["events"])
        return original(task, **kwargs)

    tasks.record_event_runs = spy
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            ticket = await _ticket(client, project_id)
            await _remove_ticket_stage(client, project_id, ticket)
    events = app.state.factory.tickets.list_events(project_id, ticket["id"]).items
    [moved] = [event for event in events if event.kind == "updated"]
    # The push planned it: delivered, or waiting for its digest window.
    assert moved.notification_state != NOTIFICATION_PENDING
    assert recorded == []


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
