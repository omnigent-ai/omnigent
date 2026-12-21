"""Settings change frames on the per-project updates socket."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import Mock

import pytest

import omnigent.factory.ticket_updates as ticket_updates
from omnigent.db.db_models import current_workspace_id
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.runtime import SettingsHint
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
def test_owner_gets_local_settings_frame_and_reader_gets_none(board: Any, db_uri: str) -> None:
    app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    with (
        client.websocket_connect(_path(project), headers=AS_ALICE) as owner,
        client.websocket_connect(_path(project), headers=AS_BOB) as reader,
    ):
        _watch(owner, ["settings"])
        _watch(reader, ["settings"])
        _local_mandate(app, project, "Synthetic mandate")
        frame = _recv_until(owner, {SETTINGS_FRAME}, deadline=time.monotonic() + DEADLINE_S)
        assert frame == {"type": SETTINGS_FRAME, "project_id": project}
        assert SETTINGS_FRAME not in _types(_quiet(reader, 0.5))


@pytest.mark.usefixtures("factory_fast_rescan")
def test_other_server_settings_write_reaches_owner_through_the_shared_scanner(
    board: Any, db_uri: str
) -> None:
    # The owner's first scan has no baseline; a write before it must still reach the owner.
    _app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    with (
        client.websocket_connect(_path(project), headers=AS_ALICE) as owner,
        client.websocket_connect(_path(project), headers=AS_BOB) as reader,
    ):
        _watch(owner, ["settings"])
        _watch(reader, ["settings"])
        _remote_mandate(db_uri, project, "Written elsewhere")
        frame = _recv_until(owner, {SETTINGS_FRAME}, deadline=time.monotonic() + DEADLINE_S)
        assert frame == {"type": SETTINGS_FRAME, "project_id": project}
        assert SETTINGS_FRAME not in _types(_quiet(reader, 0.5))


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_ticket_write_does_no_send_work_for_a_settings_only_socket(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    checks: list[str] = []
    original = ticket_updates._owner_may_receive

    def counted(runtime: Any, project_id: str, user_id: str | None) -> bool:
        checks.append(project_id)
        return original(runtime, project_id, user_id)

    monkeypatch.setattr(ticket_updates, "_owner_may_receive", counted)
    with client.websocket_connect(_path(project), headers=AS_BOB) as reader:
        _watch(reader, ["settings"])
        response = client.post(
            f"/v1/projects/{project}/tickets", json={"title": "Unwatched"}, headers=AS_ALICE
        )
        assert response.status_code == 200, response.text
        assert set(_types(_quiet(reader, 0.5))) <= {"heartbeat", "snapshot"}
    assert checks == []


@pytest.mark.usefixtures("factory_fast_rescan")
@pytest.mark.parametrize("root", [False, True])
def test_sockets_that_did_not_opt_in_get_no_change_frames_and_no_scan_reads(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, root: bool
) -> None:
    app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    reads: list[str] = []
    original = ticket_updates._read_settings_state

    def counted(runtime: Any, project_id: str, reader: Any) -> Any:
        reads.append(project_id)
        return original(runtime, project_id, reader)

    monkeypatch.setattr(ticket_updates, "_read_settings_state", counted)
    with client.websocket_connect(_path(project, root=root), headers=AS_ALICE) as owner:
        # A root-route socket may ask, but it never gets change frames.
        _watch(owner, ["settings"] if root else [])
        _local_mandate(app, project, "Not opted in")
        assert SETTINGS_FRAME not in _types(_quiet(owner, 0.5))
    assert reads == []


@pytest.mark.usefixtures("factory_fast_rescan")
def test_watch_acknowledges_only_the_change_kinds_it_accepts(board: Any, db_uri: str) -> None:
    _app, client, project, _ticket = board
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        assert _watch(owner, ["settings", "tickets"])["changes"] == ["settings"]
        assert _watch(owner, ["tickets"])["changes"] == []
    with client.websocket_connect(_path(project, root=True), headers=AS_ALICE) as root:
        assert "changes" not in _watch(root, ["settings"])


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_transferred_owner_stops_getting_settings_frames(board: Any, db_uri: str) -> None:
    app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    runtime = app.state.factory
    assert ticket_updates._owner_may_receive(runtime, project, ALICE)
    assert not ticket_updates._owner_may_receive(runtime, project, BOB)
    with (
        client.websocket_connect(_path(project), headers=AS_ALICE) as former_owner,
        client.websocket_connect(_path(project), headers=AS_BOB) as new_owner,
    ):
        _watch(former_owner, ["settings"])
        _watch(new_owner, ["settings"])
        # Workspace 0 is the test workspace; the owner change is a plain row update.
        from sqlalchemy.orm import Session

        from omnigent.db.db_models import SqlProject
        from omnigent.db.utils import get_or_create_engine

        with Session(get_or_create_engine(db_uri)) as session:
            row = session.get(SqlProject, (0, project))
            assert row is not None
            row.user_id = BOB
            session.commit()
        runtime.settings.update(project, actor_user_id=BOB, changes={"mandate": "After transfer"})
        frame = _recv_until(new_owner, {SETTINGS_FRAME}, deadline=time.monotonic() + DEADLINE_S)
        assert frame == {"type": SETTINGS_FRAME, "project_id": project}
        assert SETTINGS_FRAME not in _types(_quiet(former_owner, 0.5))
    assert not ticket_updates._owner_may_receive(runtime, project, ALICE)


@pytest.mark.usefixtures("factory_fast_rescan")
def test_another_projects_socket_gets_no_settings_frames(board: Any, db_uri: str) -> None:
    app, client, project, _ticket = board
    response = client.post("/v1/projects", json={"name": "Other"}, headers=AS_ALICE)
    assert response.status_code == 200, response.text
    other = response.json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        other, actor_user_id=ALICE, changes={"enabled": True}
    )
    with (
        client.websocket_connect(_path(project), headers=AS_ALICE) as watched,
        client.websocket_connect(_path(other), headers=AS_ALICE) as unrelated,
    ):
        _watch(watched, ["settings"])
        _watch(unrelated, ["settings"])
        _local_mandate(app, project, "Only this project")
        frame = _recv_until(watched, {SETTINGS_FRAME}, deadline=time.monotonic() + DEADLINE_S)
        assert frame == {"type": SETTINGS_FRAME, "project_id": project}
        # The unrelated socket may get its own project's first-read baseline, never this one's.
        assert project not in [frame.get("project_id") for frame in _quiet(unrelated, 0.5)]


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_disconnected_socket_leaves_the_scanner_with_no_task(board: Any) -> None:
    app, client, project, _ticket = board
    scanner = ticket_updates._project_change_scanner_for(app.state)
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        _until(lambda: scanner.running)
    _until(lambda: not scanner._members and not scanner.running)


@pytest.mark.usefixtures("factory_fast_rescan")
def test_the_scanner_stops_reading_once_factory_is_off_for_the_owner(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project, _ticket = board
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        with recorded_statements(db_uri) as on_statements:
            time.sleep(0.5)
        assert any("FROM projects" in sql for sql in on_statements)
        monkeypatch.setattr(app.state.factory, "enabled_for", lambda owner_id: False)
        time.sleep(0.2)
        with recorded_statements(db_uri) as off_statements:
            time.sleep(0.5)
        assert not [sql for sql in off_statements if "FROM projects" in sql]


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
            _recv_until(socket, {SETTINGS_FRAME}, deadline=time.monotonic() + DEADLINE_S)
        _remote_mandate(db_uri, project, "Fan out")
        for socket in sockets:
            frame = _recv_until(socket, {SETTINGS_FRAME}, deadline=time.monotonic() + DEADLINE_S)
            assert frame == {"type": SETTINGS_FRAME, "project_id": project}


@pytest.mark.usefixtures("factory_fast_rescan")
def test_every_project_is_read_when_only_one_is_read_per_pass(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ticket_updates, "SWEEP_PROJECTS_PER_PASS", 1)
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
            _recv_until(socket, {SETTINGS_FRAME}, deadline=time.monotonic() + DEADLINE_S)
        for project in projects:
            _remote_mandate(db_uri, project, "Rotated")
        for socket, project in zip(sockets, projects, strict=True):
            frame = _recv_until(socket, {SETTINGS_FRAME}, deadline=time.monotonic() + DEADLINE_S)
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
