"""Factory-off flows bound background work and keep non-owner reads free of project queries."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import os
import re
import threading
import traceback
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa

from omnigent.db import beta_factory_models, db_models
from omnigent.factory.notifications import FactoryNotifications
from omnigent.runner import create_runner_app
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.feature_flags import Feature
from omnigent.server.routes import sessions
from omnigent.server.scheduled.fire import FireDeps, build_on_fire
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.budgets import budget
from tests.server.helpers import create_test_agent
from tests.server.integration.test_host_tunnel_route import (
    _connect_route as connect_host,
)
from tests.server.integration.test_host_tunnel_route import _send_hello_and_wait
from tests.server.integration.test_runner_tunnel_route import (
    _connect_route as connect_runner,
)
from tests.server.integration.test_runner_tunnel_route import _send_hello

# These existing idle loops are an accepted fixed cost per process, including their waits.
_ALLOWED_FACTORY_TASKS = frozenset(
    {"FactoryRuntime.run_beta_retention", "FactoryNotifications._run"}
)
# Factory-only tables: beta_factory_docs, beta_factory_events, beta_factory_queue,
# project_tickets, project_ticket_counters, project_ticket_events, project_ticket_sessions,
# project_identities, project_shares. Core projects remain outside this set.
_FACTORY_TABLES = {
    mapper.local_table.name
    for mapper in db_models.OmnigentBase.registry.mappers
    if mapper.class_.__module__ == beta_factory_models.__name__
    or (
        mapper.class_.__module__ == db_models.__name__
        and mapper.class_.__name__.startswith("SqlProject")
        and mapper.class_ is not db_models.SqlProject
    )
}
_FACTORY_SQL = re.compile(
    r"\b(?:" + "|".join(map(re.escape, sorted(_FACTORY_TABLES))) + r")\b",
    re.IGNORECASE,
)
_ACCESS_TABLES = {
    model.__table__.name for model in (db_models.SqlProject, db_models.SqlProjectShare)
}
_ACCESS_SQL = re.compile(r"\b(?:" + "|".join(sorted(_ACCESS_TABLES)) + r")\b", re.IGNORECASE)
_SQL_COMMENTS_AND_LITERALS = re.compile(r"/\*.*?\*/|--[^\r\n]*|'(?:''|[^'])*'", re.DOTALL)


def _shape(statement: str) -> str:
    statement = re.sub(r"'(?:''|[^'])*'|\b\d+(?:\.\d+)?\b", "?", statement)
    return " ".join(re.sub(r"\?(?:\s*,\s*\?)+", "?", statement).split())


def _factory_coroutine(coroutine: Any) -> str | None:
    frame = getattr(coroutine, "cr_frame", None)
    code = getattr(coroutine, "cr_code", None)
    if frame is not None and frame.f_globals.get("__name__", "").startswith("omnigent.factory"):
        return code.co_qualname
    return None


def _factory_callback(callback: Any) -> str | None:
    while isinstance(callback, functools.partial):
        callback = callback.func
    owner = getattr(callback, "__self__", None)
    if isinstance(owner, asyncio.Task):
        return _factory_coroutine(owner.get_coro())
    if getattr(callback, "__module__", "").startswith("omnigent.factory"):
        return callback.__qualname__
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("all_off", [False, True], ids=["defaults", "all-off"])
async def test_factory_off_core_flows(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    all_off: bool,
) -> None:
    # A real-store journey catches aggregate Factory work hidden across unrelated routes.
    assert _FACTORY_TABLES
    monkeypatch.setenv(
        "OMNIGENT_FEATURES",
        ",".join(f"-{feature.value}" for feature in Feature) if all_off else "-factory",
    )
    # Other tests may leave workers alive; guard only work this sweep starts.
    baseline_threads = set(threading.enumerate())
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    agents = SqlAlchemyAgentStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    projects = SqlAlchemyProjectStore(db_uri)
    hosts = HostStore(db_uri)
    automations = SqlAlchemyScheduledTaskStore(db_uri)
    app = create_app(
        agent_store=agents,
        conversation_store=conversations,
        file_store=SqlAlchemyFileStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        project_store=projects,
        permission_store=permissions,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=True),
        host_store=hosts,
        default_agents_seeded=True,
    )
    assert not app.state.factory_enabled_for("local")
    loop = asyncio.get_running_loop()
    original_factory = loop.get_task_factory()
    starts: dict[str, list[str]] = {}
    offending: list[dict[str, Any]] = []
    factory_thread_sql: list[dict[str, Any]] = []
    # Attribute the pass's SQL across to_thread calls without counting unrelated writers.
    in_notification_pass = contextvars.ContextVar("in_notification_pass", default=False)
    notification_sql: list[str] = []
    statement_count = 0
    flow = "startup"

    def task_factory(loop: asyncio.AbstractEventLoop, coroutine: Any, **kwargs: Any):
        task = (
            original_factory(loop, coroutine, **kwargs)
            if original_factory is not None
            else asyncio.Task(coroutine, loop=loop, **kwargs)
        )
        if name := _factory_coroutine(coroutine):
            starts[name] = traceback.format_stack()[:-1]
        return task

    def capture_sql(_connection: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        nonlocal statement_count
        statement_count += 1
        if in_notification_pass.get():
            notification_sql.append(statement)
        if threading.current_thread().name.startswith("factory-"):
            factory_thread_sql.append(
                {
                    "statement": statement,
                    "shape": _shape(statement),
                    "thread": threading.current_thread().name,
                }
            )
        if _FACTORY_SQL.search(_SQL_COMMENTS_AND_LITERALS.sub(" ", statement)):
            offending.append(
                {
                    "flow": flow,
                    "statement": statement,
                    "shape": _shape(statement),
                    "stack": traceback.format_stack()[:-1],
                    "thread": threading.current_thread().name,
                }
            )

    loop.set_task_factory(task_factory)
    sa.event.listen(sa.Engine, "before_cursor_execute", capture_sql)
    resources = []
    owned_sessions: set[str] = set()

    async def cleanup_resources() -> None:
        for peer in resources:
            with suppress(Exception):
                await asyncio.wait_for(
                    peer.send_input({"type": "websocket.disconnect", "code": 1000}),
                    timeout=budget(2),
                )
            with suppress(Exception):
                await peer.wait(timeout=budget(2))
        resources.clear()
        relays = [
            handle.task
            for session_id, handle in sessions._runner_relay_tasks.items()
            if session_id in owned_sessions
        ]
        for relay in relays:
            relay.cancel()
        for relay in relays:
            with suppress(Exception):
                # Await completion without confusing the relay's cancellation with ours.
                await asyncio.wait_for(asyncio.wait({relay}), timeout=budget(2))
        for session_id in owned_sessions:
            sessions._runner_relay_tasks.pop(session_id, None)

    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://server"
            ) as client:
                flow = "session create/list/get/events"
                agent = await create_test_agent(client, name="factory-off-sweep")
                session_id = agent["_session_id"]
                owned_sessions.add(session_id)
                for path in (
                    "/v1/sessions",
                    f"/v1/sessions/{session_id}",
                    f"/v1/sessions/{session_id}/items",
                ):
                    response = await client.get(path)
                    assert response.status_code == 200, response.text
                flow = "runner connect"
                runner_id = "factory-off-runner"
                runner = create_runner_app(server_client=client)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=runner), base_url="http://runner"
                ) as runner_client:
                    app.state.runner_router._clients[runner_id] = runner_client
                    peer = await connect_runner(app, f"/v1/runners/{runner_id}/tunnel")
                    resources.append(peer)
                    await _send_hello(peer, app.state.tunnel_registry, runner_id=runner_id)
                    conversations.set_runner_id(session_id, runner_id)
                    flow = "post message (scaffold runner rejection)"
                    response = await client.post(
                        f"/v1/sessions/{session_id}/events",
                        json={
                            "type": "message",
                            "data": {
                                "role": "user",
                                "content": [
                                    {"type": "input_text", "text": "Check the idle server."}
                                ],
                            },
                        },
                    )
                    # ASGITransport buffers SSE, so the server rejects before forwarding.
                    assert response.status_code == 503, response.text
                    assert "relay to subscribe" in response.text
                    response = await runner_client.post(
                        f"/v1/sessions/{session_id}/events",
                        json={"type": "message", "content": []},
                    )
                    assert response.status_code == 501, response.text
                    assert "HarnessProcessManager" in response.text
                    flow = "host connect"
                    host_id = uuid4().hex
                    host = await connect_host(app, f"/v1/hosts/{host_id}/tunnel")
                    resources.append(host)
                    await _send_hello_and_wait(host, app.state.host_registry, host_id=host_id)
                    flow = "project create/delete"
                    response = await client.post("/v1/projects", json={"name": "Sweep project"})
                    assert response.status_code == 200, response.text
                    response = await client.delete(f"/v1/projects/{response.json()['id']}")
                    assert response.status_code == 200, response.text
                    flow = "automation fire (sandbox unavailable)"
                    automation = automations.create(
                        uuid4().hex,
                        "Sweep automation",
                        "Check the server",
                        "FREQ=DAILY",
                        "local",
                        agent["id"],
                        "UTC",
                        execution_target="managed_sandbox",
                    )
                    deps = FireDeps(
                        scheduled_task_store=automations,
                        agent_store=agents,
                        conversation_store=conversations,
                        permission_store=permissions,
                        host_store=hosts,
                        host_registry=app.state.host_registry,
                        app_state=app.state,
                        project_store=projects,
                    )
                    assert await build_on_fire(deps)(automation.workspace_id, automation.id)
                    await poll_until_async(
                        lambda: automations.list_runs(automation.id)[0],
                        timeout_s=budget(10),
                        interval_s=0.01,
                    )
                    [run] = automations.list_runs(automation.id)[0]
                    assert (run.status, run.error_code) == (
                        "failed",
                        "managed_sandbox_unavailable",
                    )
                    flow = "disconnect and settle"
                    await cleanup_resources()
                    flow = "notifications pass"
                    notification_task = next(
                        task
                        for task in asyncio.all_tasks()
                        if task.get_name() == "factory-notifications"
                    )
                    # The running coroutine retains the exact instance created by the lifespan.
                    notifications = notification_task.get_coro().cr_frame.f_locals["self"]
                    assert isinstance(notifications, FactoryNotifications)
                    token = in_notification_pass.set(True)
                    try:
                        await notifications.run_pass()
                    finally:
                        in_notification_pass.reset(token)
                    # runtime.py:run_beta_retention skips work while its gate is closed.
                    live = [task for task in asyncio.all_tasks() if not task.done()]
                    factory_tasks = [
                        name
                        for task in live
                        if (name := _factory_coroutine(task.get_coro())) is not None
                    ]
                    timers = []
                    for handle in loop._scheduled:
                        if handle.cancelled():
                            continue
                        owners = [_factory_callback(handle._callback)]
                        for argument in handle._args:
                            if isinstance(argument, asyncio.Future):
                                owners.extend(
                                    _factory_callback(callback)
                                    for callback, _context in (argument._callbacks or [])
                                )
                        timers.extend(name for name in owners if name is not None)
                    threads = [
                        t.name
                        for t in threading.enumerate()
                        if t not in baseline_threads
                        and t.is_alive()
                        and t.name.startswith("factory-")
                    ]
                    observation = {
                        "all_off": all_off,
                        "factory_tables": sorted(_FACTORY_TABLES),
                        "statements": statement_count,
                        "offending": offending,
                        "tasks": factory_tasks,
                        "timers": timers,
                        "threads": threads,
                        "factory_thread_statements": factory_thread_sql,
                        "starts": starts,
                        "notification_statements": list(notification_sql),
                    }
                    if output := os.environ.get("FACTORY_SWEEP_EVIDENCE"):
                        with Path(output).open("a") as stream:
                            stream.write(json.dumps(observation) + "\n")
                    assert statement_count > 0, observation
                    assert not notification_sql, observation
                    assert not offending, observation
                    assert not factory_thread_sql, observation
                    assert set(starts) <= _ALLOWED_FACTORY_TASKS, observation
                    assert set(factory_tasks) == _ALLOWED_FACTORY_TASKS, observation
                    assert len(factory_tasks) == len(_ALLOWED_FACTORY_TASKS), observation
                    assert set(timers) <= _ALLOWED_FACTORY_TASKS, observation
                    assert not threads, observation
                    assert app.state.factory_retention_task in live
            flow = "shutdown"
        assert statement_count > 0
        assert not offending, offending
        assert not factory_thread_sql, factory_thread_sql
        assert set(starts) <= _ALLOWED_FACTORY_TASKS, starts
    finally:
        try:
            await cleanup_resources()
        finally:
            loop.set_task_factory(original_factory)
            sa.event.remove(sa.Engine, "before_cursor_execute", capture_sql)
            sessions._session_status_cache.clear()


@pytest.mark.asyncio
async def test_factory_off_non_owner_access(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Non-owner fall-through must not add project queries to ordinary session reads.
    monkeypatch.setenv("OMNIGENT_FEATURES", "-factory")
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        project_store=SqlAlchemyProjectStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        default_agents_seeded=True,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server"
    ) as client:
        owner = {"X-Forwarded-Email": "owner@example.com"}
        other = {"X-Forwarded-Email": "reader@example.com"}
        agent = await create_test_agent(client, user=owner["X-Forwarded-Email"])
        session_id = agent["_session_id"]
        project = await client.post("/v1/projects", headers=owner, json={"name": "Private"})
        assert project.status_code == 200, project.text
        filed = await client.patch(
            f"/v1/sessions/{session_id}", headers=owner, json={"project_id": project.json()["id"]}
        )
        assert filed.status_code == 200, filed.text
        assert filed.json()["project_id"] == project.json()["id"]
        with recorded_statements(engines=[sa.Engine]) as statements:
            denied = await client.get(f"/v1/sessions/{session_id}", headers=other)
            assert denied.status_code == 404, denied.text
            listed = await client.get("/v1/sessions?visibility=all", headers=other)
            assert listed.status_code == 200, listed.text
            assert session_id not in {row["id"] for row in listed.json()["data"]}
        assert statements
        assert not [
            sql
            for sql in statements
            if _ACCESS_SQL.search(_SQL_COMMENTS_AND_LITERALS.sub(" ", sql))
        ]
