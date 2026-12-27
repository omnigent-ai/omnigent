"""Access through shared Factory projects: dark while gated off, never cached, bounded."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.db.db_models import SqlConversation, SqlConversationMetadata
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
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.permissions import check_session_access, project_session_access_scope
from omnigent.server.routes._auth_helpers import require_access_and_level_sync
from omnigent.server.session_orchestration import require_owned_session
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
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
    db_uri: str,
    client: httpx.AsyncClient,
    *,
    opted_in: bool,
    level: int | None,
    name: str = "Board",
) -> tuple[str, str]:
    """Alice's session filed in her project, shared with Bob at *level*."""
    session_id = _seed_session(db_uri, ALICE)
    created = await client.post("/v1/projects", json={"name": name}, headers=AS_ALICE)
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
        if features == "per-user-off":
            from omnigent.server.project_session_cleanup import project_fence_options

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
    assert levels == [LEVEL_EDIT, fallback, LEVEL_EDIT, fallback]


@pytest.mark.asyncio
async def test_session_lists_ask_the_provider_in_bounded_batches(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime_module, "MAX_LEVELS_BATCH", 2)
    app, provider = _app(db_uri, tmp_path, "factory")
    permissions = SqlAlchemyPermissionStore(db_uri)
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cleanup_case",
    [
        "live",
        "manager",
        "agent-scope",
        "off",
        "capped-orphan",
        "split-family",
        "mid-batch-off",
        "moved-family",
        "late-sibling",
        "tickets",
        "tickets-only",
        "tickets-owner-off",
        "tickets-flag-off-disabled",
        "tickets-flag-off-enabled",
        "tables-not-ready",
    ],
)
async def test_factory_project_session_cleanup_and_delete(
    runtime_init: None, db_uri: str, tmp_path: Path, cleanup_case: str
) -> None:
    from omnigent.server.routes.projects import (
        _PROJECT_DELETE_PAGE_SIZE,
        _PROJECT_DELETE_PAGES_PER_REQUEST,
    )

    enabled_users = {ALICE, BOB}

    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return user_id in enabled_users if feature is Feature.FACTORY else False

    readiness_reads = []

    def tables_ready():
        readiness_reads.append(None)
        return cleanup_case != "tables-not-ready"

    projects = SqlAlchemyProjectStore(db_uri, factory_tables_ready=tables_ready)
    app = _build_app(
        db_uri, tmp_path, SqlProjectShareProvider(db_uri), LiveFlags(), project_store=projects
    )
    sessions = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    try:
        async with _client(app) as client:
            session_id, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_MANAGE)
            cleanup_url = f"/v1/projects/{project_id}/sessions:cleanup"
            delete_url = f"/v1/projects/{project_id}"
            if cleanup_case == "live":
                from omnigent.server.project_session_cleanup import factory_project_resolver

                resolve = factory_project_resolver(app.state.factory, include_cleanup=True)
                project = projects.get(project_id, user_id=ALICE)
                before_reads = len(readiness_reads)
                assert resolve(project) and resolve(project)
                assert len(readiness_reads) == before_reads + 1
            if cleanup_case == "tables-not-ready":
                before = sessions.get_conversation(session_id)
                with recorded_statements(db_uri, own_work_only=True) as statements:
                    refused = await client.post(cleanup_url, headers=AS_ALICE)
                    strict = await client.delete(
                        delete_url, headers=AS_ALICE, params={"require_session_cleanup": "true"}
                    )
                for response in (refused, strict):
                    assert response.status_code == 409, response.text
                    assert response.json()["error"]["cleanup_code"] == "factory_off"
                    assert "Factory is off" in response.json()["error"]["message"]
                assert not any(map(is_write_statement, statements))
                assert sessions.get_conversation(session_id) == before
                return
            if cleanup_case in {
                "tickets",
                "tickets-only",
                "tickets-owner-off",
                "tickets-flag-off-disabled",
                "tickets-flag-off-enabled",
            }:
                from omnigent.entities import MessageData, NewConversationItem
                from omnigent.factory.ticket_store import EventActor

                history = sessions.append(
                    session_id,
                    [
                        NewConversationItem(
                            type="message",
                            response_id="saved-response",
                            data=MessageData(
                                role="user",
                                content=[{"type": "input_text", "text": "Keep this history"}],
                            ),
                        )
                    ],
                )
                if cleanup_case == "tickets-only":
                    assert sessions.set_conversation_project(session_id, None)
                app.state.factory.tickets.create_ticket(
                    project_id, title="Ticket", description="", stage_id="open", actor=EventActor()
                )
                if cleanup_case.startswith("tickets-flag-off-"):
                    from copy import deepcopy

                    initially_enabled = cleanup_case.endswith("-enabled")
                    if not initially_enabled:
                        _set_opt_in(db_uri, project_id, enabled=False)
                    enabled_users.clear()
                    expected_config = deepcopy(projects.get(project_id, user_id=ALICE).config)
                    expected_config["factory"]["enabled"] = False
                    with recorded_statements(db_uri, own_work_only=True) as statements:
                        cleared = await client.post(
                            f"/v1/projects/{project_id}/tickets:delete-all", headers=AS_ALICE
                        )
                    assert cleared.status_code == 200 and cleared.json()["remaining"] == 0, (
                        cleared.text
                    )
                    assert projects.get(project_id, user_id=ALICE).config == expected_config
                    assert "session_cleanup_started" not in expected_config["factory"]
                    assert sum(sql.startswith("UPDATE projects ") for sql in statements) == int(
                        initially_enabled
                    )
                    return
                strict = {"require_session_cleanup": "true"}
                probe = await client.delete(delete_url, headers=AS_ALICE, params=strict)
                assert probe.status_code == 409, probe.text
                assert probe.json()["error"]["cleanup_code"] == "tickets_remaining"
                cleaned = await client.post(cleanup_url, headers=AS_ALICE)
                assert cleaned.status_code == 200 and not cleaned.json()["remaining"], cleaned.text
                cleared = await client.post(
                    f"/v1/projects/{project_id}/tickets:delete-all", headers=AS_ALICE
                )
                assert cleared.status_code == 200 and cleared.json()["remaining"] == 0, (
                    cleared.text
                )
                disabled = projects.get(project_id, user_id=ALICE)
                assert disabled is not None and disabled.config["factory"]["enabled"] is False
                if cleanup_case == "tickets":
                    app.state.factory.settings.update(
                        project_id, actor_user_id=ALICE, changes={"mandate": "Example"}
                    )
                    await _file(client, session_id, project_id)
                    sessions.update_conversation(session_id, archived=False)
                    permissions.grant(BOB, session_id, LEVEL_OWNER)
                    permissions.revoke(ALICE, session_id)
                    async with _client(app) as fresh_client:
                        summaries = await fresh_client.get(
                            "/v1/sessions/projects", headers=AS_ALICE
                        )
                        summary = next(p for p in summaries.json() if p["id"] == project_id)
                        assert summary.get("project_sessions_cleanup") is True
                        refused = await fresh_client.delete(delete_url, headers=AS_ALICE)
                        assert refused.status_code == 409, refused.text
                        assert refused.json()["error"]["cleanup_code"] == "members_remaining"
                        assert projects.get(project_id, user_id=ALICE) is not None
                    refused = await client.delete(delete_url, headers=AS_ALICE, params=strict)
                    assert refused.status_code == 409, refused.text
                    assert refused.json()["error"]["cleanup_code"] == "members_remaining"
                    assert refused.json()["error"]["remaining_members"] == 1
                    resumed = await client.post(cleanup_url, headers=AS_ALICE)
                    assert resumed.status_code == 200, resumed.text
                    assert resumed.json()["remaining_members"] == 0
                    assert resumed.json()["remaining"] is False
                if cleanup_case == "tickets-owner-off":
                    enabled_users.remove(ALICE)
                    with recorded_statements(db_uri, own_work_only=True) as statements:
                        refused = await client.delete(delete_url, headers=AS_ALICE, params=strict)
                    assert refused.status_code == 409, refused.text
                    assert refused.json()["error"]["cleanup_code"] == "factory_off"
                    assert not any(map(is_write_statement, statements))
                    enabled_users.add(ALICE)
                assert (
                    await client.delete(delete_url, headers=AS_BOB, params=strict)
                ).status_code == 404
                deleted = await client.delete(delete_url, headers=AS_ALICE, params=strict)
                assert deleted.status_code == 200, deleted.text
                assert projects.get(project_id, user_id=ALICE) is None
                kept = sessions.get_conversation(session_id)
                assert kept is not None and kept.project_id is None
                assert kept.archived is (cleanup_case != "tickets-only")
                assert sessions.list_items(session_id).data == history
                return
            if cleanup_case == "agent-scope":
                from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
                from tests.server.integration.test_sessions_attribution import _bind_runner

                source_id, _ = await _seed(
                    db_uri, client, opted_in=True, level=None, name="Source"
                )
                before = sessions.get_conversation(session_id)
                headers = {
                    **AS_ALICE,
                    **_bind_runner(db_uri, source_id),
                    ORCHESTRATION_SOURCE_HEADER: source_id,
                }
                with _statements(db_uri) as statements:
                    refused = await client.post(cleanup_url, headers=headers)
                assert refused.status_code == 403, refused.text
                assert (
                    refused.json()["error"]["message"] == "This agent cannot change that session"
                )
                assert not any(is_write_statement(sql) for _name, sql in statements), statements
                assert sessions.get_conversation(session_id) == before
                assert not any(
                    name and name.endswith("list_project_conversation_ids_page")
                    for name, _sql in statements
                )
                return
            if cleanup_case == "manager":
                permissions.revoke(ALICE, session_id)
                permissions.grant(BOB, session_id, LEVEL_OWNER)
                with recorded_statements(db_uri, own_work_only=True) as statements:
                    refused = await client.post(cleanup_url, headers=AS_BOB)
                assert refused.status_code == 404, refused.text
                assert not any(map(is_write_statement, statements))
                assert (await client.delete(delete_url, headers=AS_BOB)).status_code == 404
                assert projects.get(project_id, user_id=ALICE) is not None
                return
            summaries = (await client.get("/v1/sessions/projects", headers=AS_ALICE)).json()
            assert summaries[0]["factory_enabled"] and summaries[0]["project_sessions_cleanup"]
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
            if cleanup_case == "moved-family":
                other = await client.post(
                    "/v1/projects", json={"name": "Elsewhere"}, headers=AS_ALICE
                )
                other_id = other.json()["id"]
                archives_committed = 0

                def move_after_last_archive(_session):
                    nonlocal archives_committed
                    if not (current_query_name() or "").endswith("archive_project_member"):
                        return
                    archives_committed += 1
                    if archives_committed == 1:
                        _set_opt_in(db_uri, project_id, enabled=False)
                        assert sessions.set_conversation_project(session_id, other_id)

                sa.event.listen(sa.orm.Session, "after_commit", move_after_last_archive)
                try:
                    conflict = await client.post(cleanup_url, headers=AS_ALICE)
                finally:
                    sa.event.remove(sa.orm.Session, "after_commit", move_after_last_archive)
                assert archives_committed == 1
                assert conflict.status_code == 409, conflict.text
                assert conflict.json()["error"]["cleanup_code"] == "partly_completed"
                assert {m.project_id for m in sessions.get_session_family(session_id)} == {
                    other_id
                }
                _set_opt_in(db_uri, project_id, enabled=True)
                retry = await client.post(cleanup_url, headers=AS_ALICE)
                assert retry.status_code == 200 and retry.json()["remaining"] is False
                assert {m.project_id for m in sessions.get_session_family(session_id)} == {
                    other_id
                }
                return
            if cleanup_case == "late-sibling":
                late: list[str] = []

                def nest_before_archive(_connection, _cursor, statement, *_args):
                    if late or statement.upper() != "BEGIN IMMEDIATE":
                        return
                    if not (current_query_name() or "").endswith("archive_project_member"):
                        return
                    # A runnerless session whose unfiled child still runs joins after preflight.
                    joined = sessions.create_conversation(agent_id=AGENT_ID, project_id=project_id)
                    child = sessions.create_conversation(
                        agent_id=AGENT_ID, parent_conversation_id=joined.id, runner_id="d" * 32
                    )
                    late.extend((joined.id, child.id))
                    sessions.add_new_sibling(
                        member_ids[1], joined.id, user_id=ALICE, move_existing=True
                    )
                    sessions.update_conversation(joined.id, archived=True)

                engine = get_or_create_engine(db_uri)
                sa.event.listen(engine, "before_cursor_execute", nest_before_archive)
                try:
                    conflict = await client.post(cleanup_url, headers=AS_ALICE)
                finally:
                    sa.event.remove(engine, "before_cursor_execute", nest_before_archive)
                joined_id, child_id = late
                assert conflict.status_code == 409, conflict.text
                assert conflict.json()["error"]["cleanup_code"] == "partly_completed"
                assert sessions.get_session_family_placements(session_id) == dict.fromkeys(
                    [*member_ids, joined_id], project_id
                )
                child = sessions.get_conversation(child_id)
                assert child.runner_id == "d" * 32 and not child.archived
                assert projects.get(project_id, user_id=ALICE) is not None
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
                enabled_users.remove(ALICE)
                summaries = (await client.get("/v1/sessions/projects", headers=AS_ALICE)).json()
                assert summaries[0]["factory_enabled"] is True
                assert "project_sessions_cleanup" not in summaries[0]
                with recorded_statements(db_uri, own_work_only=True) as statements:
                    refused = await client.post(cleanup_url, headers=AS_ALICE)
                assert refused.status_code == 409, refused.text
                assert refused.json()["error"]["cleanup_code"] == "factory_off"
                assert not any(map(is_write_statement, statements))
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
                    with _statements(db_uri) as cleanup_reads:
                        interrupted = await client.post(cleanup_url, headers=AS_ALICE)
                finally:
                    sa.event.remove(engine, "after_cursor_execute", turn_off_after_archive)
                assert not any(
                    name and name.endswith("count_project_cleanup_members")
                    for name, _sql in cleanup_reads
                )
                assert interrupted.status_code == 409, interrupted.text
                error = interrupted.json()["error"]
                assert error["cleanup_code"] == "partly_completed" and error["retryable"] is True
                assert "partly run" in error["message"]
                assert projects.get(project_id, user_id=ALICE) is not None
                from omnigent.server.project_session_cleanup import _COMPLETION_CERTIFICATE_LABEL

                assert all(
                    _COMPLETION_CERTIFICATE_LABEL
                    not in sessions.get_conversation(member_id).labels
                    for member_id in (session_id, member_ids[1])
                )
                return
            cleaned = await client.post(cleanup_url, headers=AS_ALICE)
            assert cleaned.status_code == 200, cleaned.text
            while cleaned.json()["remaining"]:
                assert cleaned.json()["progressed"]
                cleaned = await client.post(cleanup_url, headers=AS_ALICE)
                assert cleaned.status_code == 200, cleaned.text
            assert type(cleaned.json()["remaining_members"]) is int
            assert cleaned.json()["remaining_members"] == 0
            with recorded_statements(db_uri, own_work_only=True) as statements:
                repeated = await client.post(cleanup_url, headers=AS_ALICE)
            assert repeated.status_code == 200 and repeated.json()["remaining"] is False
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
@pytest.mark.parametrize(
    ("split_database", "history", "mixed_project"),
    [
        (split, history, mixed)
        for split, mixed in ((False, False), (True, False), (False, True))
        for history in ("representative_missing", "all_missing")
    ]
    + [
        (split, evidence, False)
        for split in (False, True)
        for evidence in ("verified_stop", "stop_unavailable")
    ]
    + [
        (False, history, False)
        for history in (
            "offline",
            "unregistered",
            "upgrade_required",
            "timeout",
            "teardown_in_progress",
            "unknown",
            "busy_host",
            "host_gone",
            "missing_runner",
            "unbound_child",
            "unfiled_child",
            "inheriting_child",
            "filed_child",
            "relaunch",
            "remote_host",
        )
    ],
)
async def test_project_cleanup_recovers_missing_family_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    split_database: bool,
    history: str,
    mixed_project: bool,
) -> None:
    import json
    from types import SimpleNamespace

    from omnigent.host.connect import HostProcess, _RunnerHandle
    from omnigent.host.frames import HostHelloFrame
    from omnigent.host.session_stop_tracking import SessionStopTracking
    from omnigent.stores.host_store import HostStore
    from tests._helpers.runner_lifetime import runner_lifetime_process

    enabled_users = {ALICE}

    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return user_id in enabled_users if feature is Feature.FACTORY else False

    db_uri = f"sqlite:///{tmp_path / 'cleanup.db'}"
    conversation_uri = f"sqlite:///{tmp_path / 'conversations.db'}" if split_database else None
    sessions = SqlAlchemyConversationStore(db_uri, conversation_uri)
    app, _provider = _app(db_uri, tmp_path, LiveFlags(), conversation_store=sessions)
    permissions = SqlAlchemyPermissionStore(db_uri)
    peer = None
    retained_binding = history not in {"representative_missing", "all_missing", "unbound_child"}
    probes = []
    children = []
    raced = False
    resources = contextlib.ExitStack()
    busy_process = None
    host = None
    owner_replica = None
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

            if retained_binding:
                host_id, runner_id = "a" * 32, "b" * 32
                hosts = HostStore(db_uri)
                if history != "unregistered":
                    hosts.upsert_on_connect(host_id, "example", ALICE)
                app.state.host_store = hosts
                sessions.set_host_id(root.id, host_id, workspace="/tmp/example")
                sessions.set_runner_id(root.id, runner_id)
                now = [0.0]
                tracking = SessionStopTracking(timer=lambda: now[0])
                if history != "unknown":
                    tracking.started(root.id, runner_id)
                if history == "teardown_in_progress":
                    tracking.stopping(root.id, runner_id)
                tunnels = app.state.host_registry
                if history == "remote_host":
                    from omnigent.server.routes import _host_launch

                    # The live host's tunnel is held by another replica of a sharded deployment.
                    owner_replica, _ = _app(
                        db_uri,
                        tmp_path,
                        LiveFlags(),
                        conversation_store=SqlAlchemyConversationStore(db_uri, conversation_uri),
                    )
                    monkeypatch.setattr(_host_launch, "_host_sharded", True)
                    owner_replica.state.host_store = hosts
                    tunnels = owner_replica.state.host_registry
                    tracking.completed(root.id, runner_id)
                host_connection = tunnels.register(
                    host_id,
                    SimpleNamespace(),
                    HostHelloFrame(
                        version="test",
                        frame_protocol_version=1,
                        name="example",
                        capabilities=[]
                        if history == "upgrade_required"
                        else ["session_stop_status"],
                    ),
                    ALICE,
                )

                async def answer_host():
                    while (outbound := await host_connection.outbound_queue.get()) is not None:
                        frame = json.loads(outbound.data)
                        probes.append(frame)
                        if frame["kind"] == "host.stop_runner":
                            assert frame["runner_id"] == runner_id
                            tracking.completed(root.id, runner_id)
                            host_connection.pending_stops[frame["request_id"]].set_result(
                                {"status": "stopped", "exit_confirmed": True}
                            )
                        elif frame["kind"] == "host.session_stop_status":
                            if history == "timeout":
                                continue
                            host_connection.pending_session_stop_status[
                                frame["request_id"]
                            ].set_result(
                                {
                                    **frame,
                                    "status": await host._session_stop_status(
                                        frame["session_id"], frame["runner_id"]
                                    )
                                    if history == "busy_host"
                                    else tracking.status(frame["session_id"], frame["runner_id"]),
                                }
                            )
                        else:
                            assert frame["kind"] == "host.runner_status"
                            host_connection.pending_runner_status[frame["request_id"]].set_result(
                                {"status": "unknown"}
                            )

                peer = asyncio.create_task(answer_host())
                if history in {
                    "verified_stop",
                    "unfiled_child",
                    "busy_host",
                    "filed_child",
                    "relaunch",
                }:
                    stopped = await client.post(
                        f"/v1/sessions/{root.id}/events",
                        headers=AS_ALICE,
                        json={"type": "stop_session"},
                    )
                    assert stopped.status_code == 202, stopped.text
                    assert tracking.status(root.id, runner_id) == "stopped"
                if history == "busy_host":
                    host = HostProcess.__new__(HostProcess)
                    host._session_stops = tracking
                    host._runners = {}
                    host._pending_runner_launches = {}
                    host._runner_stop_tasks = set()
                    host._maintenance_janitor = None
                    now[0] = 3601
                    assert tracking.status(root.id, runner_id) == "unknown"
                    assert tracking.has_confirmed_exit(root.id, runner_id)
                    busy_process = resources.enter_context(
                        runner_lifetime_process(
                            tmp_path / "unrelated-runner",
                            "e" * 32,
                            bootstrap=(
                                "import signal\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                            ),
                        )
                    )
                    tracking.started("f" * 32, "e" * 32)
                    host._spawn_superseded_stop(
                        "e" * 32,
                        _RunnerHandle(busy_process, tmp_path / "runner.log", session_id="f" * 32),
                        "f" * 32,
                        stop_evidence=True,
                    )
                    assert host._runner_stop_tasks
                    assert await host._session_stop_status(root.id, runner_id) == "stopped"
                retained = sessions.get_profile_host_binding(root.id)
                assert (retained.host_id, retained.runner_id) == (host_id, runner_id)
                if history == "missing_runner":
                    unbound = await client.patch(
                        f"/v1/sessions/{root.id}", headers=AS_ALICE, json={"runner_id": ""}
                    )
                    assert unbound.status_code == 200, unbound.text
                    binding = sessions.get_profile_host_binding(root.id)
                    assert (binding.host_id, binding.runner_id) == (host_id, None)
                if history in {"offline", "unregistered", "host_gone"}:
                    assert app.state.host_registry.deregister(host_id)
                    if history == "offline":
                        hosts.set_offline(host_id)
                    elif history == "host_gone":
                        assert hosts.delete_host(host_id) is not None
                        assert sessions.get_profile_host_binding(root.id).host_id is None

            if history in {"unbound_child", "unfiled_child", "inheriting_child", "filed_child"}:
                child = sessions.create_conversation(
                    agent_id=AGENT_ID,
                    parent_conversation_id=root.id,
                    project_id=project_id,
                    runner_id="d" * 32 if history == "unfiled_child" else None,
                )
                permissions.grant(ALICE, child.id, LEVEL_OWNER)
                if history != "filed_child":
                    unfiled = await client.patch(
                        f"/v1/sessions/{child.id}", headers=AS_ALICE, json={"project_id": ""}
                    )
                    assert unfiled.status_code == 200, unfiled.text
                children.append(child.id)
                if history == "unfiled_child":
                    grandchild = sessions.create_conversation(
                        agent_id=AGENT_ID, parent_conversation_id=child.id
                    )
                    children.append(grandchild.id)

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
            anchor_id = sibling.id if history != "all_missing" else root.id
            assert sessions.get_session_family_placements(anchor_id) == expected_placements
            family = sessions.get_session_family(anchor_id)
            assert {member.id for member in family} == (
                {sibling.id} if history != "all_missing" else set()
            )

            if history == "host_gone":
                from omnigent.factory.ticket_store import EventActor

                app.state.factory.tickets.create_ticket(
                    project_id, title="Ticket", description="", stage_id="open", actor=EventActor()
                )
                deleted_tickets = await client.post(
                    f"/v1/projects/{project_id}/tickets:delete-all", headers=AS_ALICE
                )
                assert deleted_tickets.status_code == 200, deleted_tickets.text
                assert deleted_tickets.json()["remaining"] == 0
                assert (
                    app.state.factory.project(project_id, refresh_gate=False).config["factory"][
                        "enabled"
                    ]
                    is False
                )

            cleanup_url = f"/v1/projects/{project_id}/sessions:cleanup"

            def relaunch_before_detach(_connection, _cursor, _statement, *_args):
                nonlocal raced
                if (
                    history == "relaunch"
                    and not raced
                    and (current_query_name() or "").endswith("move_session_family")
                ):
                    raced = True
                    with sessions._engine.begin() as transaction:
                        transaction.execute(
                            sa.update(SqlConversationMetadata)
                            .where(SqlConversationMetadata.id == root.id)
                            .values(runner_id="c" * 32)
                        )
                    tracking.started(root.id, "c" * 32)

            sa.event.listen(sessions._engine, "before_cursor_execute", relaunch_before_detach)
            try:
                with recorded_statements(
                    engines=[sessions._engine, sessions._conv_engine]
                ) as statements:
                    response = await client.post(cleanup_url, headers=AS_ALICE)
            finally:
                sa.event.remove(sessions._engine, "before_cursor_execute", relaunch_before_detach)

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

            if history == "remote_host":
                assert response.status_code == 400, response.text
                error = response.json()["error"]
                assert error["slice_key"] == host_id and error["replay_safe"] is True
                assert not any(map(is_write_statement, statements))
                assert sessions.get_session_family_placements(anchor_id) == expected_placements
                assert not probes
                slice_key = {"X-Databricks-Omnigent-Slice-Key": host_id}
                async with _client(owner_replica) as owner:
                    response = await owner.post(cleanup_url, headers={**AS_ALICE, **slice_key})

            refusals = {
                "stop_unavailable": ("partly_completed", True),
                "offline": ("partly_completed", True),
                "unregistered": ("missing_history_stop_unavailable", False),
                "upgrade_required": ("host_upgrade_required", True),
                "timeout": ("partly_completed", True),
                "teardown_in_progress": ("partly_completed", True),
                "unknown": ("partly_completed", True),
                "host_gone": ("missing_history_stop_unavailable", False),
                "missing_runner": ("missing_history_stop_unavailable", False),
                "inheriting_child": ("partly_completed", True),
                "relaunch": ("partly_completed", True),
            }
            if history in refusals:
                assert response.status_code == 409, response.text
                error = response.json()["error"]
                assert (error["cleanup_code"], error["retryable"]) == refusals[history]
                assert sessions.get_session_family_placements(anchor_id) == expected_placements
                if history != "relaunch":
                    assert not any(map(is_write_statement, statements))
                    assert not sessions.get_conversation(sibling.id).archived
                if history in {"unregistered", "host_gone", "missing_runner"}:
                    assert error["session_id"] == root.id
                    assert error["message"] == (
                        f"Session '{root.id}' has missing history and its host can't confirm "
                        "that its runner exited; its owner can PATCH this session with "
                        'archived=true and project_id="" to unfile it, then retry project cleanup.'
                    )
                if history == "unknown":
                    assert error["session_id"] == root.id and root.id in error["message"]
                    assert "Retry project cleanup" in error["message"]
                    assert "administrator" not in error["message"]
                if history in {"unknown", "host_gone"}:
                    repair_url = f"/v1/sessions/{root.id}"
                    repair: dict[str, Any] = {"archived": True, "project_id": ""}
                    if history == "unknown":
                        repair["labels"] = {"omni_project": ""}
                    permissions.grant(BOB, root.id, LEVEL_EDIT)
                    refused = await client.patch(repair_url, headers=AS_BOB, json=repair)
                    assert refused.status_code == 404, refused.text
                    enabled_users.clear()
                    refused = await client.patch(repair_url, headers=AS_ALICE, json=repair)
                    assert refused.status_code == 404, refused.text
                    enabled_users.add(ALICE)
                    if history == "unknown":
                        _set_opt_in(db_uri, project_id, enabled=False)
                        refused = await client.patch(repair_url, headers=AS_ALICE, json=repair)
                        assert refused.status_code == 404, refused.text
                        _set_opt_in(db_uri, project_id, enabled=True)
                    refused = await client.patch(
                        repair_url, headers=AS_ALICE, json={**repair, "title": "Example"}
                    )
                    assert refused.status_code == 404, refused.text
                    refused = await client.patch(
                        repair_url,
                        headers=AS_ALICE,
                        json={**repair, "labels": {"omni_project": "", "other": ""}},
                    )
                    assert refused.status_code == 404, refused.text
                    assert sessions.get_session_family_placements(root.id) == expected_placements
                    if history == "unknown":
                        app.state.permission_store.set_admin(ALICE, True)
                    archived = await client.patch(
                        f"/v1/sessions/{sibling.id}", headers=AS_ALICE, json={"archived": True}
                    )
                    assert archived.status_code == 200, archived.text
                    added = None
                    joining = False

                    def join_before_repair_lock(_connection, _cursor, _statement, *_args):
                        nonlocal added, joining
                        if not joining and (current_query_name() or "").endswith(
                            "move_session_family"
                        ):
                            joining = True
                            added = sessions.create_conversation(
                                agent_id=AGENT_ID, project_id=project_id
                            )
                            sessions.update_conversation(sibling.id, archived=False)
                            sessions.add_new_sibling(
                                sibling.id, added.id, user_id=ALICE, move_existing=True
                            )
                            sessions.update_conversation(sibling.id, archived=True)
                            sessions.update_conversation(added.id, archived=True)

                    if history == "unknown":
                        sa.event.listen(
                            sessions._engine, "before_cursor_execute", join_before_repair_lock
                        )
                        try:
                            refused = await client.patch(repair_url, headers=AS_ALICE, json=repair)
                            assert refused.status_code == 409, refused.text
                            assert added is not None
                            expected_placements[added.id] = project_id
                            assert (
                                sessions.get_session_family_placements(root.id)
                                == expected_placements
                            )
                        finally:
                            sa.event.remove(
                                sessions._engine, "before_cursor_execute", join_before_repair_lock
                            )
                        permissions.grant(ALICE, added.id, LEVEL_OWNER)
                    with _statements(db_uri) as repair_statements:
                        repaired = await client.patch(repair_url, headers=AS_ALICE, json=repair)
                    assert repaired.status_code == 200, repaired.text
                    snapshot = repaired.json()
                    assert snapshot["id"] == root.id and snapshot["archived"] is True
                    assert snapshot["project_id"] is None and snapshot["status"] == "idle"
                    assert snapshot["items"] == [] and snapshot["agent_id"] == ""
                    assert snapshot["created_at"] == 0
                    assert (
                        sum(
                            (name or "").endswith("list_permissions_for_sessions")
                            and statement.lstrip().startswith("SELECT")
                            for name, statement in repair_statements
                        )
                        == 1
                    )
                    assert sessions.get_conversation(root.id) is None
                    assert (
                        sum(
                            (name or "").endswith("move_session_family")
                            and statement.startswith(
                                "UPDATE omnigent_conversation_metadata SET project_id="
                            )
                            for name, statement in repair_statements
                        )
                        == 1
                    )
                    assert not any(
                        statement.startswith("INSERT INTO conversations")
                        for _, statement in repair_statements
                    )
                    assert sessions.get_session_family_placements(root.id) == dict.fromkeys(
                        expected_placements
                    )
                    completed = await client.post(cleanup_url, headers=AS_ALICE)
                    assert completed.status_code == 200 and completed.json()["remaining"] is False
                    return
                if history == "inheriting_child":
                    tracking.completed(root.id, runner_id)
                    assert tracking.status(root.id, runner_id) == "stopped"
                elif history == "relaunch":
                    assert (
                        raced and sessions.get_profile_host_binding(root.id).runner_id == "c" * 32
                    )
                    pending = await client.post(cleanup_url, headers=AS_ALICE)
                    assert (
                        pending.status_code == 409 and pending.json()["error"]["retryable"] is True
                    )
                    assert sessions.get_session_family_placements(anchor_id) == expected_placements
                    tracking.completed(root.id, "c" * 32)
                else:
                    return
                response = await client.post(cleanup_url, headers=AS_ALICE)

            assert response.status_code == 200 and response.json()["remaining"] is False, (
                response.text
            )
            for child_id in children:
                child = sessions.get_conversation(child_id)
                assert child is not None and child.archived is (history == "filed_child")
                assert child.project_id is None
            if retained_binding:
                status_queries = [
                    frame for frame in probes if frame["kind"] == "host.session_stop_status"
                ]
                assert status_queries and all(
                    frame["session_id"] == root.id and frame["runner_id"] in {runner_id, "c" * 32}
                    for frame in status_queries
                )
                if history == "relaunch":
                    assert status_queries[-1]["runner_id"] == "c" * 32

            assert sessions.get_session_family_placements(anchor_id) == {
                root.id: None,
                sibling.id: None,
            }
            if history != "all_missing":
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
        if peer is not None:
            peer.cancel()
            await asyncio.gather(peer, return_exceptions=True)
        if (
            busy_process is not None
            and busy_process.stdin is not None
            and not busy_process.stdin.closed
        ):
            busy_process.stdin.close()
        if host is not None:
            await asyncio.wait_for(host._drain_runner_stop_tasks(), timeout=10)
        resources.close()
        app.state.factory.close()
        if owner_replica is not None:
            owner_replica.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("file_during_delete", [False, True], ids=["filed", "filing-race"])
async def test_legacy_project_delete_refuses_remaining_members_without_changes(
    runtime_init: None, db_uri: str, tmp_path: Path, file_during_delete: bool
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
            if file_during_delete:
                for session_id in before:
                    assert sessions.set_conversation_project(session_id, None)
            filed_during_delete = False

            def file_before_delete(_connection: sa.Connection) -> None:
                nonlocal filed_during_delete
                if (
                    not file_during_delete
                    or filed_during_delete
                    or (
                        current_query_name()
                        != "omnigent.factory.files.mark_project_files_deleting"
                    )
                ):
                    return
                filed_during_delete = True
                assert any(
                    name == "omnigent.conversation_store.count_project_cleanup_members"
                    for name, _sql in statements
                )
                assert sessions.count_project_members(project_id) == 0
                for session_id in before:
                    assert sessions.set_conversation_project(session_id, project_id)

            engine = get_or_create_engine(db_uri)
            sa.event.listen(engine, "begin", file_before_delete)
            try:
                with _statements(db_uri) as statements:
                    response = await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE)
            finally:
                sa.event.remove(engine, "begin", file_before_delete)
            assert filed_during_delete is file_during_delete
            assert response.status_code == 409, response.text
            error = response.json()["error"]
            assert error["cleanup_code"] == "members_remaining"
            assert error["remaining_members"] == 2
            assert error["remaining_members_truncated"] is False
            assert error["cleanup_batch_size"] == 100
            assert error["tickets_remaining"] is False
            assert "upgrade" in error["message"].lower() and "cleanup" in error["message"]
            write_queries = {name for name, sql in statements if is_write_statement(sql)}
            assert write_queries == (
                {"omnigent.conversation_store.move_session"} if file_during_delete else set()
            ), statements
            member_probes = [
                sql
                for name, sql in statements
                if name == "omnigent.factory.files.mark_project_files_deleting"
                and "FROM omnigent_conversation_metadata" in sql
            ]
            assert len(member_probes) == 2 * int(file_during_delete)
            assert all("LIMIT" in sql for sql in member_probes)
            assert {sid: sessions.get_conversation(sid) for sid in before} == before
            assert hosts.get_host(host_id) == host_before
            assert SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE) is not None
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("remote_descendant", "legacy_host"),
    [(False, False), (True, False), (True, True)],
    ids=["sibling", "descendant", "descendant_old_host"],
)
async def test_project_cleanup_routes_each_family_member_to_its_host(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    remote_descendant: bool,
    legacy_host: bool,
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
        hello=SimpleNamespace(version="test", name="local", capabilities=["session_stop_status"]),
        host_id=host_a,
        pending_session_stop_status={},
        pending_stops={},
        pending_runner_status={},
    )
    remote_tunnel = SimpleNamespace(**{**vars(tunnel), "host_id": host_b})
    if legacy_host:
        remote_tunnel.hello = SimpleNamespace(version="test", name="legacy", capabilities=[])
    stopped: set[str] = set()
    status_probes: list[tuple[str, str]] = []

    def send(connection: Any, text: str) -> None:
        frame = json.loads(text)
        if frame["kind"] == "host.session_stop_status":
            status_probes.append((frame["session_id"], frame["runner_id"]))
            connection.pending_session_stop_status[frame["request_id"]].set_result(
                {
                    "session_id": frame["session_id"],
                    "runner_id": frame["runner_id"],
                    "status": "stopped" if frame["runner_id"] in stopped else "unknown",
                }
            )
        elif frame["kind"] == "host.runner_status":
            connection.pending_runner_status[frame["request_id"]].set_result({"status": "unknown"})
        else:
            stopped.add(frame["runner_id"])
            connection.pending_stops[frame["request_id"]].set_result(
                {"status": "stopped", "exit_confirmed": True}
            )

    monkeypatch.setattr(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)
    for replica in (first, second):
        monkeypatch.setattr(replica.state.host_registry, "send_text", send)
    monkeypatch.setattr(
        first.state.host_registry, "get", lambda host: tunnel if host == host_a else None
    )
    monkeypatch.setattr(
        second.state.host_registry, "get", lambda host: remote_tunnel if host == host_b else None
    )
    monkeypatch.setattr(_host_launch, "_host_sharded", True)

    def loaded(session_id: str):
        session = stores.get_conversation(session_id)
        assert session is not None
        return session

    try:
        async with _client(first) as a, _client(second) as b:
            root, project_id = await _seed(db_uri, a, opted_in=True, level=None)
            remote_member = stores.create_conversation(
                agent_id=AGENT_ID,
                project_id=None if remote_descendant else project_id,
                parent_conversation_id=root if remote_descendant else None,
                kind="sub_agent" if remote_descendant else "default",
            )
            permissions.grant(ALICE if remote_descendant else BOB, remote_member.id, LEVEL_OWNER)
            if not remote_descendant:
                stores.add_new_sibling(root, remote_member.id, user_id=ALICE, move_existing=True)
            completed = stores.create_conversation(agent_id=AGENT_ID, project_id=project_id)
            stores.add_new_sibling(root, completed.id, user_id=ALICE, move_existing=True)
            stores.update_conversation(completed.id, archived=True)
            stores.set_host_id(root, host_a, workspace="/tmp/demo-a")
            stores.set_runner_id(root, runner_a)
            stores.set_host_id(remote_member.id, host_b, workspace="/tmp/demo-b")
            stores.set_runner_id(remote_member.id, runner_b)
            common._session_status_cache[root] = "running"
            common._session_status_cache[remote_member.id] = "running"
            url = f"/v1/projects/{project_id}/sessions:cleanup"
            response = await a.post(url, headers=AS_ALICE)
            if remote_descendant:
                assert response.status_code == 409, response.text
                error = response.json()["error"]
                assert error["cleanup_code"] == "descendant_stop_required"
                assert error["session_id"] == remote_member.id
                assert error["host_id"] == host_b and error["retryable"] is True
                assert f"/v1/sessions/{remote_member.id}/events" in error["message"]
                assert loaded(root).project_id == project_id
                misrouted = await a.post(
                    f"/v1/sessions/{remote_member.id}/events",
                    headers=AS_ALICE,
                    json={"type": "stop_session"},
                )
                assert misrouted.status_code == 400, misrouted.text
                assert misrouted.json()["error"]["slice_key"] == host_b
                stopped_remote = await b.post(
                    f"/v1/sessions/{remote_member.id}/events",
                    headers={**AS_ALICE, "X-Databricks-Omnigent-Slice-Key": host_b},
                    json={"type": "stop_session"},
                )
                assert stopped_remote.status_code == 202, stopped_remote.text
                assert stopped_remote.json() == {"queued": False}
                assert runner_b in stopped
                if legacy_host:
                    from omnigent.server.project_session_cleanup import _STOP_RECEIPT_LABEL

                    assert _STOP_RECEIPT_LABEL not in loaded(remote_member.id).labels
                    retry = await a.post(url, headers=AS_ALICE)
                    assert retry.status_code == 409, retry.text
                    assert retry.json()["error"]["cleanup_code"] == "descendant_stop_required"
                    assert loaded(root).project_id == project_id
                    return
                response = await a.post(url, headers=AS_ALICE)
                assert response.status_code == 200 and response.json()["remaining"] is False, (
                    response.text
                )
                assert loaded(root).archived and loaded(root).project_id is None
                assert loaded(remote_member.id).project_id is None
                assert stopped == {runner_a, runner_b}
                return
            assert response.status_code == 200 and response.json()["remaining"] is True
            from omnigent.server.project_session_cleanup import (
                _COMPLETION_CERTIFICATE_LABEL,
                _STOP_RECEIPT_LABEL,
            )

            # A legacy archive can finish without persisting its host's receipt.
            stores.delete_label(root, _STOP_RECEIPT_LABEL)
            stores.delete_label(root, _COMPLETION_CERTIFICATE_LABEL)
            status_probes.clear()
            assert loaded(root).archived and loaded(root).runner_id == runner_a
            with recorded_statements(db_uri, own_work_only=True) as routing_statements:
                response = await a.post(url, headers=AS_ALICE)
            assert response.status_code == 400, response.text
            assert response.json()["error"]["slice_key"] == host_b
            assert response.json()["error"]["replay_safe"] is True
            assert (root, runner_a) in status_probes
            assert not any(map(is_write_statement, routing_statements)), routing_statements
            assert _STOP_RECEIPT_LABEL not in loaded(root).labels
            response = await b.post(
                url, headers={**AS_ALICE, "X-Databricks-Omnigent-Slice-Key": host_b}
            )
            assert response.status_code == 200 and response.json()["remaining"] is True
            response = await a.post(url, headers=AS_ALICE)
            assert response.status_code == 200 and response.json()["remaining"] is False, (
                response.text
            )
            response = await a.delete(f"/v1/projects/{project_id}", headers=AS_ALICE)
            assert response.status_code == 200, response.text
            assert all(loaded(sid).archived for sid in (root, remote_member.id, completed.id))
            assert all(
                loaded(sid).project_id is None for sid in (root, remote_member.id, completed.id)
            )
            assert stopped == {runner_a, runner_b}
    finally:
        if "root" in locals():
            common._session_status_cache.pop(root, None)
        if "remote_member" in locals():
            common._session_status_cache.pop(remote_member.id, None)
        first.state.factory.close()
        second.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_target", ["caller", "teardown"])
async def test_cancelled_cleanup_joins_archive_write_and_host_stop(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cancel_target: str,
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
        hello=SimpleNamespace(version="test", name="local", capabilities=["session_stop_status"]),
        host_id=host_id,
        pending_session_stop_status={},
        pending_stops={},
        pending_runner_status={},
    )
    monkeypatch.setattr(
        app.state.host_registry, "get", lambda host: connection if host == host_id else None
    )
    monkeypatch.setattr(_host_launch, "_host_sharded", True)
    monkeypatch.setattr(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)
    sent = asyncio.Event()
    exit_confirmed = False
    frames: list[dict[str, Any]] = []

    def send_text(conn: Any, text: str) -> None:
        frame = json.loads(text)
        if frame["kind"] == "host.session_stop_status":
            conn.pending_session_stop_status[frame["request_id"]].set_result(
                {
                    "session_id": frame["session_id"],
                    "runner_id": frame["runner_id"],
                    "status": "stopped" if exit_confirmed else "unknown",
                }
            )
        elif frame["kind"] == "host.runner_status":
            conn.pending_runner_status[frame["request_id"]].set_result({"status": "unknown"})
        else:
            frames.append(frame)
            sent.set()

    monkeypatch.setattr(app.state.host_registry, "send_text", send_text)
    entered, release = threading.Event(), threading.Event()
    engine = get_or_create_engine(db_uri)
    held = False

    def block_archive(
        conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        nonlocal held
        from omnigent.server.routes._sessions import orchestration

        archive_write = statement.lower().lstrip().startswith("update conversations set")
        teardown_read = (current_query_name() or "").endswith(
            "select_conversation_by_id"
        ) and session_id in orchestration._pending_archive_stops
        if not held and (archive_write if cancel_target == "caller" else teardown_read):
            held = True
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
            if cancel_target == "teardown":
                undone = await client.patch(
                    f"/v1/sessions/{session_id}", json={"archived": False}, headers=AS_ALICE
                )
                assert undone.status_code == 200, undone.text
                release.set()
                paused = await asyncio.wait_for(cleanup, 10)
                assert paused.status_code == 409, paused.text
                assert paused.json()["error"]["cleanup_code"] == "partly_completed"
                assert paused.json()["error"]["retryable"] is True
                assert paused.json()["error"]["remaining_members"] == 1
                current = stores.get_conversation(session_id)
                assert not current.archived and current.project_id == project_id
                assert not frames
                return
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
            exit_confirmed = True
            connection.pending_stops[frame["request_id"]].set_result(
                {"status": "stopped", "exit_confirmed": True}
            )
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(cleanup, 10)
            result = stores.get_conversation(session_id)
            assert result.archived and result.project_id == project_id
            retried = await client.post(
                f"/v1/projects/{project_id}/sessions:cleanup", headers=AS_ALICE
            )
            assert retried.status_code == 200 and retried.json()["remaining"] is False
            assert stores.get_conversation(session_id).project_id is None
    finally:
        release.set()
        sa.event.remove(engine, "after_cursor_execute", block_archive)
        app.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("move_tunnel", "pause_before_archive"), [(False, False), (True, False), (False, True)]
)
async def test_cleanup_waits_for_peer_stop_and_retries_archived_member(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    move_tunnel: bool,
    pause_before_archive: bool,
) -> None:
    import json

    from starlette.requests import Request

    from omnigent.host.frames import HostHelloFrame
    from omnigent.server.project_cleanup_walks import (
        CleanupBudget,
        CleanupPending,
        CleanupTeardownAllowance,
        cleanup_walk_scope,
    )
    from omnigent.server.project_session_cleanup import archive_project_member
    from omnigent.server.routes import _host_launch
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.server.scheduled import session_triggers
    from omnigent.stores.conversation_store import pinned_label_key
    from omnigent.stores.host_store import HostStore
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
    from tests.server.scheduled.test_session_triggers import _Stores

    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    first, _ = _app(db_uri, tmp_path, LiveFlags())
    second, _ = _app(db_uri, tmp_path, LiveFlags())
    stores = SqlAlchemyConversationStore(db_uri)
    trigger_stores = _Stores(db_uri)
    session_triggers.configure(trigger_stores.tasks, stores, trigger_stores.permissions)

    async def drain_archive_deliveries() -> None:
        # flush shuts down the worker; restart delivery before the next request.
        await asyncio.to_thread(session_triggers.flush)
        session_triggers.configure(trigger_stores.tasks, stores, trigger_stores.permissions)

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
    confirmed_runners: set[str] = set()
    connections = {}
    peers = []

    class Socket:
        async def send_text(self, data: str) -> None:
            raise AssertionError("Use the host transport queue")

    def connect(replica, host):
        connection = replica.state.host_registry.register(
            host,
            Socket(),
            HostHelloFrame(
                version="test",
                frame_protocol_version=1,
                name="example",
                capabilities=["session_stop_status"],
            ),
            ALICE,
        )
        connections[host] = connection

        async def peer():
            while (outbound := await connection.outbound_queue.get()) is not None:
                frame = json.loads(outbound.data)
                if frame["kind"] == "host.session_stop_status":
                    connection.pending_session_stop_status[frame["request_id"]].set_result(
                        {
                            **frame,
                            "status": "stopped"
                            if frame["runner_id"] in confirmed_runners
                            else "unknown",
                        }
                    )
                elif frame["kind"] == "host.runner_status":
                    connection.pending_runner_status[frame["request_id"]].set_result(
                        {"status": "unknown"}
                    )
                else:
                    assert frame["kind"] == "host.stop_runner"
                    sent.append((host, frame))
                    if replies[host].get("status") == "stopped":
                        confirmed_runners.add(frame["runner_id"])
                    connection.pending_stops[frame["request_id"]].set_result(
                        {
                            **replies[host],
                            "exit_confirmed": replies[host].get("status") == "stopped",
                        }
                    )

        peers.append(asyncio.create_task(peer()))

    connect(first, host_a)
    connect(second, host_b)
    try:
        async with _client(first) as client:
            root, project_id = await _seed(db_uri, client, opted_in=True, level=None)
            archive_trigger = trigger_stores.task(events=["session.archived"], session_ids=[root])
            stores.set_labels(root, {pinned_label_key(ALICE): "true"})
            sibling = stores.create_conversation(agent_id=AGENT_ID, project_id=project_id)
            stores.add_new_sibling(root, sibling.id, user_id=ALICE, move_existing=True)
            for session_id, host_id, runner_id in (
                (root, host_a, runner_a),
                (sibling.id, host_b, runner_b),
            ):
                stores.set_host_id(session_id, host_id, workspace="/tmp/demo")
                stores.set_runner_id(session_id, runner_id)
            url = f"/v1/projects/{project_id}/sessions:cleanup"
            before_pause = stores.get_conversation(root).labels
            if pause_before_archive:
                request = Request({"type": "http", "app": first, "headers": []})
                project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
                with cleanup_walk_scope(
                    budget=CleanupBudget(
                        teardown_allowance=CleanupTeardownAllowance(statements_left=339)
                    )
                ):
                    with pytest.raises(CleanupPending):
                        await archive_project_member(
                            request,
                            ALICE,
                            project,
                            stores.get_conversation(root),
                            stores,
                            wait_for_stop=True,
                        )
                assert not stores.get_conversation(root).archived
                assert stores.get_conversation(root).project_id == project_id
                await drain_archive_deliveries()
                assert trigger_stores.events(archive_trigger) == []
                assert stores.get_conversation(root).labels == before_pause
                assert not sent
            failed = await client.post(url, headers=AS_ALICE)
            assert failed.status_code == 409, failed.text
            assert stores.get_conversation(root).archived
            assert stores.get_conversation(root).project_id == project_id
            assert pinned_label_key(ALICE) not in stores.get_conversation(root).labels
            await drain_archive_deliveries()
            assert trigger_stores.events(archive_trigger) == [
                {"type": "session.archived", "session_id": root}
            ]
            runs, _ = trigger_stores.tasks.list_runs(archive_trigger.id)
            assert len(runs) == 1
            async with _client(second) as peer:
                progress = await peer.post(url, headers=AS_ALICE)
                assert progress.status_code == 200 and progress.json()["remaining"] is True
                assert stores.get_conversation(sibling.id).archived
                assert stores.get_conversation(sibling.id).project_id == project_id
                replies[host_a] = {"status": "failed", "error": f"unknown runner: {runner_a}"}
                if move_tunnel:
                    first.state.host_registry.deregister(host_a, conn=connections[host_a])
                    connect(second, host_a)
                    redirect = await client.post(url, headers=AS_ALICE)
                    assert redirect.status_code == 400, redirect.text
                    assert redirect.json()["error"]["slice_key"] == host_a
                owner = peer if move_tunnel else client
                failed = await owner.post(url, headers=AS_ALICE)
                assert failed.status_code == 409, failed.text
                assert stores.get_conversation(root).project_id == project_id
                await drain_archive_deliveries()
                runs, _ = trigger_stores.tasks.list_runs(archive_trigger.id)
                assert len(runs) == 1
                replies[host_a] = {"status": "stopped"}
                completed = await owner.post(url, headers=AS_ALICE)
                assert completed.status_code == 200 and completed.json()["remaining"] is False
            assert stores.get_conversation(root).project_id is None
            assert stores.get_conversation(sibling.id).project_id is None
            await drain_archive_deliveries()
            assert trigger_stores.events(archive_trigger) == [
                {"type": "session.archived", "session_id": root}
            ]
            runs, _ = trigger_stores.tasks.list_runs(archive_trigger.id)
            assert len(runs) == 1
            assert [host for host, _ in sent] == [host_a, host_b, host_a, host_a]
    finally:
        for peer in peers:
            peer.cancel()
        await asyncio.gather(*peers, return_exceptions=True)
        session_triggers.configure(None)
        first.state.factory.close()
        second.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("archive_mode", "child_has_host"),
    [("cleanup", False), ("ordinary", False), ("host_dead", False), ("cleanup", True)],
    ids=["cleanup", "ordinary", "host_dead", "explicit_child_host"],
)
async def test_cleanup_shared_runner_uses_owner_stop_receipt(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    archive_mode: str,
    child_has_host: bool,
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
        hello=SimpleNamespace(version="test", name="local", capabilities=["session_stop_status"]),
        host_id=host_id,
        pending_session_stop_status={},
        pending_stops={},
        pending_runner_status={},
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
        if frame["kind"] == "host.session_stop_status":
            # Without lifetime evidence, only the owner has a witnessed exit.
            exit_status = "unknown"
            if frame["session_id"] == root:
                exit_status = (
                    "stopped"
                    if status[0] != "alive"
                    and (stops or (archive_mode == "host_dead" and status[0] == "dead"))
                    else "running"
                )
            conn.pending_session_stop_status[frame["request_id"]].set_result(
                {
                    "session_id": frame["session_id"],
                    "runner_id": frame["runner_id"],
                    "status": exit_status,
                }
            )
        elif frame["kind"] == "host.runner_status":
            conn.pending_runner_status[frame["request_id"]].set_result({"status": status[0]})
        else:
            stops.append(frame["runner_id"])
            conn.pending_stops[frame["request_id"]].set_result(
                {**stop_result[0], "exit_confirmed": stop_result[0].get("status") == "stopped"}
            )

    for replica in (app, other):
        monkeypatch.setattr(replica.state.host_registry, "send_text", send)
    from omnigent.runtime import get_runner_client, set_runner_client

    previous_client = get_runner_client()
    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        base_url="https://runner.example.com",
    )
    set_runner_client(runner_client)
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
            assert child is not None
            if child_has_host:
                stores.set_host_id(child.id, host_id, workspace="/tmp/demo")
                child = stores.get_conversation(child.id)
                assert child is not None
            assert _STOP_RECEIPT_LABEL not in child.labels
            assert child.kind == "sub_agent"
            assert child.host_id == (host_id if child_has_host else None)
            assert child.runner_id == runner_id and child.parent_conversation_id == root
            assert child.family_id != root
            from omnigent.stores.conversation_store import (
                SIDE_CHAT_LABEL_KEY,
                SIDE_CHAT_SOURCE_LABEL_KEY,
            )

            side_chat = stores.create_conversation(
                agent_id=AGENT_ID,
                project_id=project_id,
                runner_id=runner_id,
                labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: root},
            )
            from starlette.requests import Request

            project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
            request = Request({"type": "http", "headers": [], "app": app})
            with pytest.raises(OmnigentError):
                await archive_project_member(
                    request, ALICE, project, child, stores, wait_for_stop=True
                )
            assert stores.get_conversation(child.id).project_id == project_id
            parent = stores.get_conversation(root)
            assert parent is not None and parent.project_id == project_id
            assert stops == []
            status[0] = "unknown"
            with pytest.raises(OmnigentError):
                await archive_project_member(
                    request, ALICE, project, child, stores, wait_for_stop=True
                )
            assert stops == []
            parent = stores.get_conversation(root)
            assert parent is not None and parent.project_id == project_id
            before_exit = stores.get_conversation(child.id)
            assert before_exit is not None and before_exit.project_id == project_id
            if archive_mode == "host_dead":
                status[0] = "dead"
                stop_result[0] = {"status": "failed", "error": f"unknown runner: {runner_id}"}
            if archive_mode == "ordinary":
                from omnigent.server.routes._sessions import orchestration

                archived = await client.patch(
                    f"/v1/sessions/{root}", headers=AS_ALICE, json={"archived": True}
                )
                assert archived.status_code == 200, archived.text
                await asyncio.gather(*list(orchestration._detached_stop_tasks))
                assert _STOP_RECEIPT_LABEL in stores.get_conversation(root).labels
            await archive_project_member(
                request,
                ALICE,
                project,
                stores.get_conversation(root),
                stores,
                wait_for_stop=True,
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
                assert response.status_code == 409, response.text
                assert stores.get_conversation(child.id).project_id == project_id
                status[0] = "dead"
                response = await peer.post(
                    f"/v1/projects/{project_id}/sessions:cleanup", headers=AS_ALICE
                )
                assert response.status_code == 200 and response.json()["remaining"] is False
            assert stores.get_conversation(child.id).project_id is None
            parent = stores.get_conversation(root)
            assert parent is not None and parent.project_id is None
            kept_side_chat = stores.get_conversation(side_chat.id)
            assert kept_side_chat is not None and kept_side_chat.archived
            assert kept_side_chat.project_id is None
            assert stops == [runner_id]
            deleted = await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE)
            assert deleted.status_code == 200, deleted.text
    finally:
        set_runner_client(previous_client)
        await runner_client.aclose()
        app.state.factory.close()
        other.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("old_status", ["stopped", "unknown"])
async def test_cleanup_stop_receipt_binds_owning_ancestor_and_runner(
    runtime_init: None, db_uri: str, tmp_path: Path, old_status: str
) -> None:
    import json
    from types import SimpleNamespace

    from omnigent.host.frames import HostHelloFrame
    from omnigent.server.project_cleanup_walks import CleanupAncestry, cleanup_walk_scope
    from omnigent.server.project_session_cleanup import (
        _STOP_RECEIPT_LABEL,
        _stop_receipt_value,
        cleanup_descendant_stop_confirmed,
        query_session_stop_status,
        runner_stop_receipt_host,
    )

    stores = SqlAlchemyConversationStore(db_uri)
    parent = _seed_session(db_uri, ALICE)
    host_id, runner_id = "a" * 32, "b" * 32
    stores.set_host_id(parent, host_id, workspace="/tmp/demo")
    stores.set_runner_id(parent, runner_id)
    child = stores.create_conversation(
        agent_id=AGENT_ID, parent_conversation_id=parent, kind="sub_agent"
    )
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
    retained_child = stores.get_conversation(child.id)
    assert retained_child is not None
    with cleanup_walk_scope():
        assert await cleanup_descendant_stop_confirmed(
            retained_child, stores, None, CleanupAncestry(stores, {child.id: retained_child})
        )
    with get_or_create_engine(db_uri).begin() as db:
        db.execute(
            sa.update(SqlConversationMetadata)
            .where(SqlConversationMetadata.id == child.id)
            .values(runner_id="c" * 32)
        )
    assert runner_stop_receipt_host(stores.get_conversation(child.id), stores) is None

    from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY

    stores.replace_runner_id(parent, runner_id)
    side_chat = stores.create_conversation(
        agent_id=AGENT_ID,
        runner_id=runner_id,
        labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: parent},
    )
    assert runner_stop_receipt_host(side_chat, stores) == host_id
    stores.replace_runner_id(parent, "c" * 32)
    assert runner_stop_receipt_host(side_chat, stores) is None
    stores.replace_runner_id(parent, runner_id)
    stores.set_host_id(parent, "d" * 32, workspace="/tmp/demo")
    assert runner_stop_receipt_host(side_chat, stores) is None

    stores.set_host_id(parent, host_id, workspace="/tmp/demo")
    stores.replace_runner_id(parent, "c" * 32)
    stores.replace_runner_id(child.id, runner_id)
    app, _ = _app(db_uri, tmp_path, "factory")
    probes = []
    connection = app.state.host_registry.register(
        host_id,
        SimpleNamespace(),
        HostHelloFrame(
            version="test",
            frame_protocol_version=1,
            name="example",
            capabilities=["session_stop_status"],
        ),
        ALICE,
    )

    async def answer_host():
        while (outbound := await connection.outbound_queue.get()) is not None:
            frame = json.loads(outbound.data)
            probes.append(frame)
            if frame["kind"] == "host.stop_runner":
                assert frame["runner_id"] == "c" * 32
                connection.pending_stops[frame["request_id"]].set_result(
                    {"status": "stopped", "exit_confirmed": True}
                )
            elif frame["kind"] == "host.runner_status":
                connection.pending_runner_status[frame["request_id"]].set_result(
                    {"status": "unknown" if frame["runner_id"] == runner_id else "dead"}
                )
            else:
                assert frame["kind"] == "host.session_stop_status"
                connection.pending_session_stop_status[frame["request_id"]].set_result(
                    {
                        **frame,
                        "status": old_status if frame["runner_id"] == runner_id else "stopped",
                    }
                )

    peer = asyncio.create_task(answer_host())
    try:
        async with _client(app) as client:
            unfiled_child = stores.get_conversation(child.id)
            assert unfiled_child is not None
            assert (
                await query_session_stop_status(unfiled_child, stores, app.state.host_registry)
                is None
            )
            assert not probes
            created = await client.post("/v1/projects", headers=AS_ALICE, json={"name": "Board"})
            project_id = created.json()["id"]
            _set_opt_in(db_uri, project_id, enabled=True)
            assert stores.set_conversation_project(parent, project_id)
            cleanup_url = f"/v1/projects/{project_id}/sessions:cleanup"
            response = await client.post(cleanup_url, headers=AS_ALICE)
            if old_status == "unknown":
                assert response.status_code == 409, response.text
                error = response.json()["error"]
                assert error["cleanup_code"] == "runner_exit_evidence_unavailable"
                assert error["session_id"] == child.id and error["retryable"] is False
                retained = stores.get_conversation(parent)
                assert retained is not None and retained.project_id == project_id
                SqlAlchemyPermissionStore(db_uri).grant(ALICE, child.id, LEVEL_OWNER)
                repaired = await client.patch(
                    f"/v1/sessions/{child.id}", headers=AS_ALICE, json={"runner_id": ""}
                )
                assert repaired.status_code == 200, repaired.text
                response = await client.post(cleanup_url, headers=AS_ALICE)
            assert response.status_code == 200 and response.json()["remaining"] is False, (
                response.text
            )
            detached_parent = stores.get_conversation(parent)
            detached_child = stores.get_conversation(child.id)
            assert detached_parent is not None and detached_parent.project_id is None
            assert detached_parent.archived
            assert detached_child is not None and detached_child.project_id is None
            assert any(
                frame.get("session_id") == parent and frame["runner_id"] == runner_id
                for frame in probes
            )
    finally:
        peer.cancel()
        await asyncio.gather(peer, return_exceptions=True)
        app.state.factory.close()


@pytest.mark.asyncio
async def test_cleanup_shared_runner_requires_own_stopped_status_without_receipt(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from types import SimpleNamespace

    from omnigent.server.project_session_cleanup import (
        _STOP_RECEIPT_LABEL,
        cleanup_descendant_stop_confirmed,
        query_session_stop_status,
    )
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
    connection = SimpleNamespace(
        host_id=host_id,
        hello=SimpleNamespace(capabilities=["session_stop_status"]),
        pending_session_stop_status={},
        pending_runner_status={},
    )
    monkeypatch.setattr(app.state.host_registry, "get", lambda host: connection)
    frames = []

    def send(conn: Any, text: str) -> None:
        frame = json.loads(text)
        frames.append(frame)
        if frame["kind"] == "host.runner_status":
            conn.pending_runner_status[frame["request_id"]].set_result({"status": "alive"})
        else:
            assert frame["kind"] == "host.session_stop_status"
            conn.pending_session_stop_status[frame["request_id"]].set_result(
                {**frame, "status": "stopped" if frame["session_id"] == parent else child_status}
            )

    monkeypatch.setattr(app.state.host_registry, "send_text", send)
    try:
        from omnigent.server.project_cleanup_walks import CleanupAncestry, cleanup_walk_scope

        for child_status in ("running", "unknown", "stopped"):
            frames.clear()
            with cleanup_walk_scope():
                confirmed = await cleanup_descendant_stop_confirmed(
                    child,
                    stores,
                    app.state.host_registry,
                    CleanupAncestry(stores, {child.id: child}),
                )
            assert confirmed is (child_status == "stopped")
            with cleanup_walk_scope():
                stopped = await _archive_stop(
                    child.id,
                    stores,
                    app.state.runner_router,
                    app.state.host_registry,
                    require_stop_ack=True,
                )
            assert stopped is (child_status == "stopped")
            with cleanup_walk_scope():
                assert (
                    await query_session_stop_status(
                        child, stores, app.state.host_registry, record_receipt=True
                    )
                    == child_status
                )
            assert [frame["session_id"] for frame in frames if "session_id" in frame] == [
                child.id,
                child.id,
                child.id,
            ]
            assert all(frame["runner_id"] == runner_id for frame in frames)
            assert _STOP_RECEIPT_LABEL not in stores.get_conversation(parent).labels
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("project_opted_in", "caller_id", "owner_enabled"),
    [
        (True, ALICE, False),
        (False, ALICE, True),
        (True, BOB, False),
        (True, BOB, True),
    ],
    ids=["factory", "plain", "sharer-owner-off", "sharer-owner-on"],
)
async def test_ordinary_archive_cleanup_receipt_requires_owner_flag(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    project_opted_in: bool,
    caller_id: str,
    owner_enabled: bool,
) -> None:
    import json
    from types import SimpleNamespace

    from omnigent.server.project_session_cleanup import _STOP_RECEIPT_LABEL
    from omnigent.server.routes._sessions.orchestration import _archive_stop

    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and (
                user_id == BOB or (user_id == ALICE and owner_enabled)
            )

    app, _ = _app(db_uri, tmp_path, LiveFlags())
    stores = SqlAlchemyConversationStore(db_uri)
    host_id, runner_id = "a" * 32, "b" * 32
    connection = SimpleNamespace(
        host_id=host_id,
        hello=SimpleNamespace(name="local", capabilities=["session_stop_status"]),
        pending_stops={},
        pending_session_stop_status={},
    )
    exit_status = "unknown"
    monkeypatch.setattr(app.state.host_registry, "get", lambda host: connection)

    def send(conn: Any, text: str) -> None:
        frame = json.loads(text)
        if frame["kind"] == "host.session_stop_status":
            conn.pending_session_stop_status[frame["request_id"]].set_result(
                {**frame, "status": exit_status}
            )
        else:
            assert "stop_evidence" not in frame
            conn.pending_stops[frame["request_id"]].set_result({"status": "stopped"})

    monkeypatch.setattr(app.state.host_registry, "send_text", send)
    try:
        async with _client(app) as client:
            parent, _ = await _seed(
                db_uri,
                client,
                opted_in=project_opted_in,
                level=LEVEL_EDIT if caller_id == BOB else None,
            )
            stores.set_host_id(parent, host_id, workspace="/tmp/demo")
            stores.set_runner_id(parent, runner_id)
            stores.update_conversation(parent, archived=True)
            if owner_enabled and project_opted_in:
                connection.hello.capabilities = []
                assert await _archive_stop(
                    parent,
                    stores,
                    app.state.runner_router,
                    app.state.host_registry,
                    cleanup_factory=app.state.factory,
                    cleanup_caller_id=caller_id,
                )
                assert _STOP_RECEIPT_LABEL not in stores.get_conversation(parent).labels
                connection.hello.capabilities = ["session_stop_status"]
                assert await _archive_stop(
                    parent,
                    stores,
                    app.state.runner_router,
                    app.state.host_registry,
                    cleanup_factory=app.state.factory,
                    cleanup_caller_id=caller_id,
                )
                assert _STOP_RECEIPT_LABEL not in stores.get_conversation(parent).labels
            exit_status = "stopped"
            with recorded_statements(db_uri, own_work_only=True) as statements:
                await _archive_stop(
                    parent,
                    stores,
                    app.state.runner_router,
                    app.state.host_registry,
                    cleanup_factory=app.state.factory,
                    cleanup_caller_id=caller_id,
                )
            if caller_id == ALICE and not owner_enabled:
                assert len(statements) == 11, statements
                assert not any("from projects" in sql.lower() for sql in statements)
            else:
                assert any("from projects" in sql.lower() for sql in statements)
            assert (_STOP_RECEIPT_LABEL in stores.get_conversation(parent).labels) is (
                owner_enabled and project_opted_in
            )
            assert any("INSERT INTO conversation_labels" in sql for sql in statements) is (
                owner_enabled and project_opted_in
            )
    finally:
        app.state.factory.close()
