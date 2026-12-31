"""Ticket activity on its own socket, with real access and cross-replica reads."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import omnigent.factory.ticket_updates as ticket_updates
from omnigent.db.db_models import current_workspace_id
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.ticket_store import EventActor, SqlAlchemyProjectTicketStore, TicketChange
from omnigent.factory.work_rules import work_rules_fingerprint
from omnigent.planes.routes import iter_effective_routes
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.server.feature_flags import FEATURES_ENV_VAR, DeploymentGate, resolve_feature_flags
from tests._helpers.statements import recorded_statements
from tests._helpers.websocket import receive_json_before
from tests.server.helpers import websocket_scope
from tests.server.routes.test_session_updates_ws import _recv_until
from tests.server.routes.test_session_updates_ws import fast_rescan as fast_rescan
from tests.server.test_factory_access import AS_ALICE, AS_BOB, _app, _shares
from tests.server.test_project_access_provider import ALICE, BOB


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
@pytest.mark.parametrize(
    ("remote", "project_socket", "board_traffic"),
    [
        (remote, project_socket, False)
        for remote in (False, True)
        for project_socket in (False, True)
    ]
    + [pytest.param(True, True, True, id="missed_hint_with_board_traffic")],
)
# Real socket isolation and resume guard transport wiring that a local helper review misses.
def test_ticket_writes_reach_shared_viewers_and_reconnect(
    board: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    remote: bool,
    project_socket: bool,
    board_traffic: bool,
) -> None:
    app, client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    if not remote:
        # The writer wake must deliver even with no useful rescan interval.
        monkeypatch.setattr(ticket_updates, "RESCAN_INTERVAL_S", 60)
    if board_traffic:
        app.state.feature_flags = resolve_feature_flags(
            {FEATURES_ENV_VAR: "factory,factory_board_push"}
        )
        monkeypatch.setattr(ticket_updates, "BOARD_COALESCE_S", 0)
    watch = {
        "type": "watch",
        "session_ids": [],
        "tickets": [{"project_id": project, "ticket_id": ticket}],
        **({"board": True} if board_traffic else {}),
    }
    actor = EventActor(user_id=ALICE)
    path = f"/v1/projects/{project}/factory/updates" if project_socket else "/v1/factory/updates"
    with client.websocket_connect(path, headers=AS_BOB) as socket:
        socket.send_json(watch)
        snapshot = _recv_until(socket, {"snapshot"}, deadline=time.monotonic() + 15)
        assert snapshot["items"] == []
        initial = _next_ticket(socket)
        deadline = None if remote else time.monotonic() + 15
        traffic = None
        if board_traffic:
            unrelated = uuid.uuid4().hex

            async def publish_board_traffic() -> None:
                while True:
                    app.state.factory.ticket_activity_hinted(
                        project, [unrelated], ticket_stages={unrelated: "open"}
                    )
                    await asyncio.sleep(0.005)

            traffic = socket.portal.start_task_soon(publish_board_traffic)
        try:
            if board_traffic:
                _recv_until(socket, {"board_ticket_changed"}, deadline=time.monotonic() + 2)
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
            if board_traffic:
                changed = _recv_until(
                    socket,
                    {"ticket_activity", "ticket_removed"},
                    max_frames=1000,
                    deadline=time.monotonic() + 2,
                )
            else:
                changed = _next_ticket(socket, deadline=deadline)
        finally:
            if traffic is not None:
                traffic.cancel()
        assert changed == {**initial, "position": initial["position"] + 1}
        if remote:
            _shares(db_uri, project, None)
            assert _next_ticket(socket) == {
                "type": "ticket_removed",
                "project_id": project,
                "ticket_id": ticket,
            }
            _shares(db_uri, project, LEVEL_READ)
    with client.websocket_connect(path, headers=AS_BOB) as socket:
        socket.send_json(watch)
        assert _next_ticket(socket) == changed
    assert app.state.factory._ticket_listeners == []
    assert app.state.factory._activity_by_project == {}


@pytest.mark.usefixtures("factory_fast_rescan")
@pytest.mark.parametrize(
    ("enabled", "change"),
    [(False, "comment"), *[(True, change) for change in ("comment", "stage", "ask", "new")]],
)
def test_board_only_socket_pushes_changes_when_enabled(
    board: Any, db_uri: str, enabled: bool, change: str
) -> None:
    app, client, project, ticket = board
    app.state.feature_flags = resolve_feature_flags(
        {FEATURES_ENV_VAR: "factory,factory_board_push" if enabled else "factory"}
    )
    _shares(db_uri, project, LEVEL_READ)
    with client.websocket_connect(
        f"/v1/projects/{project}/factory/updates", headers=AS_BOB
    ) as socket:
        with recorded_statements(db_uri) as statements:
            socket.send_json({"type": "watch", "session_ids": [], "tickets": [], "board": True})
            assert receive_json_before(socket, time.monotonic() + 15)["type"] == "snapshot"
            assert receive_json_before(socket, time.monotonic() + 15) == {
                "type": "board_subscribed",
                "project_id": project,
                "active": enabled,
            }
            if not enabled:
                for _ in range(2):
                    assert (
                        receive_json_before(socket, time.monotonic() + 15)["type"] == "heartbeat"
                    )
        if not enabled:
            assert statements == []
        assert bool(app.state.factory._activity_by_project) is enabled
        path = f"/v1/projects/{project}/tickets/{ticket}"
        changed = ticket
        if change == "comment":
            response = client.post(
                path + "/comments", json={"text": "Another user's comment"}, headers=AS_ALICE
            )
        elif change == "stage":
            response = client.patch(path, json={"stage_id": "in_progress"}, headers=AS_ALICE)
        elif change == "ask":
            response = client.patch(
                path,
                json={
                    "add_labels": [{"key": "needs-human", "value": "Choose wording"}],
                    "comment": f"@{BOB} Which wording should we use?",
                },
                headers=AS_ALICE,
            )
        else:
            response = client.post(
                f"/v1/projects/{project}/tickets", json={"title": "New ticket"}, headers=AS_ALICE
            )
            if response.status_code == 200:
                changed = response.json()["id"]
        assert response.status_code == 200, response.text
        if enabled:
            frame = _recv_until(socket, {"board_ticket_changed"}, deadline=time.monotonic() + 15)
            assert frame == {
                "type": "board_ticket_changed",
                "project_id": project,
                "tickets": [
                    {
                        "id": changed,
                        "stage_id": "in_progress" if change == "stage" else "open",
                    }
                ],
            }
        else:
            deadline = time.monotonic() + 0.3
            while time.monotonic() < deadline:
                assert receive_json_before(socket, time.monotonic() + 15)["type"] == "heartbeat"
    assert app.state.factory._activity_by_project == {}


@pytest.mark.usefixtures("factory_fast_rescan")
@pytest.mark.parametrize(
    "kind",
    [
        "union",
        "same_stage",
        "conflicting_stages",
        "overflow",
        "project",
        "legacy",
        "delete",
        "revoke",
        "lost_revoke",
        "disable",
        "owner_flag",
    ],
)
def test_board_push_coalesces_and_stops_on_access_or_flag_changes(
    board: Any, db_uri: str, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project, ticket = board
    app.state.feature_flags = resolve_feature_flags(
        {FEATURES_ENV_VAR: "factory,factory_board_push"}
    )
    _shares(db_uri, project, LEVEL_READ)
    with client.websocket_connect(
        f"/v1/projects/{project}/factory/updates", headers=AS_BOB
    ) as socket:
        socket.send_json({"type": "watch", "session_ids": [], "board": True})
        assert receive_json_before(socket, time.monotonic() + 15)["type"] == "snapshot"
        assert receive_json_before(socket, time.monotonic() + 15) == {
            "type": "board_subscribed",
            "project_id": project,
            "active": True,
        }
        ids = [ticket, *[uuid.uuid4().hex for _ in range(50 if kind == "overflow" else 2)]]
        if kind == "disable":
            app.state.feature_flags = resolve_feature_flags({FEATURES_ENV_VAR: "factory"})
        if kind == "owner_flag":
            monkeypatch.setattr(app.state.factory, "_enabled_for", lambda _owner: False)
        if kind == "lost_revoke":
            # Change the real grant without publishing the revocation hint.
            _shares(db_uri, project, None)
        if kind == "revoke":
            found = app.state.factory.project(project)
            assert found is not None
            app.state.factory.revoke_project(found, BOB, actor=ALICE)

        async def publish() -> None:
            if kind in {"same_stage", "conflicting_stages"}:
                for stage in ("done", "review" if kind == "conflicting_stages" else "done"):
                    app.state.factory.ticket_activity_hinted(
                        project, [ticket], ticket_stages={ticket: stage}
                    )
                return
            if kind != "delete":
                for changed in ids:
                    app.state.factory.ticket_activity_hinted(
                        project, [changed], ticket_stages={changed: "open"}
                    )
            if kind == "project":
                app.state.factory.ticket_activity_hinted(project)
            elif kind == "legacy":
                app.state.factory.ticket_activity_hinted(project, [ticket])
            elif kind == "delete":
                app.state.factory.delete_ticket(project, ticket)

        socket.portal.call(publish)
        if kind in {"revoke", "lost_revoke", "disable", "owner_flag"}:
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                received = receive_json_before(socket, time.monotonic() + 15)
                assert received["type"] == "heartbeat" or received == {
                    "type": "board_subscribed",
                    "project_id": project,
                    "active": False,
                }
            assert app.state.factory._activity_by_project == {}
        else:
            frame = _recv_until(socket, {"board_ticket_changed"}, deadline=time.monotonic() + 15)
            assert frame == {
                "type": "board_ticket_changed",
                "project_id": project,
                **(
                    {"ticket_ids": None}
                    if kind in {"overflow", "project", "legacy", "conflicting_stages"}
                    else {
                        "tickets": [
                            {
                                "id": changed,
                                "stage_id": {"delete": None, "same_stage": "done"}.get(
                                    kind, "open"
                                ),
                            }
                            for changed in sorted(
                                [ticket] if kind in {"same_stage", "delete"} else ids
                            )
                        ]
                    }
                ),
            }
            deadline = time.monotonic() + 0.3
            while time.monotonic() < deadline:
                assert receive_json_before(socket, time.monotonic() + 15)["type"] == "heartbeat"
    assert app.state.factory._activity_by_project == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_registration", [False, True])
async def test_board_listener_lifecycle_stays_off_loop_and_joins_registration(
    board: Any, monkeypatch: pytest.MonkeyPatch, cancel_registration: bool
) -> None:
    app, _client, project, _ticket = board
    runtime = app.state.factory
    entered, release = threading.Event(), threading.Event()
    original = runtime.watch_ticket_activity
    loop_thread = threading.get_ident()

    def held(listener: Any, projects: Any) -> None:
        assert threading.get_ident() != loop_thread
        if projects:
            entered.set()
            assert release.wait(10)
        original(listener, projects)

    monkeypatch.setattr(runtime, "watch_ticket_activity", held)
    watcher = ticket_updates.SocketBoard(runtime, ALICE, project, lambda: True, lambda: None)
    registration = asyncio.create_task(watcher.watch({"board": True}, {}))
    cleanup = None
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        if cancel_registration:
            registration.cancel()
        cleanup = asyncio.create_task(watcher.close())
        await asyncio.sleep(0)
        assert not cleanup.done()
        release.set()
        if cancel_registration:
            with pytest.raises(asyncio.CancelledError):
                await registration
        else:
            assert await registration
        await cleanup
        assert runtime._activity_by_project == {}
    finally:
        release.set()
        await asyncio.gather(registration, return_exceptions=True)
        if cleanup is not None:
            await cleanup
        await watcher.close()


@pytest.mark.asyncio
async def test_handler_cancellation_joins_board_registration_and_removes_listeners(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _client, project, ticket = board
    runtime = app.state.factory
    app.state.feature_flags = resolve_feature_flags(
        {FEATURES_ENV_VAR: "factory,factory_board_push"}
    )
    app.state.factory_updates_rescan_seconds = lambda: -1
    incoming: asyncio.Queue[Any] = asyncio.Queue()
    outgoing: asyncio.Queue[Any] = asyncio.Queue()
    scope = websocket_scope(f"/v1/projects/{project}/factory/updates")
    scope["headers"] = [(key.lower().encode(), value.encode()) for key, value in AS_ALICE.items()]
    incoming.put_nowait({"type": "websocket.connect"})
    handler = asyncio.create_task(app(scope, incoming.get, outgoing.put))
    entered, release = threading.Event(), threading.Event()
    original = runtime.watch_ticket_activity
    loop_thread = threading.get_ident()

    def held(listener: Any, projects: Any) -> None:
        if projects:
            assert threading.get_ident() != loop_thread
            entered.set()
            assert release.wait(10)
        original(listener, projects)

    gathering = asyncio.Event()
    original_gather = asyncio.gather

    def record_cleanup_gather(*tasks: Any, **kwargs: Any) -> Any:
        result = original_gather(*tasks, **kwargs)
        if asyncio.current_task() is handler:
            gathering.set()
        return result

    try:
        incoming.put_nowait(
            {
                "type": "websocket.receive",
                "text": json.dumps(
                    {"type": "watch", "tickets": [{"project_id": project, "ticket_id": ticket}]}
                ),
            }
        )
        async with asyncio.timeout(10):
            while True:
                frame = await outgoing.get()
                if (
                    frame["type"] == "websocket.send"
                    and json.loads(frame["text"])["type"] == "ticket_activity"
                ):
                    break
        await asyncio.to_thread(_until, lambda: bool(app.state.factory_updates_sweep._projects_of))
        assert runtime._activity_by_project
        monkeypatch.setattr(runtime, "watch_ticket_activity", held)
        monkeypatch.setattr(asyncio, "gather", record_cleanup_gather)
        incoming.put_nowait(
            {"type": "websocket.receive", "text": json.dumps({"type": "watch", "board": True})}
        )
        assert await asyncio.to_thread(entered.wait, 10)
        handler.cancel()
        # Cancel again only once teardown is joining the reader's held registration.
        await asyncio.wait_for(gathering.wait(), 10)
        handler.cancel()
        release.set()
        result = await asyncio.wait_for(original_gather(handler, return_exceptions=True), 10)
        assert result[0] is None or isinstance(result[0], asyncio.CancelledError)
        assert runtime._activity_by_project == {}
        assert app.state.factory_updates_sweep._projects_of == {}
    finally:
        release.set()
        if not handler.done():
            handler.cancel()
        await original_gather(handler, return_exceptions=True)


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
        paths = {route.path for route in iter_effective_routes(app.routes)}
        for path in ("/v1/factory/updates", "/v1/projects/{project_id}/factory/updates"):
            assert (path in paths) is enabled
        info = client.get("/v1/info").json()
        assert info["ticket_activity_push"] is enabled
        assert info["factory_project_updates"] is enabled
        assert info["factory_project_settings_changes"] is enabled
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


@pytest.mark.parametrize(
    "interval, factor, until_heartbeat, wait",
    [(4, 1, 30, 4), (4, 4, 30, 16), (4, 8, 30, 30), (4, 8, 2, 4), (60, 8, 30, 60)],
    ids=["first", "doubled", "heartbeat-cap", "never-below-interval", "slow-deployment"],
)
def test_an_idle_rescan_waits_longer_up_to_the_heartbeat(
    interval: float, factor: int, until_heartbeat: float, wait: float
) -> None:
    assert ticket_updates._rescan_wait_s(interval, factor, until_heartbeat) == wait


def test_an_idle_socket_backs_off_its_rescan_and_still_sees_remote_writes(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The production 4 s : 30 s ratio, scaled down.
    monkeypatch.setattr(ticket_updates, "RESCAN_INTERVAL_S", 0.05)
    monkeypatch.setattr(ticket_updates, "HEARTBEAT_INTERVAL_S", 0.4)
    app, client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    store = type(app.state.factory.tickets)
    reads: list[float] = []
    newest_positions = store.newest_positions

    def read(self: Any, project_id: str, ticket_ids: Any) -> Any:
        reads.append(time.monotonic())
        return newest_positions(self, project_id, ticket_ids)

    monkeypatch.setattr(store, "newest_positions", read)
    socket, initial = _watching(client, project, ticket)
    try:
        reads.clear()
        for _ in range(6):
            _recv_until(socket, {"heartbeat"}, max_frames=30, deadline=time.monotonic() + 5)
        # About one read per heartbeat once backed off; a fixed 0.05 s rescan reads ~48 times.
        assert len(reads) <= 14, len(reads)
        _remote_comment(db_uri, project, ticket)
        changed = _next_ticket(socket, deadline=time.monotonic() + 2)
        assert changed == {**initial, "position": initial["position"] + 1}
    finally:
        socket.__exit__(None, None, None)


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


@pytest.mark.usefixtures("factory_fast_rescan")
def test_project_watch_drops_other_projects_before_applying_limit(board: Any, db_uri: str) -> None:
    _app, client, project, ticket = board
    other = client.post("/v1/projects", json={"name": "Other"}, headers=AS_ALICE).json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        other, actor_user_id=ALICE, changes={"enabled": True}
    )
    with client.websocket_connect(
        f"/v1/projects/{other}/factory/updates", headers=AS_ALICE
    ) as socket:
        socket.send_json(
            {"type": "watch", "tickets": [{"project_id": project, "ticket_id": ticket}]}
        )
        assert socket.receive_json() == {"type": "snapshot", "items": []}
        assert receive_json_before(socket, time.monotonic() + 5)["type"] == "heartbeat"
    path = f"/v1/projects/{project}/factory/updates"
    with (
        recorded_statements(db_uri) as statements,
        client.websocket_connect(path, headers=AS_ALICE) as socket,
    ):
        assert statements == []
        socket.send_json(
            {
                "type": "watch",
                "tickets": [
                    {"project_id": other, "ticket_id": uuid.uuid4().hex}
                    for _ in range(ticket_updates.MAX_WATCHED_TICKETS)
                ]
                + [{"project_id": project, "ticket_id": ticket}],
            }
        )
        assert _next_ticket(socket)["ticket_id"] == ticket


@pytest.mark.asyncio
async def test_shared_viewer_rescan_reads_lead_once(board: Any, db_uri: str) -> None:
    app, _client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    with closing(
        ticket_updates.SocketTickets(app.state.factory, BOB, project_id=project)
    ) as watcher:
        watcher.watch({"tickets": [{"project_id": project, "ticket_id": ticket}]})
        with recorded_statements(db_uri) as statements:
            initial = [frame["type"] async for frame in watcher.frames(snapshot=True)]
            assert initial == ["ticket_activity"]
        assert sum("FROM project_identities" in sql for sql in statements) == 1, statements
        with recorded_statements(db_uri) as statements:
            assert [frame async for frame in watcher.frames()] == []
        assert sum("FROM project_identities" in sql for sql in statements) == 1, statements


@pytest.mark.asyncio
async def test_project_watch_bounds_foreign_entries(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _client, project, ticket = board
    other = uuid.uuid4().hex
    entries = [
        {"project_id": other, "ticket_id": uuid.uuid4().hex}
        for _ in range(ticket_updates.MAX_WATCH_ENTRIES * 2)
    ]
    entries.append({"project_id": project, "ticket_id": ticket})
    parse = Mock(wraps=ticket_updates.parse_id)
    monkeypatch.setattr(ticket_updates, "parse_id", parse)
    with closing(
        ticket_updates.SocketTickets(app.state.factory, ALICE, project_id=project)
    ) as watcher:
        watcher.watch({"type": "watch", "tickets": entries})
        assert parse.call_count == 2 * ticket_updates.MAX_WATCH_ENTRIES
        assert [frame async for frame in watcher.frames()] == []


@pytest.mark.usefixtures("factory_fast_rescan")
@pytest.mark.parametrize(
    ("access", "combined", "disable_at"),
    [
        (access, combined, None)
        for access in ("shared", "non_member", "owner_disabled")
        for combined in (False, True)
    ]
    + [
        pytest.param("shared", True, 2, id="disable_before_project_access"),
        pytest.param("shared", True, 3, id="disable_after_project_access"),
    ],
)
def test_project_socket_checks_access_on_watch(
    board: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    access: str,
    combined: bool,
    disable_at: int | None,
) -> None:
    app, client, project, ticket = board
    monkeypatch.setattr(ticket_updates, "RESCAN_INTERVAL_S", 60)
    monkeypatch.setattr(ticket_updates, "BOARD_COALESCE_S", 0)
    app.state.feature_flags = resolve_feature_flags(
        {FEATURES_ENV_VAR: "factory,factory_board_push"}
    )
    if access != "non_member":
        _shares(db_uri, project, LEVEL_READ)
    if access == "owner_disabled":
        monkeypatch.setattr(app.state.factory, "_enabled_for", lambda user: user == BOB)
        assert app.state.factory.may_be_enabled()
    board_gate_checks = 0
    if disable_at is not None:
        deployment_gate_enabled = ticket_updates.deployment_gate_enabled

        def disable_board_push(gate: DeploymentGate, name: str) -> bool:
            nonlocal board_gate_checks
            if name == "factory_board_push":
                board_gate_checks += 1
                if board_gate_checks == disable_at:
                    app.state.feature_flags = resolve_feature_flags({FEATURES_ENV_VAR: "factory"})
            return deployment_gate_enabled(gate, name)

        monkeypatch.setattr(ticket_updates, "deployment_gate_enabled", disable_board_push)
    path = f"/v1/projects/{project}/factory/updates"
    with (
        recorded_statements(db_uri) as statements,
        client.websocket_connect(path, headers=AS_BOB) as socket,
    ):
        assert statements == []
        socket.send_json(
            {
                "type": "watch",
                "tickets": [{"project_id": project, "ticket_id": ticket}],
                **({"board": True} if combined else {}),
            }
        )
        assert socket.receive_json() == {"type": "snapshot", "items": []}
        if combined:
            assert socket.receive_json() == {
                "type": "board_subscribed",
                "project_id": project,
                "active": access == "shared" and disable_at is None,
            }
        deadline = time.monotonic() + 5
        frame = receive_json_before(socket, deadline)
        if access == "shared":
            assert frame["type"] == "ticket_activity"
            assert frame["ticket_id"] == ticket
            access_reads = 1
            assert sum("FROM projects" in sql for sql in statements) == access_reads, statements
            assert sum("FROM project_identities" in sql for sql in statements) == access_reads, (
                statements
            )
            assert sum("FROM project_shares" in sql for sql in statements) == access_reads, (
                statements
            )
            if disable_at is not None:
                assert board_gate_checks == disable_at
                assert (
                    len(app.state.factory._activity_by_project[(current_workspace_id(), project)])
                    == 1
                )
                for _ in range(2):
                    assert receive_json_before(socket, deadline)["type"] == "heartbeat"
                response = client.post(
                    f"/v1/projects/{project}/tickets/{ticket}/comments",
                    json={"text": "Activity after board push stops"},
                    headers=AS_ALICE,
                )
                assert response.status_code == 200, response.text
                assert _next_ticket(socket, deadline=deadline) == {
                    **frame,
                    "position": frame["position"] + 1,
                }
            elif combined:
                # Record only the wake, after the independent write has committed.
                _remote_comment(db_uri, project, ticket)
                statements.clear()

                async def publish() -> None:
                    app.state.factory.ticket_activity_received(
                        current_workspace_id(), project, [ticket], {ticket: "open"}
                    )

                socket.portal.call(publish)
                changed = _recv_until(socket, {"ticket_activity"}, deadline=deadline)
                assert changed == {**frame, "position": frame["position"] + 1}
                assert _recv_until(socket, {"board_ticket_changed"}, deadline=deadline) == {
                    "type": "board_ticket_changed",
                    "project_id": project,
                    "tickets": [{"id": ticket, "stage_id": "open"}],
                }
                assert sum("FROM projects" in sql for sql in statements) == 1, statements
        else:
            assert frame == {"type": "ticket_removed", "project_id": project, "ticket_id": ticket}
            assert sum("FROM projects" in sql for sql in statements) == 1, statements
            assert sum("FROM project_identities" in sql for sql in statements) <= 1, statements
            assert sum("FROM project_shares" in sql for sql in statements) <= 1, statements
            for _ in range(2):
                assert receive_json_before(socket, deadline)["type"] == "heartbeat"


@pytest.mark.usefixtures("factory_fast_rescan")
@pytest.mark.parametrize("write", ["stage_move", "delete_all", "delete_all_dashed"])
def test_writes_no_ticket_listener_sees_still_reach_open_panels(
    board: Any, db_uri: str, write: str
) -> None:
    # With the rescan off, only the write's activity hint can deliver these.
    app, client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    app.state.factory_updates_rescan_seconds = lambda: -1
    watch = {
        "type": "watch",
        "session_ids": [],
        "tickets": [{"project_id": project, "ticket_id": ticket}],
    }
    with client.websocket_connect("/v1/factory/updates", headers=AS_BOB) as socket:
        socket.send_json(watch)
        _recv_until(socket, {"snapshot"}, deadline=time.monotonic() + 15)
        initial = _next_ticket(socket)
        if write == "stage_move":
            stages = client.get(f"/v1/projects/{project}/factory", headers=AS_ALICE).json()
            current = client.get(
                f"/v1/projects/{project}/tickets/{ticket}", headers=AS_ALICE
            ).json()["stage_id"]
            kept = [stage for stage in stages["stages"]["stages"] if stage["id"] != current]
            target = next(stage["id"] for stage in kept if not stage.get("is_complete"))
            response = client.put(
                f"/v1/projects/{project}/factory/stages",
                json={"stages": kept, "moves": {current: target}},
                headers=AS_ALICE,
            )
            assert response.status_code == 200, response.text
            moved = _next_ticket(socket, deadline=time.monotonic() + 5)
            assert moved["type"] == "ticket_activity"
            assert moved["position"] > initial["position"]
        else:
            # Routes accept a dashed UUID; the hint must still match the canonical watch.
            path = str(uuid.UUID(project)) if write == "delete_all_dashed" else project
            response = client.post(f"/v1/projects/{path}/tickets:delete-all", headers=AS_ALICE)
            assert response.status_code == 200, response.text
            assert _next_ticket(socket, deadline=time.monotonic() + 5) == {
                "type": "ticket_removed",
                "project_id": project,
                "ticket_id": ticket,
            }


def _watching(
    client: Any, project: str, ticket: str, headers: dict[str, str] = AS_BOB
) -> tuple[Any, dict[str, Any]]:
    socket = client.websocket_connect("/v1/factory/updates", headers=headers).__enter__()
    socket.send_json(
        {
            "type": "watch",
            "session_ids": [],
            "tickets": [{"project_id": project, "ticket_id": ticket}],
        }
    )
    _recv_until(socket, {"snapshot"}, deadline=time.monotonic() + 15)
    return socket, _next_ticket(socket)


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_received_hint_delivers_another_servers_write_without_a_rescan(
    board: Any, db_uri: str
) -> None:
    # The deployment that forwards hints turns the rescan off; only the hint delivers.
    app, client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    app.state.factory_updates_rescan_seconds = lambda: -1
    seen: list[Any] = []
    stop = app.state.factory.on_ticket_activity(seen.append)
    socket, initial = _watching(client, project, ticket)
    try:
        _remote_comment(db_uri, project, ticket)
        frame = _recv_until(
            socket,
            {"heartbeat", "ticket_activity"},
            max_frames=30,
            deadline=time.monotonic() + 5,
        )
        assert frame["type"] == "heartbeat"
        app.state.factory.ticket_activity_received(current_workspace_id(), project, [ticket])
        changed = _next_ticket(socket, deadline=time.monotonic() + 5)
        assert changed == {**initial, "position": initial["position"] + 1}
    finally:
        socket.__exit__(None, None, None)
        stop()
    assert [hint.remote for hint in seen] == [True]


@pytest.mark.usefixtures("factory_fast_rescan")
@pytest.mark.parametrize("change", ["revoke_share", "factory_off"])
def test_access_changes_remove_open_tickets_without_a_rescan(
    board: Any, db_uri: str, change: str
) -> None:
    # Revocation used to reach an idle panel only through the rescan's access check.
    app, client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    app.state.factory_updates_rescan_seconds = lambda: -1
    socket, _initial = _watching(client, project, ticket)
    try:
        if change == "revoke_share":
            response = client.delete(
                f"/v1/projects/{project}/factory/shares/{BOB}", headers=AS_ALICE
            )
        else:
            response = client.put(
                f"/v1/projects/{project}/factory", json={"enabled": False}, headers=AS_ALICE
            )
        assert response.status_code < 300, response.text
        assert _next_ticket(socket, deadline=time.monotonic() + 5) == {
            "type": "ticket_removed",
            "project_id": project,
            "ticket_id": ticket,
        }
    finally:
        socket.__exit__(None, None, None)


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_cancelled_factory_off_still_removes_open_tickets(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The client leaves while the disable is committing; its hint must still go out.
    import anyio

    from tests._helpers.asgi import cancel_request_task

    app, client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    app.state.factory_updates_rescan_seconds = lambda: -1
    settings = app.state.factory.settings
    update = settings.update
    held, release = threading.Event(), threading.Event()

    def held_update(*args: Any, **kwargs: Any) -> Any:
        held.set()
        assert release.wait(10)
        return update(*args, **kwargs)

    monkeypatch.setattr(settings, "update", held_update)
    socket, _initial = _watching(client, project, ticket)
    try:
        with anyio.from_thread.start_blocking_portal() as portal:
            client.portal = portal
            try:
                cancel_request_task(
                    client,
                    f"/v1/projects/{project}/factory",
                    method="PUT",
                    json={"enabled": False},
                    held=held,
                    release=release,
                    headers=AS_ALICE,
                )
            finally:
                client.portal = None
        assert _next_ticket(socket, deadline=time.monotonic() + 5) == {
            "type": "ticket_removed",
            "project_id": project,
            "ticket_id": ticket,
        }
    finally:
        socket.__exit__(None, None, None)
    # The cancelled request's disable committed: the project now reads as Factory off.
    view = client.get(f"/v1/projects/{project}/factory", headers=AS_ALICE)
    assert view.status_code == 404, view.text


def _until(condition: Any, seconds: float = 5) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


@pytest.fixture
def swept(board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Board with Bob's share, the rescan off and a mutable, fast sweep interval."""
    app, client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    monkeypatch.setattr(ticket_updates, "SWEEP_INTERVAL_S", 0.05)
    sweep_seconds = [0.05]
    app.state.factory_updates_rescan_seconds = lambda: -1
    app.state.factory_updates_sweep_seconds = lambda: sweep_seconds[0]
    return app, client, project, ticket, sweep_seconds


def _watch(watcher: Any, project: str, tickets: list[str], *, owner: Any = ALICE) -> None:
    watcher.watch(
        {"tickets": [{"project_id": project, "ticket_id": ticket} for ticket in tickets]}
    )
    # A socket's own first read records the project's owner; these tests skip that read.
    if owner is not ticket_updates.UNKNOWN_OWNER:
        watcher.saw_owner(project, owner)


async def _sent(watcher: Any) -> list[dict[str, Any]]:
    """What the socket would send from the sweep's handover alone."""
    return [frame async for frame in watcher.frames(read=False)]


@pytest.mark.asyncio
async def test_the_sweep_reads_each_project_once_for_every_open_socket(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two users watch one ticket: one pass reads the project and its gates once, checks
    # access once per user and reads positions once.
    app, _client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    app.state.factory.settings.update(
        project,
        actor_user_id=ALICE,
        changes={
            "work_rules": {
                "format": 3,
                "kinds": [],
                "approvals": [
                    {"name": "Review", "when": [{}], "approvers": {"roles": ["editor"]}}
                ],
            }
        },
        expected_config=f'"{work_rules_fingerprint({})}"',
    )
    checks: list[str | None] = []
    may_read = ticket_updates.may_read_project

    def check(runtime: Any, read_project: Any, active: bool, user_id: str | None) -> bool:
        checks.append(user_id)
        return may_read(runtime, read_project, active, user_id)

    monkeypatch.setattr(ticket_updates, "may_read_project", check)
    sweep = ticket_updates.TicketSweep(app.state)
    watchers = [ticket_updates.SocketTickets(app.state.factory, user) for user in (BOB, ALICE)]
    try:
        for watcher in watchers:
            _watch(watcher, project, [ticket])
            sweep.join(watcher)
        with recorded_statements(db_uri) as statements:
            await sweep.sweep()
        sent = [await _sent(watcher) for watcher in watchers]
        assert sorted(checks, key=str) == sorted([ALICE, BOB], key=str)
        _shares(db_uri, project, LEVEL_EDIT)
        await sweep.sweep()
        changed = [await _sent(watcher) for watcher in watchers]
        for initial, updated in zip(sent, changed, strict=True):
            assert updated[0]["position"] == initial[0]["position"]
            assert updated[0]["approval_membership"] != initial[0]["approval_membership"]
        _shares(db_uri, project, LEVEL_READ)
        direct = [frame async for frame in watchers[0].frames()]
        assert direct[0]["approval_membership"] != changed[0][0]["approval_membership"]
    finally:
        for watcher in watchers:
            sweep.leave(watcher)
            watcher.close()
    assert [[frame["type"] for frame in frames] for frames in sent] == [["ticket_activity"]] * 2
    assert sum("FROM projects" in sql for sql in statements) == 1, statements
    assert sum("FROM project_identities" in sql for sql in statements) == 1, statements


@pytest.mark.asyncio
async def test_the_sweep_reads_over_a_page_of_tickets_in_batches(board: Any, db_uri: str) -> None:
    # Eleven sockets watch 110 distinct tickets, over one positions page, and a third user
    # with no access watches one more: everyone still gets their result.
    app, _client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    store = app.state.factory.tickets
    created = [
        store.create_ticket(
            project,
            title=f"T{index}",
            description="",
            stage_id="open",
            actor=EventActor(user_id=ALICE),
        ).id
        for index in range(110)
    ]
    sweep = ticket_updates.TicketSweep(app.state)
    readers = [ticket_updates.SocketTickets(app.state.factory, BOB) for _ in range(11)]
    outsider = ticket_updates.SocketTickets(app.state.factory, "carol@example.com")
    watchers = [*readers, outsider]
    try:
        for index, watcher in enumerate(readers):
            _watch(watcher, project, created[index * 10 : index * 10 + 10])
            sweep.join(watcher)
        _watch(outsider, project, [ticket])
        sweep.join(outsider)
        await sweep.sweep()
        sent = [await _sent(watcher) for watcher in watchers]
    finally:
        for watcher in watchers:
            sweep.leave(watcher)
            watcher.close()
    for frames in sent[:-1]:
        assert [frame["type"] for frame in frames] == ["ticket_activity"] * 10
    assert sent[-1] == [{"type": "ticket_removed", "project_id": project, "ticket_id": ticket}]


@pytest.mark.asyncio
async def test_a_sweep_pass_stays_within_its_socket_budget_and_takes_turns(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    monkeypatch.setattr(ticket_updates, "SWEEP_SOCKETS_PER_PASS", 2)
    sweep = ticket_updates.TicketSweep(app.state)
    watchers = [ticket_updates.SocketTickets(app.state.factory, BOB) for _ in range(3)]
    try:
        for watcher in watchers:
            _watch(watcher, project, [ticket])
            sweep.join(watcher)
        await sweep.sweep()
        first = [bool(await _sent(watcher)) for watcher in watchers]
        await sweep.sweep()
        second = [bool(await _sent(watcher)) for watcher in watchers]
    finally:
        for watcher in watchers:
            sweep.leave(watcher)
            watcher.close()
    # The first pass reaches two sockets; the next takes up the one left over.
    assert first == [True, True, False]
    assert second[2] is True


@pytest.mark.asyncio
async def test_the_sweep_reads_nothing_while_the_background_gate_is_off(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    monkeypatch.setattr(app.state.factory, "_background_enabled", lambda: False)
    sweep = ticket_updates.TicketSweep(app.state)
    watcher = ticket_updates.SocketTickets(app.state.factory, BOB)
    try:
        _watch(watcher, project, [ticket])
        # A real socket reads its watch first, which tells the sweep the project's owner.
        assert [f["type"] async for f in watcher.frames(snapshot=True)] == ["ticket_activity"]
        sweep.join(watcher)
        with recorded_statements(db_uri) as statements:
            await sweep.sweep()
        sent = await _sent(watcher)
    finally:
        sweep.leave(watcher)
        watcher.close()
    assert statements == []
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("denial", ["no_share", "owner_flag_off"])
async def test_a_denied_watch_leaves_the_sweep_reading_nothing(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, denial: str
) -> None:
    # A socket already in the sweep watches a project it can't read: the snapshot removes
    # the ticket, the project leaves the index, and later passes issue no SQL for it.
    app, _client, project, ticket = board
    if denial == "no_share":
        _shares(db_uri, project, None)
    else:
        _shares(db_uri, project, LEVEL_READ)
        monkeypatch.setattr(app.state.factory, "_enabled_for", lambda _user: False)
    sweep = ticket_updates.TicketSweep(app.state)
    watcher = ticket_updates.SocketTickets(app.state.factory, BOB)
    try:
        sweep.join(watcher)
        _watch(watcher, project, [ticket], owner=ticket_updates.UNKNOWN_OWNER)
        assert [f["type"] async for f in watcher.frames(snapshot=True)] == ["ticket_removed"]
        with recorded_statements(db_uri) as statements:
            for _ in range(3):
                await sweep.sweep()
        sent = await _sent(watcher)
    finally:
        sweep.leave(watcher)
        watcher.close()
    assert statements == []
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("observed", ["none_owner", "unknown"])
async def test_the_sweep_tells_an_ownerless_project_from_an_unknown_owner(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, observed: str
) -> None:
    # ``None`` is a valid owner (an unauthenticated single-user server): its gate is
    # checked and the project is swept. Only a project with no owner observed is skipped.
    app, _client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    gated: list[str | None] = []
    owner_gate = ticket_updates._owner_background_enabled

    def recorded_gate(runtime: Any, owner: str | None) -> bool:
        gated.append(owner)
        return owner_gate(runtime, owner)

    monkeypatch.setattr(ticket_updates, "_owner_background_enabled", recorded_gate)
    sweep = ticket_updates.TicketSweep(app.state)
    watcher = ticket_updates.SocketTickets(app.state.factory, BOB)
    try:
        _watch(
            watcher,
            project,
            [ticket],
            owner=None if observed == "none_owner" else ticket_updates.UNKNOWN_OWNER,
        )
        sweep.join(watcher)
        await sweep.sweep()
        sent = await _sent(watcher)
    finally:
        sweep.leave(watcher)
        watcher.close()
    if observed == "none_owner":
        # Gated first as the observed ``None`` owner, then as the owner the read found.
        assert gated[0] is None and len(gated) == 2
        assert [frame["type"] for frame in sent] == ["ticket_activity"]
    else:
        assert gated == []
        assert sent == []


@pytest.mark.asyncio
async def test_a_stale_sweep_denial_does_not_remove_a_fresh_watch(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The sweep reads a denial; before it hands it over, Bob regains access and his fresh
    # watch reads the ticket. The older denial must not remove that watch.
    import asyncio

    app, _client, project, ticket = board
    _shares(db_uri, project, None)
    read_project = ticket_updates._read_project
    computed, release = threading.Event(), threading.Event()

    def held(*args: Any) -> Any:
        results = read_project(*args)
        computed.set()
        assert release.wait(10)
        return results

    monkeypatch.setattr(ticket_updates, "_read_project", held)
    sweep = ticket_updates.TicketSweep(app.state)
    watcher = ticket_updates.SocketTickets(app.state.factory, BOB)
    try:
        _watch(watcher, project, [ticket])
        sweep.join(watcher)
        pass_ = asyncio.create_task(sweep.sweep())
        assert await asyncio.to_thread(computed.wait, 10)
        _shares(db_uri, project, LEVEL_READ)
        _watch(watcher, project, [ticket])
        fresh = [frame["type"] async for frame in watcher.frames(snapshot=True)]
        release.set()
        await pass_
        sent = await _sent(watcher)
    finally:
        release.set()
        sweep.leave(watcher)
        watcher.close()
    assert fresh == ["ticket_activity"]
    assert sent == []
    assert watcher.watched_ids(project) == [ticket]


@pytest.mark.asyncio
async def test_a_sweep_captured_during_a_full_read_does_not_remove_its_watch(
    board: Any, db_uri: str
) -> None:
    # Bob loses access, and his socket starts a full read that waits at the database
    # boundary. A sweep pass runs meanwhile and reads the denial. Access comes back before
    # the full read checks it, so that read sends the fresh ticket. The sweep's earlier
    # denial must not then remove the watch.
    import asyncio

    app, _client, project, ticket = board
    sweep = ticket_updates.TicketSweep(app.state)
    watcher = ticket_updates.SocketTickets(app.state.factory, BOB)
    started, release = threading.Event(), threading.Event()
    _shares(db_uri, project, LEVEL_READ)
    read_positions = watcher._read_positions

    def held(*args: Any) -> Any:
        started.set()
        assert release.wait(10)
        return read_positions(*args)

    async def full_read() -> list[str]:
        return [frame["type"] async for frame in watcher.frames(snapshot=True)]

    try:
        _watch(watcher, project, [ticket])
        sweep.join(watcher)
        _shares(db_uri, project, None)
        watcher._read_positions = held  # type: ignore[method-assign]
        reading = asyncio.create_task(full_read())
        assert await asyncio.to_thread(started.wait, 10)
        await sweep.sweep()
        _shares(db_uri, project, LEVEL_READ)
        release.set()
        fresh = await reading
        sent = await _sent(watcher)
    finally:
        release.set()
        sweep.leave(watcher)
        watcher.close()
    assert fresh == ["ticket_activity"]
    assert sent == []
    assert watcher.watched_ids(project) == [ticket]


@pytest.mark.usefixtures("factory_fast_rescan")
def test_the_sweep_removes_tickets_after_a_revocation_no_hint_announced(
    swept: Any, db_uri: str
) -> None:
    _app, client, project, ticket, _sweep_seconds = swept
    socket, _initial = _watching(client, project, ticket)
    try:
        # The share store directly, so no activity hint goes out.
        _shares(db_uri, project, None)
        assert _next_ticket(socket, deadline=time.monotonic() + 5) == {
            "type": "ticket_removed",
            "project_id": project,
            "ticket_id": ticket,
        }
    finally:
        socket.__exit__(None, None, None)


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_negative_sweep_interval_reads_nothing(
    swept: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project, ticket, sweep_seconds = swept
    sweep_seconds[0] = -1
    store = type(app.state.factory.tickets)
    reads: list[str] = []
    newest_positions = store.newest_positions

    def read(self: Any, project_id: str, ticket_ids: Any) -> Any:
        reads.append(project_id)
        return newest_positions(self, project_id, ticket_ids)

    monkeypatch.setattr(store, "newest_positions", read)
    socket, _initial = _watching(client, project, ticket)
    try:
        # The socket joins once its first read has observed an owner whose gate is on.
        _until(lambda: app.state.factory_updates_sweep.running)
        reads.clear()
        _remote_comment(db_uri, project, ticket)
        for _ in range(3):
            frame = _recv_until(
                socket,
                {"heartbeat", "ticket_activity"},
                max_frames=30,
                deadline=time.monotonic() + 5,
            )
            assert frame["type"] == "heartbeat"
    finally:
        socket.__exit__(None, None, None)
    assert reads == []


@pytest.mark.usefixtures("factory_fast_rescan")
def test_the_sweep_runs_only_while_a_socket_has_its_rescan_off(board: Any, db_uri: str) -> None:
    app, client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    rescan = [0.05]
    app.state.factory_updates_rescan_seconds = lambda: rescan[0]
    socket, _initial = _watching(client, project, ticket)
    try:
        assert not app.state.factory_updates_sweep.running
    finally:
        socket.__exit__(None, None, None)
    rescan[0] = -1
    socket, _initial = _watching(client, project, ticket)
    try:
        _until(lambda: app.state.factory_updates_sweep.running)
    finally:
        socket.__exit__(None, None, None)
    _until(lambda: not app.state.factory_updates_sweep.running)


@pytest.mark.usefixtures("factory_fast_rescan")
@pytest.mark.parametrize("first", ["viewer", "owner"])
def test_the_sweep_gate_follows_the_project_owner_not_the_first_viewer(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
) -> None:
    # A per-user rollout: Factory is on for the owner, Alice, and off for her viewer, Bob.
    # Whoever connects first, and whoever leaves first, the sweep recovers both sockets.
    from omnigent.debug_logging import current_user_id
    from omnigent.server.feature_flags import Feature, FeatureFlags

    class PerUserFlags(FeatureFlags):
        def enabled(self, feature: Feature) -> bool:
            return self.enabled_for(feature, current_user_id())

        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    import anyio

    app, _provider = _app(db_uri, tmp_path, PerUserFlags())
    client = TestClient(app)
    # One loop for every socket, as one server runs them.
    portal_cm = anyio.from_thread.start_blocking_portal()
    client.portal = portal_cm.__enter__()
    try:
        project = client.post("/v1/projects", json={"name": "Board"}, headers=AS_ALICE).json()[
            "id"
        ]
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project, actor_user_id=ALICE, changes={"enabled": True}
        )
        response = client.post(
            f"/v1/projects/{project}/tickets", json={"title": "Slow page"}, headers=AS_ALICE
        )
        assert response.status_code == 200, response.text
        ticket = response.json()["id"]
        _shares(db_uri, project, LEVEL_READ)
        monkeypatch.setattr(ticket_updates, "SWEEP_INTERVAL_S", 0.05)
        app.state.factory_updates_rescan_seconds = lambda: -1
        app.state.factory_updates_sweep_seconds = lambda: 0.05
        order = [AS_BOB, AS_ALICE] if first == "viewer" else [AS_ALICE, AS_BOB]
        sockets = [_watching(client, project, ticket, headers) for headers in order]
        try:
            _remote_comment(db_uri, project, ticket)
            for socket, initial in sockets:
                changed = _next_ticket(socket, deadline=time.monotonic() + 5)
                assert changed == {**initial, "position": initial["position"] + 1}
            # The first socket leaves; the one still open keeps the sweep, and its gate.
            leaving, _ = sockets.pop(0)
            leaving.__exit__(None, None, None)
            staying, initial = sockets[0]
            _remote_comment(db_uri, project, ticket)
            changed = _next_ticket(staying, deadline=time.monotonic() + 5)
            assert changed["position"] == initial["position"] + 2
        finally:
            for socket, _ in sockets:
                socket.__exit__(None, None, None)
    finally:
        client.portal = None
        portal_cm.__exit__(None, None, None)
        client.close()
        app.state.factory.close()


def _track_owner_threads(monkeypatch: pytest.MonkeyPatch) -> list[threading.Thread]:
    """Record the thread every owner observation runs on."""
    threads: list[threading.Thread] = []
    saw_owner = ticket_updates.SocketTickets.saw_owner

    def tracked(self: Any, project_id: str, owner_id: Any) -> None:
        threads.append(threading.current_thread())
        saw_owner(self, project_id, owner_id)

    monkeypatch.setattr(ticket_updates.SocketTickets, "saw_owner", tracked)
    return threads


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["kept", "replaced", "removed"])
async def test_sweep_owner_recording_stays_on_the_loop_while_the_watch_changes(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    # The sweep's worker read is held while the loop replaces or empties the watch; the
    # owner it read is recorded on the loop against the current watch, never on the worker.
    import asyncio

    app, _client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    threads = _track_owner_threads(monkeypatch)
    gated = ticket_updates.gated_project
    entered, release = threading.Event(), threading.Event()

    def held(*args: Any) -> Any:
        entered.set()
        assert release.wait(10)
        return gated(*args)

    monkeypatch.setattr(ticket_updates, "gated_project", held)
    sweep = ticket_updates.TicketSweep(app.state)
    watcher = ticket_updates.SocketTickets(app.state.factory, BOB)
    loop_thread = threading.current_thread()
    try:
        _watch(watcher, project, [ticket])
        sweep.join(watcher)
        pass_ = asyncio.create_task(sweep.sweep())
        assert await asyncio.to_thread(entered.wait, 10)
        if change == "replaced":
            _watch(watcher, uuid.uuid4().hex, [uuid.uuid4().hex])
        elif change == "removed":
            watcher.watch({"tickets": []})
        release.set()
        await pass_
    finally:
        release.set()
        sweep.leave(watcher)
        watcher.close()
    assert threads and all(thread is loop_thread for thread in threads)
    if change == "kept":
        assert watcher.owner_of(project) == ALICE
    else:
        assert watcher.owner_of(project) is ticket_updates.UNKNOWN_OWNER


@pytest.mark.asyncio
async def test_a_sockets_own_read_records_the_owner_on_the_loop(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The socket's read runs its access check on a worker; the owner it saw is recorded
    # after the read returns, on the loop, and only for a project still watched.
    app, _client, project, ticket = board
    _shares(db_uri, project, LEVEL_READ)
    threads = _track_owner_threads(monkeypatch)
    watcher = ticket_updates.SocketTickets(app.state.factory, BOB)
    loop_thread = threading.current_thread()
    try:
        _watch(watcher, project, [ticket], owner=ticket_updates.UNKNOWN_OWNER)
        assert [f["type"] async for f in watcher.frames(snapshot=True)] == ["ticket_activity"]
    finally:
        watcher.close()
    assert threads and all(thread is loop_thread for thread in threads)
    assert watcher.owner_of(project) == ALICE


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_failed_first_read_closes_for_a_reconnect_that_recovers(swept: Any, db_uri: str) -> None:
    # With the rescan off, a watch whose first read fails before any owner is known would
    # sit outside the sweep forever. The socket closes instead; the client's reconnect
    # resends the watch, and the sweep then recovers a write that sent no hint.
    import sqlalchemy as sa
    from starlette.websockets import WebSocketDisconnect

    _app, client, project, ticket, _sweep_seconds = swept
    failed: list[str] = []

    def fail_once(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        if not failed and "FROM projects" in sql:
            failed.append(sql)
            raise sa.exc.OperationalError(sql, {}, Exception("database briefly unavailable"))

    watch = {
        "type": "watch",
        "session_ids": [],
        "tickets": [{"project_id": project, "ticket_id": ticket}],
    }
    with client.websocket_connect("/v1/factory/updates", headers=AS_BOB) as socket:
        # The first heartbeat comes after the socket read that its rescan is off.
        assert socket.receive_json()["type"] == "heartbeat"
        sa.event.listen(sa.Engine, "before_cursor_execute", fail_once)
        try:
            socket.send_json(watch)
            assert socket.receive_json()["type"] == "snapshot"
            with pytest.raises(WebSocketDisconnect) as closed:
                for _ in range(100):
                    assert socket.receive_json()["type"] == "heartbeat"
        finally:
            sa.event.remove(sa.Engine, "before_cursor_execute", fail_once)
    assert failed
    assert closed.value.code == 1011
    socket, initial = _watching(client, project, ticket)
    try:
        _remote_comment(db_uri, project, ticket)
        changed = _next_ticket(socket, deadline=time.monotonic() + 5)
        assert changed == {**initial, "position": initial["position"] + 1}
    finally:
        socket.__exit__(None, None, None)


@pytest.mark.usefixtures("factory_fast_rescan")
def test_the_sweep_task_stops_while_the_owners_gate_is_off(
    swept: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Gate off: the socket leaves at its heartbeat and the task stops, so no pass, no
    # interval-hook read and no positions read happens. Gate on again: it rejoins and
    # recovers a write that sent no hint.
    app, client, project, ticket, sweep_seconds = swept
    gate = [True]
    monkeypatch.setattr(app.state.factory, "_background_enabled", lambda: gate[0])
    hook_reads: list[float] = []

    def interval() -> float:
        hook_reads.append(sweep_seconds[0])
        return sweep_seconds[0]

    app.state.factory_updates_sweep_seconds = interval
    passes: list[int] = []
    sweep_pass = ticket_updates.TicketSweep.sweep

    async def counted(self: Any) -> None:
        passes.append(1)
        await sweep_pass(self)

    monkeypatch.setattr(ticket_updates.TicketSweep, "sweep", counted)
    socket, initial = _watching(client, project, ticket)
    try:
        sweep = app.state.factory_updates_sweep
        _until(lambda: sweep.running and bool(passes))
        gate[0] = False
        _until(lambda: not sweep.running)
        quiet_hooks, quiet_passes = len(hook_reads), len(passes)
        for _ in range(3):
            assert _recv_until(socket, {"heartbeat"}, deadline=time.monotonic() + 5)
        assert not sweep.running
        assert (len(hook_reads), len(passes)) == (quiet_hooks, quiet_passes)
        gate[0] = True
        _until(lambda: sweep.running)
        _remote_comment(db_uri, project, ticket)
        changed = _next_ticket(socket, deadline=time.monotonic() + 5)
        assert changed == {**initial, "position": initial["position"] + 1}
    finally:
        socket.__exit__(None, None, None)


@pytest.mark.usefixtures("factory_fast_rescan")
@pytest.mark.parametrize("off", ["owner", "deployment"])
def test_factory_turned_off_removes_watched_tickets_without_a_read(
    swept: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, off: str
) -> None:
    # With the rescan off and no hint, turning Factory off for the project's owner (whose
    # background gate follows it, as by default) or for the deployment still removes the
    # watched tickets, from the query-free gates alone.
    app, client, project, ticket, _sweep_seconds = swept
    socket, _initial = _watching(client, project, ticket)
    try:
        sweep = app.state.factory_updates_sweep
        _until(lambda: sweep.running)
        with recorded_statements(db_uri) as statements:
            if off == "owner":
                monkeypatch.setattr(app.state.factory, "_enabled_for", lambda user: user != ALICE)
                monkeypatch.setattr(app.state.factory, "_background_enabled", lambda: False)
            else:
                monkeypatch.setattr(app.state.factory, "_may_be_enabled", lambda: False)
            assert _next_ticket(socket, deadline=time.monotonic() + 5) == {
                "type": "ticket_removed",
                "project_id": project,
                "ticket_id": ticket,
            }
            for _ in range(3):
                assert _recv_until(socket, {"heartbeat"}, deadline=time.monotonic() + 5)
        assert statements == []
        _until(lambda: not sweep.running)
    finally:
        socket.__exit__(None, None, None)
