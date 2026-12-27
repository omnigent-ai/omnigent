"""Access through shared Factory projects: dark while gated off, never cached, bounded."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

from omnigent.db.db_models import (
    SqlConversation,
    SqlConversationMetadata,
)
from omnigent.db.query_context import current_query_name
from omnigent.db.utils import get_or_create_engine
from omnigent.debug_logging import current_user_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.auth import (
    LEVEL_COMMENT,
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
    SharingMode,
)
from omnigent.server.feature_flags import Feature, FeatureFlags, resolve_feature_flags
from omnigent.server.permissions import check_session_access, project_session_access_scope
from omnigent.server.routes._auth_helpers import require_access_and_level_sync
from omnigent.server.routes.projects import (
    _PROJECT_DELETE_PAGE_SIZE,
    _PROJECT_DELETE_PAGES_PER_REQUEST,
)
from omnigent.server.session_orchestration import require_owned_session
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.server.test_factory_lifecycle import FACTORY_TABLES
from tests.server.test_project_access_provider import (
    _PROVIDER_METHODS,
    AGENT_ID,
    ALICE,
    BOB,
    _build_app,
    _seed_session,
)

AS_ALICE = {"X-Forwarded-Email": ALICE}
AS_BOB = {"X-Forwarded-Email": BOB}


@pytest.mark.asyncio
async def test_ticketed_project_delete_leaves_sessions_untouched(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.factory.ticket_store import EventActor
    from omnigent.server.routes import _host_launch
    from omnigent.stores.host_store import HostStore

    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    app, _ = _app(db_uri, tmp_path, LiveFlags())
    sessions = SqlAlchemyConversationStore(db_uri)
    hosts = HostStore(db_uri)
    host_id, runner_id = "a" * 32, "b" * 32
    hosts.upsert_on_connect(host_id, "remote", ALICE)
    app.state.host_store = hosts
    monkeypatch.setattr(_host_launch, "_host_sharded", True)
    monkeypatch.setattr(app.state.host_registry, "get", lambda _host: None)
    try:
        async with _client(app) as client:
            session_id, project_id = await _seed(db_uri, client, opted_in=True, level=None)
            sessions.set_host_id(session_id, host_id, workspace="/tmp/demo")
            sessions.set_runner_id(session_id, runner_id)
            sessions.set_session_live_status(session_id, "running")
            app.state.factory.tickets.create_ticket(
                project_id, title="Ticket", description="", stage_id="open", actor=EventActor()
            )
            before = sessions.get_conversation(session_id)
            with recorded_statements(db_uri, own_work_only=True) as statements:
                response = await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE)
            assert response.status_code == 409 and "tickets first" in response.text
            assert not any(map(is_write_statement, statements)), statements
            assert sessions.get_conversation(session_id) == before
    finally:
        app.state.factory.close()


class _RecordingShares(SqlProjectShareProvider):
    """The SQL share provider, recording each call with its arguments."""

    def __init__(self, storage_location: str) -> None:
        super().__init__(storage_location)
        self.calls: list[tuple[str, tuple[Any, ...]]] = []


def _recording(name: str) -> Callable[..., Any]:
    inner = getattr(SqlProjectShareProvider, name)

    def method(self: _RecordingShares, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((name, args))
        return inner(self, *args, **kwargs)

    return method


for _name in _PROVIDER_METHODS:
    setattr(_RecordingShares, _name, _recording(_name))


def _app(
    db_uri: str,
    tmp_path: Path,
    features: str | FeatureFlags,
    *,
    plane: str | None = None,
    scheduled_task_store: Any = None,
    scheduled_task_dispatch: Any = None,
    conversation_store: SqlAlchemyConversationStore | None = None,
    without_project_store: bool = False,
    ticket_activity_peer: Any = None,
) -> tuple[FastAPI, _RecordingShares]:
    provider = _RecordingShares(db_uri)
    app = _build_app(
        db_uri,
        tmp_path,
        provider,
        features,
        plane=plane,
        scheduled_task_store=scheduled_task_store,
        scheduled_task_dispatch=scheduled_task_dispatch,
        conversation_store=conversation_store,
        without_project_store=without_project_store,
        ticket_activity_peer=ticket_activity_peer,
    )
    return app, provider


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _file(client: httpx.AsyncClient, session_id: str, project_id: str) -> None:
    filed = await client.patch(
        f"/v1/sessions/{session_id}", json={"project_id": project_id}, headers=AS_ALICE
    )
    assert filed.status_code == 200, filed.text


async def _seed(
    db_uri: str, client: httpx.AsyncClient, *, opted_in: bool, level: int | None
) -> tuple[str, str]:
    """Alice's session filed in her project, shared with Bob at *level*."""
    session_id = _seed_session(db_uri, ALICE)
    created = await client.post("/v1/projects", json={"name": "Board"}, headers=AS_ALICE)
    project_id = created.json()["id"]
    await _file(client, session_id, project_id)
    if opted_in:
        _set_opt_in(db_uri, project_id, enabled=True)
    if level is not None:
        _shares(db_uri, project_id, level)
    return session_id, project_id


def _set_opt_in(db_uri: str, project_id: str, *, enabled: bool) -> None:
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=ALICE, changes={"enabled": enabled}
    )


def _shares(db_uri: str, project_id: str, level: int | None) -> None:
    """Grant Bob *level* on the project, or revoke his grant for ``None``."""
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    shares = SqlProjectShareProvider(db_uri)
    if level is None:
        shares.revoke(project, BOB, actor=ALICE)
    else:
        shares.grant(project, BOB, level, actor=ALICE)


@contextlib.contextmanager
def _statements(db_uri: str) -> Iterator[list[tuple[str | None, str]]]:
    """Capture each statement with its query name."""
    statements: list[tuple[str | None, str]] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        statements.append((current_query_name(), statement))

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)


async def _level(client: httpx.AsyncClient, session_id: str) -> int | None:
    response = await client.get(f"/v1/sessions/{session_id}", headers=AS_BOB)
    return response.json()["permission_level"] if response.status_code == 200 else None


@dataclass(frozen=True)
class _FactoryFor(FeatureFlags):
    """The deployment's Factory gate on, with the flag live only for *users*."""

    users: frozenset[str] = frozenset()

    def enabled(self, feature: Feature) -> bool:
        return self.enabled_for(feature, current_user_id())

    def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
        if feature is Feature.FACTORY:
            return user_id in self.users
        return feature in self.enabled_features


def _factory_for(users: set[str], features: str = "") -> FeatureFlags:
    flags = resolve_feature_flags({"OMNIGENT_FEATURES": features})
    return _FactoryFor(enabled_features=flags.enabled_features, users=frozenset(users))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("features", "opted_in"),
    [("", True), ("factory", False)],
    ids=["flag-off", "flag-on-project-not-opted-in"],
)
async def test_gated_off_sharing_asks_no_provider_and_runs_no_factory_query(
    runtime_init: None, db_uri: str, tmp_path: Path, features: str, opted_in: bool
) -> None:
    app, provider = _app(db_uri, tmp_path, features)
    async with _client(app) as client:
        session_id, project_id = await _seed(db_uri, client, opted_in=opted_in, level=LEVEL_EDIT)
        with _statements(db_uri) as statements:
            alice_sessions = await client.get("/v1/sessions", headers=AS_ALICE)
            observed = [
                await _level(client, session_id),
                (await client.get(f"/v1/projects/{project_id}", headers=AS_BOB)).status_code,
                (await client.get("/v1/sessions", headers=AS_BOB)).json()["data"],
                [item["permission_level"] for item in alice_sessions.json()["data"]],
            ]
        assert provider.calls == []
        assert [
            (name, statement)
            for name, statement in statements
            if any(table in statement for table in FACTORY_TABLES)
            or (name or "").startswith("omnigent.factory")
        ] == []
        # With the flag off, not even the project a session is filed in is read.
        project_reads = [name for name, _ in statements if name and name.endswith("for_access")]
        assert bool(project_reads) is bool(features)
        # Main's owner-only answers: Bob's grant is stored but gives him nothing.
        assert observed == [None, 404, [], [LEVEL_OWNER]]

        listing = await client.get("/v1/projects", headers=AS_BOB)
        if not features:
            with _statements(db_uri) as move_statements:
                await _file(client, session_id, "")
            assert not any(
                "read_session_family_placements" in (name or "") for name, _ in move_statements
            ), move_statements
    assert listing.json()["data"] == []
    # Shared discovery runs unless Factory is globally disabled.
    assert [name for name, _ in provider.calls] == (["shared_with_me"] if features else [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("granted", "expected"),
    [
        (LEVEL_READ, LEVEL_READ),
        (LEVEL_EDIT, LEVEL_EDIT),
        (LEVEL_MANAGE, LEVEL_EDIT),
    ],
)
@pytest.mark.parametrize("visitor_enabled", [False, True])
async def test_a_project_grant_gives_its_session_level_until_the_project_turns_off(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    granted: int,
    expected: int,
    visitor_enabled: bool,
) -> None:
    enabled_users = {ALICE, BOB} if visitor_enabled else {ALICE}

    class PerUserFlags(FeatureFlags):
        def enabled(self, feature: Feature) -> bool:
            return self.enabled_for(feature, current_user_id())

        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return user_id in enabled_users if feature is Feature.FACTORY else False

    app, _ = _app(db_uri, tmp_path, PerUserFlags())
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    async with _client(app) as client:
        session_id, project_id = await _seed(db_uri, client, opted_in=True, level=granted)
        child = conversations.create_conversation(
            kind="sub_agent", parent_conversation_id=session_id, agent_id=AGENT_ID
        )

        info = await client.get("/v1/info", headers=AS_BOB)
        assert info.json()["factory_ticket_events_newest_first"] is True
        assert info.json()["features"]["factory"] is visitor_enabled
        assert await _level(client, session_id) == expected
        factory_url = f"/v1/projects/{project_id}/factory"
        settings = await client.get(factory_url, headers=AS_BOB)
        assert settings.status_code == 200, settings.text
        assert settings.json()["permission_level"] == granted
        assert (await client.get(f"/v1/projects/{project_id}", headers=AS_BOB)).status_code == 200
        assert (
            await client.get(f"/v1/projects/{project_id}/identities", headers=AS_BOB)
        ).status_code == 200
        listing = (await client.get("/v1/projects", headers=AS_BOB)).json()
        assert [item["id"] for item in listing["shared_projects"]] == [project_id]
        shared = (await client.get("/v1/factory/shared-projects", headers=AS_BOB)).json()
        assert [item["id"] for item in shared["data"]] == [project_id]
        edited = await client.put(
            f"{factory_url}/stages",
            json={"stages": settings.json()["stages"]["stages"]},
            headers=AS_BOB,
        )
        assert edited.status_code == (403 if granted == LEVEL_READ else 200), edited.text
        mandate = await client.patch(
            f"{factory_url}/settings", json={"mandate": "Ship weekly."}, headers=AS_BOB
        )
        assert mandate.status_code == (200 if granted == LEVEL_MANAGE else 403), mandate.text
        assert (
            await client.put(factory_url, json={"enabled": True}, headers=AS_BOB)
        ).status_code == 404
        if not visitor_enabled:
            own_project = await client.post(
                "/v1/projects", json={"name": "Personal project"}, headers=AS_BOB
            )
            assert own_project.status_code == 200
            assert (
                await client.put(
                    f"/v1/projects/{own_project.json()['id']}/factory",
                    json={"enabled": True},
                    headers=AS_BOB,
                )
            ).status_code == 404
        with project_session_access_scope(app.state.factory):
            allowed = [
                check_session_access(BOB, target, required, permissions, conversations)
                for target in (session_id, child.id)
                for required in (LEVEL_READ, LEVEL_COMMENT, LEVEL_EDIT, LEVEL_MANAGE)
            ]
        # A sub-agent delegates to its parent, as on main; a project never confers MANAGE.
        # Comment ranks between Read and Edit, so only a project's Edit lets Bob comment.
        editor = expected == LEVEL_EDIT
        assert allowed == [True, editor, editor, False] * 2

        enabled_users.remove(ALICE)
        assert await _level(client, session_id) is None
        assert (await client.get(factory_url, headers=AS_BOB)).status_code == 404
        assert (await client.get(f"/v1/projects/{project_id}", headers=AS_BOB)).status_code == 404
        assert (await client.get("/v1/factory/shared-projects", headers=AS_BOB)).json()[
            "data"
        ] == []
        assert (
            await client.put(factory_url, json={"enabled": True}, headers=AS_ALICE)
        ).status_code == 404
        app.state.permission_store.grant(BOB, session_id, LEVEL_READ)
        assert await _level(client, session_id) == LEVEL_READ
        app.state.permission_store.revoke(BOB, session_id)
        enabled_users.add(ALICE)
        assert await _level(client, session_id) == expected

        _set_opt_in(db_uri, project_id, enabled=False)
        assert await _level(client, session_id) is None
        assert (await client.get(f"/v1/projects/{project_id}", headers=AS_BOB)).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("direct_read", [False, True])
async def test_revoke_and_opt_out_apply_on_the_next_request_despite_the_cache(
    runtime_init: None, db_uri: str, tmp_path: Path, direct_read: bool
) -> None:
    app, _ = _app(db_uri, tmp_path, "factory")
    async with _client(app) as client:
        session_id, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_EDIT)
        # A direct READ grant is the part the resolve cache keeps.
        if direct_read:
            SqlAlchemyPermissionStore(db_uri).grant(BOB, session_id, LEVEL_READ)
        edited = await client.patch(
            f"/v1/sessions/{session_id}", json={"title": "Shared edit"}, headers=AS_BOB
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["permission_level"] == LEVEL_EDIT

        def watched_level():
            with TestClient(app).websocket_connect("/v1/sessions/updates", headers=AS_BOB) as ws:
                ws.send_json({"type": "watch", "session_ids": [session_id]})
                frame = ws.receive_json()
                assert frame["type"] == "snapshot", frame
                return frame["items"][0]["permission_level"] if frame["items"] else None

        assert watched_level() == LEVEL_EDIT
        levels = [await _level(client, session_id)]
        assert app.state.permission_store._resolve_cache

        for change in (
            lambda: _shares(db_uri, project_id, None),
            lambda: _shares(db_uri, project_id, LEVEL_EDIT),
            lambda: _set_opt_in(db_uri, project_id, enabled=False),
        ):
            change()
            levels.append(await _level(client, session_id))
            assert watched_level() == levels[-1]
    fallback = LEVEL_READ if direct_read else None
    assert levels == [LEVEL_EDIT, None, LEVEL_EDIT, fallback]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("factory_users", "filed", "ends", "child"),
    [
        ({ALICE}, True, True, False),
        ({ALICE}, True, True, True),
        (set(), True, False, False),
        ({ALICE, BOB}, False, False, False),
        (None, False, False, False),
    ],
    ids=["owner-on", "owner-on-child", "everyone-off", "unfiled", "factory-off"],
)
async def test_revoked_viewers_stream_ends_only_in_a_live_factory_project(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    factory_users: set[str] | None,
    filed: bool,
    ends: bool,
    child: bool,
) -> None:
    """While the project owner has Factory, a revoked viewer's stream ends at its next event.

    Bob's own flag is off there, and a sub-agent's stream follows its root's project.
    Otherwise, as on main, the stream keeps going and reads nothing.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import helpers as stream_helpers
    from tests.server.helpers import start_session_stream_collector

    # Recheck before every event, not after the session-updates interval.
    monkeypatch.setattr(sessions_module, "_SESSION_UPDATES_RESCAN_INTERVAL_S", 0.0)
    monkeypatch.setattr(stream_helpers, "_SESSION_STREAM_HEARTBEAT_INTERVAL_S", 0.01)
    app, _ = _app(db_uri, tmp_path, "" if factory_users is None else _factory_for(factory_users))
    try:
        async with _client(app) as client:
            session_id = _seed_session(db_uri, ALICE)
            project_id = ""
            if filed:
                project_id = (
                    await client.post("/v1/projects", json={"name": "Board"}, headers=AS_ALICE)
                ).json()["id"]
                await _file(client, session_id, project_id)
                _set_opt_in(db_uri, project_id, enabled=True)
            if ends:
                _shares(db_uri, project_id, LEVEL_READ)
            else:
                app.state.permission_store.grant(BOB, session_id, LEVEL_READ)
            # Grants and labels the recheck has no reason to read.
            for other in ("carol@example.com", "dave@example.com"):
                app.state.permission_store.grant(other, session_id, LEVEL_READ)
            SqlAlchemyConversationStore(db_uri).set_labels(session_id, {"topic": "a", "team": "b"})
            stream_id = session_id
            if child:
                stream_id = (
                    SqlAlchemyConversationStore(db_uri)
                    .create_conversation(
                        kind="sub_agent", parent_conversation_id=session_id, agent_id=AGENT_ID
                    )
                    .id
                )
            event = {"type": "session.status", "conversation_id": stream_id, "status": "running"}
            collector = await start_session_stream_collector(stream_id)
            # The test client returns the body only at the end, so count heartbeats as sent.
            sent: list[bytes] = []

            async def recording_app(scope: Scope, receive: Receive, send: Send) -> None:
                async def record(message: Message) -> None:
                    if message["type"] == "http.response.body":
                        sent.append(message.get("body", b""))
                    await send(message)

                await app(scope, receive, record)

            def heartbeats() -> int:
                return sum(chunk.count(b'"session.heartbeat"') for chunk in sent)

            stream_client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=recording_app), base_url="http://test"
            )
            task = asyncio.create_task(
                stream_client.get(f"/v1/sessions/{stream_id}/stream", headers=AS_BOB)
            )
            try:
                assert [v["user_id"] for v in (await collector.next_event())["viewers"]] == [BOB]
                if ends:
                    # Heartbeats carry nothing, so a dozen of them reread no access. A late
                    # recheck for the stream's own first events reads two grants each.
                    await poll_until_async(lambda: heartbeats() > 0, timeout_s=5)
                    with recorded_statements(db_uri) as idle:
                        idle_from = heartbeats()
                        await poll_until_async(lambda: heartbeats() > idle_from + 10, timeout_s=5)
                    assert len([sql for sql in idle if "session_permissions" in sql]) <= 4
                    _shares(db_uri, project_id, None)
                else:
                    app.state.permission_store.revoke(BOB, session_id)
                # One published before the stream subscribes is not seen, so keep publishing.
                with recorded_statements(db_uri) as statements:
                    for _ in range(200 if ends else 50):
                        session_stream.publish(stream_id, event)
                        if task.done():
                            break
                        await asyncio.sleep(0.01)
                if ends:
                    response = await asyncio.wait_for(task, 2.0)
                    assert '"session.status"' not in response.text, response.text
                    assert "[DONE]" not in response.text
                    assert response.text.count('"session.heartbeat"') > 10, response.text
                    # The recheck reads only the viewer's own grants, and no labels.
                    grant_reads = [sql for sql in statements if "FROM session_permissions" in sql]
                    assert grant_reads and all(
                        "session_permissions.user_id = " in sql for sql in grant_reads
                    ), grant_reads
                    assert not [sql for sql in statements if "FROM conversation_labels" in sql]
                else:
                    # As on main: an open stream outlives a plain share revoke.
                    assert not task.done()
                    # No access read per event; the open's own snapshot may still be running.
                    assert not [sql for sql in statements if "session_permissions" in sql]
                    for _ in range(200):
                        session_stream.close(stream_id)
                        if task.done():
                            break
                        await asyncio.sleep(0.01)
                    response = await asyncio.wait_for(task, 2.0)
                    assert '"session.status"' in response.text, response.text
                assert response.status_code == 200
            finally:
                session_stream.close(stream_id)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await stream_client.aclose()
                await collector.stop()
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["asc", "desc"])
@pytest.mark.parametrize("sort_by", ["created_at", "updated_at"])
async def test_session_list_private_cursor_crosses_revoked_page(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    order: str,
    sort_by: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = _app(db_uri, tmp_path, "factory")
    permissions = SqlAlchemyPermissionStore(db_uri)
    async with _client(app) as client:
        first = _seed_session(db_uri, ALICE)
        hidden, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_READ)
        last = _seed_session(db_uri, ALICE)
        for session_id in (first, hidden, last):
            permissions.grant(BOB, session_id, LEVEL_READ)
        _shares(db_uri, project_id, None)
        # Give the three generated sessions distinct sort positions.
        with get_or_create_engine(db_uri).begin() as conn:
            for index, session_id in enumerate((first, hidden, last), 1):
                created = index if order == "asc" else 4 - index
                conn.execute(
                    sa.update(SqlConversation)
                    .where(SqlConversation.id == session_id)
                    .values(created_at=created, updated_at=created)
                )
        params = {"visibility": "shared", "order": order, "sort_by": sort_by, "limit": 1}
        page = (await client.get("/v1/sessions", params=params, headers=AS_BOB)).json()
        assert [row["id"] for row in page["data"]] == [first]
        params["after"] = page["last_id"]
        denied = (await client.get("/v1/sessions", params=params, headers=AS_BOB)).json()
        assert denied["data"] == [] and denied["has_more"] is True
        assert hidden not in str(denied)
        assert denied["page_boundary"] is None
        assert len(denied["last_id"]) == 32
        params["after"] = denied["last_id"]
        with monkeypatch.context() as legacy:
            legacy.setattr(
                app.state.user_settings_store, "resolve_session_list_cursor", lambda *a, **kw: None
            )
            old_response = await client.get("/v1/sessions", params=params, headers=AS_BOB)
            assert old_response.status_code == 400
            assert old_response.json()["error"]["code"] == "stale_cursor"
        next_page = await client.get("/v1/sessions", params=params, headers=AS_BOB)
        assert [row["id"] for row in next_page.json()["data"]] == [last]
        assert (
            await client.get("/v1/sessions", params=params, headers=AS_ALICE)
        ).status_code == 400
        assert (
            await client.get(
                "/v1/sessions",
                params={**params, "order": "desc" if order == "asc" else "asc"},
                headers=AS_BOB,
            )
        ).status_code == 400
        # Only a private cursor pages backward; a plain id keeps prefix semantics.
        assert len(denied["first_id"]) == 32
        backward = {
            "visibility": "shared",
            "order": order,
            "sort_by": sort_by,
            "limit": 1,
            "before": denied["first_id"],
        }
        with monkeypatch.context() as legacy:
            legacy.setattr(
                app.state.user_settings_store, "resolve_session_list_cursor", lambda *a, **kw: None
            )
            old_response = await client.get("/v1/sessions", params=backward, headers=AS_BOB)
            assert old_response.status_code == 400
            assert old_response.json()["error"]["code"] == "stale_cursor"
        previous = await client.get("/v1/sessions", params=backward, headers=AS_BOB)
        assert [row["id"] for row in previous.json()["data"]] == [first]
        permissions.revoke(BOB, hidden)
        stale = await client.get("/v1/sessions", params=params, headers=AS_BOB)
        assert stale.status_code == 400 and hidden not in stale.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "owner_enabled,caller_enabled",
    [(True, True), (True, False), (False, True)],
    ids=["both-on", "caller-off", "owner-off"],
)
async def test_side_chat_cursor_only_hidden_by_live_owner_policy(
    runtime_init: None, db_uri: str, tmp_path: Path, owner_enabled: bool, caller_enabled: bool
) -> None:
    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and (
                (user_id == ALICE and owner_enabled) or (user_id == BOB and caller_enabled)
            )

    app, _ = _app(db_uri, tmp_path, LiveFlags())
    sessions = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    async with _client(app) as client:
        root, project = await _seed(db_uri, client, opted_in=True, level=LEVEL_READ)
        child = sessions.create_conversation(
            agent_id=AGENT_ID,
            project_id=project,
            parent_conversation_id=root,
            side_chat_parent_id=root,
            labels={"omnigent.side_chat": "1"},
        )
        permissions.grant(ALICE, child.id, LEVEL_OWNER)
        permissions.grant(BOB, child.id, LEVEL_READ)
        permissions.grant(BOB, root, LEVEL_READ)
        _shares(db_uri, project, None)
        with get_or_create_engine(db_uri).begin() as conn:
            conn.execute(
                sa.update(SqlConversation).where(SqlConversation.id == root).values(created_at=1)
            )
            conn.execute(
                sa.update(SqlConversation)
                .where(SqlConversation.id == child.id)
                .values(created_at=2)
            )
        with recorded_statements(db_uri, own_work_only=True) as statements:
            response = await client.get(
                "/v1/sessions",
                params={
                    "after": root,
                    "order": "asc",
                    "sort_by": "created_at",
                    "kind": "any",
                    "limit": 1,
                },
                headers=AS_BOB,
            )
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["data"] == []
        # The project ACL hides the child only while both the owner's and Bob's flags are on.
        if owner_enabled and caller_enabled:
            assert child.id not in response.text
            assert any(map(is_write_statement, statements))
        else:
            assert result["last_id"] == child.id
            assert not any(map(is_write_statement, statements))


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["asc", "desc"])
@pytest.mark.parametrize("sort_by", ["created_at", "updated_at"])
async def test_session_list_before_preserves_order_with_tied_times(
    runtime_init: None, db_uri: str, tmp_path: Path, order: str, sort_by: str
) -> None:
    app, _ = _app(db_uri, tmp_path, "factory")
    permissions = SqlAlchemyPermissionStore(db_uri)
    session_ids = [_seed_session(db_uri, ALICE) for _ in range(6)]
    for session_id in session_ids:
        permissions.grant(BOB, session_id, LEVEL_READ)
    with get_or_create_engine(db_uri).begin() as conn:
        conn.execute(
            sa.update(SqlConversation)
            .where(SqlConversation.id.in_(session_ids))
            .values(created_at=100, updated_at=100)
        )
    async with _client(app) as client:
        params = {"visibility": "shared", "order": order, "sort_by": sort_by}
        full = (await client.get("/v1/sessions", params=params, headers=AS_BOB)).json()["data"]
        assert len(full) == 6
        previous = (
            await client.get(
                "/v1/sessions",
                params={**params, "limit": 2, "before": full[4]["id"]},
                headers=AS_BOB,
            )
        ).json()
        # A plain before cursor returns the start of the prefix, in the list's order.
        assert [row["id"] for row in previous["data"]] == [row["id"] for row in full[:2]]
        assert previous["first_id"] == full[0]["id"]
        assert previous["last_id"] == full[1]["id"]
        assert previous["has_more"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("caller_on", [True, False], ids=["caller-on", "caller-off"])
async def test_session_lists_ask_the_provider_in_bounded_batches(
    runtime_init: None, db_uri: str, tmp_path: Path, caller_on: bool
) -> None:
    from omnigent.stores.project_store.access import MAX_LEVELS_BATCH

    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id in (
                {ALICE, BOB} if caller_on else {ALICE}
            )

    app, provider = _app(db_uri, tmp_path, LiveFlags())
    permissions = SqlAlchemyPermissionStore(db_uri)
    async with _client(app) as client:
        first, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_EDIT)
        sessions = SqlAlchemyConversationStore(db_uri)
        session_ids = [first] + [
            sessions.create_conversation(agent_id=AGENT_ID, project_id=project_id).id
            for _ in range(4)
        ]
        for session_id in session_ids:
            permissions.grant(ALICE, session_id, LEVEL_OWNER)
            permissions.grant(BOB, session_id, LEVEL_READ)

        provider.calls.clear()
        bob_rows = (await client.get("/v1/sessions", headers=AS_BOB)).json()["data"]
        asked = [len(args[1]) for name, args in provider.calls if name == "session_levels"]
        provider.calls.clear()
        alice_rows = (await client.get("/v1/sessions", headers=AS_ALICE)).json()["data"]

        assert sorted(row["id"] for row in bob_rows) == sorted(session_ids)
        assert {row["permission_level"] for row in bob_rows} == {LEVEL_EDIT}
        assert asked == [5]
        # The owner's rows already hold more than a project confers, so nothing is asked.
        assert len(alice_rows) == 5 and provider.calls == []

        root_ids = session_ids + [
            sessions.create_conversation(agent_id=AGENT_ID, project_id=project_id).id
            for _ in range(501 - len(session_ids))
        ]
        child_ids = []
        for root_id in root_ids:
            permissions.grant(ALICE, root_id, LEVEL_OWNER)
            permissions.grant(RESERVED_USER_PUBLIC, root_id, LEVEL_READ)
            child = sessions.create_conversation(
                agent_id=AGENT_ID, parent_conversation_id=root_id, kind="sub_agent"
            )
            permissions.grant(ALICE, child.id, LEVEL_OWNER)
            permissions.grant(BOB, child.id, LEVEL_READ)
            child_ids.append(child.id)

        roots = set(root_ids)
        root_reads = []

        def record_root_grants(_conn, _cursor, sql, parameters, *_args):
            if "FROM session_permissions" not in sql:
                return
            values = list(parameters.values()) if isinstance(parameters, dict) else parameters
            keys = [
                bytes(value).hex()
                if isinstance(value, (bytes, bytearray, memoryview))
                else str(value).replace("-", "")
                for value in values
            ]
            count = sum(key in roots for key in keys)
            if count:
                root_reads.append((count, sql, values))

        engine = get_or_create_engine(db_uri)
        sa.event.listen(engine, "before_cursor_execute", record_root_grants)
        try:
            page = await client.get("/v1/sessions?kind=sub_agent&limit=1000", headers=AS_BOB)
        finally:
            sa.event.remove(engine, "before_cursor_execute", record_root_grants)
        assert page.status_code == 200, page.text
        children = page.json()["data"]
        assert {row["id"] for row in children} == set(child_ids)
        assert {row["owner"] for row in children} == {ALICE}
        # Alice's flag puts the stale child grants under her project either way.
        assert {row["permission_level"] for row in children} == {LEVEL_EDIT}
        expected_batches = [MAX_LEVELS_BATCH] * (len(root_ids) // MAX_LEVELS_BATCH)
        if remainder := len(root_ids) % MAX_LEVELS_BATCH:
            expected_batches.append(remainder)
        # Bob's own flag adds one bounded owner read for each of the page's two boundary roots.
        boundary_reads = [1, 1] if caller_on else []
        assert sorted(count for count, _, _ in root_reads) == sorted(
            expected_batches * 3 + boundary_reads
        )
        assert all("session_permissions.user_id =" in sql for _, sql, _ in root_reads)
        assert all(
            len({ALICE, BOB, RESERVED_USER_PUBLIC}.intersection(values)) == 1
            for _, _, values in root_reads
        )


@pytest.mark.asyncio
async def test_a_project_edit_grant_raises_a_session_comment_grant(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    """
    Bob's Comment grant on the session ranks below the Edit his project gives.

    Comment is stored as 5, above Manage's 3 and Edit's 2, so comparing stored
    values would skip the project or keep Comment. The session's detail and its
    list row both report Edit.
    """
    app, _ = _app(db_uri, tmp_path, "factory")
    async with _client(app) as client:
        session_id, _ = await _seed(db_uri, client, opted_in=True, level=LEVEL_EDIT)
        SqlAlchemyPermissionStore(db_uri).grant(BOB, session_id, LEVEL_COMMENT)

        assert await _level(client, session_id) == LEVEL_EDIT
        rows = (await client.get("/v1/sessions", headers=AS_BOB)).json()["data"]
        assert [(row["id"], row["permission_level"]) for row in rows] == [(session_id, LEVEL_EDIT)]


@pytest.mark.asyncio
@pytest.mark.parametrize("granted", [LEVEL_READ, LEVEL_EDIT])
async def test_a_project_grant_lets_its_editors_comment(
    runtime_init: None, db_uri: str, tmp_path: Path, granted: int
) -> None:
    """
    With no grant of his own, Bob may comment only when the project gives him Edit.

    Comment is stored as 5, above every level a project gives, so comparing
    stored values would refuse the project's Edit too.
    """
    app, _ = _app(db_uri, tmp_path, "factory")
    async with _client(app) as client:
        session_id, _ = await _seed(db_uri, client, opted_in=True, level=granted)
    permissions = SqlAlchemyPermissionStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    with project_session_access_scope(app.state.factory):
        if granted == LEVEL_EDIT:
            access = require_access_and_level_sync(
                BOB, session_id, LEVEL_COMMENT, permissions, conversations
            )
            assert access.level == LEVEL_EDIT
        else:
            with pytest.raises(OmnigentError) as refused:
                require_access_and_level_sync(
                    BOB, session_id, LEVEL_COMMENT, permissions, conversations
                )
            assert refused.value.code == ErrorCode.FORBIDDEN


@pytest.mark.asyncio
@pytest.mark.parametrize("caller_on", [True, False], ids=["caller-on", "caller-off"])
async def test_an_access_check_shares_one_connection_only_for_a_caller_with_factory(
    runtime_init: None, db_uri: str, tmp_path: Path, caller_on: bool
) -> None:
    """With the caller's own flag off, each store call has its own connection, as on main."""
    app, _ = _app(db_uri, tmp_path, _factory_for({ALICE, BOB} if caller_on else {ALICE}))
    try:
        async with _client(app) as client:
            session_id, _ = await _seed(db_uri, client, opted_in=True, level=LEVEL_READ)
        permissions = SqlAlchemyPermissionStore(db_uri)
        conversations = SqlAlchemyConversationStore(db_uri)
        engine = get_or_create_engine(db_uri)
        checkouts: list[object] = []

        def count(dbapi_connection: object, *_args: object) -> None:
            checkouts.append(dbapi_connection)

        sa.event.listen(engine, "checkout", count)
        try:
            with project_session_access_scope(app.state.factory):
                allowed = check_session_access(
                    BOB, session_id, LEVEL_READ, permissions, conversations
                )
        finally:
            sa.event.remove(engine, "checkout", count)
        assert allowed
        assert (len(checkouts) == 1) is caller_on, len(checkouts)
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
async def test_runtime_session_levels_reuse_rows_for_sharing_policy(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = _app(db_uri, tmp_path, "factory")
    async with _client(app) as client:
        _, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_EDIT)
    conversations = SqlAlchemyConversationStore(db_uri)
    rows = [
        conversations.create_conversation(
            agent_id=AGENT_ID, project_id=project_id, workspace=workspace
        )
        for workspace in ("/workspace/project", "/")
    ]
    app.state.factory_sharing_mode = lambda: SharingMode.RESTRICTED_READ_ONLY
    policy_store = app.state.project_access_provider._conversations
    assert policy_store is not None
    load = Mock(wraps=policy_store.get_conversations)
    monkeypatch.setattr(policy_store, "get_conversations", load)

    assert app.state.factory.session_levels(BOB, rows) == {rows[0].id: LEVEL_READ}
    load.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE])
async def test_a_shared_project_is_readable_without_its_defaults_but_not_writable(
    runtime_init: None, db_uri: str, tmp_path: Path, level: int
) -> None:
    """Project writes check ``projects.user_id``, so even a Manager is refused them."""
    app, _ = _app(db_uri, tmp_path, "factory")
    async with _client(app) as client:
        _, project_id = await _seed(db_uri, client, opted_in=True, level=level)
        fetched = (await client.get(f"/v1/projects/{project_id}", headers=AS_BOB)).json()
        listed = (await client.get("/v1/projects", headers=AS_BOB)).json()["shared_projects"]
        writes = [
            (await client.patch(f"/v1/projects/{project_id}", json={"name": "B"}, headers=AS_BOB)),
            (await client.delete(f"/v1/projects/{project_id}", headers=AS_BOB)),
        ]
        renamed = await client.patch(
            f"/v1/projects/{project_id}", json={"name": "Board"}, headers=AS_ALICE
        )
        owned = (await client.get("/v1/projects", headers=AS_ALICE)).json()["data"]

    shared = {"id": project_id, "config": {}, "shared": True, "permission_level": level}
    assert fetched.items() >= shared.items()
    assert listed == [fetched]
    assert [response.status_code for response in writes] == [404, 404]
    assert renamed.status_code == 200, renamed.text
    assert [(entry["id"], "shared" in entry, entry["config"]) for entry in owned] == [
        (project_id, False, {"factory": {"enabled": True, "reviewer_choice_open": True}})
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("granted", [LEVEL_READ, LEVEL_EDIT])
async def test_a_session_a_project_shares_for_editing_stays_owned_for_agent_writes(
    runtime_init: None, db_uri: str, tmp_path: Path, granted: int
) -> None:
    app, _ = _app(db_uri, tmp_path, "factory")
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    async with _client(app) as client:
        session_id, _ = await _seed(db_uri, client, opted_in=True, level=granted)
    # Outside a request no project is consulted, as on main.
    assert require_owned_session(session_id, ALICE, conversations, permissions, private=True)
    with project_session_access_scope(app.state.factory):
        assert require_owned_session(session_id, ALICE, conversations, permissions, private=True)
        # Owner-private consumers still refuse a session the project shares for editing.
        if granted == LEVEL_EDIT:
            with pytest.raises(OmnigentError, match="shared with edit access"):
                require_owned_session(
                    session_id,
                    ALICE,
                    conversations,
                    permissions,
                    private=True,
                    owner_private=True,
                )


@pytest.mark.asyncio
async def test_no_caller_and_the_public_grantee_get_nothing_and_ask_nothing(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    app, provider = _app(db_uri, tmp_path, "factory")
    async with _client(app) as client:
        session_id, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_EDIT)
    session = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert session is not None
    runtime = app.state.factory
    provider.calls.clear()
    for caller in (None, "", RESERVED_USER_PUBLIC):
        assert runtime.session_levels(caller, [session]) == {}
        assert runtime.shared_projects(caller) == []
        assert runtime.shared_projects(caller, [project_id]) == []
    assert provider.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cleanup_case",
    [
        "live",
        "manager",
        "off",
        "capped-orphan",
        "split-family",
        "mid-batch-off",
        "legacy-client",
        "legacy-client-missing-representative",
        "moved-family",
    ],
)
async def test_factory_project_session_cleanup_and_delete(
    runtime_init: None, db_uri: str, tmp_path: Path, cleanup_case: str
) -> None:
    enabled_users = {ALICE, BOB}

    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return user_id in enabled_users if feature is Feature.FACTORY else False

    app, _ = _app(db_uri, tmp_path, LiveFlags())
    sessions = SqlAlchemyConversationStore(db_uri)
    projects = SqlAlchemyProjectStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    try:
        async with _client(app) as client:
            session_id, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_MANAGE)
            cleanup_url = f"/v1/projects/{project_id}/sessions:cleanup"
            delete_url = f"/v1/projects/{project_id}"
            unfile = {"archived": True, "project_id": "", "labels": {"omni_project": ""}}
            if cleanup_case == "manager":
                permissions.revoke(ALICE, session_id)
                permissions.grant(BOB, session_id, LEVEL_OWNER)
                with recorded_statements(db_uri, own_work_only=True) as statements:
                    refused = await client.post(cleanup_url, headers=AS_BOB)
                assert refused.status_code == 404, refused.text
                assert not any(map(is_write_statement, statements))
                refused = await client.patch(
                    f"/v1/sessions/{session_id}", json=unfile, headers=AS_BOB
                )
                assert refused.status_code == 403
                assert sessions.get_conversation(session_id).project_id == project_id
                assert (await client.delete(delete_url, headers=AS_BOB)).status_code == 404
                assert projects.get(project_id, user_id=ALICE) is not None
                return
            summaries = (await client.get("/v1/sessions/projects", headers=AS_ALICE)).json()
            assert summaries[0]["factory_enabled"] and summaries[0]["project_sessions_cleanup"]
            assert summaries[0]["sessions_follow_project_acl"] is True
            before = sessions.get_conversation(session_id)
            refused = await client.patch(
                f"/v1/sessions/{session_id}", json={**unfile, "title": "Rename"}, headers=AS_ALICE
            )
            assert refused.status_code == 403, refused.text
            assert sessions.get_conversation(session_id) == before
            member_ids = [session_id]
            additional = 130 if cleanup_case in ("live", "mid-batch-off") else 1
            if cleanup_case == "capped-orphan":
                additional = _PROJECT_DELETE_PAGE_SIZE * _PROJECT_DELETE_PAGES_PER_REQUEST + 1
            for index in range(additional):
                member = sessions.create_conversation(
                    agent_id=AGENT_ID,
                    project_id=project_id,
                    conversation_id=f"{index + 1:032x}"
                    if cleanup_case == "capped-orphan"
                    else None,
                    parent_conversation_id=session_id if index == 1 else None,
                    side_chat_parent_id=session_id if index == 2 else None,
                    labels={"omni_project": "Board"},
                )
                member_ids.append(member.id)
            sessions.add_new_sibling(session_id, member_ids[1], user_id=ALICE, move_existing=True)
            sessions.update_conversation(session_id, archived=True)
            if cleanup_case == "legacy-client-missing-representative":
                with sessions._conv_engine.begin() as connection:
                    connection.execute(
                        sa.delete(SqlConversation).where(SqlConversation.id == session_id)
                    )
            if cleanup_case in ("legacy-client", "legacy-client-missing-representative"):
                permissions.grant(ALICE, member_ids[1], LEVEL_OWNER)
                representative = await client.patch(
                    f"/v1/sessions/{member_ids[1]}", json=unfile, headers=AS_ALICE
                )
                assert representative.status_code == 403, representative.text
                assert not sessions.get_conversation(member_ids[1]).archived
                assert sessions.get_conversation(member_ids[1]).project_id == project_id
                assert projects.get(project_id, user_id=ALICE) is not None
                return
            if cleanup_case == "moved-family":
                other = await client.post(
                    "/v1/projects", json={"name": "Elsewhere"}, headers=AS_ALICE
                )
                other_id = other.json()["id"]
                archive = app.state.session_archive

                async def move_after_last_archive(request, user_id, member_id, **kwargs):
                    result = await archive(request, user_id, member_id, **kwargs)
                    if member_id == member_ids[1]:
                        _set_opt_in(db_uri, project_id, enabled=False)
                        assert sessions.set_conversation_project(session_id, other_id)
                    return result

                app.state.session_archive = move_after_last_archive
                try:
                    conflict = await client.post(cleanup_url, headers=AS_ALICE)
                finally:
                    app.state.session_archive = archive
                assert conflict.status_code == 409, conflict.text
                assert conflict.json()["error"]["cleanup_code"] == "partly_completed"
                assert {m.project_id for m in sessions.get_session_family(session_id)} == {
                    other_id
                }
                _set_opt_in(db_uri, project_id, enabled=True)
                retry = await client.post(cleanup_url, headers=AS_ALICE)
                assert retry.status_code == 200 and retry.json() == {"remaining": False}
                assert {m.project_id for m in sessions.get_session_family(session_id)} == {
                    other_id
                }
                return
            orphan_id = None
            if cleanup_case == "capped-orphan":
                assert session_id > max(member_ids[1:])
                orphan_id = member_ids[10]
                with get_or_create_engine(db_uri).begin() as connection:
                    connection.execute(
                        sa.delete(SqlConversation).where(SqlConversation.id == orphan_id)
                    )
                assert sessions.get_session_family(orphan_id) == []
                assert not sessions.set_conversation_project(
                    orphan_id, None, expected_project_id="f" * 32
                )
                assert orphan_id in sessions.list_project_conversation_ids_page(project_id)
            if cleanup_case == "off":
                permissions.grant(BOB, member_ids[1], LEVEL_OWNER)
                permissions.grant(ALICE, member_ids[1], LEVEL_EDIT)
                enabled_users.remove(ALICE)
                permissions.grant(BOB, session_id, LEVEL_MANAGE)
                with _statements(db_uri) as owner_off_reads:
                    shown = await client.get(f"/v1/sessions/{session_id}", headers=AS_BOB)
                assert shown.status_code == 200, shown.text
                project_reads = [
                    sql
                    for name, sql in owner_off_reads
                    if name
                    and name.endswith("select_projects_for_access")
                    and sql.lstrip().startswith("SELECT")
                ]
                assert len(project_reads) == 1, project_reads
                summaries = (await client.get("/v1/sessions/projects", headers=AS_ALICE)).json()
                assert summaries[0]["factory_enabled"] is True
                assert "sessions_follow_project_acl" not in summaries[0]
                with recorded_statements(db_uri, own_work_only=True) as statements:
                    refused = await client.post(cleanup_url, headers=AS_ALICE)
                assert refused.status_code == 409, refused.text
                assert refused.json()["error"]["cleanup_code"] == "factory_off"
                assert not any(map(is_write_statement, statements))
                refused = await client.patch(
                    f"/v1/sessions/{member_ids[1]}", json=unfile, headers=AS_ALICE
                )
                assert refused.status_code == 403, refused.text
                assert not sessions.get_conversation(member_ids[1]).archived
                assert projects.get(project_id, user_id=ALICE) is not None
                return
            if cleanup_case == "split-family":
                other = (
                    await client.post("/v1/projects", json={"name": "Other"}, headers=AS_ALICE)
                ).json()
                with get_or_create_engine(db_uri).begin() as connection:
                    connection.execute(
                        sa.update(SqlConversationMetadata)
                        .where(SqlConversationMetadata.id == member_ids[1])
                        .values(project_id=other["id"])
                    )
                earlier = sessions.create_conversation(
                    conversation_id="0" * 31 + "1",
                    agent_id=AGENT_ID,
                    project_id=project_id,
                    labels={"omni_project": "Board"},
                )
                peer = sessions.create_conversation(
                    conversation_id="0" * 31 + "2",
                    agent_id=AGENT_ID,
                    project_id=project_id,
                )
                sessions.add_new_sibling(earlier.id, peer.id, user_id=ALICE, move_existing=True)
                sessions.set_labels(earlier.id, {"omni_project": "Board", "keep": "value"})
                assert max(earlier.id, peer.id) < min(member_ids)
                before_members = {
                    sid: sessions.get_conversation(sid)
                    for sid in [*member_ids, earlier.id, peer.id]
                }
                with recorded_statements(db_uri, own_work_only=True) as statements:
                    refused = await client.post(cleanup_url, headers=AS_ALICE)
                assert refused.status_code == 409, refused.text
                error = refused.json()["error"]
                assert error["cleanup_code"] == "family_spans_projects"
                assert "owner" in error["message"] and "representative" in error["message"]
                assert "turn Factory off for the project" in error["message"]
                assert {
                    sid: sessions.get_conversation(sid) for sid in before_members
                } == before_members
                assert not any(map(is_write_statement, statements))
                assert projects.get(project_id, user_id=ALICE) is not None
                return
            if cleanup_case == "mid-batch-off":

                def turn_off_after_archive(_connection, _cursor, statement, *_args):
                    if statement.startswith("UPDATE conversations SET"):
                        enabled_users.clear()

                engine = get_or_create_engine(db_uri)
                sa.event.listen(engine, "after_cursor_execute", turn_off_after_archive)
                try:
                    interrupted = await client.post(cleanup_url, headers=AS_ALICE)
                finally:
                    sa.event.remove(engine, "after_cursor_execute", turn_off_after_archive)
                assert interrupted.status_code == 409, interrupted.text
                error = interrupted.json()["error"]
                assert error["cleanup_code"] == "partly_completed" and error["retryable"] is True
                assert "partly run" in error["message"]
                assert projects.get(project_id, user_id=ALICE) is not None
                return
            cleaned = await client.post(cleanup_url, headers=AS_ALICE)
            assert cleaned.status_code == 200, cleaned.text
            if cleanup_case == "capped-orphan":
                assert cleaned.json() == {"remaining": True}
                still_filed = sessions.list_project_conversation_ids_page(project_id)
                assert 0 < len(member_ids) - len(still_filed) <= 256
                cleaned = await client.post(cleanup_url, headers=AS_ALICE)
                assert cleaned.status_code == 200, cleaned.text
            assert cleaned.json() == {"remaining": False}
            with recorded_statements(db_uri, own_work_only=True) as statements:
                repeated = await client.post(cleanup_url, headers=AS_ALICE)
            assert repeated.status_code == 200 and repeated.json() == {"remaining": False}
            assert not any(map(is_write_statement, statements))
            deleted = await client.delete(delete_url, headers=AS_ALICE)
            assert deleted.status_code == 200, deleted.text
            assert projects.get(project_id, user_id=ALICE) is None
            for member_id in member_ids:
                kept = sessions.get_conversation(member_id)
                if member_id == orphan_id:
                    assert kept is None
                    with get_or_create_engine(db_uri).connect() as connection:
                        row = connection.execute(
                            sa.select(SqlConversationMetadata.project_id).where(
                                SqlConversationMetadata.id == member_id
                            )
                        ).one()
                        assert row.project_id is None
                else:
                    assert kept is not None and kept.archived and kept.project_id is None
                    assert "omni_project" not in kept.labels
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("split_database", [False, True])
@pytest.mark.parametrize("history", ["representative_missing", "all_missing"])
@pytest.mark.parametrize("mixed_project", [False, True])
async def test_project_cleanup_recovers_missing_family_history(
    tmp_path: Path, split_database: bool, history: str, mixed_project: bool
) -> None:
    enabled_users = {ALICE}

    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return user_id in enabled_users if feature is Feature.FACTORY else False

    db_uri = f"sqlite:///{tmp_path / 'cleanup.db'}"
    conversation_uri = f"sqlite:///{tmp_path / 'conversations.db'}" if split_database else None
    sessions = SqlAlchemyConversationStore(db_uri, conversation_uri)
    app, _provider = _app(db_uri, tmp_path, LiveFlags(), conversation_store=sessions)
    permissions = SqlAlchemyPermissionStore(db_uri)
    try:
        async with _client(app) as client:
            created = await client.post("/v1/projects", json={"name": "Board"}, headers=AS_ALICE)
            assert created.status_code == 200, created.text
            project_id = created.json()["id"]
            _set_opt_in(db_uri, project_id, enabled=True)

            root = sessions.create_conversation(agent_id=AGENT_ID, project_id=project_id)
            sibling = sessions.create_conversation(agent_id=AGENT_ID, project_id=project_id)
            permissions.grant(ALICE, root.id, LEVEL_OWNER)
            permissions.grant(ALICE, sibling.id, LEVEL_OWNER)
            sessions.add_new_sibling(root.id, sibling.id, user_id=ALICE)

            other_project_id = None
            if mixed_project:
                other = await client.post("/v1/projects", json={"name": "Other"}, headers=AS_ALICE)
                assert other.status_code == 200, other.text
                other_project_id = other.json()["id"]
                with sessions._engine.begin() as connection:
                    connection.execute(
                        sa.update(SqlConversationMetadata)
                        .where(SqlConversationMetadata.id == root.id)
                        .values(project_id=other_project_id)
                    )

            removed_ids = [root.id]
            if history == "all_missing":
                removed_ids.append(sibling.id)
            with sessions._conv_engine.begin() as connection:
                connection.execute(
                    sa.delete(SqlConversation).where(SqlConversation.id.in_(removed_ids))
                )

            expected_placements = {
                root.id: other_project_id if mixed_project else project_id,
                sibling.id: project_id,
            }
            anchor_id = sibling.id if history == "representative_missing" else root.id
            assert sessions.get_session_family_placements(anchor_id) == expected_placements
            family = sessions.get_session_family(anchor_id)
            assert {member.id for member in family} == (
                {sibling.id} if history == "representative_missing" else set()
            )

            cleanup_url = f"/v1/projects/{project_id}/sessions:cleanup"
            with recorded_statements(
                engines=[sessions._engine, sessions._conv_engine]
            ) as statements:
                response = await client.post(cleanup_url, headers=AS_ALICE)

            if mixed_project:
                assert response.status_code == 409, response.text
                assert response.json()["error"]["cleanup_code"] == "family_spans_projects"
                assert not any(map(is_write_statement, statements))
                assert sessions.get_session_family_placements(anchor_id) == expected_placements
                if history == "all_missing":
                    assert sessions.get_conversation(sibling.id) is None
                else:
                    surviving = sessions.get_conversation(sibling.id)
                    assert surviving is not None and not surviving.archived
                assert SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE) is not None
                return

            assert response.status_code == 200 and response.json() == {"remaining": False}, (
                response.text
            )
            assert sessions.get_session_family_placements(anchor_id) == {
                root.id: None,
                sibling.id: None,
            }
            if history == "representative_missing":
                restored = sessions.get_conversation(sibling.id)
                assert restored is not None and restored.archived and restored.project_id is None
            else:
                assert sessions.get_conversation(root.id) is None
                assert sessions.get_conversation(sibling.id) is None
            cleanup = await client.post(
                f"/v1/projects/{project_id}/sessions:cleanup", headers=AS_ALICE
            )
            assert cleanup.status_code == 200, cleanup.text
            deleted = await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE)
            assert deleted.status_code == 200, deleted.text
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("split_database", [False, True])
@pytest.mark.parametrize("missing_member_in_factory", [False, True])
async def test_session_move_checks_missing_family_placements(
    tmp_path: Path, split_database: bool, missing_member_in_factory: bool
) -> None:
    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    db_uri = f"sqlite:///{tmp_path / 'move.db'}"
    conversation_uri = f"sqlite:///{tmp_path / 'conversations.db'}" if split_database else None
    sessions = SqlAlchemyConversationStore(db_uri, conversation_uri)
    app, _provider = _app(db_uri, tmp_path, LiveFlags(), conversation_store=sessions)
    permissions = SqlAlchemyPermissionStore(db_uri)
    try:
        async with _client(app) as client:
            source_response = await client.post(
                "/v1/projects", json={"name": "Source"}, headers=AS_ALICE
            )
            target_response = await client.post(
                "/v1/projects", json={"name": "Target"}, headers=AS_ALICE
            )
            factory_response = await client.post(
                "/v1/projects", json={"name": "Factory"}, headers=AS_ALICE
            )
            assert source_response.status_code == target_response.status_code == 200
            assert factory_response.status_code == 200
            source_project_id = source_response.json()["id"]
            target_project_id = target_response.json()["id"]
            factory_project_id = factory_response.json()["id"]
            _set_opt_in(db_uri, factory_project_id, enabled=True)

            representative = sessions.create_conversation(
                agent_id=AGENT_ID, project_id=source_project_id
            )
            missing_history = sessions.create_conversation(
                agent_id=AGENT_ID, project_id=source_project_id
            )
            sessions.add_new_sibling(representative.id, missing_history.id, user_id=ALICE)
            permissions.grant(ALICE, representative.id, LEVEL_OWNER)
            permissions.grant(ALICE, missing_history.id, LEVEL_OWNER)

            if missing_member_in_factory:
                with sessions._engine.begin() as connection:
                    connection.execute(
                        sa.update(SqlConversationMetadata)
                        .where(SqlConversationMetadata.id == missing_history.id)
                        .values(project_id=factory_project_id)
                    )
            with sessions._conv_engine.begin() as connection:
                connection.execute(
                    sa.delete(SqlConversation).where(SqlConversation.id == missing_history.id)
                )

            before = sessions.get_session_family_placements(representative.id)
            assert set(before) == {representative.id, missing_history.id}
            response = await client.patch(
                f"/v1/sessions/{representative.id}",
                json={"project_id": target_project_id},
                headers=AS_ALICE,
            )

            if missing_member_in_factory:
                assert response.status_code == 403, response.text
                assert sessions.get_session_family_placements(representative.id) == before
            else:
                assert response.status_code == 200, response.text
                assert sessions.get_session_family_placements(representative.id) == {
                    representative.id: target_project_id,
                    missing_history.id: target_project_id,
                }
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["move", "move-and-title", "nest"])
@pytest.mark.parametrize("direction", ["into", "out_of"])
async def test_session_move_rechecks_factory_opt_in_inside_the_write(
    runtime_init: None, db_uri: str, tmp_path: Path, direction: str, change: str
) -> None:
    """A project that opts in to Factory after the route's check still refuses the move, and
    the refused PATCH changes nothing else. Joining a nest in the other project moves too."""
    app, _ = _app(db_uri, tmp_path, _factory_for({ALICE}, "sibling_sessions"))
    sessions = SqlAlchemyConversationStore(db_uri)
    engine = get_or_create_engine(db_uri)
    armed = False

    def opt_in_after_route_check(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        nonlocal armed
        # After the route's last Factory read, not its connection PRAGMAs, and before the write.
        if (
            armed
            and statement.lstrip().upper().startswith("SELECT")
            and (current_query_name() or "").endswith("select_projects_for_access")
        ):
            armed = False
            _set_opt_in(db_uri, opted_in, enabled=True)

    try:
        async with _client(app) as client:
            source_id, target_id = [
                (await client.post("/v1/projects", json={"name": name}, headers=AS_ALICE)).json()[
                    "id"
                ]
                for name in ("Source", "Target")
            ]
            opted_in = target_id if direction == "into" else source_id
            session_id = _seed_session(db_uri, ALICE)
            await _file(client, session_id, source_id)
            body: dict[str, Any] = {"project_id": target_id}
            if change == "move-and-title":
                body["title"] = "Renamed"
            elif change == "nest":
                nest_id = _seed_session(db_uri, ALICE)
                await _file(client, nest_id, target_id)
                body = {"nest_source_id": nest_id}
            armed = True
            sa.event.listen(engine, "after_cursor_execute", opt_in_after_route_check)
            try:
                moved = await client.patch(
                    f"/v1/sessions/{session_id}", json=body, headers=AS_ALICE
                )
            finally:
                sa.event.remove(engine, "after_cursor_execute", opt_in_after_route_check)
            assert not armed
            assert moved.status_code == 403, moved.text
            assert moved.json()["error"]["message"].startswith(
                "Sessions cannot move into or out of a Factory project."
            )
            after = sessions.get_conversation(session_id)
            assert (after.project_id, after.family_id, after.title) == (
                source_id,
                None,
                "Alice's session",
            )
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "factory_users", [{ALICE}, set(), None], ids=["owner-on", "everyone-off", "factory-off"]
)
async def test_a_patch_refused_after_its_checks_leaves_the_session_filed(
    runtime_init: None, db_uri: str, tmp_path: Path, factory_users: set[str] | None
) -> None:
    """A PATCH refused while a sandbox move holds the session doesn't move it either."""
    from omnigent.server.managed_hosts import new_move_claim

    app, _ = _app(db_uri, tmp_path, "" if factory_users is None else _factory_for(factory_users))
    sessions = SqlAlchemyConversationStore(db_uri)
    try:
        async with _client(app) as client:
            source_id, target_id = [
                (await client.post("/v1/projects", json={"name": name}, headers=AS_ALICE)).json()[
                    "id"
                ]
                for name in ("Source", "Target")
            ]
            session_id = _seed_session(db_uri, ALICE)
            await _file(client, session_id, source_id)
            assert sessions.set_runner_id(session_id, new_move_claim())
            refused = await client.patch(
                f"/v1/sessions/{session_id}",
                json={"project_id": target_id, "runner_id": ""},
                headers=AS_ALICE,
            )
            assert refused.status_code == 409, refused.text
            filed = sessions.get_conversation(session_id)
            assert filed is not None and filed.project_id == source_id
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
async def test_a_nest_refuses_a_session_filed_elsewhere_during_the_write(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    """A session filed into a live Factory project after the nest's checks stays there."""
    app, _ = _app(db_uri, tmp_path, _factory_for({ALICE}, "sibling_sessions"))
    sessions = SqlAlchemyConversationStore(db_uri)
    engine = get_or_create_engine(db_uri)
    armed = False

    def refile_before_the_write(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        nonlocal armed
        # After the nest read the session's project, before the write locks it.
        if armed and (current_query_name() or "").endswith("prepare_sibling_membership"):
            armed = False
            with engine.begin() as connection:
                connection.execute(
                    sa.update(SqlConversationMetadata)
                    .where(SqlConversationMetadata.id == session_id)
                    .values(project_id=factory_id)
                )

    try:
        async with _client(app) as client:
            source_id, target_id, factory_id = [
                (await client.post("/v1/projects", json={"name": name}, headers=AS_ALICE)).json()[
                    "id"
                ]
                for name in ("Source", "Target", "Factory")
            ]
            _set_opt_in(db_uri, factory_id, enabled=True)
            session_id = _seed_session(db_uri, ALICE)
            await _file(client, session_id, source_id)
            nest_id = _seed_session(db_uri, ALICE)
            await _file(client, nest_id, target_id)
            armed = True
            sa.event.listen(engine, "after_cursor_execute", refile_before_the_write)
            try:
                nested = await client.patch(
                    f"/v1/sessions/{session_id}",
                    json={"nest_source_id": nest_id},
                    headers=AS_ALICE,
                )
            finally:
                sa.event.remove(engine, "after_cursor_execute", refile_before_the_write)
            assert not armed
            assert nested.status_code == 409, nested.text
            after = sessions.get_conversation(session_id)
            assert after is not None and (after.project_id, after.family_id) == (factory_id, None)
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
async def test_legacy_project_delete_refuses_remaining_members_without_changes(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    from omnigent.stores.host_store import HostStore

    class FactoryOn(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    app, _ = _app(db_uri, tmp_path, FactoryOn())
    sessions = SqlAlchemyConversationStore(db_uri)
    hosts = HostStore(db_uri)
    host_id, runner_id = "a" * 32, "b" * 32
    hosts.upsert_on_connect(host_id, "session-host", ALICE)
    app.state.host_store = hosts
    try:
        async with _client(app) as client:
            active, project_id = await _seed(db_uri, client, opted_in=True, level=None)
            sessions.set_host_id(active, host_id, workspace="/tmp/demo")
            sessions.set_runner_id(active, runner_id)
            sessions.set_session_live_status(active, "running")
            archived = sessions.create_conversation(agent_id=AGENT_ID, project_id=project_id)
            sessions.update_conversation(archived.id, archived=True)
            before = {sid: sessions.get_conversation(sid) for sid in (active, archived.id)}
            host_before = hosts.get_host(host_id)
            with recorded_statements(db_uri, own_work_only=True) as statements:
                response = await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE)
            assert response.status_code == 409, response.text
            error = response.json()["error"]
            assert error["cleanup_code"] == "members_remaining"
            assert "upgrade" in error["message"].lower() and "cleanup" in error["message"]
            assert not any(map(is_write_statement, statements)), statements
            assert {sid: sessions.get_conversation(sid) for sid in before} == before
            assert hosts.get_host(host_id) == host_before
            assert SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE) is not None
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
async def test_factory_session_refuses_route_tool_and_automation_shares(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    import json
    import uuid

    from omnigent.runner.tool_dispatch import execute_tool
    from omnigent.server.scheduled.run_sharing import share_new_run_session
    from omnigent.spec.types import AgentSpec, SharePolicy
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

    enabled_users = {ALICE}

    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return user_id in enabled_users if feature is Feature.FACTORY else False

    app, _ = _app(db_uri, tmp_path, LiveFlags())
    permissions = app.state.permission_store
    async with _client(app) as client:
        session_id, project_id = await _seed(db_uri, client, opted_in=True, level=None)
        for grantee in (BOB, RESERVED_USER_PUBLIC, "local"):
            refused = await client.put(
                f"/v1/sessions/{session_id}/permissions",
                json={"user_id": grantee, "level": LEVEL_READ},
                headers=AS_ALICE,
            )
            assert refused.status_code == 403, refused.text
            assert "project's Share" in refused.json()["error"]["message"]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://example.com", headers=AS_ALICE
        ) as server_client:
            result = json.loads(
                await execute_tool(
                    tool_name="sys_session_share",
                    arguments=json.dumps({"user_id": BOB}),
                    server_client=server_client,
                    conversation_id=session_id,
                    agent_spec=AgentSpec(
                        spec_version=1, agent_session_sharing=SharePolicy.NON_PUBLIC
                    ),
                )
            )
        assert result == {
            "error": "access_denied",
            "session_id": session_id,
            "detail": (
                "This session gets access from its Factory project. "
                "Use the project's Share instead."
            ),
        }
        task = SqlAlchemyScheduledTaskStore(db_uri).create(
            uuid.uuid4().hex, "daily", "work", "FREQ=HOURLY", None, AGENT_ID, "UTC"
        )
        permissions.ensure_user(BOB)
        permissions.grant_for_scheduled_task(BOB, task.id, LEVEL_READ)
        conversation = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
        assert conversation is not None
        await share_new_run_session(
            task,
            conversation,
            permission_store=permissions,
            app_state=app.state,
            host_registry=None,
        )
        assert permissions.get_direct(BOB, session_id) is None
        conversations = SqlAlchemyConversationStore(db_uri)
        child = conversations.create_conversation(
            agent_id=AGENT_ID,
            parent_conversation_id=session_id,
            kind="sub_agent",
            title="Child work",
        )
        assert child.project_id is None
        child_share = await client.put(
            f"/v1/sessions/{child.id}/permissions",
            headers=AS_ALICE,
            json={"user_id": BOB, "level": LEVEL_READ},
        )
        assert child_share.status_code == 403, child_share.text
        assert permissions.get_direct(BOB, child.id) is None
        permissions.grant(BOB, child.id, LEVEL_READ)
        # The updates socket and opening the session follow Alice's flag, whatever Bob's.
        for bob_enabled in (True, False):
            if bob_enabled:
                enabled_users.add(BOB)
            else:
                enabled_users.discard(BOB)
            with TestClient(app).websocket_connect("/v1/sessions/updates", headers=AS_BOB) as ws:
                ws.send_json({"type": "watch", "session_ids": [child.id]})
                frame = ws.receive_json()
            listed = [item["id"] for item in frame["items"]]
            assert frame["type"] == "snapshot" and listed == []
            opened = await client.get(f"/v1/sessions/{child.id}", headers=AS_BOB)
            assert opened.status_code == 404, opened.text
        # Disabling the live flag restores sharing without changing stored settings.
        enabled_users.clear()
        stored_project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
        assert stored_project is not None and stored_project.config["factory"]["enabled"] is True
        shared = await client.put(
            f"/v1/sessions/{session_id}/permissions",
            json={"user_id": BOB, "level": LEVEL_READ},
            headers=AS_ALICE,
        )
        assert shared.status_code == 200, shared.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("factory", "actor"),
    [
        ("on", ALICE),
        ("off", ALICE),
        ("everyone-off", BOB),
        ("everyone-off", ALICE),
        ("owner-on", BOB),
    ],
    ids=[
        "factory-on",
        "factory-off",
        "everyone-off-collaborator",
        "everyone-off-owner",
        "owner-on-collaborator-off",
    ],
)
@pytest.mark.parametrize("path", ["clear", "rewind", "fork"])
async def test_continuations_copy_session_grants_only_outside_a_live_factory_project(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    factory: str,
    actor: str,
) -> None:
    """A continuation of a live Factory session copies only the owner's grant.

    The other user's ignored session grant stays behind and the project's Edit still reaches
    the new session. The project owner's flag decides, so a collaborator whose own flag is off
    copies only the owner too. With Factory off, the grant is copied, as on main. So it is with
    everyone's flag off; an owner's continuation leaves the project unread there.
    """
    from omnigent.server.routes.sessions import routes_core
    from tests.server.integration._session_continuation import (
        continue_session,
        create_placed_session,
        install_live_runner,
        resolve_harness_as,
    )

    features = "terminal_rewind_continuation" + (",factory" if factory == "on" else "")
    live_users = {"everyone-off": set(), "owner-on": {ALICE}}
    app, _ = _app(
        db_uri,
        tmp_path,
        _factory_for(live_users[factory], features) if factory in live_users else features,
    )
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    grantee = BOB if actor == ALICE else ALICE
    headers = {"X-Forwarded-Email": actor}
    resolve_harness_as(monkeypatch, "claude-sdk")
    seeded: list[str] = []
    seed = routes_core.remember_session_policy_project

    def record_seed(location: str, seeded_id: str, project: Any) -> None:
        seeded.append(seeded_id)
        seed(location, seeded_id, project)

    monkeypatch.setattr(routes_core, "remember_session_policy_project", record_seed)
    async with _client(app) as client, install_live_runner(app, monkeypatch):
        placed = {} if path != "fork" else {"host": False, "runner_id": None}
        source_id = await create_placed_session(client, store, user=actor, **placed)
        project_id = (
            await client.post("/v1/projects", json={"name": "Board"}, headers=AS_ALICE)
        ).json()["id"]
        if actor == ALICE:
            await _file(client, source_id, project_id)
        else:
            # Filed by its agent, a collaborator's session can sit in another's project.
            store.set_conversation_project(source_id, project_id)
        _set_opt_in(db_uri, project_id, enabled=True)
        _shares(db_uri, project_id, LEVEL_EDIT)
        permissions.grant(grantee, source_id, LEVEL_READ)

        with _statements(db_uri) as statements:
            if path == "fork":
                continued = await client.post(
                    f"/v1/sessions/{source_id}/fork",
                    json={"up_to_response_id": "resp_1", "continuation": True},
                    headers=headers,
                )
                assert continued.status_code == 201, continued.text
                new_id = continued.json()["id"]
            else:
                continued = await continue_session(client, store, source_id, path, headers)
                assert continued.is_success, continued.text
                new_id = continued.json()["session_id"]

        # Main's reads, plus the owner's policy for a collaborator's copy with the gate on.
        policy_reads = [
            sql
            for name, sql in statements
            if name and name.endswith("select_projects_for_access") and sql.startswith("SELECT")
        ]
        assert len(policy_reads) == (1 if actor == BOB and factory != "off" else 0)
        # Only an owner whose flag is on has the fork keep its project for later checks.
        assert set(seeded) == ({project_id} if factory == "on" else set())
        assert store.get_conversation(new_id).project_id == (
            project_id if actor == ALICE else None
        )
        copied = permissions.get(grantee, new_id)
        live = factory in ("on", "owner-on")
        assert (copied.level if copied else None) == (None if live else LEVEL_READ)
        owner = permissions.get(actor, new_id)
        assert owner is not None and owner.level == LEVEL_OWNER
        if actor == ALICE:
            assert await _level(client, new_id) == (LEVEL_EDIT if factory == "on" else LEVEL_READ)


@pytest.mark.asyncio
async def test_factory_session_legacy_share_is_hidden_but_project_viewer_still_reads(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    enabled_users = {ALICE, BOB}

    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return user_id in enabled_users if feature is Feature.FACTORY else False

    app, _ = _app(db_uri, tmp_path, LiveFlags())
    async with _client(app) as client:
        session_id, project_id = await _seed(db_uri, client, opted_in=True, level=None)
        permissions = app.state.permission_store
        permissions.ensure_user(BOB)
        permissions.grant(BOB, session_id, LEVEL_MANAGE)
        from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
        from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

        SqlAlchemyConversationStore(db_uri).set_labels(
            session_id, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}
        )
        assert await _level(client, session_id) is None
        # Alice's flag hides the legacy share from Bob's list, whatever his own flag.
        for bob_enabled in (True, False):
            (enabled_users.add if bob_enabled else enabled_users.discard)(BOB)
            with _statements(db_uri) as hidden_list:
                listed = await client.get("/v1/sessions?visibility=shared", headers=AS_BOB)
            assert listed.status_code == 200, listed.text
            assert session_id not in {row["id"] for row in listed.json()["data"]}
            assert (
                sum(
                    name is not None and name.endswith("select_projects_for_access")
                    for name, _ in hidden_list
                )
                == 1
            )
        _shares(db_uri, project_id, LEVEL_READ)
        # Bob's project share still lists, watches and reports the session, whatever his flag.
        for bob_enabled in (False, True):
            (enabled_users.add if bob_enabled else enabled_users.discard)(BOB)
            rows = (await client.get("/v1/sessions?visibility=shared", headers=AS_BOB)).json()
            assert [(row["id"], row["permission_level"]) for row in rows["data"]] == [
                (session_id, LEVEL_READ)
            ]
            with TestClient(app).websocket_connect("/v1/sessions/updates", headers=AS_BOB) as ws:
                ws.send_json({"type": "watch", "session_ids": [session_id]})
                frame = ws.receive_json()
            assert [item["id"] for item in frame["items"]] == [session_id]
            usage = (await client.get("/v1/usage", headers=AS_BOB)).json()
            assert [row["id"] for row in usage["sessions"]] == [session_id]
        with _statements(db_uri) as combined:
            assert await _level(client, session_id) == LEVEL_READ
        assert (
            sum(
                name is not None
                and name.endswith(("select_projects_for_access", "select_factory_project"))
                for name, _ in combined
            )
            == 1
        )
        with _statements(db_uri) as combined_list:
            assert (
                await client.get("/v1/sessions?visibility=shared", headers=AS_BOB)
            ).status_code == 200
        assert (
            sum(
                name is not None
                and name.endswith(("select_projects_for_access", "select_factory_project"))
                for name, _ in combined_list
            )
            == 1
        )
        # Stored grants survive, and become effective again when Factory is off.
        _set_opt_in(db_uri, project_id, enabled=False)
        assert await _level(client, session_id) == LEVEL_MANAGE


@pytest.mark.asyncio
async def test_project_cleanup_routes_each_family_member_to_its_host(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from types import SimpleNamespace

    from omnigent.server.routes import _host_launch
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.server.routes._sessions import common
    from omnigent.stores.host_store import HostStore

    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    first, _ = _app(db_uri, tmp_path, LiveFlags())
    second, _ = _app(db_uri, tmp_path, LiveFlags())
    stores = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    hosts = HostStore(db_uri)
    host_a, host_b = "a" * 32, "b" * 32
    runner_a, runner_b = "c" * 32, "d" * 32
    hosts.upsert_on_connect(host_a, "first", ALICE)
    hosts.upsert_on_connect(host_b, "second", ALICE)
    first.state.host_store = second.state.host_store = hosts
    tunnel = SimpleNamespace(
        hello=SimpleNamespace(version="test"), pending_stops={}, pending_runner_status={}
    )
    stopped: set[str] = set()

    def send(connection: Any, text: str) -> None:
        frame = json.loads(text)
        if frame["kind"] == "host.runner_status":
            connection.pending_runner_status[frame["request_id"]].set_result({"status": "unknown"})
        else:
            stopped.add(frame["runner_id"])
            connection.pending_stops[frame["request_id"]].set_result({"status": "stopped"})

    monkeypatch.setattr(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)
    for replica in (first, second):
        monkeypatch.setattr(replica.state.host_registry, "send_text", send)
    monkeypatch.setattr(
        first.state.host_registry, "get", lambda host: tunnel if host == host_a else None
    )
    monkeypatch.setattr(
        second.state.host_registry, "get", lambda host: tunnel if host == host_b else None
    )
    monkeypatch.setattr(_host_launch, "_host_sharded", True)

    def loaded(session_id: str):
        session = stores.get_conversation(session_id)
        assert session is not None
        return session

    try:
        async with _client(first) as a, _client(second) as b:
            root, project_id = await _seed(db_uri, a, opted_in=True, level=None)
            remote_member = stores.create_conversation(agent_id=AGENT_ID, project_id=project_id)
            permissions.grant(BOB, remote_member.id, LEVEL_OWNER)
            stores.add_new_sibling(root, remote_member.id, user_id=ALICE, move_existing=True)
            stores.set_host_id(root, host_a, workspace="/tmp/demo-a")
            stores.set_runner_id(root, runner_a)
            stores.set_host_id(remote_member.id, host_b, workspace="/tmp/demo-b")
            stores.set_runner_id(remote_member.id, runner_b)
            common._session_status_cache[root] = "running"
            common._session_status_cache[remote_member.id] = "running"
            url = f"/v1/projects/{project_id}/sessions:cleanup"
            response = await a.post(url, headers=AS_ALICE)
            assert response.status_code == 200 and response.json() == {"remaining": True}
            response = await a.post(url, headers=AS_ALICE)
            assert response.status_code == 400, response.text
            assert response.json()["error"]["slice_key"] == host_b
            assert response.json()["error"]["replay_safe"] is True
            response = await b.post(
                url, headers={**AS_ALICE, "X-Databricks-Omnigent-Slice-Key": host_b}
            )
            assert response.status_code == 200 and response.json() == {"remaining": False}, (
                response.text
            )
            response = await a.delete(f"/v1/projects/{project_id}", headers=AS_ALICE)
            assert response.status_code == 200, response.text
            assert all(loaded(sid).archived for sid in (root, remote_member.id))
            assert all(loaded(sid).project_id is None for sid in (root, remote_member.id))
            assert stopped == {runner_a, runner_b}
    finally:
        if "root" in locals():
            common._session_status_cache.pop(root, None)
        if "remote_member" in locals():
            common._session_status_cache.pop(remote_member.id, None)
        first.state.factory.close()
        second.state.factory.close()


@pytest.mark.asyncio
async def test_cancelled_cleanup_joins_archive_write_and_host_stop(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from types import SimpleNamespace

    from omnigent.server.routes import _host_launch
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.stores.host_store import HostStore

    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    app, _ = _app(db_uri, tmp_path, LiveFlags())
    stores = SqlAlchemyConversationStore(db_uri)
    hosts = HostStore(db_uri)
    host_id, runner_id = "a" * 32, "b" * 32
    hosts.upsert_on_connect(host_id, "test", ALICE)
    app.state.host_store = hosts
    connection = SimpleNamespace(
        hello=SimpleNamespace(version="test"), pending_stops={}, pending_runner_status={}
    )
    monkeypatch.setattr(
        app.state.host_registry, "get", lambda host: connection if host == host_id else None
    )
    monkeypatch.setattr(_host_launch, "_host_sharded", True)
    monkeypatch.setattr(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)
    sent = asyncio.Event()
    frames: list[dict[str, Any]] = []

    def send_text(conn: Any, text: str) -> None:
        frame = json.loads(text)
        if frame["kind"] == "host.runner_status":
            conn.pending_runner_status[frame["request_id"]].set_result({"status": "unknown"})
        else:
            frames.append(frame)
            sent.set()

    monkeypatch.setattr(app.state.host_registry, "send_text", send_text)
    entered, release = threading.Event(), threading.Event()
    engine = get_or_create_engine(db_uri)

    def block_archive(
        conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        if (
            statement.lower().lstrip().startswith("update conversations set")
            and "archived" in statement.lower()
        ):
            entered.set()
            assert release.wait(10)

    try:
        async with _client(app) as client:
            session_id, project_id = await _seed(db_uri, client, opted_in=True, level=None)
            stores.set_host_id(session_id, host_id, workspace="/tmp/demo")
            stores.set_runner_id(session_id, runner_id)
            sa.event.listen(engine, "after_cursor_execute", block_archive)
            cleanup = asyncio.create_task(
                client.post(f"/v1/projects/{project_id}/sessions:cleanup", headers=AS_ALICE)
            )
            assert await asyncio.to_thread(entered.wait, 10)
            cleanup.cancel()
            await asyncio.sleep(0)
            assert not cleanup.done()
            release.set()
            await asyncio.wait_for(sent.wait(), 10)
            assert not cleanup.done()
            assert len(frames) == 1
            assert stores.get_conversation(session_id).project_id == project_id
            frame = frames[0]
            assert frame["runner_id"] == runner_id
            connection.pending_stops[frame["request_id"]].set_result({"status": "stopped"})
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(cleanup, 10)
            result = stores.get_conversation(session_id)
            assert result.archived and result.project_id == project_id
            retried = await client.post(
                f"/v1/projects/{project_id}/sessions:cleanup", headers=AS_ALICE
            )
            assert retried.status_code == 200 and retried.json() == {"remaining": False}
            assert stores.get_conversation(session_id).project_id is None
    finally:
        release.set()
        sa.event.remove(engine, "after_cursor_execute", block_archive)
        app.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("move_tunnel", [False, True])
async def test_cleanup_waits_for_peer_stop_and_retries_archived_member(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    move_tunnel: bool,
) -> None:
    import json
    from types import SimpleNamespace

    from omnigent.server.routes import _host_launch
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.stores.host_store import HostStore

    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    first, _ = _app(db_uri, tmp_path, LiveFlags())
    second, _ = _app(db_uri, tmp_path, LiveFlags())
    stores = SqlAlchemyConversationStore(db_uri)
    hosts = HostStore(db_uri)
    host_a, host_b, runner_a, runner_b = (x * 32 for x in "abcd")
    hosts.upsert_on_connect(host_a, "first", ALICE)
    hosts.upsert_on_connect(host_b, "second", ALICE)
    first.state.host_store = second.state.host_store = hosts
    monkeypatch.setattr(_host_launch, "_host_sharded", True)
    monkeypatch.setattr(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)
    replies = {
        host_a: {"status": "failed", "error": "other failure"},
        host_b: {"status": "stopped"},
    }
    sent: list[tuple[str, dict[str, Any]]] = []
    connections = {
        host: SimpleNamespace(
            hello=SimpleNamespace(version="test"), pending_stops={}, pending_runner_status={}
        )
        for host in (host_a, host_b)
    }
    locations = {host_a: first, host_b: second}
    for app in (first, second):
        monkeypatch.setattr(
            app.state.host_registry,
            "get",
            lambda candidate, replica=app: (
                connections.get(candidate) if locations.get(candidate) is replica else None
            ),
        )

        def send(connection: Any, text: str) -> None:
            frame = json.loads(text)
            if frame["kind"] == "host.runner_status":
                connection.pending_runner_status[frame["request_id"]].set_result(
                    {"status": "unknown"}
                )
                return
            host = next(key for key, value in connections.items() if value is connection)
            sent.append((host, frame))
            connection.pending_stops[frame["request_id"]].set_result(replies[host])

        monkeypatch.setattr(app.state.host_registry, "send_text", send)
    try:
        async with _client(first) as client:
            root, project_id = await _seed(db_uri, client, opted_in=True, level=None)
            sibling = stores.create_conversation(agent_id=AGENT_ID, project_id=project_id)
            stores.add_new_sibling(root, sibling.id, user_id=ALICE, move_existing=True)
            for session_id, host_id, runner_id in (
                (root, host_a, runner_a),
                (sibling.id, host_b, runner_b),
            ):
                stores.set_host_id(session_id, host_id, workspace="/tmp/demo")
                stores.set_runner_id(session_id, runner_id)
            url = f"/v1/projects/{project_id}/sessions:cleanup"
            failed = await client.post(url, headers=AS_ALICE)
            assert failed.status_code == 409, failed.text
            assert stores.get_conversation(root).archived
            assert stores.get_conversation(root).project_id == project_id
            async with _client(second) as peer:
                progress = await peer.post(url, headers=AS_ALICE)
                assert progress.status_code == 200 and progress.json() == {"remaining": True}
                assert stores.get_conversation(sibling.id).archived
                assert stores.get_conversation(sibling.id).project_id == project_id
                replies[host_a] = {"status": "failed", "error": f"unknown runner: {runner_a}"}
                if move_tunnel:
                    locations[host_a] = second
                    redirect = await client.post(url, headers=AS_ALICE)
                    assert redirect.status_code == 400, redirect.text
                    assert redirect.json()["error"]["slice_key"] == host_a
                owner = peer if move_tunnel else client
                failed = await owner.post(url, headers=AS_ALICE)
                assert failed.status_code == 409, failed.text
                assert stores.get_conversation(root).project_id == project_id
                replies[host_a] = {"status": "stopped"}
                completed = await owner.post(url, headers=AS_ALICE)
                assert completed.status_code == 200 and completed.json() == {"remaining": False}
            assert stores.get_conversation(root).project_id is None
            assert stores.get_conversation(sibling.id).project_id is None
            assert [host for host, _ in sent] == [host_a, host_b, host_a, host_a]
    finally:
        first.state.factory.close()
        second.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("archive_mode", ["cleanup", "ordinary", "host_dead"])
async def test_cleanup_shared_runner_uses_owner_stop_receipt(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    archive_mode: str,
) -> None:
    import json
    from types import SimpleNamespace

    from omnigent.server.project_session_cleanup import (
        _STOP_RECEIPT_LABEL,
        archive_project_member,
        unfile_archived_project_family,
    )
    from omnigent.server.routes import _host_launch
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.stores.host_store import HostStore

    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    app, _ = _app(db_uri, tmp_path, LiveFlags())
    other, _ = _app(db_uri, tmp_path, LiveFlags())
    stores = SqlAlchemyConversationStore(db_uri)
    hosts = HostStore(db_uri)
    host_id, runner_id = "a" * 32, "b" * 32
    hosts.upsert_on_connect(host_id, "test", ALICE)
    app.state.host_store = other.state.host_store = hosts
    connection = SimpleNamespace(
        hello=SimpleNamespace(version="test"), pending_stops={}, pending_runner_status={}
    )
    for replica in (app, other):
        monkeypatch.setattr(
            replica.state.host_registry,
            "get",
            lambda host: connection if host == host_id else None,
        )
    monkeypatch.setattr(_host_launch, "_host_sharded", True)
    monkeypatch.setattr(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)
    status = ["alive"]
    stop_result = [{"status": "stopped"}]
    stops: list[str] = []

    def send(conn: Any, text: str) -> None:
        frame = json.loads(text)
        if frame["kind"] == "host.runner_status":
            conn.pending_runner_status[frame["request_id"]].set_result({"status": status[0]})
        else:
            stops.append(frame["runner_id"])
            conn.pending_stops[frame["request_id"]].set_result(stop_result[0])

    for replica in (app, other):
        monkeypatch.setattr(replica.state.host_registry, "send_text", send)
    try:
        async with _client(app) as client:
            root, project_id = await _seed(db_uri, client, opted_in=True, level=None)
            stores.set_host_id(root, host_id, workspace="/tmp/demo")
            stores.set_runner_id(root, runner_id)
            forged = f"{root}:{host_id}:{runner_id}"
            patched = await client.patch(
                f"/v1/sessions/{root}",
                headers=AS_ALICE,
                json={"labels": {_STOP_RECEIPT_LABEL: forged}},
            )
            assert patched.status_code == 400
            from tests.server.helpers import build_agent_bundle

            uploaded = await client.post(
                "/v1/sessions",
                headers=AS_ALICE,
                data={"metadata": json.dumps({"labels": {_STOP_RECEIPT_LABEL: forged}})},
                files={
                    "bundle": ("agent.tar.gz", build_agent_bundle("proof"), "application/gzip")
                },
            )
            assert uploaded.status_code == 201, uploaded.text
            assert (
                _STOP_RECEIPT_LABEL
                not in stores.get_conversation(uploaded.json()["session_id"]).labels
            )
            created = await client.post(
                "/v1/sessions",
                headers=AS_ALICE,
                json={
                    "agent_id": AGENT_ID,
                    "project_id": project_id,
                    "parent_session_id": root,
                    "labels": {_STOP_RECEIPT_LABEL: forged},
                },
            )
            assert created.status_code == 201, created.text
            child = stores.get_conversation(created.json()["id"])
            assert _STOP_RECEIPT_LABEL not in child.labels
            assert child.kind == "sub_agent"
            assert child.runner_id == runner_id and child.parent_conversation_id == root
            assert child.family_id != root
            from starlette.requests import Request

            from omnigent.server.session_sharing import factory_session_policy_scope

            project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
            request = Request({"type": "http", "headers": [], "app": app})
            with factory_session_policy_scope(app.state.factory):
                with pytest.raises(OmnigentError):
                    await archive_project_member(
                        request, ALICE, project, child, wait_for_stop=True
                    )
                assert stores.get_conversation(child.id).project_id == project_id
                assert stops == []
                status[0] = "unknown"
                with pytest.raises(OmnigentError):
                    await archive_project_member(
                        request, ALICE, project, child, wait_for_stop=True
                    )
            assert stops == []
            if archive_mode == "host_dead":
                status[0] = "dead"
                stop_result[0] = {"status": "failed", "error": f"unknown runner: {runner_id}"}
            if archive_mode == "ordinary":
                from omnigent.server.routes.sessions import routes_core

                spawn = routes_core._spawn_archive_stop
                spawned = []

                def retain_stop(*args, **kwargs):
                    task = spawn(*args, **kwargs)
                    spawned.append(task)
                    return task

                with monkeypatch.context() as patch:
                    patch.setattr(routes_core, "_spawn_archive_stop", retain_stop)
                    archived = await client.patch(
                        f"/v1/sessions/{root}", headers=AS_ALICE, json={"archived": True}
                    )
                assert archived.status_code == 200, archived.text
                assert len(spawned) == 1 and await spawned[0]
                assert _STOP_RECEIPT_LABEL in stores.get_conversation(root).labels
            with factory_session_policy_scope(app.state.factory):
                await archive_project_member(
                    request, ALICE, project, stores.get_conversation(root), wait_for_stop=True
                )
            parent = stores.get_conversation(root)
            assert parent.archived and parent.project_id == project_id
            assert _STOP_RECEIPT_LABEL in parent.labels
            assert stops == [runner_id]
            await unfile_archived_project_family(project, root, [parent], stores)
            # Another replica reads the receipt, but a live runner wins over it.
            status[0] = "alive"
            async with _client(other) as peer:
                response = await peer.post(
                    f"/v1/projects/{project_id}/sessions:cleanup", headers=AS_ALICE
                )
                assert response.status_code == 409, response.text
                assert stores.get_conversation(child.id).project_id == project_id
                status[0] = "unknown"
                response = await peer.post(
                    f"/v1/projects/{project_id}/sessions:cleanup", headers=AS_ALICE
                )
                assert response.status_code == 200 and response.json() == {"remaining": False}
            assert stores.get_conversation(child.id).project_id is None
            assert stops == [runner_id]
            deleted = await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE)
            assert deleted.status_code == 200, deleted.text
    finally:
        app.state.factory.close()
        other.state.factory.close()


def test_cleanup_stop_receipt_binds_owning_ancestor_and_runner(
    runtime_init: None, db_uri: str
) -> None:
    from omnigent.server.project_session_cleanup import (
        _STOP_RECEIPT_LABEL,
        _stop_receipt_value,
        runner_stop_receipt_host,
    )

    stores = SqlAlchemyConversationStore(db_uri)
    parent = _seed_session(db_uri, ALICE)
    host_id, runner_id = "a" * 32, "b" * 32
    stores.set_host_id(parent, host_id, workspace="/tmp/demo")
    stores.set_runner_id(parent, runner_id)
    child = stores.create_conversation(agent_id=AGENT_ID, parent_conversation_id=parent)
    stores.set_runner_id(child.id, runner_id)
    stores.set_labels(
        parent, {_STOP_RECEIPT_LABEL: _stop_receipt_value(child.id, host_id, runner_id)}
    )
    assert runner_stop_receipt_host(stores.get_conversation(child.id), stores) is None
    stores.set_labels(
        parent, {_STOP_RECEIPT_LABEL: _stop_receipt_value(parent, host_id, runner_id)}
    )
    assert runner_stop_receipt_host(stores.get_conversation(child.id), stores) == host_id
    with get_or_create_engine(db_uri).begin() as db:
        db.execute(
            sa.update(SqlConversationMetadata)
            .where(SqlConversationMetadata.id == parent)
            .values(runner_id="c" * 32)
        )
    assert runner_stop_receipt_host(stores.get_conversation(child.id), stores) == host_id
    with get_or_create_engine(db_uri).begin() as db:
        db.execute(
            sa.update(SqlConversationMetadata)
            .where(SqlConversationMetadata.id == child.id)
            .values(runner_id="c" * 32)
        )
    assert runner_stop_receipt_host(stores.get_conversation(child.id), stores) is None


@pytest.mark.asyncio
async def test_cleanup_shared_runner_accepts_host_dead_without_receipt(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from types import SimpleNamespace

    from omnigent.server.routes._sessions.orchestration import _archive_stop

    app, _ = _app(db_uri, tmp_path, "factory")
    stores = SqlAlchemyConversationStore(db_uri)
    host_id, runner_id = "a" * 32, "b" * 32
    parent = _seed_session(db_uri, ALICE)
    stores.set_host_id(parent, host_id, workspace="/tmp/demo")
    stores.set_runner_id(parent, runner_id)
    child = stores.create_conversation(
        agent_id=AGENT_ID, parent_conversation_id=parent, kind="sub_agent", runner_id=runner_id
    )
    stores.update_conversation(child.id, archived=True)
    connection = SimpleNamespace(pending_runner_status={})
    monkeypatch.setattr(app.state.host_registry, "get", lambda host: connection)
    frames = []

    def send(conn: Any, text: str) -> None:
        frame = json.loads(text)
        frames.append(frame)
        assert frame["kind"] == "host.runner_status"
        conn.pending_runner_status[frame["request_id"]].set_result({"status": "dead"})

    monkeypatch.setattr(app.state.host_registry, "send_text", send)
    try:
        assert await _archive_stop(
            child.id,
            stores,
            app.state.runner_router,
            app.state.host_registry,
            require_stop_ack=True,
        )
        assert len(frames) == 1 and frames[0]["runner_id"] == runner_id
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
async def test_ordinary_archive_does_not_write_cleanup_receipt_when_owner_flag_off(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from types import SimpleNamespace

    from omnigent.server.project_session_cleanup import _STOP_RECEIPT_LABEL
    from omnigent.server.routes._sessions.orchestration import _archive_stop

    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return False

    app, _ = _app(db_uri, tmp_path, LiveFlags())
    stores = SqlAlchemyConversationStore(db_uri)
    host_id, runner_id = "a" * 32, "b" * 32
    connection = SimpleNamespace(pending_stops={})
    monkeypatch.setattr(app.state.host_registry, "get", lambda host: connection)

    def send(conn: Any, text: str) -> None:
        frame = json.loads(text)
        assert frame["kind"] == "host.stop_runner"
        conn.pending_stops[frame["request_id"]].set_result({"status": "stopped"})

    monkeypatch.setattr(app.state.host_registry, "send_text", send)
    try:
        async with _client(app) as client:
            parent, _ = await _seed(db_uri, client, opted_in=True, level=None)
            stores.set_host_id(parent, host_id, workspace="/tmp/demo")
            stores.set_runner_id(parent, runner_id)
            stores.update_conversation(parent, archived=True)
            with recorded_statements(db_uri, own_work_only=True) as statements:
                assert await _archive_stop(
                    parent,
                    stores,
                    app.state.runner_router,
                    app.state.host_registry,
                    cleanup_factory=app.state.factory,
                )
            assert _STOP_RECEIPT_LABEL not in stores.get_conversation(parent).labels
            assert not any("INSERT INTO conversation_labels" in sql for sql in statements)
    finally:
        app.state.factory.close()
