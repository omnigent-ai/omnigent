"""Guard automation runner release, reversible retention and bounded cross-workspace sweeps."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
from sqlalchemy import event, insert

from omnigent.db.db_models import SqlScheduledTaskRun, current_workspace_id, workspace_scope
from omnigent.db.enum_codecs import encode_scheduled_task_run_status
from omnigent.entities import MessageData, NewConversationItem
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
from omnigent.server import session_live_state
from omnigent.server.app import create_app
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.routes import sessions
from omnigent.server.routes._sessions import orchestration
from omnigent.server.scheduled.fire import FireDeps, build_on_fire
from omnigent.server.scheduled.scheduler import ScheduledTaskScheduler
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
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests._helpers.polling import poll_until_async
from tests.budgets import budget
from tests.server.helpers import build_agent_bundle
from tests.server.scheduled.test_scheduler import FakeScheduleSeam
from tests.server.test_host_registry import FakeWebSocket

pytestmark = pytest.mark.asyncio


@dataclass
class _Clock:
    value: float = field(default_factory=time.time)
    sleeps: asyncio.Queue = field(default_factory=asyncio.Queue)

    def now(self) -> float:
        return self.value

    async def sleep(self, delay: float) -> None:
        waiting = asyncio.get_running_loop().create_future()
        await self.sleeps.put((delay, waiting))
        await waiting

    async def tick(self, expected: float | None = None) -> None:
        delay, waiting = await asyncio.wait_for(self.sleeps.get(), budget(15))
        if expected is not None:
            assert delay == expected
        self.value += delay
        waiting.set_result(None)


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
    deps = FireDeps(
        tasks,
        agents,
        conversations,
        None,
        hosts,
        app.state.host_registry,
        agent_cache=cache,
        runner_router=app.state.runner_router,
        tunnel_registry=app.state.tunnel_registry,
        file_store=files,
        artifact_store=artifacts,
        app_state=app.state,
    )
    yield app, conversations, tasks, agent_id, deps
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


# A real fire-to-release-to-message journey catches lifecycle wiring that isolated stop tests miss.
@pytest.mark.parametrize(
    "continued_by_person",
    [False, True, "queued", "late_settlement", "trailing", "descendants", "source_copy"],
)
async def test_finished_run_releases_but_a_persons_new_work_does_not(setup, continued_by_person):
    from omnigent.server.scheduled import run_release

    app, conversations, tasks, agent_id, deps = setup
    clock = _Clock()
    host_id = uuid.uuid4().hex
    peer = _HostPeer(app, conversations, host_id)
    peer.work.append(asyncio.create_task(peer.host()))
    source_id = None
    if continued_by_person == "source_copy":
        from omnigent.server.scheduled.source_session import copy_session

        source = conversations.create_conversation(
            agent_id=agent_id, labels={run_release.PERSON_CONTINUED_LABEL_KEY: "true"}
        )
        conversations.append(
            source.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=uuid.uuid4().hex,
                    data=MessageData(
                        role="assistant",
                        agent="default",
                        content=[{"type": "output_text", "text": "Finished"}],
                    ),
                )
            ],
        )
        copied = copy_session(
            conversation_store=conversations,
            file_store=deps.file_store,
            artifact_store=deps.artifact_store,
            source_id=source.id,
            title="Automation source",
            agent_id=agent_id,
            created_by=None,
            project_id=None,
            carry_history_into_native=False,
        )
        assert run_release.PERSON_CONTINUED_LABEL_KEY not in copied.labels
        assert (
            run_release.PERSON_CONTINUED_LABEL_KEY
            in conversations.get_conversation(source.id).labels
        )
        source_id = copied.id
    task = tasks.create(
        uuid.uuid4().hex,
        "hourly",
        "Summarize changes",
        "FREQ=HOURLY",
        None,
        agent_id,
        "UTC",
        workspace="/repo",
        host_id=host_id,
        source_session_id=source_id,
    )
    timers = FakeScheduleSeam()
    scheduler = ScheduledTaskScheduler(
        tasks, build_on_fire(deps), now=clock.now, schedule_call=timers, cancel_call=timers.cancel
    )
    release = run_release.for_app(
        app, conversations, tasks, sleep=clock.sleep, monotonic=clock.now
    )
    run_release.configure(release)
    session_live_state.configure(conversations, tasks)
    try:
        await scheduler.start()
        await timers.fire_latest()
        await poll_until_async(
            lambda: bool(tasks.list_runs(task.id)[0]), timeout_s=budget(30), interval_s=0.01
        )
        run = tasks.list_runs(task.id)[0][0]
        assert run.status == "running", (
            run.error,
            [type(frame).__name__ for frame in peer.frames],
            [str(work.exception()) for work in peer.work if work.done()],
        )
        session_id = run.conversation_id
        assert session_id is not None
        if continued_by_person == "queued":
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={
                        "type": "message",
                        "data": {
                            "role": "user",
                            "content": [{"type": "text", "text": "Keep working here"}],
                        },
                    },
                )
                assert response.status_code in (200, 202), response.text
                assert not response.json().get("denied")
            conversations.set_session_live_status(session_id, "running")
        elif continued_by_person == "late_settlement":
            conversations.set_session_live_status(session_id, "running")
        else:
            conversations.set_session_live_status(session_id, "idle")
        if continued_by_person == "descendants":
            parent_id = session_id
            for _ in range(2):
                child = conversations.create_conversation(
                    agent_id=agent_id,
                    parent_conversation_id=parent_id,
                    runner_id=conversations.get_conversation(session_id).runner_id,
                )
                conversations.set_session_live_status(child.id, "idle")
                parent_id = child.id
            unrelated = conversations.create_conversation(agent_id=agent_id)
            conversations.set_runner_id(
                unrelated.id, conversations.get_conversation(session_id).runner_id
            )
            assert not await release._runner_is_its_own(conversations.get_conversation(session_id))
            conversations.clear_runner_id(unrelated.id)
            assert await release._runner_is_its_own(conversations.get_conversation(session_id))
        session_live_state.persist_scheduled_run_completion(
            session_id, "succeeded", turn_completed=True
        )
        if continued_by_person == "queued":
            observed = asyncio.get_running_loop().create_future()
            asyncio.get_running_loop().call_soon(observed.set_result, None)
            await observed
            conversations.set_session_live_status(session_id, "idle")
            await poll_until_async(
                lambda: not run_release.pending(session_id), timeout_s=budget(15), interval_s=0.01
            )
            assert not any(isinstance(frame, HostStopRunnerFrame) for frame in peer.frames)
            return
        if continued_by_person is True:
            delay, waiting = await asyncio.wait_for(clock.sleeps.get(), budget(15))
            assert delay == 120
            if continued_by_person is True:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    response = await client.post(
                        f"/v1/sessions/{session_id}/events",
                        json={
                            "type": "message",
                            "data": {
                                "role": "user",
                                "content": [{"type": "text", "text": "Keep working here"}],
                            },
                        },
                    )
                    assert response.status_code in (200, 202), response.text
                    assert not response.json().get("denied")
            clock.value += delay
            waiting.set_result(None)
            await poll_until_async(
                lambda: not run_release.pending(session_id), timeout_s=budget(15), interval_s=0.01
            )
            assert not any(isinstance(frame, HostStopRunnerFrame) for frame in peer.frames)
            return
        settled_not_before = None
        if continued_by_person == "late_settlement":
            await poll_until_async(
                lambda: not clock.sleeps.empty(), timeout_s=budget(15), interval_s=0.01
            )
            clock.value += 120
            conversations.set_session_live_status(session_id, "idle")
            await clock.tick()
            settled_not_before = clock.value + 120
        elif continued_by_person == "trailing":
            await poll_until_async(
                lambda: not clock.sleeps.empty(), timeout_s=budget(15), interval_s=0.01
            )
            conversations.append(
                session_id,
                [
                    NewConversationItem(
                        type="message",
                        response_id=uuid.uuid4().hex,
                        data=MessageData(
                            role="assistant",
                            agent="default",
                            content=[{"type": "output_text", "text": "Finished"}],
                        ),
                    )
                ],
            )
            await clock.tick(120)
            settled_not_before = clock.value + 120
            assert not any(isinstance(frame, HostStopRunnerFrame) for frame in peer.frames)
        if settled_not_before is not None:
            for _ in range(12):
                await poll_until_async(
                    lambda: (
                        any(isinstance(frame, HostStopRunnerFrame) for frame in peer.frames)
                        or not run_release.pending(session_id)
                        or not clock.sleeps.empty()
                    ),
                    timeout_s=budget(15),
                    interval_s=0.01,
                )
                if any(isinstance(frame, HostStopRunnerFrame) for frame in peer.frames):
                    assert clock.value >= settled_not_before, (
                        "Runner stopped before the full settled grace period"
                    )
                    break
                assert run_release.pending(session_id), (
                    "Trailing persistence abandoned the runner release"
                )
                await clock.tick()
        else:
            await clock.tick(120)
        await poll_until_async(
            lambda: any(isinstance(frame, HostStopRunnerFrame) for frame in peer.frames),
            timeout_s=budget(15),
            interval_s=0.01,
        )
        assert not conversations.get_conversation(session_id).archived
        first_runner = next(
            frame.runner_id for frame in peer.frames if isinstance(frame, HostStopRunnerFrame)
        )
        assert app.state.tunnel_registry.get(first_runner) is None
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [{"type": "text", "text": "Continue here"}],
                    },
                },
            )
            assert response.status_code in (200, 202), response.text
            assert not response.json().get("denied")
        launches = [frame for frame in peer.frames if isinstance(frame, HostLaunchRunnerFrame)]
        assert len(launches) == 2
        assert token_bound_runner_id(launches[-1].binding_token) != first_runner
    finally:
        scheduler.stop()
        run_release.configure(None)
        await peer.close()
        await app.state.runner_router.aclose()
        relay_tasks = [handle.task for handle in sessions._runner_relay_tasks.values()]
        for relay in relay_tasks:
            relay.cancel()
        await asyncio.gather(*relay_tasks, return_exceptions=True)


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

    app, conversations, tasks, agent_id, _ = setup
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
    count = session_retention.RUN_PAGE + 7 if scenario == "pages" else 9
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

    def change_candidate(connection, cursor, statement, parameters, context, executemany):
        nonlocal interleaved
        if (
            not interleaved
            and scenario.endswith("_interleaved")
            and "FROM scheduled_task_runs" in statement
            and "conversation_id =" in statement
            and uuid.UUID(ids[1]).bytes in parameters
        ):
            interleaved = True
            if scenario == "pin_interleaved":
                conversations.set_labels(ids[1], {PINNED_LABEL_KEY + ".owner": "true"})
            elif scenario == "family_pin_interleaved":
                conversations.set_family_pin(ids[1], "true", user_id="owner")
            else:
                conversations.set_session_live_status(ids[1], "running")

    event.listen(tasks._engine, "before_cursor_execute", change_candidate)
    try:
        result = await retention.sweep(now=now)
    finally:
        event.remove(tasks._engine, "before_cursor_execute", change_candidate)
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
    if scenario.endswith("_interleaved"):
        assert interleaved
    if scenario == "pin_interleaved":
        assert conversations.get_conversation(ids[1]).labels[PINNED_LABEL_KEY + ".owner"] == "true"
    if scenario in ("family_pinned", "family_pin_interleaved"):
        assert (
            conversations.get_conversation(ids[1]).labels[family_pinned_label_key("owner")]
            == "true"
        )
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
async def test_retention_task_pages_have_an_indexed_query_budget(setup):
    from omnigent.server import session_retention

    app, conversations, tasks, agent_id, _ = setup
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
