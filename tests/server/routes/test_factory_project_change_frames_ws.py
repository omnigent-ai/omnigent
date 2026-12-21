"""Settings change frames on the per-project updates socket, for writes on this server."""

from __future__ import annotations

import asyncio
import dataclasses
import time
from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session
from starlette import status
from starlette.websockets import WebSocketDisconnect

import omnigent.factory.ticket_updates as ticket_updates
from omnigent.db.db_models import SqlProject, current_workspace_id
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.runtime import SettingsHint
from omnigent.factory.ticket_store import EventActor
from omnigent.factory.ticket_updates import SETTINGS_ENDED_CLOSE_CODE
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


def _watch(socket: Any, changes: list[str]) -> None:
    """Send a watch that opts in to *changes*, and wait for its acknowledgment."""
    socket.send_json({"type": "watch", "session_ids": [], "changes": changes})
    _recv_until(socket, {"snapshot"}, deadline=time.monotonic() + DEADLINE_S)


def _settings_frame(socket: Any) -> dict[str, Any]:
    """The next settings frame; the cap is high because heartbeats arrive while it waits."""
    return _recv_until(
        socket, {SETTINGS_FRAME}, max_frames=10_000, deadline=time.monotonic() + DEADLINE_S
    )


def _types(frames: list[dict[str, Any]]) -> list[str]:
    return [frame["type"] for frame in frames]


def _path(project: str, *, root: bool = False) -> str:
    return "/v1/factory/updates" if root else f"/v1/projects/{project}/factory/updates"


def _local_mandate(app: Any, project: str, text: str) -> None:
    app.state.factory.settings.update(project, actor_user_id=ALICE, changes={"mandate": text})


def _remote_mandate(db_uri: str, project: str, text: str) -> None:
    """A write with no hook, as another server would make it."""
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=ALICE, changes={"mandate": text}
    )


def _until(condition: Any, seconds: float = 10) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.02)


def _key(app: Any, project: str) -> tuple[int, str]:
    return (current_workspace_id(), project)


def _fail_project_reads(app: Any, project: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the project reader's database session, below its own project lookup."""
    app.state.factory.project(project, refresh_gate=False)
    reader = app.state.factory._stores["projects"]

    def unavailable(name: str) -> None:
        raise RuntimeError("injected database failure")

    monkeypatch.setattr(reader, "_session", unavailable)


def _closed_code(socket: Any) -> int:
    """Read until the server closes *socket*, and return the close code."""
    with pytest.raises(WebSocketDisconnect) as closed:
        for _ in range(10_000):
            receive_json_before(socket, time.monotonic() + DEADLINE_S)
    return closed.value.code


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_local_settings_write_reaches_only_its_owner_and_project(
    board: Any, db_uri: str
) -> None:
    app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    response = client.post("/v1/projects", json={"name": "Other"}, headers=AS_ALICE)
    assert response.status_code == 200, response.text
    other = response.json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        other, actor_user_id=ALICE, changes={"enabled": True}
    )
    with (
        client.websocket_connect(_path(project), headers=AS_ALICE) as owner,
        client.websocket_connect(_path(project), headers=AS_BOB) as reader,
        client.websocket_connect(_path(other), headers=AS_ALICE) as unrelated,
    ):
        _watch(owner, ["settings"])
        _watch(unrelated, ["settings"])
        reader.send_json({"type": "watch", "session_ids": []})
        _recv_until(reader, {"snapshot"}, deadline=time.monotonic() + DEADLINE_S)
        _local_mandate(app, project, "Synthetic mandate")
        assert _settings_frame(owner) == {"type": SETTINGS_FRAME, "project_id": project}
        assert SETTINGS_FRAME not in _types(_quiet(reader, 0.5))
        assert project not in [item.get("project_id") for item in _quiet(unrelated, 0.5)]


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_stage_edit_sends_settings_changed_locally(board: Any) -> None:
    app, client, project, _ticket = board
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
def test_a_retirement_sends_settings_changed_locally(board: Any, db_uri: str) -> None:
    app, client, project, _ticket = board
    identity = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project, actor_user_id=ALICE, name="Docs"
    )
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        app.state.factory.settings.set_retired(
            project,
            identity.id,
            actor_user_id=ALICE,
            retirement={"retired_at": 1, "reason": "Done"},
        )
        assert _settings_frame(owner) == {"type": SETTINGS_FRAME, "project_id": project}


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_settings_write_from_another_server_is_left_to_the_poll(board: Any, db_uri: str) -> None:
    _app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        # A store with no hook stands in for a write made on another server.
        _remote_mandate(db_uri, project, "Written elsewhere")
        assert SETTINGS_FRAME not in _types(_quiet(owner, 0.5))


@pytest.mark.usefixtures("factory_fast_rescan")
@pytest.mark.parametrize("root", [False, True])
def test_sockets_that_did_not_opt_in_get_no_change_frames_and_no_reads(
    board: Any, db_uri: str, root: bool
) -> None:
    app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    with client.websocket_connect(_path(project, root=root), headers=AS_ALICE) as owner:
        # A root-route socket may ask, but it never gets change frames.
        message: dict[str, Any] = {"type": "watch", "session_ids": []}
        if root:
            message["changes"] = ["settings"]
        owner.send_json(message)
        assert _recv_until(owner, {"snapshot"}, deadline=time.monotonic() + DEADLINE_S) == {
            "type": "snapshot",
            "items": [],
        }
        _local_mandate(app, project, "Not opted in")
        with recorded_statements(db_uri) as statements:
            frames = _quiet(owner, 0.5)
        assert SETTINGS_FRAME not in _types(frames)
    assert not [sql for sql in statements if "FROM projects" in sql]


@pytest.mark.usefixtures("factory_fast_rescan")
def test_an_owner_socket_with_no_writes_issues_no_statements(board: Any, db_uri: str) -> None:
    _app, client, project, _ticket = board
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        with recorded_statements(db_uri) as statements:
            _quiet(owner, 0.5)
    assert statements == []


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_reader_without_ownership_is_refused_with_the_terminal_code(
    board: Any, db_uri: str
) -> None:
    app, client, project, _ticket = board
    _shares(db_uri, project, LEVEL_READ)
    with client.websocket_connect(_path(project), headers=AS_BOB) as reader:
        reader.send_json({"type": "watch", "session_ids": [], "changes": ["settings"]})
        assert _closed_code(reader) == SETTINGS_ENDED_CLOSE_CODE
    assert _key(app, project) not in app.state.factory_settings_dispatch._subscribers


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
        # Workspace 0 is the test workspace; the owner change is a plain row update.
        with Session(get_or_create_engine(db_uri)) as session:
            row = session.get(SqlProject, (0, project))
            assert row is not None
            row.user_id = BOB
            session.commit()
        with client.websocket_connect(_path(project), headers=AS_BOB) as new_owner:
            _watch(new_owner, ["settings"])
            runtime.settings.update(
                project, actor_user_id=BOB, changes={"mandate": "After transfer"}
            )
            assert _settings_frame(new_owner) == {"type": SETTINGS_FRAME, "project_id": project}
        # The former owner's next hint finds no ownership: no frame, and the subscription ends.
        runtime.settings.update(project, actor_user_id=BOB, changes={"mandate": "Later"})
        assert _closed_code(former_owner) == SETTINGS_ENDED_CLOSE_CODE


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_failed_send_closes_and_a_later_write_is_delivered_after_reconnect(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project, _ticket = board
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        _fail_project_reads(app, project, monkeypatch)
        _local_mandate(app, project, "Changed during the failure")
        assert _closed_code(owner) == status.WS_1011_INTERNAL_ERROR
        monkeypatch.undo()
    with client.websocket_connect(_path(project), headers=AS_ALICE) as again:
        _watch(again, ["settings"])
        _local_mandate(app, project, "Written after reconnect")
        assert _settings_frame(again) == {"type": SETTINGS_FRAME, "project_id": project}


@pytest.mark.usefixtures("factory_fast_rescan")
def test_an_operational_admission_failure_closes_with_1011(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project, _ticket = board
    _fail_project_reads(app, project, monkeypatch)
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        owner.send_json({"type": "watch", "session_ids": [], "changes": ["settings"]})
        assert _closed_code(owner) == status.WS_1011_INTERNAL_ERROR


@pytest.mark.usefixtures("factory_fast_rescan")
@pytest.mark.parametrize("scope", ["deployment", "owner"])
def test_factory_turned_off_ends_a_settings_subscription_at_its_heartbeat(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    app, client, project, _ticket = board
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        if scope == "deployment":
            # The deployment's flag set has no Factory: the same input the server reads live.
            monkeypatch.setattr(
                app.state,
                "feature_flags",
                dataclasses.replace(app.state.feature_flags, enabled_features=frozenset()),
            )
        else:
            # An owner's flag is resolved by the runtime's injected source.
            monkeypatch.setattr(app.state.factory, "_enabled_for", lambda owner_id: False)
        # The heartbeat finds Factory off in memory, so the end reads no project data.
        with recorded_statements(db_uri) as statements:
            assert _closed_code(owner) == SETTINGS_ENDED_CLOSE_CODE
    assert not [sql for sql in statements if "FROM projects" in sql]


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
            tickets.settings_written(hint)
        ready, _wait = tickets.take_project_changes(now=100.0)
        assert ready == ["settings"]
        for _ in range(3):
            tickets.settings_written(hint)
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
def test_a_watch_with_ticket_interests_ignores_settings_changes(board: Any, db_uri: str) -> None:
    app, client, project, ticket = board
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        owner.send_json(
            {
                "type": "watch",
                "session_ids": [],
                "tickets": [{"project_id": project, "ticket_id": ticket}],
                "changes": ["settings"],
            }
        )
        _recv_until(owner, {"snapshot"}, deadline=time.monotonic() + DEADLINE_S)
        assert _key(app, project) not in app.state.factory._settings_listeners
        _local_mandate(app, project, "Ignored on a combined watch")
        assert SETTINGS_FRAME not in _types(_quiet(owner, 0.5))


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_write_reaches_only_its_projects_registered_sockets(board: Any, db_uri: str) -> None:
    app, client, project, _ticket = board
    response = client.post("/v1/projects", json={"name": "Other"}, headers=AS_ALICE)
    assert response.status_code == 200, response.text
    other = response.json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        other, actor_user_id=ALICE, changes={"enabled": True}
    )
    registry = app.state.factory_settings_dispatch._subscribers
    with (
        client.websocket_connect(_path(project), headers=AS_ALICE) as watched,
        client.websocket_connect(_path(other), headers=AS_ALICE) as unrelated,
        client.websocket_connect(_path(project), headers=AS_ALICE) as plain,
    ):
        _watch(watched, ["settings"])
        _watch(unrelated, ["settings"])
        plain.send_json({"type": "watch", "session_ids": []})
        _recv_until(plain, {"snapshot"}, deadline=time.monotonic() + DEADLINE_S)
        # Each project's registration holds only its own admitted socket.
        assert len(registry[_key(app, project)]) == 1
        assert len(registry[_key(app, other)]) == 1
        _local_mandate(app, project, "Only this project")
        assert _settings_frame(watched) == {"type": SETTINGS_FRAME, "project_id": project}
        assert SETTINGS_FRAME not in _types(_quiet(plain, 0.5))
        assert project not in [item.get("project_id") for item in _quiet(unrelated, 0.5)]
    # Closing removes the registrations.
    assert _key(app, project) not in registry
    assert _key(app, other) not in registry


@pytest.mark.usefixtures("factory_fast_rescan")
def test_registering_and_removing_a_socket_does_not_touch_the_runtime_listener_list(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project, _ticket = board
    calls: list[str] = []
    original = app.state.factory.on_settings_changed

    def counted(listener: Any) -> Any:
        calls.append("registered")
        return original(listener)

    monkeypatch.setattr(app.state.factory, "on_settings_changed", counted)
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
    assert calls == []


@pytest.mark.usefixtures("factory_fast_rescan")
def test_an_owner_disabled_admission_closes_with_4020_and_reads_nothing(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project, _ticket = board
    monkeypatch.setattr(app.state.factory, "_enabled_for", lambda owner_id: False)
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        with recorded_statements(db_uri) as statements:
            owner.send_json({"type": "watch", "session_ids": [], "changes": ["settings"]})
            assert _closed_code(owner) == SETTINGS_ENDED_CLOSE_CODE
    assert statements == []


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_pending_hint_after_the_owner_is_disabled_sends_nothing_and_reads_nothing(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project, _ticket = board
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        monkeypatch.setattr(app.state.factory, "_enabled_for", lambda owner_id: False)
        # A hint with no write: the dispatch delivers it to the owner's socket.
        with recorded_statements(db_uri) as statements:
            app.state.factory.settings_hinted(project)
            assert _closed_code(owner) == SETTINGS_ENDED_CLOSE_CODE
    assert statements == []


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_cleanup_ends_the_owners_subscription_with_4020(board: Any) -> None:
    app, client, project, _ticket = board
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        app.state.factory.settings.disable_for_cleanup(project, actor_user_id=ALICE)
        assert _closed_code(owner) == SETTINGS_ENDED_CLOSE_CODE


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_rolled_back_settings_write_sends_nothing(board: Any) -> None:
    app, client, project, _ticket = board
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        # A stale expected config makes the write refuse under its lock, so it rolls back.
        with pytest.raises(OmnigentError):
            app.state.factory.settings.update(
                project,
                actor_user_id=ALICE,
                changes={"mandate": "Never stored"},
                expected_config={"stale": True},
            )
        assert SETTINGS_FRAME not in _types(_quiet(owner, 0.5))
