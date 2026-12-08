"""Guard reversible run retention, archive-only effects and bounded cross-workspace sweeps."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import event, insert

from omnigent.db.db_models import (
    SqlScheduledTaskRun,
    current_workspace_id,
    workspace_scope,
)
from omnigent.db.enum_codecs import encode_scheduled_task_run_status
from omnigent.host.frames import (
    HostHelloFrame,
    HostLaunchRunnerFrame,
    HostStatFrame,
    HostStopRunnerFrame,
    decode_host_frame,
)
from omnigent.runner.identity import token_bound_runner_id
from omnigent.runner.transports.ws_tunnel.frames import (
    HelloFrame,
    RequestFrame,
    ResponseBodyFrame,
    ResponseEndFrame,
    ResponseHeadFrame,
    decode_frame,
)
from omnigent.runtime import init as init_runtime
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes import sessions
from omnigent.server.routes._sessions import orchestration
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import (
    ARCHIVED_AT_LABEL_KEY,
    PINNED_LABEL_KEY,
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    family_pinned_label_key,
    pinned_label_key,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.server.helpers import build_agent_bundle
from tests.server.test_host_registry import FakeWebSocket

pytestmark = pytest.mark.asyncio


@dataclass
class _Clock:
    value: float = field(default_factory=time.time)

    def now(self) -> float:
        return self.value


@pytest.fixture
def setup(db_uri: str, tmp_path: Path):
    conversations = SqlAlchemyConversationStore(db_uri)
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    agents = SqlAlchemyAgentStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_id = uuid.uuid4().hex
    artifacts.put("automation/bundle", build_agent_bundle("automation-runner"))
    agents.create(agent_id, "automation-runner", "automation/bundle")
    cache = AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache")
    files = SqlAlchemyFileStore(db_uri)
    hosts = HostStore(db_uri)
    init_runtime(
        conversation_store=conversations,
        agent_store=agents,
        agent_cache=cache,
        file_store=files,
        artifact_store=artifacts,
    )
    app = create_app(
        agent_store=agents,
        conversation_store=conversations,
        file_store=files,
        artifact_store=artifacts,
        agent_cache=cache,
        scheduled_task_store=tasks,
        host_store=hosts,
        project_store=SqlAlchemyProjectStore(db_uri),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "-factory,-automations_v2"}),
    )
    app.state.retention_test_stores = {
        "agent_store": agents,
        "conversation_store": conversations,
        "file_store": files,
        "artifact_store": artifacts,
        "agent_cache": cache,
        "host_store": hosts,
        "project_store": SqlAlchemyProjectStore(db_uri),
        "feature_flags": resolve_feature_flags({"OMNIGENT_FEATURES": "-factory,-automations_v2"}),
    }
    yield app, conversations, tasks, agent_id
    app.state.factory.close()
    for session_id in list(orchestration._pending_archive_stops):
        sessions._cancel_pending_archive_stop(session_id)


class _HostPeer:
    def __init__(self, app, conversations, host_id):
        self.app = app
        self.conversations = conversations
        app.state.host_store.upsert_on_connect(host_id, "automation-host", "local")
        self.conn = app.state.host_registry.register(
            host_id,
            FakeWebSocket(),
            HostHelloFrame(version="test", frame_protocol_version=1, name="automation-host"),
            owner=None,
        )
        self.frames: list = []
        self.requests: list[RequestFrame] = []
        self.work: list[asyncio.Task] = []

    async def host(self):
        while True:
            outgoing = await self.conn.outbound_queue.get()
            if outgoing is None:
                return
            frame = decode_host_frame(outgoing.data)
            self.frames.append(frame)
            if isinstance(frame, HostLaunchRunnerFrame):
                runner_id = token_bound_runner_id(frame.binding_token)
                runner = self.app.state.tunnel_registry.register(
                    runner_id,
                    FakeWebSocket(),
                    HelloFrame(
                        runner_version="test",
                        frame_protocol_version=1,
                        harnesses=["default"],
                        envs=["os_sandbox"],
                    ),
                )
                self.conversations.touch_runner_liveness([runner_id], int(time.time()))
                self.work.append(asyncio.create_task(self.runner(runner)))
                self.conn.pending_launches[frame.request_id].set_result(
                    {"status": "started", "runner_id": runner_id}
                )
            elif isinstance(frame, HostStopRunnerFrame):
                self.app.state.tunnel_registry.deregister(frame.runner_id)
                self.conversations.clear_runner_liveness(frame.runner_id)
                self.conn.pending_stops[frame.request_id].set_result({"status": "stopped"})
            elif isinstance(frame, HostStatFrame):
                self.conn.pending_stats[frame.request_id].set_result(
                    {
                        "status": "ok",
                        "exists": True,
                        "type": "directory",
                        "canonical_path": "/repo",
                    }
                )

    async def runner(self, runner):
        while True:
            outgoing = await runner.outbound_queue.get()
            if outgoing is None:
                return
            frame = decode_frame(outgoing.data)
            if not isinstance(frame, RequestFrame):
                continue
            self.requests.append(frame)
            if "/stream" in frame.path:
                self.app.state.tunnel_registry.route_response_frame(
                    runner.runner_id,
                    ResponseHeadFrame(frame.id, 200, [["content-type", "text/event-stream"]]),
                )
                self.app.state.tunnel_registry.route_response_frame(
                    runner.runner_id,
                    ResponseBodyFrame(frame.id, 'data: {"type":"session.heartbeat"}\n\n'),
                )
                continue
            for response in (
                ResponseHeadFrame(
                    frame.id,
                    202 if frame.path.endswith("/events") else 200,
                    [["content-type", "application/json"]],
                ),
                ResponseBodyFrame(
                    frame.id, json.dumps({"queued": True, "session_id": uuid.uuid4().hex})
                ),
                ResponseEndFrame(frame.id),
            ):
                self.app.state.tunnel_registry.route_response_frame(runner.runner_id, response)

    async def close(self):
        for task in self.work:
            task.cancel()
        await asyncio.gather(*self.work, return_exceptions=True)


# Automatic archives must hide sessions without the manual archive's transport teardown.
@pytest.mark.parametrize("archive_mode", ["automatic", "manual"])
async def test_archiving_only_stops_a_runner_when_a_person_requests_it(
    setup, monkeypatch, archive_mode
):
    from omnigent.server import session_retention

    app, conversations, tasks, agent_id = setup
    now = int(time.time())
    clock = _Clock(now - 10000)
    monkeypatch.setattr(time, "time", clock.now)
    monkeypatch.setattr(sessions, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)
    host_id = uuid.uuid4().hex
    peer = _HostPeer(app, conversations, host_id)
    peer.work.append(asyncio.create_task(peer.host()))
    task = tasks.create(uuid.uuid4().hex, "hourly", "Work", "FREQ=HOURLY", None, agent_id, "UTC")
    candidate = conversations.create_conversation(
        agent_id=agent_id,
        host_id=host_id,
        workspace="/repo",
        labels={SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: uuid.uuid4().hex},
    )
    try:
        launch = await sessions._launch_runner_on_host(
            candidate, conversations, app.state.host_registry, peer.conn
        )
        assert not launch.error and not launch.error_code
        conversations.set_session_live_status(candidate.id, "idle")
        for offset in range(6):
            conv = (
                candidate if offset == 0 else conversations.create_conversation(agent_id=agent_id)
            )
            tasks.create_run(
                uuid.uuid4().hex,
                task.id,
                "succeeded",
                now - 10000 + offset,
                conversation_id=conv.id,
                finished_at=now - 10000 + offset,
            )
        peer.frames.clear()
        peer.requests.clear()
        clock.value = now
        if archive_mode == "automatic":
            result = await session_retention.for_app(app, conversations).sweep(now=now)
            assert result.archived == [candidate.id]
        else:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.patch(
                    f"/v1/sessions/{candidate.id}", json={"archived": True}
                )
                assert response.status_code == 200, response.text
        await asyncio.gather(*list(orchestration._pending_archive_stops.values()))
        archived = conversations.get_conversation(candidate.id)
        assert archived.archived
        assert archived.updated_at > candidate.updated_at
        if archive_mode == "automatic":
            assert not peer.frames
            assert not peer.requests
            assert conversations.get_conversation(candidate.id).runner_id == launch.runner_id
        else:
            assert any(isinstance(frame, HostStopRunnerFrame) for frame in peer.frames)
            assert any(frame.method == "DELETE" for frame in peer.requests)
    finally:
        await peer.close()
        await app.state.runner_router.aclose()


# This grid protects exceptions and pagination together, including reversible normal archiving.
@pytest.mark.parametrize(
    "scenario",
    [
        "keep",
        "pinned",
        "family_pinned",
        "recent",
        "interactive",
        "continued",
        "continued_by_another_task",
        "continued_interleaved",
        "continued_after_check",
        "candidate_failure",
        "busy",
        "pages",
        "factory",
        "pin_interleaved",
        "family_pin_interleaved",
        "work_interleaved",
    ],
)
async def test_old_run_retention_grid(setup, monkeypatch, scenario, db_uri):
    from omnigent.server import session_retention

    app, conversations, tasks, agent_id = setup
    now = int(time.time())
    clock = _Clock(now - 10000)
    monkeypatch.setattr(time, "time", clock.now)
    task = tasks.create(uuid.uuid4().hex, "hourly", "Work", "FREQ=HOURLY", None, agent_id, "UTC")
    project_id = None
    if scenario == "factory":
        app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
        project_id = uuid.uuid4().hex
        SqlAlchemyProjectStore(db_uri).create(project_id, "Factory runs", None)
        app.state.factory.settings.update(
            project_id, actor_user_id=None, changes={"enabled": True}
        )
    count = (
        session_retention.RUN_PAGE + 7
        if scenario == "pages"
        else 7
        if scenario == "continued_by_another_task"
        else 9
    )
    ids = []
    for offset in range(count):
        labels = (
            {}
            if scenario == "interactive" and offset == 1
            else {SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: uuid.uuid4().hex}
        )
        if scenario == "pinned" and offset == 1:
            labels[PINNED_LABEL_KEY + ".owner"] = "true"
        conv = conversations.create_conversation(
            agent_id=agent_id,
            labels=labels,
            project_id=project_id if offset == 1 else None,
        )
        ids.append(conv.id)
        tasks.create_run(
            uuid.uuid4().hex,
            task.id,
            "succeeded",
            now - 10000 + offset,
            conversation_id=conv.id,
            finished_at=now - 10000 + offset,
        )
    if scenario == "recent":
        clock.value = now - 3599
        conversations.update_conversation(ids[1], title="Recently used")
    elif scenario == "continued":
        tasks.update(task.id, session_id=ids[1], session_mode="continue")
    elif scenario == "continued_by_another_task":
        other = tasks.create(
            uuid.uuid4().hex, "other", "Work", "FREQ=HOURLY", None, agent_id, "UTC"
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.patch(
                f"/v1/scheduled-tasks/{other.id}",
                json={"session_id": ids[1], "session_mode": "continue"},
            )
            assert response.status_code == 200, response.text
    elif scenario == "busy":
        conversations.set_session_live_status(ids[1], "running")
    if scenario in ("family_pinned", "family_pin_interleaved"):
        sibling = conversations.create_conversation(agent_id=agent_id)
        if scenario == "family_pinned":
            conversations.set_labels(ids[1], {pinned_label_key("owner"): "true"})
        conversations.add_new_sibling(ids[1], sibling.id, user_id="owner")
        if scenario == "family_pinned":
            labels = conversations.get_conversation(ids[1]).labels
            assert pinned_label_key("owner") not in labels
            assert labels[family_pinned_label_key("owner")] == "true"
    if scenario == "pages" and tasks._engine.dialect.name == "sqlite":
        deep_ids = [uuid.uuid4().hex for _ in range(4000)]
        with tasks._session("seed_deep_run_history") as session:
            session.execute(
                insert(SqlScheduledTaskRun),
                [
                    {
                        "id": run_id,
                        "scheduled_task_id": task.id,
                        "status": encode_scheduled_task_run_status("succeeded"),
                        "scheduled_at": now - 20000 - offset,
                    }
                    for offset, run_id in enumerate(deep_ids)
                ],
            )
        steps = []
        for after_id in (None, deep_ids[-102]):
            work = 0

            def count_step():
                nonlocal work
                work += 1
                return 0

            def start_count(connection, cursor, statement, parameters, context, executemany):
                connection.connection.driver_connection.set_progress_handler(count_step, 1)

            event.listen(tasks._engine, "before_cursor_execute", start_count)
            try:
                page, _ = tasks.list_runs(task.id, limit=100, after_id=after_id)
                assert len(page) == 100
            finally:
                event.remove(tasks._engine, "before_cursor_execute", start_count)
                with tasks._engine.connect() as connection:
                    connection.connection.driver_connection.set_progress_handler(None, 0)
            steps.append(work)
        assert steps[1] <= steps[0] * 3, steps
    clock.value = now
    retention = session_retention.for_app(app, conversations)
    interleaved = False
    continuation_saved = False

    def change_candidate(connection, cursor, statement, parameters, context, executemany):
        nonlocal interleaved
        if not interleaved and (
            (
                scenario.endswith("_interleaved")
                and "FROM scheduled_task_runs" in statement
                and "conversation_id =" in statement
                and uuid.UUID(ids[1]).bytes in parameters
            )
            or (
                scenario == "continued_after_check"
                and "UPDATE conversations SET" in statement
                and uuid.UUID(ids[1]).bytes in parameters
            )
            or (
                scenario == "candidate_failure"
                and "FROM conversations" in statement
                and uuid.UUID(ids[1]).bytes in parameters
            )
        ):
            interleaved = True
            if scenario == "pin_interleaved":
                conversations.set_labels(ids[1], {PINNED_LABEL_KEY + ".owner": "true"})
            elif scenario == "family_pin_interleaved":
                conversations.set_family_pin(ids[1], "true", user_id="owner")
            elif scenario == "continued_interleaved":
                tasks.update(task.id, session_id=ids[1], session_mode="continue")
            elif scenario == "candidate_failure":
                raise RuntimeError("one candidate is temporarily unavailable")
            elif scenario == "continued_after_check":
                pass
            else:
                conversations.set_session_live_status(ids[1], "running")

    def after_archive_commit(connection, record):
        nonlocal continuation_saved
        if scenario == "continued_after_check" and interleaved and not continuation_saved:
            continuation_saved = True
            tasks.update(task.id, session_id=ids[1], session_mode="continue")

    event.listen(tasks._engine, "before_cursor_execute", change_candidate)
    event.listen(conversations._conv_engine, "checkin", after_archive_commit)
    if conversations._conv_engine is not tasks._engine:
        event.listen(conversations._conv_engine, "before_cursor_execute", change_candidate)
    try:
        result = await retention.sweep(now=now)
    finally:
        event.remove(tasks._engine, "before_cursor_execute", change_candidate)
        event.remove(conversations._conv_engine, "checkin", after_archive_commit)
        if conversations._conv_engine is not tasks._engine:
            event.remove(conversations._conv_engine, "before_cursor_execute", change_candidate)
    expected = set(ids[:-5])
    if scenario not in ("keep", "pages"):
        expected.remove(ids[1])
    assert set(result.archived) <= expected
    assert len(result.archived) == min(len(expected), session_retention.ARCHIVE_MAX)
    if scenario == "pages":
        for _ in range(8):
            await retention.sweep(now=now)
    assert {
        session_id for session_id in ids if conversations.get_conversation(session_id).archived
    } == expected
    if scenario.endswith("_interleaved") or scenario == "continued_after_check":
        assert interleaved
    if scenario == "pin_interleaved":
        assert conversations.get_conversation(ids[1]).labels[PINNED_LABEL_KEY + ".owner"] == "true"
    if scenario in ("family_pinned", "family_pin_interleaved"):
        assert (
            conversations.get_conversation(ids[1]).labels[family_pinned_label_key("owner")]
            == "true"
        )
    if scenario == "continued_by_another_task":
        key = "omnigent.continued_by." + other.id
        token = conversations.get_labels(ids[1], (key,))[key]
        replacement = conversations.create_conversation(agent_id=agent_id)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.patch(
                f"/v1/scheduled-tasks/{other.id}", json={"session_id": replacement.id}
            )
            assert response.status_code == 200, response.text
            assert not conversations.get_labels(ids[1], (key,))
            conversations.set_labels(ids[1], {key: "pending:new-assignment"})
            assert not conversations.replace_label_if(ids[1], key, expected=token, value=None)
            assert conversations.has_pins(ids[1])
            response = await client.delete(f"/v1/scheduled-tasks/{other.id}")
            assert response.status_code == 200, response.text
            assert not conversations.get_labels(replacement.id, (key,))
    if expected:
        archived_id = next(iter(expected))
        assert conversations.get_conversation(archived_id).labels[ARCHIVED_AT_LABEL_KEY] == str(
            now
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.patch(f"/v1/sessions/{archived_id}", json={"archived": False})
            assert response.status_code == 200, response.text
        assert not conversations.get_conversation(archived_id).archived


# A cross-workspace inventory must remain bounded even when automations outnumber one page.
async def test_retention_task_pages_have_an_indexed_query_budget(setup, db_uri):
    from omnigent.server import session_retention

    app, conversations, tasks, agent_id = setup
    for offset in range(session_retention.TASK_PAGE + 3):
        with workspace_scope(41 if offset % 2 else 42):
            tasks.create(
                uuid.uuid5(uuid.NAMESPACE_URL, str(offset // 2)).hex,
                f"automation-{offset}",
                "Work",
                "FREQ=HOURLY",
                None,
                agent_id,
                "UTC",
            )
    recorded = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            recorded.append((statement, parameters))

    retention = session_retention.for_app(app, conversations)
    with contextlib.ExitStack() as cleanup:
        event.listen(tasks._engine, "before_cursor_execute", capture)
        cleanup.callback(event.remove, tasks._engine, "before_cursor_execute", capture)
        await retention.sweep(now=time.time())
    assert len(recorded) <= 1 + session_retention.TASK_PAGE * 4
    routing = [
        sql
        for sql, _ in recorded
        if sql.startswith("SELECT scheduled_tasks.workspace_id, scheduled_tasks.id")
    ]
    assert len(routing) == 1
    assert (
        len([sql for sql, _ in recorded if "FROM scheduled_task_runs" in sql])
        == session_retention.TASK_PAGE
    )
    with tasks._engine.connect() as connection:
        for statement, parameters in recorded:
            plan = connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
            if "FROM scheduled_task_runs" in statement:
                assert any("ix_scheduled_task_runs_scheduled_task_id" in row[-1] for row in plan)
                assert all("SCAN scheduled_task_runs" not in row[-1] for row in plan)
            elif "FROM scheduled_tasks" in statement:
                assert any("sqlite_autoindex_scheduled_tasks_1" in row[-1] for row in plan)
    recorded.clear()
    event.listen(tasks._engine, "before_cursor_execute", capture)
    try:
        await retention.sweep(now=time.time())
    finally:
        event.remove(tasks._engine, "before_cursor_execute", capture)
    assert len([sql for sql, _ in recorded if "FROM scheduled_task_runs" in sql]) == 3
    with tasks._engine.connect() as connection:
        for statement, parameters in recorded:
            if statement.startswith("SELECT scheduled_tasks.workspace_id, scheduled_tasks.id"):
                plan = connection.exec_driver_sql(
                    "EXPLAIN QUERY PLAN " + statement, parameters
                ).all()
                assert any("SEARCH scheduled_tasks" in row[-1] for row in plan)
                assert any("sqlite_autoindex_scheduled_tasks_1" in row[-1] for row in plan)
    assert current_workspace_id() == 0
    if conversations._conv_engine.dialect.name != "sqlite":
        return
    permissions = SqlAlchemyPermissionStore(db_uri)
    authorized = create_app(
        **app.state.retention_test_stores,
        scheduled_task_store=tasks,
        permission_store=permissions,
        auth_provider=UnifiedAuthProvider(source="header"),
    )
    counts = []
    try:
        for label_count in (0, 4000):
            task = tasks.create(
                uuid.uuid4().hex, "labels", "Work", "FREQ=HOURLY", None, agent_id, "UTC"
            )
            candidate = conversations.create_conversation(
                agent_id=agent_id, labels={SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "run"}
            )
            permissions.grant("local", candidate.id, 4)
            for offset in range(6):
                tasks.create_run(
                    uuid.uuid4().hex,
                    task.id,
                    "succeeded",
                    time.time() - 20000 + offset,
                    conversation_id=candidate.id if offset == 0 else uuid.uuid4().hex,
                )
            conversations.set_labels(
                candidate.id, {f"a.unrelated.{offset:05}": "true" for offset in range(label_count)}
            )
            work = 0

            def count_step():
                nonlocal work
                work += 1
                return 0

            def count_labels(connection, cursor, statement, parameters, context, executemany):
                handler = count_step if "FROM conversation_labels" in statement else None
                connection.connection.driver_connection.set_progress_handler(handler, 1)

            engine = conversations._conv_engine
            event.listen(engine, "before_cursor_execute", count_labels)
            try:
                result = await session_retention.for_app(authorized, conversations).sweep(
                    now=time.time() + 7200
                )
                assert candidate.id in result.archived
            finally:
                event.remove(engine, "before_cursor_execute", count_labels)
                with engine.connect() as connection:
                    connection.connection.driver_connection.set_progress_handler(None, 0)
            counts.append(work)
        assert counts[1] <= counts[0] * 3, counts
    finally:
        authorized.state.factory.close()


# A saved continuation must win whether retention archives before validation or during the save.
@pytest.mark.parametrize(
    "timing,operation",
    [
        ("already_archived", "update"),
        ("during_save", "update"),
        ("manual", "update"),
        ("already_archived", "create"),
    ],
)
async def test_task_update_preserves_a_retention_archived_target(
    setup, timing, operation, tmp_path
):
    app, conversations, tasks, agent_id = setup
    tasks = SqlAlchemyScheduledTaskStore(f"sqlite:///{tmp_path / 'separate-tasks.db'}")
    app = create_app(
        **app.state.retention_test_stores,
        scheduled_task_store=tasks,
    )
    task = tasks.create(uuid.uuid4().hex, "hourly", "Work", "FREQ=HOURLY", None, agent_id, "UTC")
    target = conversations.create_conversation(agent_id=agent_id)
    if timing == "already_archived":
        assert conversations.archive_if_unchanged(target)
    elif timing == "manual":
        conversations.update_conversation(target.id, archived=True)
    interleaved = False

    def archive_before_save(connection, cursor, statement, parameters, context, executemany):
        nonlocal interleaved
        if (
            timing == "during_save"
            and not interleaved
            and (
                "UPDATE scheduled_tasks SET" in statement
                if operation == "update"
                else "INSERT INTO scheduled_tasks" in statement
            )
        ):
            interleaved = True
            assert not conversations.archive_if_unchanged(target)

    event.listen(tasks._engine, "before_cursor_execute", archive_before_save)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            body = {"session_id": target.id, "session_mode": "continue"}
            if operation == "update":
                response = await client.patch(f"/v1/scheduled-tasks/{task.id}", json=body)
            else:
                response = await client.post(
                    "/v1/scheduled-tasks",
                    json=dict(
                        body, agent_id=agent_id, name="new", prompt="Work", rrule="FREQ=HOURLY"
                    ),
                )
    finally:
        event.remove(tasks._engine, "before_cursor_execute", archive_before_save)
        app.state.factory.close()
    assert response.status_code == (400 if timing == "manual" else 200), response.text
    assert conversations.get_conversation(target.id).archived is (timing == "manual")
    if timing != "manual":
        saved_id = response.json()["id"]
        assert tasks.get(saved_id).session_id == target.id
        assert conversations.has_pins(target.id)
    if timing == "during_save":
        assert interleaved


# Older writes and archives without the new guard must never undo a person's archive.
@pytest.mark.parametrize("write", ["same_second_older_writer", "legacy_without_guard"])
async def test_older_writer_archive_prevents_continuation_restore(setup, monkeypatch, write):
    app, conversations, tasks, agent_id = setup
    now = int(time.time())
    clock = _Clock(now - 10000)
    monkeypatch.setattr(time, "time", clock.now)
    task = tasks.create(uuid.uuid4().hex, "hourly", "Work", "FREQ=HOURLY", None, agent_id, "UTC")
    target = conversations.create_conversation(agent_id=agent_id)
    clock.value = now
    assert conversations.archive_if_unchanged(target)
    retained = conversations.get_conversation(target.id)
    assert retained.updated_at > target.updated_at
    if write == "same_second_older_writer":
        conversations.update_conversation(target.id, archived=True)
        # An older writer leaves the server-only markers behind on a redundant archive.
        conversations.set_labels(target.id, retained.labels)
    else:
        conversations.delete_label(target.id, "omnigent.retention_archive_guard")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.patch(
            f"/v1/scheduled-tasks/{task.id}",
            json={"session_id": target.id, "session_mode": "continue"},
        )
    assert response.status_code == 400, response.text
    assert not conversations.restore_retention_archive(target.id)
    assert conversations.get_conversation(target.id).archived


# Tasks saved before protection labels existed must repair only retention-owned archives at fire.
async def test_legacy_continuation_repairs_retention_archive_at_fire(setup, monkeypatch):
    from omnigent.server.scheduled import fire

    app, conversations, tasks, agent_id = setup
    now = int(time.time())
    clock = _Clock(now - 10000)
    monkeypatch.setattr(time, "time", clock.now)
    host_id = uuid.uuid4().hex
    peer = _HostPeer(app, conversations, host_id)
    peer.work.append(asyncio.create_task(peer.host()))
    target = conversations.create_conversation(
        agent_id=agent_id,
        host_id=host_id,
        workspace="/repo",
        labels={SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: uuid.uuid4().hex},
    )
    task = tasks.create(
        uuid.uuid4().hex,
        "legacy",
        "Work",
        "FREQ=HOURLY",
        None,
        agent_id,
        "UTC",
        session_mode="continue",
        session_id=target.id,
        host_id=host_id,
        workspace="/repo",
    )
    clock.value = now
    assert conversations.archive_if_unchanged(target)
    deps = fire.FireDeps(
        scheduled_task_store=tasks,
        agent_store=app.state.retention_test_stores["agent_store"],
        conversation_store=conversations,
        permission_store=None,
        host_store=app.state.host_store,
        host_registry=app.state.host_registry,
        agent_cache=app.state.retention_test_stores["agent_cache"],
        runner_router=app.state.runner_router,
        tunnel_registry=app.state.tunnel_registry,
        startup_inputs=app.state.startup_inputs,
        app_state=app.state,
    )
    try:
        await fire.build_on_fire(deps)(current_workspace_id(), task.id)
        async with asyncio.timeout(20):
            while fire._PENDING_FIRES:
                await asyncio.gather(*list(fire._PENDING_FIRES))
        runs, _ = tasks.list_runs(task.id)
        assert runs[0].status == "succeeded", runs[0].error
        assert not conversations.get_conversation(target.id).archived
        assert conversations.has_pins(target.id)
        assert any(frame.path.endswith("/events") for frame in peer.requests)
    finally:
        await peer.close()
        await app.state.runner_router.aclose()


# A store that lacks id mapping for the new methods must not break task saves or flood the log.
async def test_deployment_store_without_retention_id_mapping(setup, db_uri, monkeypatch, caplog):
    from omnigent.server.session_retention import for_app

    class DeploymentStoreWithoutRetentionIdMapping(SqlAlchemyConversationStore):
        """A deployment store without retention-method overrides for its own session id type."""

        def has_pins(self, conversation_id: str) -> bool:
            raise ValueError("deployment session id is not a base UUID")

        def restore_retention_archive(self, conversation_id: str) -> bool:
            raise ValueError("deployment session id is not a base UUID")

    app, conversations, tasks, agent_id = setup
    deployment_store = DeploymentStoreWithoutRetentionIdMapping(db_uri)
    stores = dict(app.state.retention_test_stores, conversation_store=deployment_store)
    app = create_app(**stores, scheduled_task_store=tasks)
    now = int(time.time())
    clock = _Clock(now - 10000)
    monkeypatch.setattr(time, "time", clock.now)
    task = tasks.create(uuid.uuid4().hex, "hourly", "Work", "FREQ=HOURLY", None, agent_id, "UTC")
    target = conversations.create_conversation(agent_id=agent_id)
    assert conversations.archive_if_unchanged(target)
    candidates = []
    for offset in range(9):
        candidate = conversations.create_conversation(
            agent_id=agent_id, labels={SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "run"}
        )
        candidates.append(candidate.id)
        tasks.create_run(
            uuid.uuid4().hex,
            task.id,
            "succeeded",
            now - 10000 + offset,
            conversation_id=candidate.id,
        )
    clock.value = now
    caplog.set_level(logging.WARNING)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            response = await client.patch(
                f"/v1/scheduled-tasks/{task.id}",
                json={"session_id": target.id, "session_mode": "continue"},
            )
        restore_logs = [
            record for record in caplog.records if record.name.endswith("routes.scheduled_tasks")
        ]
        caplog.clear()
        result = await for_app(app, deployment_store).sweep(now=now)
        sweep_logs = [
            record for record in caplog.records if record.name.endswith("session_retention")
        ]
    finally:
        app.state.factory.close()
    assert (response.status_code, len(sweep_logs)) == (200, 1)
    assert tasks.get(task.id).session_id == target.id
    assert conversations.get_conversation(target.id).archived
    assert not result.archived
    assert all(
        not conversations.get_conversation(session_id).archived for session_id in candidates
    )
    assert len(restore_logs) == 1
    for record in restore_logs + sweep_logs:
        assert record.levelno == logging.WARNING
        assert record.exc_info is None
        assert "ValueError: deployment session id is not a base UUID" in record.getMessage()
    assert "4 candidates; first failure: ValueError:" in sweep_logs[0].getMessage()


# A live foreign host must not strand either replica's run-page cursor.
async def test_retention_replicas_reach_staggered_candidates(setup, monkeypatch):
    from omnigent.server import session_retention
    from omnigent.server.routes import _host_launch

    app, conversations, tasks, agent_id = setup
    monkeypatch.setattr(_host_launch, "_host_sharded", True)
    monkeypatch.setattr(session_retention, "KEEP", 1)
    monkeypatch.setattr(session_retention, "RUN_PAGE", 1)
    monkeypatch.setattr(session_retention, "RUN_PAGES_MAX", 1)
    now = int(time.time())
    clock = _Clock(now - 10000)
    monkeypatch.setattr(time, "time", clock.now)
    task = tasks.create(uuid.uuid4().hex, "hourly", "Work", "FREQ=HOURLY", None, agent_id, "UTC")
    registries = [HostRegistry(), HostRegistry()]
    host_ids = [uuid.uuid4().hex for _ in registries]
    for registry, host_id in zip(registries, host_ids, strict=True):
        app.state.host_store.upsert_on_connect(host_id, "retention-host", "local")
        registry.register(
            host_id,
            FakeWebSocket(),
            HostHelloFrame(name="retention-host", version="test", frame_protocol_version=1),
            owner=None,
        )
    candidates = []
    run_ids = []
    for offset in range(6):
        conv = conversations.create_conversation(
            agent_id=agent_id,
            host_id=host_ids[1 if offset in (1, 4) else 0],
            workspace="/repo",
            labels={SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "run"},
            runner_id=uuid.uuid4().hex,
        )
        candidates.append(conv.id)
        run_id = uuid.uuid4().hex
        run_ids.append(run_id)
        tasks.create_run(
            run_id, task.id, "succeeded", now - 10000 - offset, conversation_id=conv.id
        )
    conversations.set_session_live_status(candidates[2], "running")
    replicas = []
    for registry, after in zip(registries, (run_ids[0], run_ids[2]), strict=True):
        replica = SimpleNamespace(
            state=SimpleNamespace(
                session_archive=app.state.session_archive,
                scheduled_task_store=tasks,
                host_registry=registry,
                host_store=app.state.host_store,
            )
        )
        retention = session_retention.for_app(replica, conversations)
        retention._runs[task.id] = session_retention._RunCursor(after=after, kept={candidates[0]})
        replicas.append(retention)
    clock.value = now
    for host_id in host_ids:
        app.state.host_store.upsert_on_connect(host_id, "retention-host", "local")
    for retention in replicas:
        await retention.sweep(now=now)
    conversations.set_session_live_status(candidates[2], "idle")
    for retention in replicas:
        await retention.sweep(now=now)
    assert conversations.get_conversation(candidates[2]).archived
    assert conversations.get_conversation(candidates[4]).archived
