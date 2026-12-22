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
from omnigent.planes.handlers import SharedTokenAuth, create_session_plane_app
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
    """The session plane's internal app, the one listeners.py serves on the internal socket."""
    plane = create_session_plane_app(receiver, auth=SharedTokenAuth(PLANE_TOKEN))
    return TestClient(
        plane, base_url="http://session-plane", headers={PLANE_TOKEN_HEADER: PLANE_TOKEN}
    )


def _mock_peer(status: list[int]) -> tuple[HttpTicketActivity, list[str]]:
    """A peer answering *status[0]* to each hint, and the paths it was sent to."""
    paths: list[str] = []

    def route(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(status[0])

    client = httpx.Client(base_url="http://session-plane", transport=httpx.MockTransport(route))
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
def test_with_the_gate_off_nothing_is_queued_and_no_thread_starts(
    board: Any, db_uri: str, tmp_path: Path
) -> None:
    _receiver, _client, project, ticket = board
    writer, _provider = _app(db_uri, tmp_path / "writer", "factory")
    writer_client = TestClient(writer)
    peer, paths = _mock_peer([200])
    forwarder = TicketActivityForwarder(peer, enabled=False)
    remove = writer.state.factory.forward_ticket_activity(forwarder)
    try:
        assert _comment(writer_client, project, ticket, "Gate off").status_code == 200
        assert paths == [] and not forwarder.running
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
def test_a_peer_error_pauses_sends_and_each_write_still_commits(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("omnigent.factory.ticket_activity_forward.FLUSH_SECONDS", 0.01)
    _receiver, client, project, ticket = board
    store = SqlAlchemyProjectTicketStore(db_uri)
    status, now = [404], [0.0]
    peer, paths = _mock_peer(status)
    forwarder = TicketActivityForwarder(peer, enabled=True, clock=lambda: now[0])
    _receiver.state.factory.forward_ticket_activity(forwarder)

    def position() -> int:
        found = store.get_ticket(project, ticket)
        assert found is not None
        return found.next_event_position

    def write(text: str, at: float, answer: int) -> None:
        """A real comment write at *at* seconds, which the peer answers with *answer*."""
        now[0], status[0] = at, answer
        before = position()
        assert _comment(client, project, ticket, text).status_code == 200
        poll_until(lambda: not forwarder.running)
        assert position() == before + 1  # The write commits whatever the peer answers.

    write("Peer has no route", 0.0, 404)  # Sent; sends pause for 300 seconds.
    assert len(paths) == 1
    write("While paused", 299.0, 200)  # Not sent.
    assert len(paths) == 1
    write("Peer refuses", 301.0, 409)  # Sent; sends pause for 30 seconds.
    assert len(paths) == 2
    write("Still paused", 330.0, 200)
    assert len(paths) == 2
    write("Peer errors", 332.0, 500)  # Sent; the backoff doubles to 60 seconds.
    assert len(paths) == 3
    write("Still paused", 391.0, 200)
    assert len(paths) == 3
    write("Recovered", 393.0, 200)  # Sent; a success resets the backoff.
    assert len(paths) == 4


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_remotely_received_hint_is_not_forwarded_again(board: Any) -> None:
    receiver, _client, project, ticket = board
    peer, paths = _mock_peer([200])
    forwarder = TicketActivityForwarder(peer, enabled=True)
    receiver.state.factory.forward_ticket_activity(forwarder)
    receiver.state.factory.ticket_activity_received(current_workspace_id(), project, [ticket])
    assert paths == [] and not forwarder.running


@pytest.mark.usefixtures("factory_fast_rescan")
def test_the_receiver_refuses_an_unknown_project(board: Any) -> None:
    receiver, _client, _project, ticket = board
    unknown = _plane_client(receiver).post(
        "/internal/v1/projects/no-such-project/ticket-activity",
        json={"workspace_id": current_workspace_id(), "ticket_ids": [ticket]},
    )
    assert unknown.status_code == 409
