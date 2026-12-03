"""Ticket activity on the existing socket, with real access and cross-replica reads."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import omnigent.server.routes.sessions as session_routes
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.ticket_store import EventActor, SqlAlchemyProjectTicketStore, TicketChange
from omnigent.server.auth import LEVEL_READ
from tests._helpers.statements import recorded_statements
from tests.server.routes.test_session_updates_ws import fast_rescan as fast_rescan
from tests.server.test_factory_access import AS_ALICE, AS_BOB, _app, _shares
from tests.server.test_project_access_provider import ALICE


def _next_ticket(socket: Any) -> dict[str, Any]:
    for _ in range(30):
        frame = socket.receive_json()
        if frame["type"].startswith("ticket_"):
            return frame
    pytest.fail("No ticket frame within 30 frames")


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


@pytest.mark.usefixtures("fast_rescan")
@pytest.mark.parametrize("remote", [False, True])
def test_ticket_writes_reach_shared_viewers_and_reconnect(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, remote: bool
) -> None:
    app, client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    if not remote:
        # The writer wake must deliver even with no useful rescan interval.
        monkeypatch.setattr(session_routes, "_SESSION_UPDATES_RESCAN_INTERVAL_S", 60)
    watch = {
        "type": "watch",
        "session_ids": [],
        "tickets": [{"project_id": project, "ticket_id": ticket}],
    }
    actor = EventActor(user_id=ALICE)
    with client.websocket_connect("/v1/sessions/updates", headers=AS_BOB) as socket:
        socket.send_json(watch)
        assert socket.receive_json() == {"type": "snapshot", "items": []}
        initial = _next_ticket(socket)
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
        changed = _next_ticket(socket)
        assert changed == {**initial, "position": initial["position"] + 1}
    with client.websocket_connect("/v1/sessions/updates", headers=AS_BOB) as socket:
        socket.send_json(watch)
        assert _next_ticket(socket) == changed
    assert app.state.factory._ticket_listeners == []


@pytest.mark.usefixtures("fast_rescan")
@pytest.mark.parametrize("revoke", ["grant", "opt_in", "flag", "delete"])
def test_idle_watch_revokes_without_leaking_positions(
    board: Any, db_uri: str, revoke: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    watch = {
        "type": "watch",
        "session_ids": [],
        "tickets": [{"project_id": project, "ticket_id": ticket}],
    }
    with client.websocket_connect("/v1/sessions/updates", headers=AS_BOB) as socket:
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
        else:
            app.state.factory.tickets.delete_ticket(project, ticket)
        assert _next_ticket(socket) == {
            "type": "ticket_removed",
            "project_id": project,
            "ticket_id": ticket,
        }
        for _ in range(3):
            assert socket.receive_json()["type"] == "heartbeat"


@pytest.mark.usefixtures("fast_rescan")
def test_off_and_no_ticket_watch_do_not_read_factory(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    for enabled, watching in [(False, True), (True, False)]:
        app, _provider = _app(db_uri, tmp_path, "factory" if enabled else "")
        client = TestClient(app)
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


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [None, 7])
async def test_unsent_notifications_remain_retryable(
    board: Any, monkeypatch: pytest.MonkeyPatch, position: int | None
) -> None:
    from omnigent.factory.ticket_updates import SocketTickets

    app, _client, project, ticket = board
    watcher = SocketTickets(app.state.factory, ALICE)
    other = uuid.uuid4().hex
    other_project = uuid.uuid4().hex
    watcher.watch(
        {
            "tickets": [
                {"project_id": project, "ticket_id": ticket},
                {"project_id": other_project, "ticket_id": other},
            ]
        }
    )
    failed = False

    def read(read_project: str, keys: list[str]) -> dict[str, int]:
        nonlocal failed
        if read_project == other_project and not failed:
            failed = True
            raise RuntimeError("Temporary read failure")
        return {} if position is None else dict.fromkeys(keys, position)

    monkeypatch.setattr(watcher, "_read_positions", read)
    try:
        frames = watcher.frames()
        first = await anext(frames)
        await frames.aclose()  # A send failure never resumes the generator.
        frames = watcher.frames()
        assert await anext(frames) == first
        with pytest.raises(StopAsyncIteration):
            await anext(frames)  # First frame delivered, second project read failed.
        retried = [frame async for frame in watcher.frames()]
        assert [frame["ticket_id"] for frame in retried] == [other]
    finally:
        watcher.close()


@pytest.mark.asyncio
async def test_ticket_watch_caps_and_deduplicates_untrusted_inputs(board: Any) -> None:
    from omnigent.factory.ticket_updates import MAX_WATCHED_TICKETS, SocketTickets

    app, _client, project, ticket = board
    watcher = SocketTickets(app.state.factory, ALICE)
    try:
        watcher.watch(
            {
                "tickets": [None, {}, {"project_id": [], "ticket_id": 3}]
                + [
                    {"project_id": project, "ticket_id": key}
                    for key in (
                        [ticket] * 3 + [uuid.uuid4().hex for _ in range(MAX_WATCHED_TICKETS + 2)]
                    )
                ]
            }
        )
        frames = [frame async for frame in watcher.frames()]
        assert len(frames) == MAX_WATCHED_TICKETS
        assert len({frame["ticket_id"] for frame in frames}) == MAX_WATCHED_TICKETS
        assert frames[0]["type"] == "ticket_activity"
        watcher.watch({"tickets": []})
        assert [frame async for frame in watcher.frames()] == []
    finally:
        watcher.close()


def test_cursor_catch_up_reads_only_new_events(board: Any) -> None:
    _app, client, project, ticket = board
    url = f"/v1/projects/{project}/tickets/{ticket}"
    initial = client.get(f"{url}/events", headers=AS_ALICE).json()["data"]
    for text in ("One", "Two", "Three"):
        assert (
            client.post(f"{url}/comments", json={"text": text}, headers=AS_ALICE).status_code
            == 200
        )
    params = {"since_position": initial[-1]["position"], "limit": 2}
    response = client.get(f"{url}/events", params=params, headers=AS_ALICE)
    assert response.status_code == 200
    page = response.json()
    assert [event["payload"]["text"] for event in page["data"]] == ["One", "Two"]
    params["after"] = page["next_cursor"]
    final = client.get(f"{url}/events", params=params, headers=AS_ALICE).json()
    assert [event["payload"]["text"] for event in final["data"]] == ["Three"]
    assert final["next_cursor"] is None
    assert client.get(f"{url}/events?since_position=-1", headers=AS_ALICE).status_code == 422


@pytest.mark.usefixtures("fast_rescan")
def test_watch_after_rollout_and_session_only_watch_preserves_tickets(
    board: Any,
    monkeypatch: pytest.MonkeyPatch,
    db_uri: str,
) -> None:
    monkeypatch.setattr(session_routes, "_SESSION_UPDATES_RESCAN_INTERVAL_S", 60)
    app, client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    monkeypatch.setattr(app.state.factory, "_may_be_enabled", lambda: False)
    # Shared viewers need no personal rollout flag.
    monkeypatch.setattr(app.state.factory, "_enabled_for", lambda user: user == ALICE)
    with client.websocket_connect("/v1/sessions/updates", headers=AS_BOB) as socket:
        socket.send_json({"type": "watch", "session_ids": []})
        assert socket.receive_json() == {"type": "snapshot", "items": []}
        assert app.state.factory._ticket_listeners == []
        monkeypatch.setattr(app.state.factory, "_may_be_enabled", lambda: True)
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
        assert (
            client.post(
                f"/v1/projects/{project}/tickets/{ticket}/comments",
                json={"text": "Still watching"},
                headers=AS_ALICE,
            ).status_code
            == 200
        )
        assert _next_ticket(socket)["position"] == initial["position"] + 1
