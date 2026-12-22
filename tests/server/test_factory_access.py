"""Access through shared Factory projects: dark while gated off, never cached, bounded."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.db.db_models import SqlConversationMetadata
from omnigent.db.query_context import current_query_name
from omnigent.db.utils import get_or_create_engine
from omnigent.debug_logging import current_user_id
from omnigent.errors import OmnigentError
from omnigent.factory import runtime as runtime_module
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
)
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.permissions import check_session_access, project_session_access_scope
from omnigent.server.routes.projects import (
    _PROJECT_DELETE_PAGE_SIZE,
    _PROJECT_DELETE_PAGES_PER_REQUEST,
)
from omnigent.server.session_orchestration import require_owned_session
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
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
                for required in (LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE)
            ]
        # A sub-agent delegates to its parent, as on main; a project never confers MANAGE.
        assert allowed == [True, expected == LEVEL_EDIT, False] * 2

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
async def test_session_lists_ask_the_provider_in_bounded_batches(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.project_store.access import MAX_LEVELS_BATCH

    monkeypatch.setattr(runtime_module, "MAX_LEVELS_BATCH", 2)
    app, provider = _app(db_uri, tmp_path, "factory")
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
        assert asked == [2, 2, 1]
        # The owner's rows already hold more than a project confers, so nothing is asked.
        assert len(alice_rows) == 5 and provider.calls == []

        monkeypatch.setattr(runtime_module, "MAX_LEVELS_BATCH", MAX_LEVELS_BATCH)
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
        assert {row["permission_level"] for row in children} == {LEVEL_EDIT}
        assert {row["owner"] for row in children} == {ALICE}
        expected_batches = [MAX_LEVELS_BATCH] * (len(root_ids) // MAX_LEVELS_BATCH)
        if remainder := len(root_ids) % MAX_LEVELS_BATCH:
            expected_batches.append(remainder)
        assert sorted(count for count, _, _ in root_reads) == sorted(expected_batches * 3)
        assert all("session_permissions.user_id =" in sql for _, sql, _ in root_reads)
        assert all(
            len({ALICE, BOB, RESERVED_USER_PUBLIC}.intersection(values)) == 1
            for _, _, values in root_reads
        )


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
    ("project_owner", "cleanup_members", "cleanup_case"),
    [
        (True, False, "normal"),
        (False, True, "normal"),
        (True, True, "normal"),
        (True, True, "capped"),
        (True, True, "split-family"),
    ],
    ids=[
        "project-owner",
        "session-owner-project-manager",
        "factory-off-explicit-cleanup",
        "bounded-cleanup-retry",
        "split-family-repair",
    ],
)
async def test_archiving_and_unfiling_for_deletion_requires_project_ownership(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    project_owner: bool,
    cleanup_members: bool,
    cleanup_case: str,
) -> None:
    enabled_users = {ALICE, BOB}

    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return user_id in enabled_users if feature is Feature.FACTORY else False

    app, _ = _app(db_uri, tmp_path, LiveFlags())
    sessions = SqlAlchemyConversationStore(db_uri)
    projects = SqlAlchemyProjectStore(db_uri)
    try:
        async with _client(app) as client:
            session_id, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_MANAGE)
            headers = AS_ALICE if project_owner else AS_BOB
            if not project_owner:
                permissions = SqlAlchemyPermissionStore(db_uri)
                assert permissions.revoke(ALICE, session_id)
                permissions.grant(BOB, session_id, LEVEL_OWNER)
            sessions.set_labels(session_id, {"omni_project": "Board"})
            before = sessions.get_conversation(session_id)
            assert before is not None and before.runner_id is None and not before.archived
            shown = await client.get(f"/v1/sessions/{session_id}", headers=headers)
            assert shown.status_code == 200 and shown.json()["permission_level"] == LEVEL_OWNER
            ordinary_move = await client.patch(
                f"/v1/sessions/{session_id}", json={"project_id": ""}, headers=headers
            )
            assert ordinary_move.status_code == 403, ordinary_move.text
            assert "Sessions cannot move" in ordinary_move.text
            assert sessions.get_conversation(session_id) == before

            if project_owner:
                summaries = (await client.get("/v1/sessions/projects", headers=headers)).json()
                assert summaries[0]["factory_enabled"] is True
                assert summaries[0]["delete_cleans_up_members"] is True
                members = await client.get("/v1/sessions?project=Board", headers=headers)
                assert members.status_code == 200, members.text
                assert [row["id"] for row in members.json()["data"]] == [session_id]
            preview = await client.post(
                f"/v1/projects/{project_id}/tickets:delete-all?dry_run=true", headers=headers
            )
            assert preview.status_code == 200 and preview.json()["remaining"] == 0
            archived = await client.patch(
                f"/v1/sessions/{session_id}",
                json={"archived": True, "project_id": "", "labels": {"omni_project": ""}},
                headers=headers,
            )
            assert archived.status_code == 403, archived.text
            assert "Sessions cannot move" in archived.text
            assert sessions.get_conversation(session_id) == before
            if not project_owner:
                refused = await client.delete(
                    f"/v1/projects/{project_id}",
                    params={"cleanup_members": "true"},
                    headers=headers,
                )
                assert refused.status_code == 404, refused.text
                assert projects.get(project_id, user_id=ALICE) is not None
                return
            # Cross the member-page boundary, including a family, a child,
            # a side chat and an already archived member. Project ownership
            # authorizes cleanup even without individual session grants.
            member_ids = [session_id]
            if cleanup_case == "capped":
                additional_members = (
                    _PROJECT_DELETE_PAGE_SIZE * _PROJECT_DELETE_PAGES_PER_REQUEST + 1
                )
            elif cleanup_case == "split-family":
                additional_members = 1
            else:
                additional_members = 130
            for index in range(additional_members):
                member = sessions.create_conversation(
                    agent_id=AGENT_ID,
                    conversation_id=f"{index + 1:032x}" if cleanup_case == "capped" else None,
                    project_id=project_id,
                    parent_conversation_id=session_id if index == 1 else None,
                    side_chat_parent_id=session_id if index == 2 else None,
                    labels={"omni_project": "Board"},
                )
                member_ids.append(member.id)
                if index == 3:
                    sessions.update_conversation(member.id, archived=True)
            if cleanup_case == "capped":
                # The family's root falls outside the page containing its peer.
                assert session_id > max(member_ids[1:])
            sessions.add_new_sibling(session_id, member_ids[1], user_id=ALICE, move_existing=True)
            sessions.update_conversation(session_id, archived=True)
            if cleanup_case == "split-family":
                other = await client.post("/v1/projects", json={"name": "Other"}, headers=headers)
                assert other.status_code == 200, other.text
                other_id = other.json()["id"]
                # Simulate legacy metadata that split a family across projects.
                with get_or_create_engine(db_uri).begin() as connection:
                    connection.execute(
                        sa.update(SqlConversationMetadata)
                        .where(SqlConversationMetadata.id == member_ids[1])
                        .values(project_id=other_id)
                    )
                family_before = {sid: sessions.get_conversation(sid) for sid in member_ids}
                refused = await client.delete(
                    f"/v1/projects/{project_id}",
                    params={"cleanup_members": "true"},
                    headers=headers,
                )
                assert refused.status_code == 409, refused.text
                assert refused.json()["error"]["code"] == "conflict"
                assert "cleanup_code" not in refused.json()["error"]
                assert {sid: sessions.get_conversation(sid) for sid in member_ids} == family_before
                assert projects.get(project_id, user_id=ALICE) is not None
                disabled = await client.post(
                    f"/v1/projects/{project_id}/tickets:delete-all", headers=headers
                )
                assert disabled.status_code == 200, disabled.text
                assert disabled.json()["remaining"] == 0
                project = projects.get(project_id, user_id=ALICE)
                assert project is not None and project.config["factory"]["enabled"] is False
                SqlAlchemyPermissionStore(db_uri).grant(ALICE, member_ids[1], LEVEL_OWNER)
                repaired = await client.patch(
                    f"/v1/sessions/{member_ids[1]}",
                    json={"project_id": project_id},
                    headers=headers,
                )
                assert repaired.status_code == 200, repaired.text
                assert {m.project_id for m in sessions.get_session_family(session_id)} == {
                    project_id
                }
                assert projects.get(other_id, user_id=ALICE) is not None
            elif cleanup_members:
                enabled_users.clear()
            with _statements(db_uri) as statements:
                deleted = await client.delete(
                    f"/v1/projects/{project_id}",
                    params={"cleanup_members": "true"} if cleanup_members else None,
                    headers=headers,
                )
                if cleanup_case == "capped":
                    assert deleted.status_code == 409, deleted.text
                    error = deleted.json()["error"]
                    assert (
                        error["code"] == "conflict"
                        and error["cleanup_code"] == "members_remaining"
                    )
                    assert error["retryable"] is True and "retry" in error["message"]
                    assert projects.get(project_id, user_id=ALICE) is not None
                    completed = [
                        sid
                        for sid in member_ids
                        if sessions.get_conversation(sid).project_id is None
                    ]
                    assert (
                        0
                        < len(completed)
                        <= _PROJECT_DELETE_PAGE_SIZE * _PROJECT_DELETE_PAGES_PER_REQUEST
                    )
                    assert len(completed) < len(member_ids)
                    deleted = await client.delete(
                        f"/v1/projects/{project_id}",
                        params={"cleanup_members": "true"},
                        headers=headers,
                    )
            assert deleted.status_code == 200, deleted.text
            pages = [
                sql
                for name, sql in statements
                if name
                and name.endswith(".list_project_conversation_ids_page")
                and sql.lstrip().upper().startswith("SELECT")
            ]
            assert deleted.json() == {
                "id": project_id,
                "object": "project.deleted",
                "deleted": True,
            }
            assert projects.get(project_id, user_id=ALICE) is None
            assert (
                await client.get(f"/v1/projects/{project_id}", headers=headers)
            ).status_code == 404
            for member_id in member_ids:
                kept = sessions.get_conversation(member_id)
                assert kept is not None and kept.archived and kept.project_id is None
                assert "omni_project" not in kept.labels
            expected_pages = 2 if cleanup_case == "split-family" else 3
            if cleanup_case == "capped":
                assert len(pages) >= 4, pages
            else:
                assert len(pages) == expected_pages, pages
            assert all("LIMIT" in sql.upper() for sql in pages), pages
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
        assert result["error"] == "access_denied"
        assert "project's Share" in result["detail"]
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
        with TestClient(app).websocket_connect("/v1/sessions/updates", headers=AS_BOB) as ws:
            ws.send_json({"type": "watch", "session_ids": [child.id]})
            frame = ws.receive_json()
            assert frame["type"] == "snapshot" and frame["items"] == [], frame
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
async def test_factory_session_legacy_share_is_hidden_but_project_viewer_still_reads(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    app, _ = _app(db_uri, tmp_path, "factory")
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
        listed = await client.get("/v1/sessions?visibility=shared", headers=AS_BOB)
        assert listed.status_code == 200, listed.text
        assert session_id not in {row["id"] for row in listed.json()["data"]}
        _shares(db_uri, project_id, LEVEL_READ)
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
