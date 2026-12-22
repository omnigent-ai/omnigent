"""Ticket activity hints forwarded to another server's board socket, with its rescan off."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from omnigent.db.db_models import current_workspace_id
from omnigent.factory.ticket_activity_forward import TicketActivityForwarder
from omnigent.factory.ticket_store import SqlAlchemyProjectTicketStore
from omnigent.planes.api import PLANE_TOKEN_HEADER
from omnigent.planes.handlers import SharedTokenAuth, create_project_plane_app
from omnigent.planes.http_client import HttpTicketActivity
from omnigent.server.auth import LEVEL_READ
from tests._helpers.polling import poll_until
from tests.server.routes.test_factory_ticket_updates_ws import _next_ticket, _watching
from tests.server.routes.test_factory_ticket_updates_ws import board as board
from tests.server.routes.test_factory_ticket_updates_ws import (
    factory_fast_rescan as factory_fast_rescan,
)
from tests.server.routes.test_session_updates_ws import fast_rescan as fast_rescan
from tests.server.test_factory_access import AS_ALICE, _app, _shares

PLANE_TOKEN = "test-plane-token"


def _comment(client: TestClient, project: str, ticket: str, text: str) -> httpx.Response:
    return client.post(
        f"/v1/projects/{project}/tickets/{ticket}/comments", json={"text": text}, headers=AS_ALICE
    )


def _plane_client(receiver: FastAPI) -> TestClient:
    """The receiver's internal plane app, reached as a real peer would reach it."""
    plane = create_project_plane_app(receiver, auth=SharedTokenAuth(PLANE_TOKEN))
    return TestClient(
        plane, base_url="http://project-plane", headers={PLANE_TOKEN_HEADER: PLANE_TOKEN}
    )


def _mock_peer(status: list[int]) -> tuple[HttpTicketActivity, list[str]]:
    """A peer answering *status[0]* to each hint, and the paths it was sent to."""
    paths: list[str] = []

    def route(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(status[0])

    client = httpx.Client(base_url="http://project-plane", transport=httpx.MockTransport(route))
    return HttpTicketActivity(client), paths


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_write_on_one_server_reaches_another_servers_socket_without_a_rescan(
    board: Any, db_uri: str, tmp_path: Path
) -> None:
    # The receiving server's rescan is off, so only the forwarded hint can deliver the write.
    receiver, client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    receiver.state.factory_updates_rescan_seconds = lambda: -1
    writer, _provider = _app(
        db_uri,
        tmp_path / "writer",
        "factory,factory_ticket_activity_forward",
        ticket_activity_peer=HttpTicketActivity(_plane_client(receiver)),
    )
    socket, initial = _watching(client, project, ticket)
    try:
        with TestClient(writer) as writer_client:
            response = _comment(writer_client, project, ticket, "Written on the other server")
            assert response.status_code == 200, response.text
            changed = _next_ticket(socket, deadline=time.monotonic() + 5)
    finally:
        socket.__exit__(None, None, None)
    assert changed == {**initial, "position": initial["position"] + 1}


@pytest.mark.usefixtures("factory_fast_rescan")
def test_the_forwarder_sends_only_while_its_gate_is_on(
    board: Any, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("omnigent.factory.ticket_activity_forward.FLUSH_SECONDS", 0.01)
    _receiver, _client, project, ticket = board
    writer, _provider = _app(db_uri, tmp_path / "writer", "factory")
    writer_client = TestClient(writer)
    gate_on = [False]
    peer, paths = _mock_peer([200])
    forwarder = TicketActivityForwarder(peer, enabled=lambda: gate_on[0])
    remove = writer.state.factory.forward_ticket_activity(forwarder)
    try:
        assert _comment(writer_client, project, ticket, "Gate off").status_code == 200
        assert paths == [] and not forwarder.running  # Off: nothing queued, no thread.
        gate_on[0] = True
        assert _comment(writer_client, project, ticket, "Gate on").status_code == 200
        poll_until(lambda: len(paths) == 1)  # Positive control: the same setup sends once on.
        poll_until(lambda: not forwarder.running)
        gate_on[0] = False
        assert _comment(writer_client, project, ticket, "Gate off again").status_code == 200
        assert len(paths) == 1 and not forwarder.running  # Toggled off: nothing queued.
    finally:
        remove()
        writer_client.close()
        writer.state.factory.close()


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_failed_thread_start_is_retried_by_the_next_hint(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    receiver, _client, project, ticket = board
    peer, paths = _mock_peer([200])
    receiver.state.factory.forward_ticket_activity(TicketActivityForwarder(peer, enabled=True))

    def cannot_start(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", cannot_start)
    receiver.state.factory.ticket_activity_hinted(project, (ticket,))  # Must not raise.
    monkeypatch.undo()
    receiver.state.factory.ticket_activity_hinted(project, (ticket,))
    poll_until(lambda: len(paths) == 1)


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_peer_error_pauses_sends_and_recovers_after_the_pause(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("omnigent.factory.ticket_activity_forward.FLUSH_SECONDS", 0.01)
    receiver, _client, project, ticket = board
    status, now = [404], [0.0]
    peer, paths = _mock_peer(status)
    forwarder = TicketActivityForwarder(peer, enabled=True, clock=lambda: now[0])
    receiver.state.factory.forward_ticket_activity(forwarder)

    def hint_and_settle() -> None:
        receiver.state.factory.ticket_activity_hinted(project, (ticket,))
        poll_until(lambda: not forwarder.running)

    def hint_while_paused() -> None:
        receiver.state.factory.ticket_activity_hinted(project, (ticket,))
        assert not forwarder.running  # Dropped without a send or a thread.

    hint_and_settle()
    assert len(paths) == 1  # 404: no route, so sends pause for 300 seconds.
    now[0] = 299.0
    hint_while_paused()
    assert len(paths) == 1
    now[0], status[0] = 301.0, 409
    hint_and_settle()
    assert len(paths) == 2  # 409 pauses for the first 30 second backoff step.
    now[0], status[0] = 330.0, 200
    hint_while_paused()
    assert len(paths) == 2
    now[0] = 332.0
    hint_and_settle()
    assert len(paths) == 3


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_remotely_received_hint_is_not_forwarded_again(board: Any) -> None:
    receiver, _client, project, ticket = board
    peer, paths = _mock_peer([200])
    forwarder = TicketActivityForwarder(peer, enabled=True)
    receiver.state.factory.forward_ticket_activity(forwarder)
    receiver.state.factory.ticket_activity_received(current_workspace_id(), project, [ticket])
    assert paths == [] and not forwarder.running


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_sender_error_leaves_the_write_committed(board: Any, db_uri: str) -> None:
    receiver, client, project, ticket = board
    store = SqlAlchemyProjectTicketStore(db_uri)

    def position() -> int:
        found = store.get_ticket(project, ticket)
        assert found is not None
        return found.next_event_position

    before = position()
    peer, paths = _mock_peer([500])
    receiver.state.factory.forward_ticket_activity(TicketActivityForwarder(peer, enabled=True))
    assert _comment(client, project, ticket, "Peer is down").status_code == 200
    poll_until(lambda: len(paths) == 1)
    assert position() == before + 1


@pytest.mark.usefixtures("factory_fast_rescan")
def test_the_receiver_refuses_an_unknown_project(board: Any) -> None:
    receiver, _client, _project, ticket = board
    unknown = _plane_client(receiver).post(
        "/internal/v1/projects/no-such-project/ticket-activity",
        json={"workspace_id": current_workspace_id(), "ticket_ids": [ticket]},
    )
    assert unknown.status_code == 409
