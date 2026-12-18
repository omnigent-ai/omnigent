"""Ticket activity on its own socket, with real access and cross-replica reads."""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import omnigent.factory.ticket_updates as ticket_updates
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.ticket_store import EventActor, SqlAlchemyProjectTicketStore, TicketChange
from omnigent.planes.routes import iter_effective_routes
from omnigent.server.auth import LEVEL_READ
from tests._helpers.statements import recorded_statements
from tests.server.routes.test_session_updates_ws import _recv_until
from tests.server.routes.test_session_updates_ws import fast_rescan as fast_rescan
from tests.server.test_factory_access import AS_ALICE, AS_BOB, _app, _shares
from tests.server.test_project_access_provider import ALICE


@pytest.fixture
def factory_fast_rescan(fast_rescan: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ticket_updates, "RESCAN_INTERVAL_S", 0.05)
    monkeypatch.setattr(ticket_updates, "HEARTBEAT_INTERVAL_S", 0.1)


def _next_ticket(socket: Any, *, deadline: float | None = None) -> dict[str, Any]:
    return _recv_until(
        socket,
        {"ticket_activity", "ticket_removed"},
        max_frames=30,
        deadline=deadline if deadline is not None else time.monotonic() + 15,
    )


@pytest.fixture
def board(runtime_init: None, db_uri: str, tmp_path: Path) -> Any:
    app, _provider = _app(db_uri, tmp_path, "factory")
    client = TestClient(app)
    response = client.post("/v1/projects", json={"name": "Board"}, headers=AS_ALICE)
    assert response.status_code == 200, response.text
    project = response.json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=ALICE, changes={"enabled": True}
    )
    response = client.post(
        f"/v1/projects/{project}/tickets", json={"title": "Slow page"}, headers=AS_ALICE
    )
    assert response.status_code == 200, response.text
    ticket = response.json()["id"]
    yield app, client, project, ticket
    client.close()
    app.state.factory.close()


@pytest.mark.usefixtures("factory_fast_rescan")
@pytest.mark.parametrize("remote", [False, True])
# Real socket isolation and resume guard transport wiring that a local helper review misses.
def test_ticket_writes_reach_shared_viewers_and_reconnect(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, remote: bool
) -> None:
    app, client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    if not remote:
        # The writer wake must deliver even with no useful rescan interval.
        monkeypatch.setattr(ticket_updates, "RESCAN_INTERVAL_S", 60)
    watch = {
        "type": "watch",
        "session_ids": [],
        "tickets": [{"project_id": project, "ticket_id": ticket}],
    }
    actor = EventActor(user_id=ALICE)
    with client.websocket_connect("/v1/factory/updates", headers=AS_BOB) as socket:
        socket.send_json(watch)
        snapshot = _recv_until(socket, {"snapshot"}, deadline=time.monotonic() + 15)
        assert snapshot["items"] == []
        initial = _next_ticket(socket)
        deadline = None if remote else time.monotonic() + 15
        if remote:
            # An independent store writes the shared DB without this runtime's wake.
            SqlAlchemyProjectTicketStore(db_uri).edit_ticket(
                project,
                ticket,
                actor=actor,
                edit=lambda _project, _ticket, _event: TicketChange(
                    comment={"text": "Remote write"}
                ),
            )
        else:
            response = client.post(
                f"/v1/projects/{project}/tickets/{ticket}/comments",
                json={"text": "Local write"},
                headers=AS_ALICE,
            )
            assert response.status_code == 200, response.text
        changed = _next_ticket(socket, deadline=deadline)
        assert changed == {**initial, "position": initial["position"] + 1}
        if remote:
            _shares(db_uri, project, None)
            assert _next_ticket(socket) == {
                "type": "ticket_removed",
                "project_id": project,
                "ticket_id": ticket,
            }
            _shares(db_uri, project, LEVEL_READ)
    with client.websocket_connect("/v1/factory/updates", headers=AS_BOB) as socket:
        socket.send_json(watch)
        assert _next_ticket(socket) == changed
    assert app.state.factory._ticket_listeners == []


@pytest.mark.usefixtures("factory_fast_rescan")
@pytest.mark.parametrize("revoke", ["grant", "opt_in", "flag", "owner_flag", "delete"])
def test_idle_watch_revokes_without_leaking_positions(
    board: Any, db_uri: str, revoke: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Idle socket scans remove revoked tickets without disclosing later activity positions."""
    app, client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    watch = {
        "type": "watch",
        "session_ids": [],
        "tickets": [{"project_id": project, "ticket_id": ticket}],
    }
    with client.websocket_connect("/v1/factory/updates", headers=AS_BOB) as socket:
        socket.send_json(watch)
        assert _next_ticket(socket)["type"] == "ticket_activity"
        if revoke == "grant":
            _shares(db_uri, project, None)
        elif revoke == "opt_in":
            SqlAlchemyFactorySettingsStore(db_uri).update(
                project, actor_user_id=ALICE, changes={"enabled": False}
            )
        elif revoke == "flag":
            monkeypatch.setattr(app.state.factory, "_may_be_enabled", lambda: False)
        elif revoke == "owner_flag":
            assert app.state.factory.may_be_enabled()
            monkeypatch.setattr(app.state.factory, "_enabled_for", lambda _user: False)
        else:
            app.state.factory.tickets.delete_ticket(project, ticket)
        assert _next_ticket(socket) == {
            "type": "ticket_removed",
            "project_id": project,
            "ticket_id": ticket,
        }
        for _ in range(3):
            assert socket.receive_json()["type"] == "heartbeat"


@pytest.mark.usefixtures("factory_fast_rescan")
def test_off_and_no_ticket_watch_do_not_read_factory(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    for enabled, watching in [(False, True), (True, False), (True, True)]:
        app, _provider = _app(db_uri, tmp_path, "factory" if enabled else "")
        client = TestClient(app)
        # A route inventory catches accidental mounting even when a handshake refuses access.
        assert (
            any(route.path == "/v1/factory/updates" for route in iter_effective_routes(app.routes))
            is enabled
        )
        assert client.get("/v1/info").json()["ticket_activity_push"] is enabled
        with recorded_statements(db_uri) as statements:
            with client.websocket_connect("/v1/sessions/updates", headers=AS_ALICE) as socket:
                message: dict[str, Any] = {"type": "watch", "session_ids": []}
                if watching:
                    message["tickets"] = [
                        {"project_id": uuid.uuid4().hex, "ticket_id": uuid.uuid4().hex}
                    ]
                socket.send_json(message)
                assert socket.receive_json() == {"type": "snapshot", "items": []}
                for _ in range(3):
                    assert socket.receive_json() == {"type": "heartbeat"}
        assert not [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
        app.state.factory.close()


@pytest.mark.usefixtures("factory_fast_rescan")
def test_watch_without_tickets_preserves_shared_viewer_subscription(
    board: Any,
    monkeypatch: pytest.MonkeyPatch,
    db_uri: str,
) -> None:
    monkeypatch.setattr(ticket_updates, "RESCAN_INTERVAL_S", 60)
    app, client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    # Shared viewers need no personal rollout flag.
    monkeypatch.setattr(app.state.factory, "_enabled_for", lambda user: user == ALICE)
    with client.websocket_connect("/v1/factory/updates", headers=AS_BOB) as socket:
        socket.send_json({"type": "watch", "session_ids": []})
        assert socket.receive_json() == {"type": "snapshot", "items": []}
        assert client.get("/v1/info", headers=AS_BOB).json()["ticket_activity_push"] is True
        socket.send_json(
            {
                "type": "watch",
                "session_ids": [],
                "tickets": [{"project_id": project, "ticket_id": ticket}],
            }
        )
        initial = _next_ticket(socket)
        socket.send_json({"type": "watch", "session_ids": []})
        assert socket.receive_json() == {"type": "snapshot", "items": []}
        deadline = time.monotonic() + 15
        assert (
            client.post(
                f"/v1/projects/{project}/tickets/{ticket}/comments",
                json={"text": "Still watching"},
                headers=AS_ALICE,
            ).status_code
            == 200
        )
        assert _next_ticket(socket, deadline=deadline)["position"] == initial["position"] + 1


def _remote_comment(db_uri: str, project: str, ticket: str) -> None:
    # An independent store writes the shared DB without this runtime's wake.
    SqlAlchemyProjectTicketStore(db_uri).edit_ticket(
        project,
        ticket,
        actor=EventActor(user_id=ALICE),
        edit=lambda _project, _ticket, _event: TicketChange(comment={"text": "Remote write"}),
    )


@pytest.mark.usefixtures("factory_fast_rescan")
@pytest.mark.parametrize(
    "hook, fast",
    [
        (lambda: 0.05, True),
        (lambda: 60, False),
        (lambda: -1, False),
        (lambda: 0, True),
        (lambda: "0.05", True),
        (lambda: 1 / 0, True),
    ],
    ids=["faster", "slower", "off", "zero", "string", "raises"],
)
def test_deployment_rescan_interval_paces_remote_reads_but_not_heartbeats(
    board: Any, db_uri: str, hook: Any, fast: bool
) -> None:
    # A positive number replaces the 0.05 s test default and a negative one turns the rescan
    # off; heartbeats keep their own 0.1 s cadence either way.
    app, client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    app.state.factory_updates_rescan_seconds = hook
    watch = {
        "type": "watch",
        "session_ids": [],
        "tickets": [{"project_id": project, "ticket_id": ticket}],
    }
    with client.websocket_connect("/v1/factory/updates", headers=AS_BOB) as socket:
        socket.send_json(watch)
        _recv_until(socket, {"snapshot"}, deadline=time.monotonic() + 15)
        initial = _next_ticket(socket)
        _remote_comment(db_uri, project, ticket)
        if fast:
            changed = _next_ticket(socket, deadline=time.monotonic() + 5)
            assert changed == {**initial, "position": initial["position"] + 1}
        else:
            # Heartbeats keep coming while the slow or stopped rescan hasn't seen the write.
            for _ in range(3):
                frame = _recv_until(
                    socket,
                    {"heartbeat", "ticket_activity"},
                    max_frames=30,
                    deadline=time.monotonic() + 5,
                )
                assert frame["type"] == "heartbeat"


@pytest.mark.usefixtures("factory_fast_rescan")
def test_the_rescan_interval_is_reread_at_every_heartbeat(board: Any, db_uri: str) -> None:
    # Each read is due one heartbeat after the previous read started, so a read that takes
    # time must not push the next one past the following heartbeat.
    app, client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    reads: list[float] = []

    def read() -> float:
        reads.append(time.monotonic())
        time.sleep(0.02)
        return 60.0

    app.state.factory_updates_rescan_seconds = read
    watch = {
        "type": "watch",
        "session_ids": [],
        "tickets": [{"project_id": project, "ticket_id": ticket}],
    }
    with client.websocket_connect("/v1/factory/updates", headers=AS_BOB) as socket:
        socket.send_json(watch)
        _recv_until(socket, {"snapshot"}, deadline=time.monotonic() + 15)
        _next_ticket(socket)
        reads.clear()
        heartbeats = 0
        while heartbeats < 8:
            _recv_until(socket, {"heartbeat"}, max_frames=30, deadline=time.monotonic() + 5)
            heartbeats += 1
    # Started at roughly every 0.1 s heartbeat, not every other one.
    assert len(reads) >= heartbeats - 2, (len(reads), heartbeats)
