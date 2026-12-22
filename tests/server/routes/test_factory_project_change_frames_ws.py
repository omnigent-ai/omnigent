"""Settings change frames on the per-project updates socket, for writes on this server."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import threading
import time
from collections.abc import Iterator
from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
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


def _key(app: Any, project: str) -> tuple[int, str]:
    return (current_workspace_id(), project)


class _DatabaseFaults:
    """Faults for the project reads a worker thread runs, injected at the engine's cursor.

    The reader, its session and the store code run unchanged. The test thread's own writes are
    never faulted, so the test controls only the server's reads. ``hold`` makes the next such
    read wait at a barrier: it sets ``entered`` and resumes once the test sets ``release``.
    """

    def __init__(self) -> None:
        self.test_thread = threading.get_ident()
        self.fail = False
        self.hold = False
        self.entered = threading.Event()
        self.release = threading.Event()

    def before_cursor_execute(
        self, conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: bool
    ) -> None:
        if threading.get_ident() == self.test_thread or "FROM projects" not in statement:
            return
        if self.fail:
            raise OperationalError(statement, parameters, Exception("injected database failure"))
        if self.hold:
            self.hold = False
            self.entered.set()
            self.release.wait(DEADLINE_S)


@contextlib.contextmanager
def _database_faults(db_uri: str) -> Iterator[_DatabaseFaults]:
    engine = get_or_create_engine(db_uri)
    faults = _DatabaseFaults()
    event.listen(engine, "before_cursor_execute", faults.before_cursor_execute)
    try:
        yield faults
    finally:
        event.remove(engine, "before_cursor_execute", faults.before_cursor_execute)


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
    registry = app.state.factory_settings_dispatch._subscribers
    with (
        client.websocket_connect(_path(project), headers=AS_ALICE) as owner,
        client.websocket_connect(_path(project), headers=AS_BOB) as reader,
        client.websocket_connect(_path(other), headers=AS_ALICE) as unrelated,
        client.websocket_connect(_path(project), headers=AS_ALICE) as plain,
    ):
        _watch(owner, ["settings"])
        _watch(unrelated, ["settings"])
        reader.send_json({"type": "watch", "session_ids": []})
        _recv_until(reader, {"snapshot"}, deadline=time.monotonic() + DEADLINE_S)
        plain.send_json({"type": "watch", "session_ids": []})
        _recv_until(plain, {"snapshot"}, deadline=time.monotonic() + DEADLINE_S)
        # Each project's registration holds only its own admitted socket.
        assert len(registry[_key(app, project)]) == 1
        assert len(registry[_key(app, other)]) == 1
        # Idle: no writes, no statements, and no frames for the sockets that didn't opt in.
        with recorded_statements(db_uri) as idle:
            _quiet(owner, 0.5)
            assert SETTINGS_FRAME not in _types(_quiet(plain, 0.5))
        assert idle == []
        # A refused write sends nothing: a stale expected config rolls it back.
        with pytest.raises(OmnigentError):
            app.state.factory.settings.update(
                project,
                actor_user_id=ALICE,
                changes={"mandate": "Never stored"},
                expected_config={"stale": True},
            )
        assert SETTINGS_FRAME not in _types(_quiet(owner, 0.5))
        # The successful write still reaches its owner, and only its owner and project.
        _local_mandate(app, project, "Synthetic mandate")
        assert _settings_frame(owner) == {"type": SETTINGS_FRAME, "project_id": project}
        assert SETTINGS_FRAME not in _types(_quiet(reader, 0.5))
        assert SETTINGS_FRAME not in _types(_quiet(plain, 0.5))
        assert project not in [item.get("project_id") for item in _quiet(unrelated, 0.5)]
    # Closing removes the registrations.
    assert _key(app, project) not in registry
    assert _key(app, other) not in registry


@pytest.mark.usefixtures("factory_fast_rescan")
@pytest.mark.parametrize("writer", ["stage_edit", "retirement"])
def test_a_writer_outside_update_sends_settings_changed_locally(
    board: Any, db_uri: str, writer: str
) -> None:
    app, client, project, _ticket = board
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        if writer == "stage_edit":
            stages = client.get(f"/v1/projects/{project}/factory", headers=AS_ALICE).json()[
                "stages"
            ]
            renamed = [dict(stage) for stage in stages["stages"]]
            renamed[0]["name"] = "Renamed by a stage edit"
            app.state.factory.settings.update_stages(
                project,
                actor=EventActor(user_id=ALICE),
                actor_level=None,
                moves={},
                document={"stages": renamed},
            )
        else:
            identity = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
                project, actor_user_id=ALICE, name="Docs"
            )
            app.state.factory.settings.set_retired(
                project,
                identity.id,
                actor_user_id=ALICE,
                retirement={"retired_at": 1, "reason": "Done"},
            )
        assert _settings_frame(owner) == {"type": SETTINGS_FRAME, "project_id": project}


@pytest.mark.usefixtures("factory_fast_rescan")
@pytest.mark.parametrize("root", [True])
def test_a_root_watch_never_becomes_a_settings_subscription(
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
    board: Any, db_uri: str
) -> None:
    app, client, project, _ticket = board
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        with _database_faults(db_uri) as faults:
            faults.fail = True
            _local_mandate(app, project, "Changed during the failure")
            assert _closed_code(owner) == status.WS_1011_INTERNAL_ERROR
    with client.websocket_connect(_path(project), headers=AS_ALICE) as again:
        _watch(again, ["settings"])
        _local_mandate(app, project, "Written after reconnect")
        assert _settings_frame(again) == {"type": SETTINGS_FRAME, "project_id": project}


@pytest.mark.usefixtures("factory_fast_rescan")
def test_an_operational_admission_failure_closes_with_1011(
    board: Any, db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    _app, client, project, _ticket = board
    with _database_faults(db_uri) as faults:
        faults.fail = True
        with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
            owner.send_json({"type": "watch", "session_ids": [], "changes": ["settings"]})
            assert _closed_code(owner) == status.WS_1011_INTERNAL_ERROR
    # The close is logged with the failed read, not the subscription end that carried it.
    [record] = [
        record
        for record in caplog.records
        if record.name == ticket_updates.__name__ and "settings subscription" in record.message
    ]
    assert record.exc_info is not None
    assert not isinstance(record.exc_info[1], ticket_updates.ProjectSubscriptionEnded)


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
        assert tickets.ready_project_changes(100.0) == [("settings", 5)]
        tickets.sent_project_change("settings", 5, 100.0)
        for _ in range(3):
            tickets.settings_written(hint)
        assert tickets.ready_project_changes(100.5) == []
        assert tickets._gap_deadline == pytest.approx(101.0)
        assert tickets.ready_project_changes(101.0) == [("settings", 3)]
        tickets.sent_project_change("settings", 3, 101.0)
        assert tickets.ready_project_changes(105.0) == []
        tickets.close()

    asyncio.run(run())


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_settings_subscription_ignores_ticket_interests_and_reads_no_tickets(
    board: Any, db_uri: str
) -> None:
    app, client, project, ticket = board
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        _watch(owner, ["settings"])
        owner.send_json(
            {
                "type": "watch",
                "session_ids": [],
                "tickets": [{"project_id": project, "ticket_id": ticket}],
                "changes": [],
            }
        )
        with recorded_statements(db_uri) as statements:
            _recv_until(owner, {"snapshot"}, deadline=time.monotonic() + DEADLINE_S)
            frames = _quiet(owner, 0.5)
        assert not [sql for sql in statements if "project_tickets" in sql]
        assert "ticket_activity" not in _types(frames)
        _local_mandate(app, project, "Still subscribed")
        assert _settings_frame(owner) == {"type": SETTINGS_FRAME, "project_id": project}


@pytest.mark.usefixtures("factory_fast_rescan")
def test_a_ticket_socket_cannot_subscribe_to_settings_and_its_ticket_watch_keeps_working(
    board: Any,
) -> None:
    app, client, project, ticket = board
    registry = app.state.factory_settings_dispatch._subscribers
    with client.websocket_connect(_path(project), headers=AS_ALICE) as owner:
        owner.send_json(
            {
                "type": "watch",
                "session_ids": [],
                "tickets": [{"project_id": project, "ticket_id": ticket}],
            }
        )
        _recv_until(owner, {"snapshot"}, deadline=time.monotonic() + DEADLINE_S)
        owner.send_json({"type": "watch", "session_ids": [], "changes": ["settings"]})
        _recv_until(owner, {"snapshot"}, deadline=time.monotonic() + DEADLINE_S)
        # Not registered: a ticket socket is never a settings subscription.
        assert _key(app, project) not in registry
        _local_mandate(app, project, "Not for a ticket socket")
        assert SETTINGS_FRAME not in _types(_quiet(owner, 0.5))
        # The ticket watch still delivers activity.
        response = client.post(
            f"/v1/projects/{project}/tickets/{ticket}/comments",
            json={"text": "Ticket activity while watched"},
            headers=AS_ALICE,
        )
        assert response.status_code == 200, response.text
        assert _recv_until(owner, {"ticket_activity"}, deadline=time.monotonic() + DEADLINE_S)


@pytest.mark.usefixtures("factory_fast_rescan")
def test_two_writes_inside_one_gap_send_a_second_frame_after_the_gap(
    board: Any, db_uri: str
) -> None:
    app, client, project, _ticket = board
    with (
        _database_faults(db_uri) as faults,
        client.websocket_connect(_path(project), headers=AS_ALICE) as owner,
    ):
        _watch(owner, ["settings"])
        faults.hold = True
        _local_mandate(app, project, "First")
        # The first frame's ownership read is held at the barrier; the second write commits now.
        assert faults.entered.wait(DEADLINE_S)
        _local_mandate(app, project, "Second, during the held ownership check")
        faults.release.set()
        assert _settings_frame(owner) == {"type": SETTINGS_FRAME, "project_id": project}
        first_at = time.monotonic()
        assert _settings_frame(owner) == {"type": SETTINGS_FRAME, "project_id": project}
        second_at = time.monotonic()
        # The gap runs from the first frame's transmission, so the second frame waits for it.
        assert second_at - first_at >= ticket_updates.PROJECT_CHANGE_GAP_S - 0.2
        # No third write, and no third frame.
        assert SETTINGS_FRAME not in _types(_quiet(owner, 1.5))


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


def test_a_dispatch_walks_a_project_in_batches_and_restarts_once_per_hint() -> None:
    async def run() -> None:
        runtime = Mock()
        runtime.on_ticket_activity.return_value = lambda: None
        runtime.on_settings_changed.return_value = lambda: None
        project = "00000000000000000000000000000002"
        key = (current_workspace_id(), project)
        dispatch = ticket_updates.SettingsDispatch()
        visits = [0] * 128
        steps: list[int] = []
        counted = [0]
        original_step = dispatch._step

        def counted_step(walk: Any, hint: Any) -> None:
            before = counted[0]
            original_step(walk, hint)
            steps.append(counted[0] - before)

        dispatch._step = counted_step  # type: ignore[method-assign]
        for index in range(len(visits)):
            socket = ticket_updates.SocketTickets(runtime, ALICE, project_id=project)
            socket.set_changes(["settings"])

            def visit(hint: Any, index: int = index) -> None:
                visits[index] += 1
                counted[0] += 1

            socket.settings_written = visit  # type: ignore[method-assign]
            dispatch.add(socket, key)
        dispatch._dispatch(SettingsHint(current_workspace_id(), project))
        # A second hint arrives while the first walk is in progress.
        dispatch._dispatch(SettingsHint(current_workspace_id(), project))
        for _ in range(20):
            await asyncio.sleep(0)
        assert steps and max(steps) <= ticket_updates.SETTINGS_DISPATCH_BATCH
        assert visits == [2] * len(visits)

    asyncio.run(run())
