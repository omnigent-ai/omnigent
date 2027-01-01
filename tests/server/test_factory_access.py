"""Access through shared Factory projects: dark while gated off, never cached, bounded."""

from __future__ import annotations

import asyncio
import contextlib
import re
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

from omnigent.db.db_models import SqlConversation
from omnigent.db.query_context import current_query_name
from omnigent.db.utils import get_or_create_engine
from omnigent.debug_logging import current_user_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import runtime as runtime_module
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
from omnigent.server.routes.sessions import routes_core
from omnigent.server.session_orchestration import require_owned_session
from omnigent.server.session_sharing import project_policy_read_scope
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store import factory_config_enabled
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
from tests.stores.test_conversation_store import _ACCEPTED_PROFILE

AS_ALICE = {"X-Forwarded-Email": ALICE}
AS_BOB = {"X-Forwarded-Email": BOB}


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


def _project_reads(statements: list[tuple[str | None, str]]) -> list[str]:
    """The first word of each statement a project read ran, its checkout's PRAGMAs included."""
    return [
        sql.split()[0]
        for name, sql in statements
        if name == "omnigent.project_store.select_projects_for_access"
    ]


@dataclass(frozen=True)
class _FactoryFor(FeatureFlags):
    """The deployment's Factory gate on, with the flag live only for *users*."""

    users: frozenset[str] = frozenset()
    factory_reads: list[str | None] = field(default_factory=list, compare=False)

    def enabled(self, feature: Feature) -> bool:
        return self.enabled_for(feature, current_user_id())

    def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
        if feature is Feature.FACTORY:
            self.factory_reads.append(user_id)
            return user_id in self.users
        return feature in self.enabled_features


def _factory_for(users: set[str], features: str = "") -> FeatureFlags:
    flags = resolve_feature_flags({"OMNIGENT_FEATURES": features})
    return _FactoryFor(enabled_features=flags.enabled_features, users=frozenset(users))


async def _level(client: httpx.AsyncClient, session_id: str) -> int | None:
    response = await client.get(f"/v1/sessions/{session_id}", headers=AS_BOB)
    return response.json()["permission_level"] if response.status_code == 200 else None


def _set_times(db_uri: str, times: dict[str, int], *columns: str) -> None:
    """Set *columns*, both times by default, of each session in *times* to its time."""
    columns = columns or ("created_at", "updated_at")
    with get_or_create_engine(db_uri).begin() as conn:
        for session_id, time in times.items():
            update = sa.update(SqlConversation).where(SqlConversation.id == session_id)
            conn.execute(update.values(dict.fromkeys(columns, time)))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("features", "opted_in"),
    [("", True), ("factory", False), ("per-user-off", True)],
    ids=["flag-off", "flag-on-project-not-opted-in", "per-user-owner-off"],
)
async def test_gated_off_sharing_asks_no_provider_and_runs_no_factory_query(
    runtime_init: None, db_uri: str, tmp_path: Path, features: str, opted_in: bool
) -> None:
    class PerUserFlags(FeatureFlags):
        def enabled(self, feature: Feature) -> bool:
            return self.enabled_for(feature, current_user_id())

        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == BOB

    app, provider = _app(
        db_uri, tmp_path, PerUserFlags() if features == "per-user-off" else features
    )
    async with _client(app) as client:
        session_id, project_id = await _seed(db_uri, client, opted_in=opted_in, level=LEVEL_EDIT)
        from omnigent.server.project_session_cleanup import project_fence_options

        if features != "factory":
            # States a and b: no fence options, so every filing call passes main's arguments.
            assert project_fence_options(getattr(app.state, "factory", None), ALICE) == {}
        if not features:
            # With the gate off, opening a denied sub-agent stream runs only a plain access check.
            child = SqlAlchemyConversationStore(db_uri).create_conversation(
                kind="sub_agent", parent_conversation_id=session_id, agent_id=AGENT_ID
            )
            with recorded_statements(db_uri, own_work_only=True) as opened:
                denied = await client.get(f"/v1/sessions/{child.id}/stream", headers=AS_BOB)
            assert denied.status_code == 404, denied.text
            permissions = SqlAlchemyPermissionStore(db_uri)
            conversations = SqlAlchemyConversationStore(db_uri)
            with (
                recorded_statements(db_uri, own_work_only=True) as checked,
                pytest.raises(OmnigentError),
            ):
                require_access_and_level_sync(
                    BOB, child.id, LEVEL_READ, permissions, conversations
                )
            # A connection's setup varies with the pool, so compare the queries alone.
            queries = [sql for sql in opened if not sql.startswith("PRAGMA")]
            check_queries = [sql for sql in checked if not sql.startswith("PRAGMA")]
            assert check_queries and queries == check_queries
        if features == "per-user-off":
            factory = app.state.factory
            assert factory.may_be_enabled() and not factory.enabled_for(ALICE)
            store = SqlAlchemyConversationStore(db_uri)
            missing_project = "f" * 32
            with recorded_statements(db_uri, own_work_only=True) as main_statements:
                assert store.set_conversation_project(session_id, missing_project)
            assert store.set_conversation_project(session_id, project_id)
            with recorded_statements(db_uri, own_work_only=True) as off_statements:
                assert store.set_conversation_project(
                    session_id, missing_project, **project_fence_options(factory, ALICE)
                )
            assert off_statements == main_statements
            assert not any("FROM projects" in sql for sql in off_statements)
            assert store.get_conversation(session_id).project_id == missing_project
            assert store.set_conversation_project(session_id, project_id)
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
    # A live Factory project ignores the direct grant; it counts again once the project opts out.
    assert levels == [LEVEL_EDIT, None, LEVEL_EDIT, fallback]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("live_users", "owner"),
    [(None, ALICE), (set(), ALICE), ({ALICE}, ALICE), ({ALICE}, BOB), ({BOB}, BOB)],
    ids=["factory-off", "everyone-off", "owner-on", "owner-on-member-off", "member-on-owner-off"],
)
async def test_a_live_factory_session_refuses_its_own_shares(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    live_users: set[str] | None,
    owner: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While the project owner's flag is on, its sessions take no shares of their own.

    The route refuses any grantee, on the session and a grandchild, and points to the project's
    Share; the share tool passes that on and an automation run shares nothing. The session
    owner's own flag doesn't matter. A stored grant can still be revoked. Otherwise as on main.
    """
    import json
    import uuid

    from omnigent.runner.tool_dispatch import execute_tool
    from omnigent.server.routes.sessions import routes_permissions
    from omnigent.server.scheduled.run_sharing import share_new_run_session
    from omnigent.spec.types import AgentSpec, SharePolicy
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

    # The rows each share keeps from its access check, as the refusal receives them.
    kept: dict[str, set[str]] = {}
    refuse_if_live = routes_permissions._require_root_share_allowed

    def keeping(conversations: Any, grants: Any, target: str, rows: dict[str, Any]) -> None:
        kept[target] = set(rows)
        refuse_if_live(conversations, grants, target, rows)

    monkeypatch.setattr(routes_permissions, "_require_root_share_allowed", keeping)
    live = live_users is not None and ALICE in live_users
    app, _ = _app(db_uri, tmp_path, "" if live_users is None else _factory_for(live_users))
    sessions = SqlAlchemyConversationStore(db_uri)
    permissions = app.state.permission_store
    carol, dave = "carol@example.com", "dave@example.com"
    as_owner, as_dave = {"X-Forwarded-Email": owner}, {"X-Forwarded-Email": dave}
    try:
        async with _client(app) as client:
            session_id, project_id = await _seed(db_uri, client, opted_in=True, level=None)
            if owner == BOB:
                # Filed by its agent, a member's session can sit in another's project.
                session_id = _seed_session(db_uri, BOB)
                sessions.set_conversation_project(session_id, project_id)
            parent_id = session_id
            for _ in range(2):
                child = sessions.create_conversation(
                    agent_id=AGENT_ID, parent_conversation_id=parent_id, kind="sub_agent"
                )
                parent_id = child.id
            permissions.ensure_user(dave)
            permissions.grant(dave, session_id, LEVEL_MANAGE)

            url = f"/v1/sessions/{session_id}/permissions"
            with _statements(db_uri) as statements:
                shared = await client.put(
                    url, json={"user_id": carol, "level": LEVEL_READ}, headers=as_owner
                )
            # The owner's check reads no project; a share asks once while the gate is on, on a
            # checkout it already holds, so no PRAGMA comes first.
            asked = [] if live_users is None else ["SELECT"]
            assert _project_reads(statements) == asked
            # A manager's check reads the project, and the share's refusal reuses that row.
            with _statements(db_uri) as statements:
                await client.put(
                    url, json={"user_id": carol, "level": LEVEL_READ}, headers=as_dave
                )
            assert sum("FROM projects" in sql for _, sql in statements) == len(asked)
            others = [
                await client.put(
                    target, json={"user_id": grantee, "level": LEVEL_READ}, headers=as_owner
                )
                for target, grantee in (
                    (url, RESERVED_USER_PUBLIC),
                    (url, "local"),
                    (f"/v1/sessions/{child.id}/permissions", carol),
                )
            ]
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://example.com",
                headers=as_owner,
            ) as server_client:
                tool = json.loads(
                    await execute_tool(
                        tool_name="sys_session_share",
                        arguments=json.dumps({"user_id": carol}),
                        server_client=server_client,
                        conversation_id=session_id,
                        agent_spec=AgentSpec(
                            spec_version=1, agent_session_sharing=SharePolicy.NON_PUBLIC
                        ),
                    )
                )
            unshared, task = (
                SqlAlchemyScheduledTaskStore(db_uri).create(
                    uuid.uuid4().hex, name, "work", "FREQ=HOURLY", owner, AGENT_ID, "UTC"
                )
                for name in ("solo", "daily")
            )
            permissions.grant_for_scheduled_task(carol, task.id, LEVEL_READ)
            run_session = sessions.get_conversation(session_id)
            assert run_session is not None
            permissions.revoke(carol, session_id)
            # An automation nobody is granted reads no project.
            for automation, reads in ((unshared, []), (task, asked)):
                with _statements(db_uri) as statements:
                    await share_new_run_session(
                        automation,
                        run_session,
                        permission_store=permissions,
                        app_state=app.state,
                        host_registry=None,
                    )
                assert _project_reads(statements) == reads
            automation_grant = permissions.get_direct(carol, session_id)
            revoked = await client.delete(f"{url}/{dave}", headers=as_owner)
            projects = (await client.get("/v1/sessions/projects", headers=AS_ALICE)).json()
    finally:
        app.state.factory.close()

    message = "This session gets access from its Factory project. Use the project's Share instead."
    if live:
        for response in (shared, *others):
            assert response.status_code == 403, response.text
            assert response.json()["error"]["message"] == message
        assert tool == {"error": "access_denied", "session_id": session_id, "detail": message}
        assert automation_grant is None
        assert permissions.get_direct(carol, child.id) is None
    else:
        assert shared.status_code == 200, shared.text
        assert others[-1].status_code == 200, others[-1].text
        assert tool["shared"] is True, tool
        assert automation_grant is not None and automation_grant.level == LEVEL_READ
    # The grandchild's share keeps only it and its root, not the parent between them.
    assert kept.get(child.id) == (None if live_users is None else {child.id, session_id})
    # A stored grant is ignored while live, but its owner can still remove it.
    assert revoked.status_code == 204, revoked.text
    assert permissions.get_direct(dave, session_id) is None
    summary = next(project for project in projects if project["id"] == project_id)
    # Sent only while true, so the summary otherwise reads as on main.
    assert summary.get("sessions_follow_project_acl", "absent") == (True if live else "absent")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("factory_users", "via_share", "opt_out", "ends", "child", "interval", "viewer", "refile"),
    [
        ({ALICE}, True, False, True, False, 0.0, BOB, False),
        ({ALICE}, True, False, True, True, 0.0, BOB, False),
        ({ALICE}, True, True, False, False, 0.0, BOB, False),
        ({ALICE}, True, False, False, False, 3600.0, BOB, False),
        ({ALICE}, True, False, False, False, 0.0, ALICE, False),
        ({BOB}, False, False, False, False, 0.0, BOB, False),
        ({ALICE, BOB}, None, False, False, False, 0.0, BOB, False),
        (None, None, False, False, False, 0.0, BOB, False),
        ({ALICE}, False, False, True, False, 0.0, BOB, True),
    ],
    ids=[
        "owner-on",
        "owner-on-child",
        "opted-out",
        "within-interval",
        "owner-streams",
        "owner-off",
        "unfiled",
        "factory-off",
        "refiled",
    ],
)
async def test_a_lost_viewers_stream_ends_only_in_a_live_factory_project(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    factory_users: set[str] | None,
    via_share: bool | None,
    opt_out: bool,
    ends: bool,
    child: bool,
    interval: float,
    viewer: str,
    refile: bool,
) -> None:
    """While the project owner has Factory, a viewer who lost access stops at the next event.

    Bob reads through a project share (``via_share``), a direct grant, or an unfiled session's
    grant (``None``), and loses it. An opt-out first, or the owner's flag off, keeps the open
    stream; past the first two rows only the opt-out reads anything per event, and the
    owner's own stream never rechecks. A session moved from an opted-out project into a live
    one Bob has no share in (``refile``) ends his stream, though his direct grant stays.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import helpers as stream_helpers
    from tests.server.helpers import start_session_stream_collector

    monkeypatch.setattr(sessions_module, "_SESSION_UPDATES_RESCAN_INTERVAL_S", interval)
    monkeypatch.setattr(stream_helpers, "_SESSION_STREAM_HEARTBEAT_INTERVAL_S", 0.01)
    app, _ = _app(db_uri, tmp_path, "" if factory_users is None else _factory_for(factory_users))
    try:
        async with _client(app) as client:
            session_id = _seed_session(db_uri, ALICE)
            project_id = ""
            if via_share is not None:
                project_id = (
                    await client.post("/v1/projects", json={"name": "Board"}, headers=AS_ALICE)
                ).json()["id"]
                await _file(client, session_id, project_id)
                _set_opt_in(db_uri, project_id, enabled=True)
            if refile:
                # Bob opens through his direct grant while the session's project is opted out.
                _set_opt_in(db_uri, project_id, enabled=False)
                live_project_id = (
                    await client.post("/v1/projects", json={"name": "Live"}, headers=AS_ALICE)
                ).json()["id"]
                _set_opt_in(db_uri, live_project_id, enabled=True)
            if via_share:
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
                stream_client.get(
                    f"/v1/sessions/{stream_id}/stream", headers={"X-Forwarded-Email": viewer}
                )
            )
            try:
                viewers = (await collector.next_event())["viewers"]
                assert [v["user_id"] for v in viewers] == [viewer]
                if ends:
                    # Heartbeats carry nothing, so a dozen of them reread no access. A late
                    # recheck for the stream's own first events reads two grants each.
                    await poll_until_async(lambda: heartbeats() > 0, timeout_s=5)
                    with recorded_statements(db_uri) as idle:
                        idle_from = heartbeats()
                        await poll_until_async(lambda: heartbeats() > idle_from + 10, timeout_s=5)
                    assert len([sql for sql in idle if "session_permissions" in sql]) <= 4
                if opt_out:
                    _set_opt_in(db_uri, project_id, enabled=False)
                if refile:
                    await _file(client, session_id, live_project_id)
                elif via_share:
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
                    # The installed sharing policy passes the loaded rows on, so the project's
                    # share levels reuse the recheck's one project read, joined or not.
                    project_reads = [
                        sql
                        for sql in statements
                        if re.search(r"\b(?:FROM|JOIN)\s+projects\b", sql)
                    ]
                    assert len(project_reads) == 1, project_reads
                    if refile:
                        reopened = await client.get(f"/v1/sessions/{stream_id}", headers=AS_BOB)
                        assert reopened.status_code == 404, reopened.text
                else:
                    # Outside a live Factory project, an open stream outlives the lost access.
                    assert not task.done()
                    # The open's own snapshot may still be running, but no access read per event.
                    grant_reads = [sql for sql in statements if "session_permissions" in sql]
                    assert bool(grant_reads) == opt_out, grant_reads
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
@pytest.mark.parametrize("caller_on", [True, False], ids=["caller-on", "caller-off"])
@pytest.mark.parametrize("order", ["asc", "desc"])
@pytest.mark.parametrize("sort_by", ["created_at", "updated_at"])
async def test_session_list_private_cursor_crosses_revoked_page(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    order: str,
    sort_by: str,
    caller_on: bool,
) -> None:
    """A row the project ACL hides never names itself at a page boundary, whatever Bob's flag."""
    app, _ = _app(db_uri, tmp_path, "factory" if caller_on else _factory_for({ALICE}))
    permissions = SqlAlchemyPermissionStore(db_uri)
    async with _client(app) as client:
        first = _seed_session(db_uri, ALICE)
        hidden, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_READ)
        sub = SqlAlchemyConversationStore(db_uri).create_conversation(
            agent_id=AGENT_ID, parent_conversation_id=hidden
        )
        last = _seed_session(db_uri, ALICE)
        for session_id in (first, hidden, sub.id, last):
            permissions.grant(BOB, session_id, LEVEL_READ)
        _shares(db_uri, project_id, None)
        rows = (first, hidden, sub.id, last) if order == "asc" else (last, sub.id, hidden, first)
        _set_times(db_uri, dict(zip(rows, range(1, 5), strict=True)))
        base = {"visibility": "shared", "order": order, "sort_by": sort_by, "kind": "any"}
        params = {**base, "limit": 1}
        page = (await client.get("/v1/sessions", params=params, headers=AS_BOB)).json()
        assert [row["id"] for row in page["data"]] == [first]
        params["after"] = page["last_id"]
        denied = (await client.get("/v1/sessions", params=params, headers=AS_BOB)).json()
        assert denied["data"] == [] and denied["has_more"] is True
        assert hidden not in str(denied)
        assert denied["page_boundary"] is None
        assert len(denied["last_id"]) == 32
        params.update(after=denied["last_id"], limit=2)
        with _root_reads(db_uri, conversations={hidden}, projects={project_id}) as reads:
            next_page = await client.get("/v1/sessions", params=params, headers=AS_BOB)
        # The ACL hides the root's child too; cursor check and page share its root's reads.
        assert [row["id"] for row in next_page.json()["data"]] == [last]
        assert reads == {"conversations": [1, 1] if caller_on else [1, 1, 1], "projects": [1]}
        flipped = "desc" if order == "asc" else "asc"
        backward = {**base, "limit": 1, "before": denied["first_id"]}
        # The resolver refuses either cursor to another user, or for another query.
        for headers, query in (
            (AS_ALICE, params),
            (AS_BOB, {**params, "order": flipped}),
            (AS_BOB, {**backward, "order": flipped}),
        ):
            refused = await client.get("/v1/sessions", params=query, headers=headers)
            assert refused.status_code == 400
            assert refused.json()["error"]["code"] == "stale_cursor"
        # Only a private cursor pages backward; a plain id keeps prefix semantics.
        assert len(denied["first_id"]) == 32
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

    app, provider = _app(db_uri, tmp_path, LiveFlags())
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
        # An ordinary sibling after the side chat, under the same root, off the page.
        sibling = sessions.create_conversation(agent_id=AGENT_ID, parent_conversation_id=root)
        permissions.grant(ALICE, child.id, LEVEL_OWNER)
        permissions.grant(BOB, child.id, LEVEL_READ)
        permissions.grant(BOB, root, LEVEL_READ)
        if owner_enabled:
            permissions.grant(BOB, sibling.id, LEVEL_READ)
        _shares(db_uri, project, None)
        _set_times(db_uri, {root: 1, child.id: 2, sibling.id: 3}, "created_at")
        query = {"after": root, "order": "asc", "sort_by": "created_at", "kind": "any", "limit": 1}
        provider.calls.clear()
        with (
            _root_reads(
                db_uri, conversations={root}, projects={project}, session_permissions={root}
            ) as reads,
            recorded_statements(db_uri, own_work_only=True) as statements,
        ):
            response = await client.get("/v1/sessions", params=query, headers=AS_BOB)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["data"] == []
        # The owner's live project ACL hides both children whatever Bob's own flag says.
        if owner_enabled:
            assert child.id not in response.text and sibling.id not in response.text
            assert any(map(is_write_statement, statements))
            # The boundary and the sibling's batch share one read of the root and its project;
            # with Bob's flag on, his cursor snapshot holds the root's grants, else each is read.
            asked = [name for name, _ in provider.calls].count("session_levels")
            counts = [len(found) for found in reads.values()]
            assert (counts, asked) == ([3, 1, 1 if caller_enabled else 5], 1)
            # A page of only the denied side chat gives a cursor its next page accepts.
            later = _seed_session(db_uri, ALICE)
            permissions.grant(BOB, later, LEVEL_READ)
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(routes_core, "_SIDE_CHAT_PAGE_REREADS", 0)
                page = (await client.get("/v1/sessions", params=query, headers=AS_BOB)).json()
            query.update(after=page["last_id"], limit=2)
            page = (await client.get("/v1/sessions", params=query, headers=AS_BOB)).json()
            assert [row["id"] for row in page["data"]] == [later]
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
    _set_times(db_uri, dict.fromkeys(session_ids, 100))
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


@contextlib.contextmanager
def _root_reads(db_uri: str, **roots_by_table: set[str]) -> Iterator[dict[str, list[int]]]:
    """Per statement on each table in the block, how many of that table's roots it names."""
    counts: dict[str, list[int]] = {table: [] for table in roots_by_table}

    def record(_conn: Any, _cursor: Any, sql: str, parameters: Any, *_args: Any) -> None:
        values = list(parameters.values()) if isinstance(parameters, dict) else parameters
        keys = [
            bytes(value).hex()
            if isinstance(value, (bytes, bytearray, memoryview))
            else str(value).replace("-", "")
            for value in values
        ]
        for table, roots in roots_by_table.items():
            if f"FROM {table} " in sql + " " and (count := sum(key in roots for key in keys)):
                counts[table].append(count)

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield counts
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)


@pytest.mark.asyncio
@pytest.mark.parametrize("caller_on", [True, False], ids=["caller-on", "caller-off"])
async def test_session_lists_ask_the_provider_in_bounded_batches(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caller_on: bool,
) -> None:
    from omnigent.stores.project_store.access import MAX_LEVELS_BATCH

    monkeypatch.setattr(runtime_module, "MAX_LEVELS_BATCH", 2)
    app, provider = _app(db_uri, tmp_path, "factory" if caller_on else _factory_for({ALICE}))
    permissions = SqlAlchemyPermissionStore(db_uri)
    sessions = SqlAlchemyConversationStore(db_uri)
    async with _client(app) as client:
        first, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_EDIT)
        session_ids = [first] + [_seed_session(db_uri, ALICE) for _ in range(4)]
        for session_id in session_ids:
            await _file(client, session_id, project_id)
            permissions.grant(BOB, session_id, LEVEL_READ)

        provider.calls.clear()
        bob_rows = (await client.get("/v1/sessions", headers=AS_BOB)).json()["data"]
        asked = [len(args[1]) for name, args in provider.calls if name == "session_levels"]
        provider.calls.clear()
        alice_rows = (await client.get("/v1/sessions", headers=AS_ALICE)).json()["data"]

    assert sorted(row["id"] for row in bob_rows) == sorted(session_ids)
    assert {row["permission_level"] for row in bob_rows} == {LEVEL_EDIT}
    assert asked == [2, 2, 1]
    # The owner's rows already hold more than a project confers, so nothing is asked.
    assert len(alice_rows) == 5 and provider.calls == []

    async with _client(app) as client:
        # A page of only shared children, whose roots none of the page holds.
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
        with _root_reads(
            db_uri, session_permissions=roots, conversations=roots, projects={project_id}
        ) as reads:
            page = await client.get("/v1/sessions?kind=sub_agent&limit=1000", headers=AS_BOB)
        grant_reads, root_rows, project_reads = reads.values()
        assert page.status_code == 200, page.text
        children = page.json()["data"]
        assert {row["id"] for row in children} == set(child_ids)
        assert {row["owner"] for row in children} == {ALICE}
        # Alice's flag puts the stale child grants under her project either way.
        assert {row["permission_level"] for row in children} == {LEVEL_EDIT}

        def batches(count: int) -> list[int]:
            sizes = [MAX_LEVELS_BATCH] * (count // MAX_LEVELS_BATCH)
            return sizes + ([count % MAX_LEVELS_BATCH] if count % MAX_LEVELS_BATCH else [])

        # Both decisions share one read of the missing roots and of their project.
        assert sorted(root_rows) == sorted(batches(len(root_ids)))
        assert project_reads == [1]
        # Bob's own flag reads the two boundary roots' bounded owner snapshots, not their grants.
        boundary_reads = [1, 1] if caller_on else []
        fetched = batches(len(root_ids) - len(boundary_reads)) * 3
        assert sorted(grant_reads) == sorted(fetched + boundary_reads)

    watched = child_ids[:250]
    with (
        _root_reads(db_uri, conversations=roots, projects={project_id}) as reads,
        TestClient(app).websocket_connect("/v1/sessions/updates", headers=AS_BOB) as ws,
    ):
        ws.send_json({"type": "watch", "session_ids": watched})
        frame = ws.receive_json()
    assert frame["type"] == "snapshot", frame
    assert {item["id"] for item in frame["items"]} == set(watched)
    assert sorted(reads["conversations"]) == sorted(batches(len(watched)))
    assert reads["projects"] == [1]


@pytest.mark.asyncio
async def test_a_page_reads_a_deleted_root_once(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    """With Bob's flag off, a root that no longer exists is read once for both decisions."""
    app, _ = _app(db_uri, tmp_path, _factory_for({ALICE}))
    sessions = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    async with _client(app) as client:
        live_root, project_id = await _seed(db_uri, client, opted_in=True, level=None)
        gone_root = sessions.create_conversation(agent_id=AGENT_ID, project_id=project_id).id
        children = []
        for root_id in (live_root, gone_root):
            child = sessions.create_conversation(
                agent_id=AGENT_ID, parent_conversation_id=root_id, kind="sub_agent"
            )
            permissions.grant(ALICE, child.id, LEVEL_OWNER)
            permissions.grant(BOB, child.id, LEVEL_READ)
            children.append(child.id)
        with get_or_create_engine(db_uri).begin() as conn:
            conn.execute(sa.delete(SqlConversation).where(SqlConversation.id == gone_root))
        with _root_reads(db_uri, conversations={gone_root}) as reads:
            page = await client.get("/v1/sessions?kind=sub_agent", headers=AS_BOB)
    assert page.status_code == 200, page.text
    # The live project hides its child from Bob; the orphan keeps its own grant, as on main.
    assert [row["id"] for row in page.json()["data"]] == [children[1]]
    assert reads == {"conversations": [1]}


async def _child_levels(app: FastAPI, client: httpx.AsyncClient, child_id: str) -> list[Any]:
    """Bob's level on *child_id* in GET, both lists and the watch; ``None`` where it's hidden."""
    levels = [await _level(client, child_id)]
    for path in ("/v1/sessions?kind=any", "/v1/sessions?kind=sub_agent"):
        rows = (await client.get(path, headers=AS_BOB)).json()["data"]
        levels.append(
            next((row["permission_level"] for row in rows if row["id"] == child_id), None)
        )
    with TestClient(app).websocket_connect("/v1/sessions/updates", headers=AS_BOB) as ws:
        ws.send_json({"type": "watch", "session_ids": [child_id]})
        frame = ws.receive_json()
    assert frame["type"] == "snapshot", frame
    return [*levels, next((item["permission_level"] for item in frame["items"]), None)]


@pytest.mark.asyncio
@pytest.mark.parametrize("caller_on", [True, False], ids=["caller-on", "caller-off"])
async def test_a_child_bob_owns_follows_its_live_root_everywhere(
    runtime_init: None, db_uri: str, tmp_path: Path, caller_on: bool
) -> None:
    """Bob's own child of a shared root is hidden everywhere until Bob joins the project.

    Then it shows his own Owner grant everywhere, as on main, though the root gives Read.
    """
    app, _ = _app(db_uri, tmp_path, "factory" if caller_on else _factory_for({ALICE}))
    permissions = SqlAlchemyPermissionStore(db_uri)
    async with _client(app) as client:
        root, project_id = await _seed(db_uri, client, opted_in=True, level=None)
        child = SqlAlchemyConversationStore(db_uri).create_conversation(
            agent_id=AGENT_ID, parent_conversation_id=root, kind="sub_agent"
        )
        permissions.grant(BOB, root, LEVEL_READ)
        permissions.grant(BOB, child.id, LEVEL_OWNER)
        # GET, both lists and the watch give one answer, before and after Bob joins.
        assert await _child_levels(app, client, child.id) == [None] * 4
        _shares(db_uri, project_id, LEVEL_READ)
        assert await _child_levels(app, client, child.id) == [LEVEL_OWNER] * 4
    app.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("caller_on", [True, False], ids=["caller-on", "caller-off"])
async def test_a_child_shows_the_level_its_live_root_gives_everywhere(
    runtime_init: None, db_uri: str, tmp_path: Path, caller_on: bool
) -> None:
    """Bob's Read child of his own live root shows Owner everywhere, the root on the page too.

    With every flag off it shows its own Read grant everywhere, as on main.
    """

    class OwnCheck(SqlAlchemyPermissionStore):
        def check_access(self, user_id, conversation_id, required_level, **options):
            return super().check_access(user_id, conversation_id, required_level, **options)

    app, provider = _app(db_uri, tmp_path, _factory_for({ALICE, BOB} if caller_on else {ALICE}))
    permissions = OwnCheck(db_uri)
    sessions = SqlAlchemyConversationStore(db_uri)
    async with _client(app) as client:
        _, project_id = await _seed(db_uri, client, opted_in=True, level=None)
        root = sessions.create_conversation(agent_id=AGENT_ID, project_id=project_id)
        child = sessions.create_conversation(
            agent_id=AGENT_ID, parent_conversation_id=root.id, kind="sub_agent"
        )
        # With only the project's Read, a cold GET with the caller's flag on reads the root's
        # grants and asks its project once each, and a watch of only the child agrees with GET.
        permissions.grant(ALICE, root.id, LEVEL_OWNER)
        _shares(db_uri, project_id, LEVEL_READ)
        provider.calls.clear()
        with _root_reads(db_uri, session_permissions={root.id}) as reads:
            got = await client.get(f"/v1/sessions/{child.id}", headers=AS_BOB)
        assert got.json()["permission_level"] == LEVEL_READ
        asks = [name for name, _ in provider.calls].count("session_levels")
        # Then main's side-chat owner check; with the caller's flag off, main's check runs first.
        assert (*reads.values(), asks) == (([2, 1], 1) if caller_on else ([1, 1, 1], 1))
        levels = await _child_levels(app, client, child.id)
        assert levels[0] == levels[3] == LEVEL_READ, levels
        permissions.grant(BOB, root.id, LEVEL_OWNER)
        permissions.grant(BOB, child.id, LEVEL_READ)
        app.state.feature_flags.factory_reads.clear()
        assert await _level(client, child.id) == LEVEL_OWNER
        with project_session_access_scope(app.state.factory):
            got = require_access_and_level_sync(BOB, child.id, LEVEL_READ, permissions, sessions)
        # The SQL store and one overriding check_access each read the root's live project once.
        assert (got.level, app.state.feature_flags.factory_reads.count(ALICE)) == (LEVEL_OWNER, 2)
        assert await _child_levels(app, client, child.id) == [LEVEL_OWNER] * 4
        app.state.feature_flags = _factory_for(set())
        assert await _child_levels(app, client, child.id) == [LEVEL_READ] * 4
        # With every flag off, main's uncached check denies a root grant revoked just now.
        permissions.revoke(BOB, root.id)
        assert (await client.get(f"/v1/sessions/{child.id}", headers=AS_BOB)).status_code == 404
    app.state.factory.close()


@pytest.mark.asyncio
async def test_a_watch_shows_stored_grants_again_once_the_project_opts_out(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import omnigent.server.routes.sessions as sessions_routes

    monkeypatch.setattr(sessions_routes, "_SESSION_UPDATES_RESCAN_INTERVAL_S", 0.05)
    app, _ = _app(db_uri, tmp_path, _factory_for({ALICE}))
    async with _client(app) as client:
        session_id, project_id = await _seed(db_uri, client, opted_in=True, level=None)
    SqlAlchemyPermissionStore(db_uri).grant(BOB, session_id, LEVEL_READ)
    with TestClient(app).websocket_connect("/v1/sessions/updates", headers=AS_BOB) as ws:
        ws.send_json({"type": "watch", "session_ids": [session_id]})
        frame = ws.receive_json()
        assert frame == {"type": "snapshot", "items": []}, frame
        _set_opt_in(db_uri, project_id, enabled=False)
        while (frame := ws.receive_json())["type"] != "changed":
            assert frame["type"] == "heartbeat", frame
    assert [(item["id"], item["permission_level"]) for item in frame["items"]] == [
        (session_id, LEVEL_READ)
    ]
    app.state.factory.close()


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
@pytest.mark.parametrize("owner_on", [True, False], ids=["owner-on", "owner-off"])
async def test_one_access_check_reads_its_project_row_once_whatever_the_owners_flag(
    runtime_init: None, db_uri: str, tmp_path: Path, owner_on: bool
) -> None:
    """Bob's stale grant costs the policy a project read; his project level reuses that row
    whether or not Alice has Factory on, and still reads her flag live."""
    app, _ = _app(db_uri, tmp_path, _factory_for({ALICE} if owner_on else set()))
    async with _client(app) as client:
        session_id, _ = await _seed(db_uri, client, opted_in=True, level=LEVEL_READ)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.grant(BOB, session_id, LEVEL_READ)
    conversations = SqlAlchemyConversationStore(db_uri)
    with project_session_access_scope(app.state.factory), _statements(db_uri) as statements:
        access = require_access_and_level_sync(
            BOB, session_id, LEVEL_READ, permissions, conversations
        )
    assert access.level == LEVEL_READ
    assert sum("FROM projects" in sql for _, sql in statements) == 1
    app.state.factory.close()


@pytest.mark.asyncio
async def test_two_runtime_project_reads_in_one_scope_each_select(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    """With the gate on and the owner's flag off, every runtime read selects, as on main."""
    app, _ = _app(db_uri, tmp_path, _factory_for(set()))
    async with _client(app) as client:
        _, project_id = await _seed(db_uri, client, opted_in=True, level=None)
    factory = app.state.factory
    with project_session_access_scope(factory), project_policy_read_scope():
        with _statements(db_uri) as statements:
            first = factory.project(project_id, refresh_gate=False)
            second = factory.project(project_id, refresh_gate=False)
    assert first is not None and second == first
    assert sum("FROM projects" in sql for _, sql in statements) == 2
    factory.close()


@pytest.mark.asyncio
async def test_a_request_sees_another_threads_opt_out_on_its_next_read(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    """No reuse spans a request: another thread's opt-out shows on the next runtime read and
    lets Bob's stale grant count again on the next access check, as on main."""
    app, _ = _app(db_uri, tmp_path, _factory_for({ALICE}))
    seen: list[tuple[bool, bool]] = []
    async with _client(app) as client:
        session_id, project_id = await _seed(db_uri, client, opted_in=True, level=None)
        permissions = SqlAlchemyPermissionStore(db_uri)
        permissions.grant(BOB, session_id, LEVEL_READ)
        conversations = SqlAlchemyConversationStore(db_uri)

        def read() -> None:
            project = app.state.factory.project(project_id, refresh_gate=False)
            assert project is not None
            allowed = check_session_access(BOB, session_id, LEVEL_READ, permissions, conversations)
            seen.append((factory_config_enabled(project.config), allowed))

        async def probe() -> dict[str, bool]:
            read()
            other = threading.Thread(
                target=_set_opt_in, args=(db_uri, project_id), kwargs={"enabled": False}
            )
            other.start()
            other.join()
            read()
            return {"read": True}

        app.add_api_route("/project-read-probe", probe)
        app.router.routes.insert(0, app.router.routes.pop())
        response = await client.get("/project-read-probe", headers=AS_ALICE)
    assert response.status_code == 200, response.text
    assert seen == [(True, False), (False, True)]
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
    """Shared reads hide defaults; only the owner patches, but a Manager can delete."""
    app, _ = _app(db_uri, tmp_path, "factory")
    async with _client(app) as client:
        _, project_id = await _seed(db_uri, client, opted_in=True, level=level)
        fetched = (await client.get(f"/v1/projects/{project_id}", headers=AS_BOB)).json()
        listed = (await client.get("/v1/projects", headers=AS_BOB)).json()["shared_projects"]
        patched = await client.patch(
            f"/v1/projects/{project_id}", json={"name": "B"}, headers=AS_BOB
        )
        renamed = await client.patch(
            f"/v1/projects/{project_id}", json={"name": "Board"}, headers=AS_ALICE
        )
        owned = (await client.get("/v1/projects", headers=AS_ALICE)).json()["data"]
        deleted = await client.delete(f"/v1/projects/{project_id}", headers=AS_BOB)
        remaining = await client.get(f"/v1/projects/{project_id}", headers=AS_ALICE)

    shared = {"id": project_id, "config": {}, "shared": True, "permission_level": level}
    assert fetched.items() >= shared.items()
    assert listed == [fetched]
    assert patched.status_code == 404
    assert deleted.status_code == (200 if level == LEVEL_MANAGE else 403), deleted.text
    assert remaining.status_code == (404 if level == LEVEL_MANAGE else 200)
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
@pytest.mark.parametrize("state", ["gate-off", "owner-off", "owner-on"])
async def test_runner_binds_read_one_project_row_and_refuse_only_cleanup_marks(
    runtime_init: None, db_uri: str, tmp_path: Path, state: str
) -> None:
    from omnigent.server.project_session_cleanup import (
        project_fence_options,
        runner_binding_options,
    )
    from omnigent.stores.conversation_store import (
        PROJECT_CLEANUP_COMPLETED_LABEL_KEY,
        ROLE_LAUNCH_WITHDRAWN_LABEL_KEY,
        CleanupArchivedLaunchError,
        project_cleanup_certificate,
        project_cleanup_launch_withdrawn,
    )

    owner_reads: list[str | None] = []

    class OwnerFlags(FeatureFlags):
        def enabled(self, feature: Feature) -> bool:
            return self.enabled_for(feature, current_user_id())

        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            if feature is Feature.FACTORY:
                owner_reads.append(user_id)
            return (
                feature is Feature.FACTORY
                and state != "gate-off"
                and user_id == (ALICE if state == "owner-on" else BOB)
            )

        def may_be_enabled(self, feature: Feature) -> bool:
            # The deployment gate: off answers every flag off, as an empty flag set does.
            return state != "gate-off" and super().may_be_enabled(feature)

    store = SqlAlchemyConversationStore(db_uri)
    app, _ = _app(db_uri, tmp_path, OwnerFlags(), conversation_store=store)
    async with _client(app) as client:
        session_id, project_id = await _seed(db_uri, client, opted_in=True, level=None)
        other = await client.post("/v1/projects", json={"name": "Other"}, headers=AS_ALICE)
    other_id = other.json()["id"]
    _set_opt_in(db_uri, other_id, enabled=True)
    factory = app.state.factory
    installed = store.runner_binding_project
    assert installed is not None
    captured: dict[bool, list[list[str]]] = {}
    for wired in (False, True):
        # Main's store has no resolver; the app installs one for every runner bind.
        store.runner_binding_project = installed if wired else None
        member = store.get_conversation(session_id)
        with recorded_statements(db_uri, own_work_only=True) as first_bind:
            assert store.set_runner_id(session_id, str(int(wired)) * 32, launch_binding=member)
        bound = store.get_conversation(session_id)
        with recorded_statements(db_uri, own_work_only=True) as second_bind:
            store.replace_runner_id(session_id, "f" * 32, expected_runner=bound)
        captured[wired] = [first_bind, second_bind]
        store.clear_runner_id(session_id)
    store.runner_binding_project = installed
    for main, ours in zip(captured[False], captured[True], strict=True):
        if state == "gate-off":
            assert ours == main
            continue
        # Main's statements plus one projects primary-key read on the bind's own connection.
        (project_read,) = [sql for sql in ours if "FROM projects" in sql]
        assert project_read.endswith("WHERE projects.workspace_id = ? AND projects.id = ?")
        if state == "owner-off":
            assert [sql for sql in ours if sql != project_read] == main
    # A project this request already read lets its owner's flag skip the guard; the guard
    # itself still reads the row on the bind's connection and decides from it.
    loaded = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert loaded is not None
    member = store.get_conversation(session_id)
    owner_reads.clear()
    options = await runner_binding_options(factory, member, project=loaded)
    if state == "gate-off":
        # An inline create's launch reads no owner's flag and passes main's options.
        assert owner_reads == [] and options == {"launch_binding": member}
    with recorded_statements(db_uri, own_work_only=True) as reused:
        assert store.set_runner_id(session_id, "9" * 32, **options)
    store.clear_runner_id(session_id)
    assert reused == captured[state == "owner-on"][0]
    if state != "owner-on":
        return

    # Cleanup's certificate refuses a resume only while the session stays in its project.
    store.update_conversation(session_id, archived=True)
    certificate = project_cleanup_certificate(project_id, "fingerprint")
    store.set_labels(session_id, {PROJECT_CLEANUP_COMPLETED_LABEL_KEY: certificate})
    with pytest.raises(CleanupArchivedLaunchError):
        store.set_runner_id(
            session_id, "c" * 32, launch_binding=store.get_conversation(session_id)
        )
    assert store.set_conversation_project(
        session_id, other_id, **project_fence_options(factory, ALICE)
    )
    moved = store.get_conversation(session_id)
    assert moved.archived and moved.labels[PROJECT_CLEANUP_COMPLETED_LABEL_KEY] == certificate
    assert store.set_runner_id(session_id, "c" * 32, launch_binding=moved)

    def filed() -> Any:
        return store.get_conversation(store.create_conversation(project_id=project_id).id)

    # Cleanup's archive writes its own withdrawal, even over a copied role "1".
    cleaned, copied = filed(), filed()
    store.set_labels(copied.id, {ROLE_LAUNCH_WITHDRAWN_LABEL_KEY: "1"})
    copied = store.get_conversation(copied.id)
    for launched in (cleaned, copied):
        assert store.archive_conversation_if_project(launched.id, expected_project_id=project_id)
        archived = store.get_conversation(launched.id)
        assert archived.labels[ROLE_LAUNCH_WITHDRAWN_LABEL_KEY] == (
            project_cleanup_launch_withdrawn(launched.id)
        )
        with pytest.raises(CleanupArchivedLaunchError):
            store.set_runner_id(launched.id, "d" * 32, launch_binding=launched)
    # A role's "1" and a fork's copy of another session's withdrawal bind as on main.
    role = filed()
    assert store.archive_conversation_if_runner(
        role.id, expected_runner=role, withdraw_startup=True
    )
    fork = store.fork_conversation(
        cleaned.id,
        project_id=project_id,
        extra_labels={
            ROLE_LAUNCH_WITHDRAWN_LABEL_KEY: project_cleanup_launch_withdrawn(cleaned.id)
        },
    )
    store.update_conversation(fork.id, archived=True)
    for launched in (role, fork):
        assert store.set_runner_id(launched.id, "e" * 32, launch_binding=launched)


async def _receipt_project(
    db_uri: str, tmp_path: Path, state: str, store: SqlAlchemyConversationStore
) -> tuple[str, str, FastAPI]:
    """Alice's opted-in project and a host; *state* turns the gate or her flag on."""
    from omnigent.stores.host_store import HostStore

    class OwnerFlags(FeatureFlags):
        owner = ALICE if state == "owner-on" else BOB
        deployment = True

        def enabled(self, feature: Feature) -> bool:
            return self.enabled_for(feature, current_user_id())

        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return self.deployment and feature is Feature.FACTORY and user_id == self.owner

        def may_be_enabled(self, feature: Feature) -> bool:
            return self.deployment

    flags = "" if state == "gate-off" else OwnerFlags()
    app, _ = _app(db_uri, tmp_path, flags, conversation_store=store)
    async with _client(app) as client:
        created = await client.post("/v1/projects", json={"name": "Board"}, headers=AS_ALICE)
    project_id = created.json()["id"]
    _set_opt_in(db_uri, project_id, enabled=True)
    host_id = "a" * 32
    HostStore(db_uri).upsert_on_connect(host_id, "example", ALICE)
    return project_id, host_id, app


@pytest.mark.asyncio
async def test_cleared_runner_receipt_reads_its_labels_as_a_current_read(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compile MySQL receipt reads to check locking; SQLite executes the bookkeeping."""
    from sqlalchemy.dialects import mysql
    from sqlalchemy.orm import Session

    from omnigent.stores.conversation_store import (
        PROJECT_CLEANUP_CLEARED_LABEL_KEY,
        has_cleared_runner_receipt,
        sqlalchemy_store,
    )

    store = SqlAlchemyConversationStore(db_uri)
    project_id, host_id, _ = await _receipt_project(db_uri, tmp_path, "owner-on", store)
    session_id = store.create_conversation(
        project_id=project_id, host_id=host_id, workspace="/work"
    ).id
    store.replace_runner_id(session_id, "r" * 32)
    store.clear_runner_id(session_id)
    reads: list[str] = []

    def record_receipt_read(execution) -> None:
        if not execution.is_select:
            return
        compiled = execution.statement.compile(dialect=mysql.dialect())
        bound = {**compiled.params, **(execution.parameters or {})}.values()
        keys = [key for value in bound if isinstance(value, (list, tuple)) for key in value]
        if PROJECT_CLEANUP_CLEARED_LABEL_KEY in keys:
            reads.append(str(compiled))

    sa.event.listen(Session, "do_orm_execute", record_receipt_read)
    try:
        store.set_host_id(session_id, host_id, "/work")
        assert has_cleared_runner_receipt(store.get_conversation(session_id))
        store.replace_runner_id(session_id, "r" * 32)
        # MySQL reads labels before an upsert (forced here); the withdraw skips that read.
        monkeypatch.setattr(sqlalchemy_store, "_upsert_skips_unchanged_rows", lambda _: False)
        store.clear_runner_id(session_id, withdraw_receipt=True)
    finally:
        sa.event.remove(Session, "do_orm_execute", record_receipt_read)
    assert len(reads) == 1 and all(sql.endswith("FOR UPDATE") for sql in reads), reads
    assert not has_cleared_runner_receipt(store.get_conversation(session_id))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation, previous",
    [
        ("place", None),
        ("empty-clear", None),
        ("place", ""),
        ("place", "voided:token:"),
        ("place", "same"),
        ("place", "changed"),
        ("empty-clear", "same"),
        ("real-clear", None),
        ("unfiled-clear", None),
    ],
)
async def test_only_a_real_clear_records_fresh_runner_proof(
    runtime_init: None, db_uri: str, tmp_path: Path, operation: str, previous: str | None
) -> None:
    from omnigent.db.db_models import SqlConversationLabel, SqlConversationMetadata
    from omnigent.stores.conversation_store import (
        PROJECT_CLEANUP_CLEARED_LABEL_KEY,
        has_cleared_runner_receipt,
    )
    from tests._helpers.statements import is_write_statement

    store = SqlAlchemyConversationStore(db_uri)
    project_id, host_id, _ = await _receipt_project(db_uri, tmp_path, "owner-on", store)
    created = store.create_conversation(project_id=project_id, host_id=host_id, workspace="/work")
    if previous in {"same", "changed"}:
        store.replace_runner_id(created.id, "r" * 32)
        assert has_cleared_runner_receipt(store.clear_runner_id(created.id))
    elif previous is None:
        store.delete_label(created.id, PROJECT_CLEANUP_CLEARED_LABEL_KEY)
    else:
        store.set_labels(created.id, {PROJECT_CLEANUP_CLEARED_LABEL_KEY: previous})
    if operation in {"real-clear", "unfiled-clear"}:
        store.replace_runner_id(created.id, "r" * 32)
    receipt_key = (
        SqlConversationLabel.conversation_id == created.id,
        SqlConversationLabel.key == PROJECT_CLEANUP_CLEARED_LABEL_KEY,
    )
    receipt = sa.select(SqlConversationLabel.value, SqlConversationLabel.updated_at).where(
        *receipt_key
    )
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlConversationLabel).where(*receipt_key).values(updated_at=1)
        )
        before = connection.execute(receipt).one_or_none()
    with recorded_statements(db_uri, own_work_only=True) as statements:
        if operation == "place":
            store.set_host_id(created.id, host_id, "/moved" if previous == "changed" else "/work")
        elif operation == "unfiled-clear":
            # Keep the stale ORM row across an unfile commit, as an unlocked clear can.
            with store._session("load_clear_metadata") as metadata:
                stale = metadata.scalars(
                    sa.select(SqlConversationMetadata).where(
                        SqlConversationMetadata.id == created.id
                    )
                ).one()
                assert stale is not None and stale.project_id == project_id
            assert store.set_conversation_project(created.id, None)
            with store._session_immediate("record_after_unfile") as metadata:
                metadata.add(stale)
                stale.runner_id = None
                assert (
                    store._record_cleared_runner_receipt(metadata, stale, explicit_clear=True)
                    is None
                )
        else:
            store.clear_runner_id(created.id)
    with get_or_create_engine(db_uri).connect() as connection:
        after = connection.execute(receipt).one_or_none()
    current = store.get_conversation(created.id)
    if operation == "real-clear":
        assert before is None and after is not None
        assert has_cleared_runner_receipt(current)
    else:
        assert after == before
        assert not any(
            "conversation_labels" in sql and is_write_statement(sql) for sql in statements
        )
        assert has_cleared_runner_receipt(current) == (previous == "same")
        if previous is None:
            assert PROJECT_CLEANUP_CLEARED_LABEL_KEY not in current.labels


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["gate-off", "owner-off", "owner-on"])
async def test_cleared_runner_receipts_record_in_each_sites_transaction(
    runtime_init: None, db_uri: str, tmp_path: Path, state: str
) -> None:
    from omnigent.db.db_models import SqlConversationMetadata
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, SqlAlchemyProjectIdentityStore
    from omnigent.server.managed_hosts import new_move_claim
    from omnigent.stores.conversation_store import (
        ARCHIVED_AT_LABEL_KEY,
        PROJECT_CLEANUP_CLEARED_LABEL_KEY,
        PROJECT_IDENTITY_LABEL_KEY,
        STARTUP_LABEL,
        has_cleared_runner_receipt,
    )
    from tests.server.test_managed_sandbox_stop_on_archive import _archived_session_on_a_sandbox

    store = SqlAlchemyConversationStore(db_uri)
    project_id, host_id, app = await _receipt_project(db_uri, tmp_path, state, store)
    installed = store.cleared_runner_receipts_enabled
    gate = store.cleared_runner_receipts_may_be_enabled
    assert installed is not None and gate is not None
    ordinary_project = SqlAlchemyProjectStore(db_uri).create("b" * 32, "Ordinary", ALICE).id
    sites = ("create", "set_host_id", "reassign", "clear_runner_id")
    identity = {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}
    sandboxes = [await _archived_session_on_a_sandbox(db_uri, labels=identity) for _ in "mo"]

    def run_sites(prefix: str, sandbox: Any) -> tuple[str, dict[str, list[str]]]:
        captured: dict[str, list[str]] = {}

        def site(name: str, call: Callable[[], Any]) -> Any:
            with recorded_statements(db_uri, own_work_only=True) as statements:
                result = call()
            captured[name] = statements
            return result

        created = site(
            "create",
            lambda: store.create_conversation(
                project_id=project_id, host_id=host_id, workspace="/work/a", fence_project=True
            ),
        )
        site("set_host_id", lambda: store.set_host_id(created.id, host_id, "/work/b"))
        site("empty_clear", lambda: store.clear_runner_id(created.id))
        store.replace_runner_id(created.id, new_move_claim())
        site("move_claim_clear", lambda: store.clear_runner_id(created.id))
        # A second session shares the runner, so the rotation may detach it from this one.
        sharer = store.create_conversation(project_id=project_id, host_id=host_id, workspace="/w")
        for name, runner_id in (
            ("move_claim_reassign", new_move_claim()),
            ("reassign", prefix + "1" * 31),
        ):
            for session in (created.id, sharer.id):
                store.replace_runner_id(session, runner_id)
            site(
                name,
                lambda runner_id=runner_id: store.reassign_runner_with_host(
                    created.id, host_id, None, expected_runner_id=runner_id
                ),
            )
            if name == "move_claim_reassign":
                assert (
                    PROJECT_CLEANUP_CLEARED_LABEL_KEY
                    not in store.get_conversation(created.id).labels
                )
        store.replace_runner_id(created.id, prefix + "2" * 31)
        site("bound", lambda: store.set_host_id(created.id, host_id, "/work/c"))
        site("clear_runner_id", lambda: store.clear_runner_id(created.id))
        runner = [prefix + digit * 31 for digit in "0123456"]
        site("set_runner_id", lambda: store.set_runner_id(created.id, runner[3]))
        site("replace_runner_id", lambda: store.replace_runner_id(created.id, runner[4]))
        site(
            "withdraw_clear_runner_id",
            lambda: store.clear_runner_id(created.id, withdraw_receipt=True),
        )
        store.set_runner_id(created.id, runner[4])
        unbound = store.clear_runner_id(created.id)
        site(
            "reassign_bind",
            lambda: store.reassign_runner_with_host(
                created.id, host_id, runner[1], expected_runner_id=None
            ),
        )
        site(
            "rollback_runner_reassignment",
            lambda: store.rollback_runner_reassignment(
                unbound, expected_runner_id=runner[1], expected_host_id=host_id
            ),
        )
        bound = store.get_profile_host_binding(created.id)
        previous = site(
            "bind_profiled_host",
            lambda: store.bind_profiled_host(
                *(created.id, host_id, "/work/c", _ACCEPTED_PROFILE),
                runner_id=runner[5],
                expected_binding=bound,
            ),
        )
        site(
            "rollback_profiled_host",
            lambda: store.rollback_profiled_host(
                previous, expected_host_id=host_id, expected_runner_id=runner[5]
            ),
        )
        store.clear_runner_id(created.id)
        dropped = store.create_conversation(project_id=project_id, host_id=host_id, workspace="/w")
        store.replace_runner_id(dropped.id, runner[6])
        site("clear_host_binding", lambda: store.clear_host_binding(dropped.id))
        unfiled = store.create_conversation(host_id=host_id, workspace="/w")
        site("unfiled", lambda: store.set_host_id(unfiled.id, host_id, "/work/d"))
        store.replace_runner_id(unfiled.id, runner[0])
        site("unfiled_clear", lambda: store.clear_runner_id(unfiled.id))
        store.replace_runner_id(unfiled.id, runner[0])
        site("unfiled_drop", lambda: store.clear_host_binding(unfiled.id))
        for family in (False, True):
            kind = "family" if family else "standalone"
            head = store.create_conversation(
                project_id=project_id, host_id=host_id, workspace="/w/unfile"
            )
            members = [head]
            if family:
                sibling = store.create_conversation(
                    project_id=project_id, host_id=host_id, workspace="/w/sibling"
                )
                store.add_new_sibling(head.id, sibling.id, user_id=ALICE)
                members.append(sibling)
            for member in members:
                store.replace_runner_id(member.id, runner[0])
                store.clear_runner_id(member.id)
            for action, destination in (
                ("unfile", None),
                ("file", project_id),
                ("move_project", ordinary_project),
                ("unfile_non_factory", None),
            ):
                site(
                    f"{action}_{kind}",
                    lambda head=head, destination=destination: store.set_conversation_project(
                        head.id, destination, fence_project=True
                    ),
                )
        _, hosts, _, archived = sandbox
        store.set_conversation_project(archived.id, project_id)
        store.set_runner_id(archived.id, runner[2])
        store.clear_runner_id(archived.id)
        store.set_runner_id(archived.id, runner[2])
        store.set_labels(archived.id, {ARCHIVED_AT_LABEL_KEY: "1"})
        successor = store.create_conversation(project_id=project_id, labels=identity)
        assert SqlAlchemyProjectIdentityStore(db_uri).set_active_session(
            project_id, LEAD_IDENTITY_UUID, successor.id
        )
        previous = store.get_conversation(archived.id)
        handoff = (previous, successor, hosts.get_host(archived.host_id))
        assert site("handoff", lambda: store.handoff_archived_host(*handoff, reuse=True))
        return created.id, captured

    store.cleared_runner_receipts_enabled = store.cleared_runner_receipts_may_be_enabled = None
    main_session, main = run_sites("m", sandboxes[0])
    store.cleared_runner_receipts_enabled = installed
    store.cleared_runner_receipts_may_be_enabled = gate
    session_id, ours = run_sites("o", sandboxes[1])
    unread = {
        "create",
        "set_host_id",
        "empty_clear",
        "move_claim_clear",
        "move_claim_reassign",
        "bound",
        "unfiled",
        "unfiled_clear",
        "unfiled_drop",
    }
    for name in unread:
        assert ours[name] == main[name], name
    for name in sites:
        if state == "gate-off" or name in unread:
            assert ours[name] == main[name], name
            continue
        writes = [sql for sql in ours[name] if sql.startswith("INSERT INTO conversation_labels")]
        assert len(writes) == (1 if state == "owner-on" else 0), name
        (membership_read,) = [
            sql
            for sql in ours[name]
            if sql.startswith("SELECT omnigent_conversation_metadata.project_id")
        ]
        assert membership_read.endswith(
            "WHERE omnigent_conversation_metadata.workspace_id = ? "
            "AND omnigent_conversation_metadata.id = ?"
        )
        (project_read,) = [sql for sql in ours[name] if "FROM projects" in sql]
        assert project_read.endswith("WHERE projects.workspace_id = ? AND projects.id = ?")
        if state == "owner-off":
            assert [
                sql for sql in ours[name] if sql not in (project_read, membership_read)
            ] == main[name], name
    withdrawing = {
        "withdraw_clear_runner_id": 1,
        "rollback_runner_reassignment": 1,
        "rollback_profiled_host": 0,
        "clear_host_binding": 0,
        "handoff": 1,
        "unfile_standalone": 1,
        "unfile_family": 2,
        "unfile_non_factory_standalone": 0,
        "unfile_non_factory_family": 0,
    }
    for name in ours.keys() - {*sites, *unread}:
        if state == "gate-off" or name not in withdrawing:
            assert ours[name] == main[name], name
            continue
        added = list(ours[name])
        for sql in main[name]:
            added.remove(sql)
        live = withdrawing[name] if state == "owner-on" else 0
        assert [sql.split()[0] for sql in added] == ["SELECT", *["INSERT"] * live], name
        assert added[0].startswith("SELECT conversation_labels"), name
    receipted = store.get_conversation(session_id)
    assert not has_cleared_runner_receipt(receipted)
    assert PROJECT_CLEANUP_CLEARED_LABEL_KEY not in store.get_conversation(main_session).labels
    if state != "owner-on":
        assert PROJECT_CLEANUP_CLEARED_LABEL_KEY not in receipted.labels
        return
    flags = app.state.feature_flags
    for turn in (
        lambda on: setattr(flags, "owner", ALICE if on else BOB),
        lambda on: _set_opt_in(db_uri, project_id, enabled=on),
    ):
        lapsed = store.create_conversation(
            project_id=project_id, host_id=host_id, workspace="/w/l"
        )
        store.replace_runner_id(lapsed.id, "l" * 32)
        lapsed = store.clear_runner_id(lapsed.id)
        assert has_cleared_runner_receipt(lapsed)
        store.replace_runner_id(lapsed.id, "l" * 32)
        turn(False)
        store.clear_runner_id(lapsed.id, withdraw_receipt=True)
        turn(True)
        assert not has_cleared_runner_receipt(store.get_conversation(lapsed.id))

    created = store.create_conversation(project_id=project_id, host_id=host_id, workspace="/w/c")
    assert not has_cleared_runner_receipt(created)
    assert not has_cleared_runner_receipt(store.get_conversation(created.id))
    store.replace_runner_id(created.id, "c" * 32)
    assert has_cleared_runner_receipt(store.clear_runner_id(created.id))
    store.set_host_id(created.id, host_id, "/w/d")
    assert not has_cleared_runner_receipt(store.get_conversation(created.id))
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlConversationMetadata)
            .where(SqlConversationMetadata.id == created.id)
            .values(workspace="/w/e")
        )
    assert not has_cleared_runner_receipt(store.get_conversation(created.id))
    for withheld in (
        {PROJECT_CLEANUP_CLEARED_LABEL_KEY: "voided:token:"},
        {STARTUP_LABEL: "pending"},
    ):
        store.delete_label(created.id, PROJECT_CLEANUP_CLEARED_LABEL_KEY)
        store.set_labels(created.id, withheld)
        store.set_host_id(created.id, host_id, "/w/f")
        assert not has_cleared_runner_receipt(store.get_conversation(created.id))
        store.replace_runner_id(created.id, "r" * 32)
        store.clear_runner_id(created.id)
        assert has_cleared_runner_receipt(store.get_conversation(created.id))
        store.delete_label(created.id, STARTUP_LABEL)
    assert has_cleared_runner_receipt(store.get_conversation(created.id))
    fork = store.fork_conversation(created.id)
    assert PROJECT_CLEANUP_CLEARED_LABEL_KEY not in store.get_conversation(fork.id).labels
    # Split-store withdrawal must commit before unbinding a runner.
    split = SqlAlchemyConversationStore(db_uri, f"sqlite:///{tmp_path / 'split-history.db'}")
    split.cleared_runner_receipts_enabled = store.cleared_runner_receipts_enabled
    split.cleared_runner_receipts_may_be_enabled = gate
    held = split.create_conversation(project_id=project_id, host_id=host_id, workspace="/w/s")
    split.replace_runner_id(held.id, "s" * 32)
    held = split.clear_runner_id(held.id)
    previous = split.bind_profiled_host(
        *(held.id, host_id, "/w/s", _ACCEPTED_PROFILE), runner_id="s" * 32
    )

    def fail_withdraw(_connection: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.startswith("INSERT INTO conversation_labels"):
            raise RuntimeError("Label storage unavailable")

    sa.event.listen(split._conv_engine, "before_cursor_execute", fail_withdraw)
    try:
        with pytest.raises(RuntimeError, match="Label storage unavailable"):
            split.rollback_profiled_host(
                previous, expected_host_id=host_id, expected_runner_id="s" * 32
            )
        with pytest.raises(RuntimeError, match="Label storage unavailable"):
            split.clear_host_binding(held.id, clear_profile=True)
    finally:
        sa.event.remove(split._conv_engine, "before_cursor_execute", fail_withdraw)
    current = split.get_conversation(held.id)
    assert has_cleared_runner_receipt(held) and current.runner_id == "s" * 32
    assert current.host_id == host_id and not has_cleared_runner_receipt(current)
    for family in (False, True):
        if family:
            sibling = split.create_conversation(project_id=project_id)
            split.add_new_sibling(held.id, sibling.id, user_id=ALICE)
        sa.event.listen(split._conv_engine, "before_cursor_execute", fail_withdraw)
        try:
            with pytest.raises(RuntimeError, match="Label storage unavailable"):
                split.set_conversation_project(held.id, None)
        finally:
            sa.event.remove(split._conv_engine, "before_cursor_execute", fail_withdraw)
        assert split.get_conversation(held.id).project_id == project_id
    assert split.set_conversation_project(held.id, None)
    assert split.get_conversation(held.id).labels[PROJECT_CLEANUP_CLEARED_LABEL_KEY] == ""


@pytest.mark.asyncio
async def test_cleared_runner_receipt_is_withdrawn_when_a_dropped_runner_may_be_live(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, SqlAlchemyProjectIdentityStore
    from omnigent.stores.conversation_store import (
        ARCHIVED_AT_LABEL_KEY,
        PROJECT_CLEANUP_CLEARED_LABEL_KEY,
        PROJECT_IDENTITY_LABEL_KEY,
        has_cleared_runner_receipt,
    )
    from tests.server.test_managed_sandbox_stop_on_archive import _archived_session_on_a_sandbox

    identity = {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}
    _, hosts, store, archived = await _archived_session_on_a_sandbox(db_uri, labels=identity)
    project_id, host_id, app = await _receipt_project(db_uri, tmp_path, "owner-on", store)

    def cleared(session_id: str) -> None:
        store.set_runner_id(session_id, "r" * 32)
        assert has_cleared_runner_receipt(store.clear_runner_id(session_id))

    rotated = store.create_conversation(project_id=project_id, host_id=host_id, workspace="/w/r")
    cleared(rotated.id)
    rotated = store.get_conversation(rotated.id)
    source = store.create_conversation(project_id=project_id, host_id=host_id, workspace="/w/r")
    store.replace_runner_id(source.id, "q" * 32)
    store.reassign_runner_with_host(rotated.id, host_id, "q" * 32, expected_runner_id=None)
    assert store.rollback_runner_reassignment(
        rotated, expected_runner_id="q" * 32, expected_host_id=host_id
    )
    profiled = store.create_conversation(project_id=project_id, host_id=host_id, workspace="/w/p")
    cleared(profiled.id)
    profiled = store.get_conversation(profiled.id)
    previous = store.bind_profiled_host(
        *(profiled.id, host_id, "/w/p", _ACCEPTED_PROFILE), runner_id="y" * 32
    )
    assert store.rollback_profiled_host(
        previous, expected_host_id=host_id, expected_runner_id="y" * 32
    )
    for unbound in (rotated, profiled):
        current = store.get_conversation(unbound.id)
        assert has_cleared_runner_receipt(unbound) and current.runner_id is None
        assert (current.host_id, current.workspace) == (host_id, unbound.workspace)
        assert not has_cleared_runner_receipt(current)
    unplaced = store.create_conversation(project_id=project_id)
    previous = store.bind_profiled_host(
        *(unplaced.id, host_id, "/w/u", _ACCEPTED_PROFILE), runner_id="u" * 32
    )
    assert store.rollback_profiled_host(
        previous, expected_host_id=host_id, expected_runner_id="u" * 32
    )
    assert PROJECT_CLEANUP_CLEARED_LABEL_KEY not in store.get_conversation(unplaced.id).labels
    store.set_host_id(unplaced.id, host_id, "/w/u")
    assert not has_cleared_runner_receipt(store.get_conversation(unplaced.id))
    moved = store.create_conversation(project_id=project_id, host_id=host_id, workspace="/w/m")
    idle = store.create_conversation(project_id=project_id, host_id=host_id, workspace="/w/i")
    cleared(moved.id)
    store.set_runner_id(moved.id, "x" * 32)
    for session in (moved, idle):
        store.clear_host_binding(session.id)
        store.set_host_id(session.id, host_id, session.workspace)
    assert not has_cleared_runner_receipt(store.get_conversation(moved.id))
    assert not has_cleared_runner_receipt(store.get_conversation(idle.id))
    store.set_conversation_project(archived.id, project_id)
    cleared(archived.id)
    store.set_runner_id(archived.id, "x" * 32)
    store.set_labels(archived.id, {ARCHIVED_AT_LABEL_KEY: "1"})
    successor = store.create_conversation(project_id=project_id, labels=identity)
    assert SqlAlchemyProjectIdentityStore(db_uri).set_active_session(
        project_id, LEAD_IDENTITY_UUID, successor.id
    )
    previous_session = store.get_conversation(archived.id)
    sandbox = hosts.get_host(archived.host_id)
    assert store.handoff_archived_host(previous_session, successor, sandbox, reuse=True)
    store.set_host_id(archived.id, sandbox.host_id, archived.workspace)
    assert not has_cleared_runner_receipt(store.get_conversation(archived.id))
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from omnigent.server.routes import sessions as sessions_routes
    from omnigent.server.sandbox_profiles import SandboxProfileCatalog
    from omnigent.stores.host_store import HostStore
    from tests.server.helpers import create_test_agent, register_test_runner
    from tests.server.integration._session_continuation import save_inference_snapshot

    register_test_runner(app, "f" * 32, owner=ALICE)
    rejecting = SimpleNamespace(post=AsyncMock(return_value=httpx.Response(409)))
    monkeypatch.setattr(sessions_routes, "_get_runner_client", AsyncMock(return_value=rejecting))
    flags = app.state.feature_flags
    catalog = SandboxProfileCatalog(store, None, HostStore(db_uri))
    for profiles, off, unfiled, family in (
        (None, {}, False, False),
        (catalog, {}, False, False),
        (None, {"owner": BOB}, False, False),
        (None, {"deployment": False}, False, False),
        (None, {}, True, False),
        (None, {}, True, True),
    ):
        app.state.sandbox_profiles = profiles
        async with _client(app) as client:
            refused_id = (await create_test_agent(client, user=ALICE))["_session_id"]
            store.set_conversation_project(refused_id, project_id)
            store.set_host_id(refused_id, host_id, "/w/f")
            cleared(refused_id)
            snapshot = {"runtime_config": {}, "harness": "claude-sdk"}
            save_inference_snapshot(db_uri, refused_id, snapshot)
            assert has_cleared_runner_receipt(store.get_conversation(refused_id))
            if family:
                sibling_id = (await create_test_agent(client, user=ALICE))["_session_id"]
                store.set_conversation_project(sibling_id, project_id)
                store.set_host_id(sibling_id, host_id, "/w/sibling")
                store.add_new_sibling(refused_id, sibling_id, user_id=ALICE)
                cleared(sibling_id)
            if unfiled:
                await _file(client, refused_id, "")
                assert not has_cleared_runner_receipt(store.get_conversation(refused_id))
                if family:
                    assert not has_cleared_runner_receipt(store.get_conversation(sibling_id))
            for name, value in off.items():
                setattr(flags, name, value)
            response = await client.patch(
                f"/v1/sessions/{refused_id}", json={"runner_id": "f" * 32}, headers=AS_ALICE
            )
            emptied = await client.patch(
                f"/v1/sessions/{refused_id}", json={"runner_id": ""}, headers=AS_ALICE
            )
            flags.owner, flags.deployment = ALICE, True
        assert response.status_code == 503, response.text
        assert "saved inference configuration" in response.text
        assert emptied.status_code == 200, emptied.text
        refused = store.get_conversation(refused_id)
        assert refused.runner_id is None and refused.host_id == host_id
        # Gate-off keeps main's writes, so its stale receipt matches when enabled again.
        assert has_cleared_runner_receipt(refused) == ("deployment" in off)
        if unfiled:
            async with _client(app) as client:
                await _file(client, refused_id, project_id)
            assert not has_cleared_runner_receipt(store.get_conversation(refused_id))
            if family:
                assert not has_cleared_runner_receipt(store.get_conversation(sibling_id))
    assert rejecting.post.await_count == 6
    app.state.sandbox_profiles = None
    async with _client(app) as client:
        unmoved_id = (await create_test_agent(client, user=ALICE))["_session_id"]
        store.set_conversation_project(unmoved_id, project_id)
        store.set_host_id(unmoved_id, host_id, "/w/v")
        cleared(unmoved_id)
        assert has_cleared_runner_receipt(store.get_conversation(unmoved_id))
        moved = await client.post(
            f"/v1/sessions/{unmoved_id}/managed-host", json={}, headers=AS_ALICE
        )
    assert moved.status_code == 400 and "not configured" in moved.text, moved.text
    unmoved = store.get_conversation(unmoved_id)
    assert unmoved.runner_id is None and unmoved.host_id == host_id
    assert unmoved.labels[PROJECT_CLEANUP_CLEARED_LABEL_KEY] == ""
