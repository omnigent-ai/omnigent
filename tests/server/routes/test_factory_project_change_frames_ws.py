"""Project change frames (settings and tickets) on the per-project updates socket."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session

import omnigent.factory.ticket_updates as ticket_updates
from omnigent.db.db_models import SqlProject, current_workspace_id
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.runtime import SettingsHint
from omnigent.server.auth import LEVEL_READ
from tests._helpers.websocket import receive_json_before
from tests.server.routes import test_factory_ticket_updates_ws as ticket_socket_tests
from tests.server.routes.test_session_updates_ws import _recv_until
from tests.server.routes.test_session_updates_ws import fast_rescan as fast_rescan
from tests.server.test_factory_access import AS_ALICE, AS_BOB, _shares
from tests.server.test_project_access_provider import ALICE, BOB

board = ticket_socket_tests.board
factory_fast_rescan = ticket_socket_tests.factory_fast_rescan

SETTINGS_FRAME = "settings_changed"
TICKETS_FRAME = "tickets_changed"


def _quiet(socket: Any, seconds: float) -> list[dict[str, Any]]:
    """Frames received over *seconds*; the window's end is not an error."""
    frames: list[dict[str, Any]] = []
    deadline = time.monotonic() + seconds
    while True:
        try:
            frames.append(receive_json_before(socket, deadline))
        except TimeoutError:
            return frames


def _watch(socket: Any, changes: list[str], tickets: list[dict[str, str]] | None = None) -> None:
    message: dict[str, Any] = {"type": "watch", "session_ids": [], "changes": changes}
    if tickets is not None:
        message["tickets"] = tickets
    socket.send_json(message)
    snapshot = _recv_until(socket, {"snapshot"}, deadline=time.monotonic() + 15)
    assert snapshot["items"] == []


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


@pytest.mark.usefixtures("factory_fast_rescan")
def test_owner_gets_local_settings_frame_and_reader_gets_none(board: Any, db_uri: str) -> None:
    app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    with (
        client.websocket_connect(_path(project), headers=AS_ALICE) as owner,
        client.websocket_connect(_path(project), headers=AS_BOB) as reader,
    ):
        _watch(owner, ["settings"])
        _watch(reader, ["settings", "tickets"])
        _local_mandate(app, project, "Synthetic mandate")
        frame = _recv_until(owner, {SETTINGS_FRAME}, deadline=time.monotonic() + 15)
        assert frame == {"type": SETTINGS_FRAME, "project_id": project}
        response = client.post(
            f"/v1/projects/{project}/tickets", json={"title": "Second"}, headers=AS_ALICE
        )
        assert response.status_code == 200, response.text
        received = _types(_quiet(reader, 0.5))
        assert TICKETS_FRAME in received
        assert SETTINGS_FRAME not in received


@pytest.mark.usefixtures("factory_fast_rescan")
def test_other_server_settings_write_reaches_owner_through_the_shared_scanner(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    scanner = ticket_updates._project_change_scanner_for(app.state)
    with (
        client.websocket_connect(_path(project), headers=AS_ALICE) as owner,
        client.websocket_connect(_path(project), headers=AS_BOB) as reader,
    ):
        _watch(owner, ["settings"])
        _watch(reader, ["settings"])
        # The scanner's first read only sets the baseline, so the write must come after it.
        _until(lambda: bool(scanner._digests))
        # A store with no hook stands in for a write on another server.
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project, actor_user_id=ALICE, changes={"mandate": "Written elsewhere"}
        )
        frame = _recv_until(owner, {SETTINGS_FRAME}, deadline=time.monotonic() + 15)
        assert frame == {"type": SETTINGS_FRAME, "project_id": project}
        assert SETTINGS_FRAME not in _types(_quiet(reader, 0.5))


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
        _watch(owner, ["settings", "tickets"] if root else [])
        _local_mandate(app, project, "Not opted in")
        assert not {SETTINGS_FRAME, TICKETS_FRAME} & set(_types(_quiet(owner, 0.5)))
    assert reads == []


@pytest.mark.usefixtures("factory_fast_rescan")
def test_tickets_changed_reaches_a_reader_for_unwatched_ticket_writes(
    board: Any, db_uri: str
) -> None:
    _app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    with client.websocket_connect(_path(project), headers=AS_BOB) as reader:
        _watch(reader, ["tickets"])
        response = client.post(
            f"/v1/projects/{project}/tickets", json={"title": "Unwatched"}, headers=AS_ALICE
        )
        assert response.status_code == 200, response.text
        frame = _recv_until(reader, {TICKETS_FRAME}, deadline=time.monotonic() + 15)
        assert frame == {"type": TICKETS_FRAME, "project_id": project}


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_revoked_reader_gets_no_ticket_changes(board: Any, db_uri: str) -> None:
    _app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    with client.websocket_connect(_path(project), headers=AS_BOB) as reader:
        _watch(reader, ["tickets"])
        _shares(db_uri, project, None)
        response = client.post(
            f"/v1/projects/{project}/tickets", json={"title": "After revoke"}, headers=AS_ALICE
        )
        assert response.status_code == 200, response.text
        assert TICKETS_FRAME not in _types(_quiet(reader, 0.5))


def test_access_is_checked_at_send_time_for_each_kind(board: Any, db_uri: str) -> None:
    app, _client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    runtime = app.state.factory
    assert ticket_updates._change_allowed(runtime, project, ALICE, "settings")
    assert not ticket_updates._change_allowed(runtime, project, BOB, "settings")
    assert ticket_updates._change_allowed(runtime, project, BOB, "tickets")
    _shares(db_uri, project, None)
    assert not ticket_updates._change_allowed(runtime, project, BOB, "tickets")


@pytest.mark.usefixtures("factory_fast_rescan")
def test_the_scanner_reads_each_project_once_per_tick_for_all_its_sockets(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    scans = 0
    reads = 0
    original_scan = ticket_updates.ProjectChangeScanner.scan
    original_read = ticket_updates._read_settings_state

    async def counted_scan(self: Any) -> None:
        nonlocal scans
        scans += 1
        await original_scan(self)

    def counted_read(runtime: Any, project_id: str, reader: Any) -> Any:
        nonlocal reads
        reads += 1
        return original_read(runtime, project_id, reader)

    monkeypatch.setattr(ticket_updates.ProjectChangeScanner, "scan", counted_scan)
    monkeypatch.setattr(ticket_updates, "_read_settings_state", counted_read)
    with (
        client.websocket_connect(_path(project), headers=AS_ALICE) as first,
        client.websocket_connect(_path(project), headers=AS_ALICE) as second,
        client.websocket_connect(_path(project), headers=AS_ALICE) as third,
    ):
        for socket in (first, second, third):
            _watch(socket, ["settings"])
        _until(lambda: scans >= 4, seconds=15)
        assert scans - 1 <= reads <= scans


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
def test_a_transferred_owner_stops_getting_settings_frames(board: Any, db_uri: str) -> None:
    app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    with (
        client.websocket_connect(_path(project), headers=AS_ALICE) as former_owner,
        client.websocket_connect(_path(project), headers=AS_BOB) as new_owner,
    ):
        _watch(former_owner, ["settings"])
        _watch(new_owner, ["settings"])
        # Workspace 0 is the test workspace; the owner change is a plain row update.
        with Session(get_or_create_engine(db_uri)) as session:
            row = session.get(SqlProject, (0, project))
            assert row is not None
            row.user_id = BOB
            session.commit()
        app.state.factory.settings.update(
            project, actor_user_id=BOB, changes={"mandate": "After transfer"}
        )
        frame = _recv_until(new_owner, {SETTINGS_FRAME}, deadline=time.monotonic() + 15)
        assert frame == {"type": SETTINGS_FRAME, "project_id": project}
        assert SETTINGS_FRAME not in _types(_quiet(former_owner, 0.5))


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
        frame = _recv_until(watched, {SETTINGS_FRAME}, deadline=time.monotonic() + 15)
        assert frame == {"type": SETTINGS_FRAME, "project_id": project}
        assert SETTINGS_FRAME not in _types(_quiet(unrelated, 0.5))
