"""Long-lived streams keep their caller checks current.

A positive result is reused for 30 s from the read; a refusal lasts for the
connection. A store error sends nothing and is not cached.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from starlette.requests import HTTPConnection

from omnigent.db.db_models import SqlUser, current_workspace_id
from omnigent.db.utils import get_or_create_engine
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runtime import session_stream, user_session_stream
from omnigent.server import agent_session_scope
from omnigent.server.auth import CONNECTION_IDENTITY_KEY, LEVEL_OWNER
from omnigent.server.feature_flags import resolve_feature_flags
from tests._helpers.statements import recorded_statements
from tests.server.integration.test_sessions_attribution import _bind_runner
from tests.server.test_account_revocation import create_session
from tests.server.test_account_revocation import setup_app as setup_app


@pytest.fixture
def project_app(monkeypatch, db_uri):
    import omnigent.server.app as app_module
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    create_app = app_module.create_app

    def with_projects(**kwargs):
        return create_app(**kwargs, project_store=SqlAlchemyProjectStore(db_uri))

    monkeypatch.setattr(app_module, "create_app", with_projects)


@pytest.fixture
def caller(project_app, setup_app, db_uri, monkeypatch):
    admin, alice, stores, _ = setup_app
    app = admin.app
    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    project = alice.post("/v1/projects", json={"name": "Stream project"})
    assert project.status_code in (200, 201), project.text
    project_id = project.json()["id"]
    created = create_session(alice)
    assert created.status_code == 201, created.text
    source_id = created.json()["session_id"]
    conversations = stores["conversation_store"]
    permissions = stores["permission_store"]
    conversations.set_conversation_project(source_id, project_id)
    source = conversations.get_conversation(source_id)

    def session(**kwargs):
        row = conversations.create_conversation(
            agent_id=source.agent_id, project_id=project_id, **kwargs
        )
        permissions.grant("alice", row.id, LEVEL_OWNER)
        return row

    parent = session()
    rows = [session(parent_conversation_id=parent.id) for _ in range(4)]
    clock = [100.0]
    monkeypatch.setattr(agent_session_scope, "monotonic", lambda: clock[0], raising=False)
    return SimpleNamespace(
        app=app,
        admin=admin,
        alice=alice,
        stores=stores,
        headers={**_bind_runner(db_uri, source_id), ORCHESTRATION_SOURCE_HEADER: source_id},
        rows=rows,
        parent=parent,
        clock=clock,
        db_uri=db_uri,
    )


def _credentials(caller, kind):
    login = caller.alice.post(
        "/auth/login",
        json={"username": "alice", "password": "alice-pw-1234", "issue_refresh": True},
    )
    assert login.status_code == 200, login.text
    body = login.json()
    if kind == "cookie":
        return {"cookie": "; ".join(f"{k}={v}" for k, v in caller.alice.cookies.items())}, None
    if kind == "jwt":
        return {"authorization": f"Bearer {body['token']}"}, None
    exchanged = caller.alice.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": body["refresh_token"]},
    )
    assert exchanged.status_code == 200, exchanged.text
    body = exchanged.json()
    return {"authorization": f"Bearer {body['access_token']}"}, body["refresh_token"]


class _Wire:
    def __init__(self, app, path, headers, *, websocket):
        self.app = app
        self.websocket = websocket
        self.input = asyncio.Queue()
        self.output = asyncio.Queue()
        self.messages = []
        self.identity = None
        self.scope = {
            "type": "websocket" if websocket else "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "scheme": "ws" if websocket else "http",
            "method": "GET",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 80),
            "subprotocols": [],
            "state": {},
        }

    async def send(self, message):
        if self.identity is None:
            self.identity = self.scope.get(CONNECTION_IDENTITY_KEY)
        self.messages.append(message)
        await self.output.put(message)

    async def next(self, predicate):
        async with asyncio.timeout(8):
            for _ in range(200):
                message = await self.output.get()
                if self.websocket:
                    if message["type"] == "websocket.send":
                        value = json.loads(message["text"])
                    else:
                        value = message
                else:
                    if message["type"] == "http.response.start":
                        assert message["status"] == 200, message
                        continue
                    body = message.get("body", b"").decode()
                    values = [
                        json.loads(line[6:])
                        for line in body.splitlines()
                        if line.startswith("data: {")
                    ]
                    if not values:
                        continue
                    assert len(values) == 1, body
                    value = values[0]
                if predicate(value):
                    return value
        raise AssertionError("Expected stream frame was not received")

    async def watch(self, rows):
        await self.input.put(
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "watch", "session_ids": rows}),
            }
        )
        return await self.next(lambda value: value.get("type") == "snapshot")

    def assert_identity(self):
        assert self.identity is not None
        assert self.scope[CONNECTION_IDENTITY_KEY] is self.identity


@asynccontextmanager
async def _connect(caller, credentials, *, websocket=True, headers=None):
    path = "/v1/sessions/updates" if websocket else f"/v1/sessions/{caller.parent.id}/stream"
    wire = _Wire(
        caller.app,
        path,
        {**credentials, **(caller.headers if headers is None else headers)},
        websocket=websocket,
    )
    await wire.input.put(
        {"type": "websocket.connect"}
        if websocket
        else {"type": "http.request", "body": b"", "more_body": False}
    )
    task = asyncio.create_task(caller.app(wire.scope, wire.input.get, wire.send))
    wire.task = task
    try:
        if websocket:
            await wire.next(lambda value: value.get("type") == "websocket.accept")
        else:
            await wire.next(lambda value: value.get("type") == "session.heartbeat")
        yield wire
    finally:
        await wire.input.put(
            {"type": "websocket.disconnect", "code": 1000}
            if websocket
            else {"type": "http.disconnect"}
        )
        try:
            await asyncio.wait_for(task, 8)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


def _reads(statements):
    return (
        sum("FROM users" in sql and "users.password_hash" in sql for sql in statements),
        sum("FROM device_grants" in sql for sql in statements),
    )


def _refuse(caller, reason, refresh):
    if reason == "grant":
        response = caller.alice.post("/oauth/revoke", data={"refresh_token": refresh})
        assert response.status_code == 200, response.text
    elif reason == "tombstone":
        with get_or_create_engine(caller.db_uri).begin() as connection:
            connection.execute(
                sa.update(SqlUser)
                .where(SqlUser.workspace_id == current_workspace_id(), SqlUser.id == "alice")
                .values(deleted_at=1)
            )
    else:
        response = caller.alice.post(
            "/auth/users/me/password",
            json={"old_password": "alice-pw-1234", "new_password": "alice-new-pw-1234"},
        )
        assert response.status_code == 204, response.text


@pytest.mark.parametrize("credential", ["cookie", "jwt", "grant"])
async def test_watch_checks_share_a_fixed_read_window(caller, credential, monkeypatch):
    import omnigent.server.routes.sessions as routes

    monkeypatch.setattr(routes, "_SESSION_UPDATES_RESCAN_INTERVAL_S", 0.03)
    monkeypatch.setattr(routes, "_SESSION_UPDATES_HEARTBEAT_INTERVAL_S", 0.03)
    credentials, _ = _credentials(caller, credential)
    expected = (1, int(credential == "grant"))
    ids = [caller.headers[ORCHESTRATION_SOURCE_HEADER], *[row.id for row in caller.rows]]
    async with _connect(caller, credentials) as wire:
        with recorded_statements(caller.db_uri) as statements:
            for watched in ([ids[0]], ids, ids, [ids[0]]):
                frame = await wire.watch(watched)
                assert {row["id"] for row in frame["items"]} == set(watched)
            for _ in range(3):
                await wire.next(lambda value: value.get("type") == "heartbeat")
            assert _reads(statements) == expected
            caller.clock[0] += 29.9
            await wire.watch(ids)
            assert _reads(statements) == expected
            caller.clock[0] += 0.2
            await wire.watch(ids)
            assert _reads(statements) == tuple(2 * count for count in expected)
        wire.assert_identity()
        assert "verified_policy_source_id" not in wire.scope["state"]


@pytest.mark.parametrize("reason", ["grant", "tombstone", "password"])
async def test_watch_keeps_caller_checks_current_after_accept(caller, reason, monkeypatch):
    import omnigent.server.routes.sessions as routes

    monkeypatch.setattr(routes, "_SESSION_UPDATES_RESCAN_INTERVAL_S", 0.03)
    credentials, refresh = _credentials(caller, "grant")
    control = {"cookie": "; ".join(f"{k}={v}" for k, v in caller.admin.cookies.items())}
    unfiled = caller.stores["conversation_store"].create_conversation(
        agent_id=caller.rows[0].agent_id
    )
    caller.stores["permission_store"].grant("alice", unfiled.id, LEVEL_OWNER)
    filed_ids = [row.id for row in caller.rows]
    ids = [*filed_ids, unfiled.id]
    async with (
        _connect(caller, control, headers={}) as healthy,
        _connect(caller, credentials) as wire,
    ):
        assert len((await healthy.watch(ids))["items"]) == len(ids)
        assert len((await wire.watch(ids))["items"]) == len(ids)
        _refuse(caller, reason, refresh)
        # The isolated tombstone and password change retain the session ACL rows.
        assert caller.stores["permission_store"].get_direct("alice", ids[0]).level == LEVEL_OWNER
        caller.clock[0] += 31
        with recorded_statements(caller.db_uri) as refused:
            removed = await wire.next(lambda value: value.get("type") == "removed")
            assert set(removed["ids"]) == set(filed_ids)
        assert _reads(refused) == (1, int(reason == "grant"))
        with recorded_statements(caller.db_uri) as repeated:
            caller.clock[0] += 100
            # Like OIDC mode, the watch ACL retains the connect-time user for unfiled rows.
            assert [row["id"] for row in (await wire.watch(ids))["items"]] == [unfiled.id]
            await wire.watch([])
            discovered = asyncio.Event()
            loop = asyncio.get_running_loop()

            def discovery_read(_connection, _cursor, statement, *_args):
                if "FROM conversations" in statement:
                    loop.call_soon_threadsafe(discovered.set)

            engine = get_or_create_engine(caller.db_uri)
            sa.event.listen(engine, "before_cursor_execute", discovery_read)
            offset = len(wire.messages)
            try:
                user_session_stream.publish(
                    "alice", {"type": "session_added", "session_id": ids[0]}
                )
                await asyncio.wait_for(discovered.wait(), 8)
                assert [row["id"] for row in (await wire.watch(ids))["items"]] == [unfiled.id]
            finally:
                sa.event.remove(engine, "before_cursor_execute", discovery_read)
            assert not any(
                json.loads(message["text"]).get("type") in {"changed", "access_changed"}
                for message in wire.messages[offset:]
                if message["type"] == "websocket.send"
            )
        assert _reads(repeated) == (0, 0)
        assert len((await healthy.watch(ids))["items"]) == len(ids)
        wire.assert_identity()


async def _barrier(caller, wire):
    session_stream.publish(
        caller.parent.id,
        {
            "type": "session.changed_files.invalidated",
            "session_id": caller.parent.id,
            "environment_id": "barrier",
        },
    )
    await wire.next(lambda value: value.get("environment_id") == "barrier")


def _publish_child(caller, row, title):
    session_stream.publish(
        caller.parent.id,
        {
            "type": "session.child_session.updated",
            "conversation_id": caller.parent.id,
            "child_session_id": row.id,
            "child": {"id": row.id, "title": title, "status": "idle"},
        },
    )


@pytest.mark.parametrize("credential", ["cookie", "grant"])
async def test_child_events_share_one_caller_read_window(caller, credential):
    credentials, refresh = _credentials(caller, credential)
    async with _connect(caller, credentials, websocket=False) as wire:
        await _barrier(caller, wire)
        caller.clock[0] += 31
        offset = len(wire.messages)
        with recorded_statements(caller.db_uri) as statements:
            for row in caller.rows:
                _publish_child(caller, row, "Current child")
            await _barrier(caller, wire)
        assert sum(
            b"Current child" in message.get("body", b"") for message in wire.messages[offset:]
        ) == len(caller.rows)
        assert _reads(statements) == (1, int(credential == "grant"))
        _refuse(caller, "grant" if refresh else "password", refresh)
        caller.clock[0] += 31
        offset = len(wire.messages)
        with recorded_statements(caller.db_uri) as refused:
            for row in caller.rows:
                _publish_child(caller, row, "Later child")
            await _barrier(caller, wire)
        assert _reads(refused) == (1, int(credential == "grant"))
        assert not any(
            b"Later child" in message.get("body", b"") for message in wire.messages[offset:]
        )
        caller.clock[0] += 100
        with recorded_statements(caller.db_uri) as repeated:
            _publish_child(caller, caller.rows[0], "Later child")
            await _barrier(caller, wire)
        assert _reads(repeated) == (0, 0)
        wire.assert_identity()


@pytest.mark.parametrize("agent,factory", [(False, True), (True, False)])
async def test_watches_without_caller_refresh_add_no_reads(caller, agent, factory):
    credentials, _ = _credentials(caller, "cookie")
    caller.app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory" if factory else ""}
    )
    async with _connect(caller, credentials, headers=caller.headers if agent else {}) as wire:
        with recorded_statements(caller.db_uri) as statements:
            for _ in range(3):
                assert len((await wire.watch([caller.rows[0].id]))["items"]) == 1
        assert _reads(statements) == (0, 0)
        wire.assert_identity()


async def test_watch_retries_a_failed_caller_read_without_delivering(caller, monkeypatch):
    import omnigent.server.routes.sessions as routes

    monkeypatch.setattr(routes, "_SESSION_UPDATES_RESCAN_INTERVAL_S", 0.03)
    credentials, _ = _credentials(caller, "grant")
    engine = get_or_create_engine(caller.db_uri)
    failed = asyncio.Event()
    loop = asyncio.get_running_loop()
    unavailable = [True]

    def fault(_connection, _cursor, statement, *_args):
        if unavailable[0] and "FROM users" in statement and "users.password_hash" in statement:
            loop.call_soon_threadsafe(failed.set)
            raise sa.exc.OperationalError(statement, {}, RuntimeError("store unavailable"))

    async with _connect(caller, credentials) as wire:
        ids = [caller.rows[0].id]
        assert len((await wire.watch(ids))["items"]) == 1
        caller.stores["conversation_store"].update_conversation(ids[0], title="Current title")
        caller.clock[0] += 31
        sa.event.listen(engine, "before_cursor_execute", fault)
        try:
            await asyncio.wait_for(failed.wait(), 8)
            assert not any("Current title" in message.get("text", "") for message in wire.messages)
            wire.assert_identity()
        finally:
            unavailable[0] = False
            sa.event.remove(engine, "before_cursor_execute", fault)
        with recorded_statements(caller.db_uri) as retried:
            changed = await wire.next(lambda value: value.get("type") == "changed")
        assert changed["items"][0]["title"] == "Current title"
        assert _reads(retried) == (1, 1)
        wire.assert_identity()


@pytest.mark.parametrize("provider_kind", ["accounts", "oidc"])
async def test_child_event_caller_read_error_ends_stream_without_caching(
    caller, setup_app, provider_kind
):
    from dataclasses import replace

    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.server.device_grant_store import DeviceGrantStore
    from tests.server.test_oidc import _make_oidc_config

    credentials, _ = _credentials(caller, "grant")
    if provider_kind == "oidc":
        _, _, stores, create_app = setup_app
        config = replace(
            _make_oidc_config(),
            redirect_uri="http://app.example.test/auth/callback",
            cookie_secret=stores["auth_provider"]._accounts_config.cookie_secret,
        )
        provider = UnifiedAuthProvider("oidc", oidc_config=config)
        provider.set_grant_revocation_check(DeviceGrantStore(caller.db_uri).is_revoked)
        caller.app = create_app(
            **{
                **stores,
                "auth_provider": provider,
                "account_store": None,
                "feature_flags": resolve_feature_flags({"OMNIGENT_FEATURES": "factory"}),
            }
        )
    engine = get_or_create_engine(caller.db_uri)
    failed = asyncio.Event()
    loop = asyncio.get_running_loop()

    def fault(_connection, _cursor, statement, *_args):
        if (
            "FROM users" in statement and "users.password_hash" in statement
        ) or "FROM device_grants" in statement:
            loop.call_soon_threadsafe(failed.set)
            raise sa.exc.OperationalError(statement, {}, RuntimeError("store unavailable"))

    try:
        with pytest.raises(RuntimeError, match="response already started") as error:
            async with _connect(caller, credentials, websocket=False) as wire:
                await _barrier(caller, wire)
                caller.clock[0] += 31
                offset = len(wire.messages)
                sa.event.listen(engine, "before_cursor_execute", fault)
                _publish_child(caller, caller.rows[0], "Child during store error")
                await asyncio.wait_for(failed.wait(), 8)
                await asyncio.wait_for(asyncio.shield(wire.task), 8)
    finally:
        sa.event.remove(engine, "before_cursor_execute", fault)
    assert isinstance(error.value.__cause__, sa.exc.OperationalError)
    assert not any(
        b"Child during store error" in message.get("body", b"")
        or b"[DONE]" in message.get("body", b"")
        for message in wire.messages[offset:]
    )
    # Reuse the failed stream's scope to prove the error did not become a cached refusal.
    with recorded_statements(caller.db_uri) as retried:
        await asyncio.to_thread(
            caller.app.state.agent_session_scope.require,
            HTTPConnection(wire.scope),
            caller.rows[0].id,
            "read",
            fresh_source=True,
        )
    assert _reads(retried) == ((1, 1) if provider_kind == "accounts" else (0, 2))


async def test_concurrent_caller_checks_share_one_read(caller):
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context
    from threading import Barrier, Event

    credentials, _ = _credentials(caller, "grant")
    engine = get_or_create_engine(caller.db_uri)
    start = Barrier(9)
    release = Event()
    reached = Event()

    def pause(_connection, _cursor, statement, *_args):
        if "FROM users" in statement and "users.password_hash" in statement:
            reached.set()
            assert release.wait(8)

    async with _connect(caller, credentials) as wire:
        connection = HTTPConnection(wire.scope)
        policy = caller.app.state.agent_session_scope

        def check():
            start.wait(timeout=8)
            policy.require(
                connection, caller.headers[ORCHESTRATION_SOURCE_HEADER], "read", fresh_source=True
            )

        sa.event.listen(engine, "before_cursor_execute", pause)
        # All nine barrier participants need a worker, independent of the default pool.
        executor = ThreadPoolExecutor(max_workers=9)
        loop = asyncio.get_running_loop()
        try:
            with recorded_statements(caller.db_uri) as statements:
                checks = [
                    loop.run_in_executor(executor, copy_context().run, check) for _ in range(8)
                ]
                await loop.run_in_executor(executor, start.wait, 8)
                try:
                    assert await loop.run_in_executor(executor, reached.wait, 2)
                finally:
                    release.set()
                    await asyncio.wait_for(asyncio.gather(*checks), 8)
            assert _reads(statements) == (1, 1)
        finally:
            release.set()
            executor.shutdown(wait=True)
            sa.event.remove(engine, "before_cursor_execute", pause)
        wire.assert_identity()
        assert "verified_policy_source_id" not in wire.scope["state"]


async def test_internal_caller_checks_keep_the_dispatch_owner(caller):
    from starlette.datastructures import Headers

    context = SimpleNamespace(app=caller.app, headers=Headers(caller.headers), user_id="alice")
    with recorded_statements(caller.db_uri) as statements:
        for row in caller.rows:
            await agent_session_scope.require_session_scope(
                context, row.id, "read", fresh_source=True
            )
    assert _reads(statements) == (0, 0)


@pytest.mark.parametrize("provider_kind", ["oidc", "oidc_grant", "header", "none"])
async def test_other_providers_keep_their_stream_results(caller, setup_app, provider_kind):
    from dataclasses import replace

    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.server.device_grant_store import DeviceGrantStore
    from tests.server.test_oidc import _make_oidc_config

    credentials, refresh = _credentials(
        caller, "grant" if provider_kind == "oidc_grant" else "cookie"
    )
    _, _, stores, create_app = setup_app
    provider = None
    if provider_kind.startswith("oidc"):
        config = replace(
            _make_oidc_config(),
            redirect_uri="http://app.example.test/auth/callback",
            cookie_secret=stores["auth_provider"]._accounts_config.cookie_secret,
        )
        provider = UnifiedAuthProvider("oidc", oidc_config=config)
        provider.set_grant_revocation_check(DeviceGrantStore(caller.db_uri).is_revoked)
    elif provider_kind == "header":
        provider = UnifiedAuthProvider("header", local_single_user=False)
        credentials = {"X-Forwarded-Email": "alice"}
    else:
        credentials = {}
    caller.app = create_app(
        **{
            **stores,
            "auth_provider": provider,
            "account_store": None,
            "permission_store": stores["permission_store"] if provider else None,
            "feature_flags": resolve_feature_flags({"OMNIGENT_FEATURES": "factory"}),
        }
    )
    ids = [caller.rows[0].id]
    async with _connect(caller, credentials) as wire:
        with recorded_statements(caller.db_uri) as statements:
            for _ in range(3):
                assert len((await wire.watch(ids))["items"]) == 1
        assert _reads(statements) == (0, 3 if refresh else 0)
        if refresh:
            _refuse(caller, "grant", refresh)
            assert (await wire.watch(ids))["items"] == []


@pytest.mark.parametrize("reason", ["grant", "tombstone", "password"])
async def test_child_events_keep_caller_checks_current_after_ready(caller, reason):
    credentials, refresh = _credentials(caller, "grant")
    async with _connect(caller, credentials, websocket=False) as wire:
        _refuse(caller, reason, refresh)
        caller.clock[0] += 31
        offset = len(wire.messages)
        with recorded_statements(caller.db_uri) as statements:
            _publish_child(caller, caller.rows[0], "Child after ready")
            await _barrier(caller, wire)
        assert not any(
            b"Child after ready" in message.get("body", b"") for message in wire.messages[offset:]
        )
        assert _reads(statements) == (1, int(reason == "grant"))
        wire.assert_identity()
