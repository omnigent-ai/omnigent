"""Settings change frames on the per-project updates socket."""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session
from starlette import status
from starlette.websockets import WebSocketDisconnect

import omnigent.factory.ticket_updates as ticket_updates
from omnigent.db.db_models import SqlProject, current_workspace_id
from omnigent.db.utils import get_or_create_engine
from omnigent.factory import runtime as factory_runtime
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.runtime import SettingsHint
from omnigent.factory.ticket_store import EventActor
from omnigent.server.auth import LEVEL_READ
from tests._helpers.statements import recorded_statements
from tests._helpers.websocket import receive_json_before
from tests.server.routes import test_factory_ticket_updates_ws as ticket_socket_tests
from tests.server.routes.test_session_updates_ws import _recv_until
from tests.server.routes.test_session_updates_ws import fast_rescan as fast_rescan
from tests.server.test_factory_access import AS_ALICE, AS_BOB, _shares
from tests.server.test_project_access_provider import ALICE, BOB

board = ticket_socket_tests.board
factory_fast_rescan = ticket_socket_tests.factory_fast_rescan

SETTINGS_FRAME = "settings_changed"
DEADLINE_S = 15


def _quiet(socket: Any, seconds: float) -> list[dict[str, Any]]:
    """Frames received over *seconds*; the window's end is not an error."""
    frames: list[dict[str, Any]] = []
    deadline = time.monotonic() + seconds
    while True:
        try:
            frames.append(receive_json_before(socket, deadline))
        except TimeoutError:
            return frames


def _watch(socket: Any, changes: list[str]) -> dict[str, Any]:
    """Send a watch that opts in to *changes*; return its acknowledgment."""
    socket.send_json({"type": "watch", "session_ids": [], "changes": changes})
    return _recv_until(socket, {"snapshot"}, deadline=time.monotonic() + DEADLINE_S)


def _settings_frame(socket: Any) -> dict[str, Any]:
    """The next settings frame; the cap is high because budgeted pushes queue behind heartbeats."""
    return _recv_until(
        socket, {SETTINGS_FRAME}, max_frames=10_000, deadline=time.monotonic() + DEADLINE_S
    )


def _hold_scanner(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the scanner from reading, so only a local hint can deliver a frame."""

    async def idle_scan(self: Any) -> None:
        return None

    monkeypatch.setattr(ticket_updates.ProjectChangeScanner, "scan", idle_scan)


def _types(frames: list[dict[str, Any]]) -> list[str]:
    return [frame["type"] for frame in frames]


def _until(condition: Any, seconds: float = 10) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.02)


def _path(project: str, *, root: bool = False) -> str:
    return "/v1/factory/updates" if root else f"/v1/projects/{project}/factory/updates"


def _local_mandate(app: Any, project: str, text: str) -> None:
    app.state.factory.settings.update(project, actor_user_id=ALICE, changes={"mandate": text})


def _remote_mandate(db_uri: str, project: str, text: str) -> None:
    """A write with no hook, as another server would make it."""
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=ALICE, changes={"mandate": text}
    )


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_local_settings_write_reaches_only_its_owner_and_project(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    response = client.post("/v1/projects", json={"name": "Other"}, headers=AS_ALICE)
    assert response.status_code == 200, response.text
    other = response.json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        other, actor_user_id=ALICE, changes={"enabled": True}
    )
    _hold_scanner(monkeypatch)
    with (
        client.websocket_connect(_path(project), headers=AS_ALICE) as owner,
        client.websocket_connect(_path(project), headers=AS_BOB) as reader,
        client.websocket_connect(_path(other), headers=AS_ALICE) as unrelated,
    ):
        _watch(owner, ["settings"])
        _watch(reader, ["settings"])
        _watch(unrelated, ["settings"])
        _local_mandate(app, project, "Synthetic mandate")
        assert _settings_frame(owner) == {"type": SETTINGS_FRAME, "project_id": project}
        assert SETTINGS_FRAME not in _types(_quiet(reader, 0.5))
        assert project not in [item.get("project_id") for item in _quiet(unrelated, 0.5)]


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_stage_edit_sends_settings_changed_locally(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project, _ticket = board
    _hold_scanner(monkeypatch)
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        stages = client.get(f"/v1/projects/{project}/factory", headers=AS_ALICE).json()["stages"]
        renamed = [dict(stage) for stage in stages["stages"]]
        renamed[0]["name"] = "Renamed by a stage edit"
        app.state.factory.settings.update_stages(
            project,
            actor=EventActor(user_id=ALICE),
            actor_level=None,
            moves={},
            document={"stages": renamed},
        )
        assert _settings_frame(owner) == {"type": SETTINGS_FRAME, "project_id": project}


@pytest.mark.usefixtures("factory_fast_rescan")
def test_other_server_settings_write_reaches_owner_through_the_shared_scanner(
    board: Any, db_uri: str
) -> None:
    _app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    with (
        client.websocket_connect(_path(project), headers=AS_ALICE) as owner,
        client.websocket_connect(_path(project), headers=AS_BOB) as reader,
    ):
        _watch(owner, ["settings"])
        _watch(reader, ["settings"])
        # Drain the owner's first-read baseline, so only the remote write below is left to find.
        _settings_frame(owner)
        _remote_mandate(db_uri, project, "Written elsewhere")
        assert _settings_frame(owner) == {"type": SETTINGS_FRAME, "project_id": project}
        assert SETTINGS_FRAME not in _types(_quiet(reader, 0.5))


@pytest.mark.usefixtures("factory_fast_rescan")
@pytest.mark.parametrize("root", [False, True])
def test_sockets_that_did_not_opt_in_get_no_change_frames_and_no_scan_reads(
    board: Any, db_uri: str, root: bool
) -> None:
    app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    with client.websocket_connect(_path(project, root=root), headers=AS_ALICE) as owner:
        # A root-route socket may ask, but it never gets change frames.
        _watch(owner, ["settings"] if root else [])
        _local_mandate(app, project, "Not opted in")
        with recorded_statements(db_uri) as statements:
            frames = _quiet(owner, 0.5)
        assert SETTINGS_FRAME not in _types(frames)
    assert not [sql for sql in statements if "FROM projects" in sql]


@pytest.mark.usefixtures("factory_fast_rescan")
def test_watch_acknowledges_only_the_change_kinds_it_accepts(board: Any, db_uri: str) -> None:
    _app, client, project, _ticket = board
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        assert _watch(owner, ["settings", "tickets"])["changes"] == ["settings"]
        assert _watch(owner, ["tickets"])["changes"] == []
    with client.websocket_connect(_path(project, root=True), headers=AS_ALICE) as root:
        assert "changes" not in _watch(root, ["settings"])


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_transferred_owner_loses_the_subscription_and_the_new_owner_gains_it(
    board: Any, db_uri: str
) -> None:
    app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    runtime = app.state.factory
    assert ticket_updates._owner_check(runtime, project, ALICE)
    assert not ticket_updates._owner_check(runtime, project, BOB)
    with client.websocket_connect(_path(project), headers=AS_ALICE) as former_owner:
        _watch(former_owner, ["settings"])
        # Drain the former owner's first-read baseline before the transfer.
        _settings_frame(former_owner)
        # Workspace 0 is the test workspace; the owner change is a plain row update.
        with Session(get_or_create_engine(db_uri)) as session:
            row = session.get(SqlProject, (0, project))
            assert row is not None
            row.user_id = BOB
            session.commit()
        # The scanner's next read ends the former owner's subscription.
        with pytest.raises(WebSocketDisconnect) as ended:
            for _ in range(10_000):
                receive_json_before(former_owner, time.monotonic() + DEADLINE_S)
        assert ended.value.code == status.WS_1000_NORMAL_CLOSURE
    assert not ticket_updates._owner_check(runtime, project, ALICE)
    with client.websocket_connect(_path(project), headers=AS_BOB) as new_owner:
        assert _watch(new_owner, ["settings"])["changes"] == ["settings"]
        runtime.settings.update(project, actor_user_id=BOB, changes={"mandate": "After transfer"})
        frame = _settings_frame(new_owner)
        assert frame == {"type": SETTINGS_FRAME, "project_id": project}


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_disconnected_socket_leaves_the_scanner_with_no_task(board: Any) -> None:
    app, client, project, _ticket = board
    scanner = ticket_updates._project_change_scanner_for(app.state)
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        _until(lambda: scanner.running)
    _until(lambda: not scanner._members and not scanner.running)


@pytest.mark.usefixtures("factory_fast_rescan")
def test_the_scanner_stops_reading_once_the_owners_factory_is_off(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project, _ticket = board
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        with recorded_statements(db_uri) as on_statements:
            time.sleep(0.5)
        assert any("FROM projects" in sql for sql in on_statements)
        # The owner's flag is an injected source; turning it off ends the subscription.
        monkeypatch.setattr(app.state.factory, "_enabled_for", lambda owner_id: False)
        time.sleep(0.2)
        with recorded_statements(db_uri) as off_statements:
            time.sleep(0.5)
        assert not [sql for sql in off_statements if "FROM projects" in sql]


@pytest.mark.usefixtures("factory_fast_rescan")
def test_deployment_wide_factory_off_ends_settings_subscriptions_and_stops_the_scanner(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project, _ticket = board
    scanner = ticket_updates._project_change_scanner_for(app.state)
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        _until(lambda: scanner.running)
        monkeypatch.setattr(app.state.factory, "_may_be_enabled", lambda: False)
        with (
            recorded_statements(db_uri) as statements,
            pytest.raises(WebSocketDisconnect) as closed,
        ):
            for _ in range(10_000):
                receive_json_before(owner, time.monotonic() + DEADLINE_S)
    assert closed.value.code == status.WS_1000_NORMAL_CLOSURE
    assert not [sql for sql in statements if "FROM projects" in sql]
    _until(lambda: not scanner._members and not scanner.running)


@pytest.mark.usefixtures("factory_fast_rescan")
def test_owner_sockets_are_all_notified_within_a_small_pass_budget(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ticket_updates, "SWEEP_SOCKETS_PER_PASS", 1)
    _app, client, project, _ticket = board
    with (
        client.websocket_connect(_path(project), headers=AS_ALICE) as first,
        client.websocket_connect(_path(project), headers=AS_ALICE) as second,
        client.websocket_connect(_path(project), headers=AS_ALICE) as third,
    ):
        sockets = (first, second, third)
        for socket in sockets:
            _watch(socket, ["settings"])
        # Each socket's first-read baseline frame.
        for socket in sockets:
            _settings_frame(socket)
        _remote_mandate(db_uri, project, "Fan out")
        for socket in sockets:
            frame = _settings_frame(socket)
            assert frame == {"type": SETTINGS_FRAME, "project_id": project}


@pytest.mark.usefixtures("factory_fast_rescan")
def test_every_project_is_read_when_only_one_is_read_per_pass(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ticket_updates, "SWEEP_PROJECTS_PER_PASS", 1)
    # One queued project and one socket per pass: the backlog drains across passes.
    monkeypatch.setattr(ticket_updates, "SWEEP_SOCKETS_PER_PASS", 1)
    _app, client, first_project, _ticket = board
    projects = [first_project]
    for name in ("Second", "Third"):
        response = client.post("/v1/projects", json={"name": name}, headers=AS_ALICE)
        assert response.status_code == 200, response.text
        projects.append(response.json()["id"])
        SqlAlchemyFactorySettingsStore(db_uri).update(
            projects[-1], actor_user_id=ALICE, changes={"enabled": True}
        )
    with (
        client.websocket_connect(_path(projects[0]), headers=AS_ALICE) as one,
        client.websocket_connect(_path(projects[1]), headers=AS_ALICE) as two,
        client.websocket_connect(_path(projects[2]), headers=AS_ALICE) as three,
    ):
        sockets = (one, two, three)
        for socket, project in zip(sockets, projects, strict=True):
            _watch(socket, ["settings"])
            _settings_frame(socket)
        for project in projects:
            _remote_mandate(db_uri, project, "Rotated")
        for socket, project in zip(sockets, projects, strict=True):
            frame = _settings_frame(socket)
            assert frame == {"type": SETTINGS_FRAME, "project_id": project}


def test_a_burst_of_hints_yields_one_frame_per_gap() -> None:
    async def run() -> None:
        runtime = Mock()
        runtime.on_ticket_activity.return_value = lambda: None
        runtime.on_settings_changed.return_value = lambda: None
        project = "00000000000000000000000000000001"
        tickets = ticket_updates.SocketTickets(runtime, ALICE, project_id=project)
        tickets.set_changes(["settings"])
        hint = SettingsHint(current_workspace_id(), project)
        for _ in range(5):
            tickets._settings_changed(hint)
        ready, _wait = tickets.take_project_changes(now=100.0)
        assert ready == ["settings"]
        for _ in range(3):
            tickets._settings_changed(hint)
        ready, wait = tickets.take_project_changes(now=100.5)
        assert ready == []
        assert wait == pytest.approx(ticket_updates.PROJECT_CHANGE_GAP_S - 0.5)
        ready, _wait = tickets.take_project_changes(now=101.0)
        assert ready == ["settings"]
        ready, _wait = tickets.take_project_changes(now=105.0)
        assert ready == []
        tickets.close()

    asyncio.run(run())


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_reader_without_ownership_gets_no_settings_subscription(board: Any, db_uri: str) -> None:
    _app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    scanner = ticket_updates._project_change_scanner_for(_app.state)
    with client.websocket_connect(_path(project), headers=AS_BOB) as reader:
        assert _watch(reader, ["settings"])["changes"] == []
        with recorded_statements(db_uri) as statements:
            frames = _quiet(reader, 0.5)
        assert SETTINGS_FRAME not in _types(frames)
    assert not [sql for sql in statements if "FROM projects" in sql]
    assert not scanner._members


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_nonexistent_project_joins_no_scanner_rotation(board: Any) -> None:
    app, client, _project, _ticket = board
    scanner = ticket_updates._project_change_scanner_for(app.state)
    missing = uuid.uuid4().hex
    with client.websocket_connect(_path(missing), headers=AS_ALICE) as socket:
        assert _watch(socket, ["settings"])["changes"] == []
    assert not scanner._members


@pytest.mark.usefixtures("factory_fast_rescan")
def test_an_inactive_project_closes_its_owner_socket(board: Any, db_uri: str) -> None:
    app, client, project, _ticket = board
    scanner = ticket_updates._project_change_scanner_for(app.state)
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        _until(lambda: scanner.running)
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project, actor_user_id=ALICE, changes={"enabled": False}
        )
        with pytest.raises(WebSocketDisconnect) as closed:
            for _ in range(50):
                receive_json_before(owner, time.monotonic() + DEADLINE_S)
    assert closed.value.code == status.WS_1000_NORMAL_CLOSURE
    _until(lambda: not scanner._members and not scanner.running)


@pytest.mark.usefixtures("factory_fast_rescan")
def test_an_operational_failure_closes_and_the_reconnect_delivers_the_change(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project, _ticket = board
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        _settings_frame(owner)

        def unreadable(self: Any, project_id: str) -> None:
            raise RuntimeError("injected database failure")

        monkeypatch.setattr(factory_runtime._ProjectReader, "get", unreadable)
        _local_mandate(app, project, "Changed during the failure")
        with pytest.raises(WebSocketDisconnect) as failed:
            for _ in range(50):
                receive_json_before(owner, time.monotonic() + DEADLINE_S)
        assert failed.value.code == status.WS_1011_INTERNAL_ERROR
        monkeypatch.undo()
    with client.websocket_connect(_path(project), headers=AS_ALICE) as again:
        assert _watch(again, ["settings"])["changes"] == ["settings"]
    stored = client.get(f"/v1/projects/{project}/factory", headers=AS_ALICE).json()
    assert stored["mandate"] == "Changed during the failure"
