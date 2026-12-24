"""Ticket activity hints forwarded to another server's board socket, with its rescan off."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from starlette.testclient import TestClient

from omnigent.db.db_models import current_workspace_id
from omnigent.factory.runtime import TicketActivityHint
from omnigent.factory.ticket_activity_forward import TicketActivityForwarder
from omnigent.factory.ticket_store import SqlAlchemyProjectTicketStore
from omnigent.factory.ticket_updates import SocketTickets
from omnigent.planes.api import PLANE_TOKEN_HEADER, TicketActivityRequest
from omnigent.planes.handlers import SharedTokenAuth, create_session_plane_app
from omnigent.planes.http_client import HttpTicketActivity
from omnigent.planes.listeners import serve, wire_ticket_activity_peer
from omnigent.planes.supervisor import ChildTransport
from omnigent.runner._zygote import ZYGOTE_HARNESS_FD_ENV_VAR
from omnigent.server import shutdown_state
from omnigent.server.auth import LEVEL_READ
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from tests._helpers.polling import poll_until
from tests.server.routes.test_factory_ticket_updates_ws import _next_ticket
from tests.server.routes.test_factory_ticket_updates_ws import board as board
from tests.server.routes.test_factory_ticket_updates_ws import (
    factory_fast_rescan as factory_fast_rescan,
)
from tests.server.routes.test_session_updates_ws import _recv_until
from tests.server.routes.test_session_updates_ws import fast_rescan as fast_rescan
from tests.server.test_factory_access import AS_ALICE, AS_BOB, _app, _shares

PLANE_TOKEN = "test-plane-token"


@pytest.fixture(autouse=True)
def _no_inherited_zygote_fd(monkeypatch: pytest.MonkeyPatch) -> None:
    # An inherited fd number would wrap an unrelated socket and block an event loop.
    monkeypatch.delenv(ZYGOTE_HARNESS_FD_ENV_VAR, raising=False)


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


def _assert_stage_free_full_refresh(
    socket: Any,
    forwarded: list[dict[str, Any]],
    project: str,
    ticket: str,
    *,
    forwarded_before: int,
) -> None:
    """Wait for one forwarded batch and its full-refresh frame; the ticket carries no stage."""
    deadline = time.monotonic() + 5
    while len(forwarded) <= forwarded_before and time.monotonic() < deadline:
        time.sleep(0.05)
    assert len(forwarded) > forwarded_before
    assert _recv_until(socket, {"board_ticket_changed"}, deadline=deadline) == {
        "type": "board_ticket_changed",
        "project_id": project,
        "ticket_ids": None,
    }
    assert forwarded[-1]["ticket_ids"] == [ticket]
    assert ticket not in (forwarded[-1].get("ticket_stages") or {})


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_write_on_one_server_reaches_another_servers_socket_without_a_rescan(
    board: Any, db_uri: str, tmp_path: Path
) -> None:
    # The receiving server's rescan is off, so only the forwarded hint can deliver the write.
    receiver, client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    receiver.state.factory_updates_rescan_seconds = lambda: -1
    receiver.state.feature_flags = resolve_feature_flags(
        {FEATURES_ENV_VAR: "factory,factory_board_push"}
    )
    plane = _plane_client(receiver)
    forwarded: list[dict[str, Any]] = []
    plane.event_hooks["request"].append(
        lambda request: forwarded.append(json.loads(request.content))
    )
    writer, _provider = _app(
        db_uri,
        tmp_path / "writer",
        "factory,factory_ticket_activity_forward",
        ticket_activity_peer=HttpTicketActivity(plane),
    )
    socket = client.websocket_connect(
        f"/v1/projects/{project}/factory/updates", headers=AS_BOB
    ).__enter__()
    try:
        socket.send_json(
            {
                "type": "watch",
                "board": True,
                "tickets": [{"project_id": project, "ticket_id": ticket}],
            }
        )
        ack = _recv_until(socket, {"board_subscribed"}, deadline=time.monotonic() + 5)
        assert ack == {"type": "board_subscribed", "project_id": project, "active": True}
        initial = _next_ticket(socket, deadline=time.monotonic() + 5)
        with TestClient(writer) as writer_client:
            response = _comment(writer_client, project, ticket, "Written on the other server")
            assert response.status_code == 200, response.text
            changed = _next_ticket(socket, deadline=time.monotonic() + 5)
            board_frame = _recv_until(
                socket, {"board_ticket_changed"}, deadline=time.monotonic() + 5
            )
            assert board_frame == {
                "type": "board_ticket_changed",
                "project_id": project,
                "tickets": [{"id": ticket, "stage_id": "open"}],
            }
            # Batch A: two different stages in one batch must forward no stage for the ticket.
            for stage in ("done", "review", "done"):
                writer.state.factory.ticket_activity_hinted(
                    project, (ticket,), ticket_stages={ticket: stage}
                )
            _assert_stage_free_full_refresh(socket, forwarded, project, ticket, forwarded_before=1)
            # Batch B: a stage-less hint, then a staged one, must not restore a stage.
            writer.state.factory.ticket_activity_hinted(project, (ticket,))
            for stage in ("done", "done"):
                writer.state.factory.ticket_activity_hinted(
                    project, (ticket,), ticket_stages={ticket: stage}
                )
            _assert_stage_free_full_refresh(socket, forwarded, project, ticket, forwarded_before=2)
    finally:
        socket.__exit__(None, None, None)
    assert changed == {**initial, "position": initial["position"] + 1}


@pytest.mark.usefixtures("factory_fast_rescan")
def test_turning_the_gate_off_stops_the_next_hint(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("omnigent.factory.ticket_activity_forward.FLUSH_SECONDS", 0.01)
    receiver, _client, project, ticket = board
    gate = [True]
    peer, paths = _mock_peer([200])
    forwarder = TicketActivityForwarder(peer, enabled=lambda: gate[0])
    receiver.state.factory.forward_ticket_activity(forwarder)
    receiver.state.factory.ticket_activity_hinted(project, (ticket,))
    poll_until(lambda: len(paths) == 1)
    started: list[threading.Thread] = []
    real_start = threading.Thread.start
    monkeypatch.setattr(
        threading.Thread, "start", lambda self: (started.append(self), real_start(self))
    )
    gate[0] = False
    receiver.state.factory.ticket_activity_hinted(project, (ticket,))
    # A send thread starts inside offer, so this holds without waiting on the drain's timing.
    assert started == [] and len(paths) == 1


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_peer_error_pauses_sends_and_each_write_still_commits(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("omnigent.factory.ticket_activity_forward.FLUSH_SECONDS", 0.01)
    receiver, client, project, ticket = board
    store = SqlAlchemyProjectTicketStore(db_uri)
    status, now = [404], [0.0]
    peer, paths = _mock_peer(status)
    forwarder = TicketActivityForwarder(peer, enabled=True, clock=lambda: now[0])
    receiver.state.factory.forward_ticket_activity(forwarder)

    def position() -> int:
        found = store.get_ticket(project, ticket)
        assert found is not None
        return found.next_event_position

    def write(text: str, at: float, answer: int, sent_count: int) -> None:
        """A real comment write at *at* seconds; the peer answers *answer* and has *sent_count*."""
        now[0], status[0] = at, answer
        before = position()
        assert _comment(client, project, ticket, text).status_code == 200
        poll_until(lambda: not forwarder.running)
        assert position() == before + 1  # The write commits whatever the peer answers.
        assert len(paths) == sent_count

    write("Peer has no route", 0.0, 404, 1)  # Sends pause for 300 seconds.
    write("While paused", 299.0, 200, 1)  # Still inside the 404 pause, so not sent.
    write("Project is gone", 301.0, 409, 2)  # Only this project's hints are dropped.
    now[0], status[0] = 301.0, 200
    receiver.state.factory.ticket_activity_hinted("other-project", (ticket,))
    poll_until(lambda: not forwarder.running)
    assert paths[1:] == [
        f"/internal/v1/projects/{project}/ticket-activity",
        "/internal/v1/projects/other-project/ticket-activity",
    ]
    write("Peer errors", 302.0, 500, 4)  # The first failure pauses for 30 seconds.
    write("Peer errors again", 333.0, 500, 5)  # The second doubles the pause to 60 seconds.
    write("Still paused", 391.0, 200, 5)
    write("Recovered", 394.0, 200, 6)  # A success resets the backoff.
    unknown = _plane_client(receiver).post(
        "/internal/v1/projects/no-such-project/ticket-activity",
        json={"workspace_id": current_workspace_id(), "ticket_ids": [ticket]},
    )
    assert unknown.status_code == 409, "ticket-activity route: unknown project must answer 409"


@pytest.mark.usefixtures("factory_fast_rescan")
def test_the_project_plane_forwards_its_writes_and_stops_at_shutdown(
    board: Any, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("omnigent.factory.ticket_activity_forward.FLUSH_SECONDS", 0.01)
    receiver, _client, project, ticket = board
    real_peer = HttpTicketActivity(_plane_client(receiver))
    sent: list[str] = []
    recording_peer = SimpleNamespace(
        send=lambda project_id, request: (
            real_peer.send(project_id, request),
            sent.append(project_id),
        )
    )
    closes: list[int] = []
    original_close = TicketActivityForwarder.close
    monkeypatch.setattr(
        TicketActivityForwarder,
        "close",
        lambda self: (closes.append(1), original_close(self)),
    )
    project_plane, _provider = _app(
        db_uri,
        tmp_path / "project",
        "factory,factory_ticket_activity_forward",
        plane="project",
        ticket_activity_peer=recording_peer,
    )
    listeners = project_plane.state.factory._activity_listeners
    listeners_before = len(listeners)
    with TestClient(project_plane) as project_client:
        assert _comment(project_client, project, ticket, "Project plane").status_code == 200
        poll_until(lambda: sent == [project], timeout_s=5)
        assert len(listeners) == listeners_before + 1
    # Shutdown removes the forwarder's listener and closes it.
    assert len(listeners) == listeners_before
    assert closes == [1]


def test_the_project_plane_wires_a_ticket_activity_peer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = ChildTransport(
        token=PLANE_TOKEN,
        internal_socket=str(tmp_path / "internal.sock"),
        project_socket=str(tmp_path / "project.sock"),
        parent_fd=0,
        public_fd=None,
    )
    built: list[str] = []
    paths: list[str] = []

    def route(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200)

    def mock_transport(uds: str) -> httpx.MockTransport:
        built.append(uds)
        return httpx.MockTransport(route)

    monkeypatch.setattr("httpx.HTTPTransport", mock_transport)
    app = FastAPI()
    peer = wire_ticket_activity_peer(app, transport)
    assert built == []  # the client is built by the first send, not at wiring
    peer.send("project-a", TicketActivityRequest(workspace_id=1, ticket_ids=None))
    assert built == [transport.internal_socket]
    assert paths == ["/internal/v1/projects/project-a/ticket-activity"]
    wire_ticket_activity_peer(FastAPI(), transport).close()
    assert built == [transport.internal_socket]  # closing with nothing built builds nothing


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_remotely_received_hint_is_not_forwarded_again(board: Any) -> None:
    receiver, _client, project, ticket = board
    peer, paths = _mock_peer([200])
    forwarder = TicketActivityForwarder(peer, enabled=True)
    receiver.state.factory.forward_ticket_activity(forwarder)
    receiver.state.factory.ticket_activity_received(current_workspace_id(), project, [ticket])
    assert paths == [] and not forwarder.running


async def test_cancelling_the_project_plane_closes_its_peer_off_the_loop(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The in-process server's shutdown mark must not leak into later tests.
    monkeypatch.setattr(shutdown_state, "_marked_at", None)
    loop_thread = threading.current_thread()
    closed_on: list[threading.Thread] = []

    class RecordingTransport(httpx.MockTransport):
        def __init__(self, uds: str) -> None:
            super().__init__(lambda request: httpx.Response(200))

        def close(self) -> None:
            closed_on.append(threading.current_thread())

    monkeypatch.setattr("httpx.HTTPTransport", RecordingTransport)
    app, _provider = _app(
        db_uri, tmp_path / "project", "factory,factory_ticket_activity_forward", plane="project"
    )
    transport = ChildTransport(
        token=PLANE_TOKEN,
        internal_socket=str(tmp_path / "internal.sock"),
        project_socket=str(tmp_path / "project.sock"),
        parent_fd=0,
        public_fd=None,
    )
    serving = asyncio.create_task(
        serve(
            app, uvicorn.Config(app, lifespan="off", log_config=None), "project", None, transport
        )
    )
    while getattr(app.state, "ticket_activity_peer", None) is None:
        await asyncio.sleep(0.01)
    # A send builds the client, so there is a transport to close.
    await asyncio.to_thread(
        app.state.ticket_activity_peer.send,
        "project-a",
        TicketActivityRequest(workspace_id=current_workspace_id(), ticket_ids=None),
    )
    serving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await serving
    assert len(closed_on) == 1 and closed_on[0] is not loop_thread


async def test_a_hint_for_one_project_wakes_no_socket_watching_another(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    receiver, client, project, ticket = board
    runtime = receiver.state.factory
    other_project = client.post(
        "/v1/projects", json={"name": "Other board"}, headers=AS_ALICE
    ).json()["id"]
    woken: list[SocketTickets] = []
    real_changed = SocketTickets._changed

    def recording_changed(self: SocketTickets, hint: TicketActivityHint) -> None:
        woken.append(self)
        real_changed(self, hint)

    monkeypatch.setattr(SocketTickets, "_changed", recording_changed)
    watching_project = SocketTickets(runtime, None)
    watching_other = SocketTickets(runtime, None)
    try:
        watching_project.watch({"tickets": [{"project_id": project, "ticket_id": ticket}]})
        watching_other.watch({"tickets": [{"project_id": other_project, "ticket_id": ticket}]})
        runtime.ticket_activity_received(current_workspace_id(), project, [ticket])
        await asyncio.sleep(0)  # the hint's callbacks were queued on this loop
        assert woken == [watching_project]
    finally:
        watching_project.close()
        watching_other.close()


def test_stopping_during_a_batch_sends_no_later_project(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("omnigent.factory.ticket_activity_forward.FLUSH_SECONDS", 0.2)
    sent: list[str] = []
    running_after_close: list[bool] = []

    class StoppingPeer:
        def send(self, project_id: str, request: TicketActivityRequest) -> None:
            sent.append(project_id)
            if project_id == "project-a":
                # Stop during A's send: B was dequeued in the same batch and must not go.
                forwarder.close()
                running_after_close.append(forwarder.running)

    forwarder = TicketActivityForwarder(StoppingPeer(), enabled=True)
    forwarder.offer(TicketActivityHint(workspace_id=1, project_id="project-a", ticket_ids=None))
    forwarder.offer(TicketActivityHint(workspace_id=1, project_id="project-b", ticket_ids=None))
    poll_until(lambda: not forwarder.running)
    assert sent == ["project-a"]
    assert running_after_close == [True]  # the thread has not exited yet, so it still runs
