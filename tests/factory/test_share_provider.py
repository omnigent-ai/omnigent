"""Project sharing over ``project_shares``: who holds which level, and only while Factory is on."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any, cast
from unittest.mock import Mock

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import (
    SqlProject,
    SqlProjectIdentity,
    SqlProjectShare,
    current_workspace_id,
    workspace_scope,
)
from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import share_provider
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.auth import LEVEL_OWNER
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.access import (
    GRANTABLE_LEVELS,
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_READ,
    MAX_LEVELS_BATCH,
    ProjectAccessProvider,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

OWNER = "owner@example.com"
MANAGER = "manager@example.com"
EDITOR = "editor@example.com"
VIEWER = "viewer@example.com"
# What an older server stored for a commenter; no longer a project level.
LEGACY_COMMENT_LEVEL = 5


@pytest.fixture
def provider(db_uri: str) -> SqlProjectShareProvider:
    return SqlProjectShareProvider(db_uri)


@pytest.fixture
def make_project(db_uri: str) -> Any:
    projects = SqlAlchemyProjectStore(db_uri)
    settings = SqlAlchemyFactorySettingsStore(db_uri)

    def make(*, factory_on: bool = True, owner: str | None = OWNER) -> Project:
        project_id = uuid.uuid4().hex
        projects.create(project_id, f"P {project_id[:6]}", owner)
        if factory_on:
            settings.update(project_id, actor_user_id=owner, changes={"enabled": True})
        project = projects.get(project_id, user_id=owner)
        assert project is not None
        return project

    return make


def _refused(code: str, call: Any, *args: Any, **kwargs: Any) -> None:
    with pytest.raises(OmnigentError) as caught:
        call(*args, **kwargs)
    assert caught.value.code == code


def _store_share(
    provider: SqlProjectShareProvider, project: Project, user_id: str, level: int
) -> None:
    """Write a share row directly, as an older server or another writer may have left it."""
    with provider._engine.begin() as connection:
        connection.execute(
            sa.insert(SqlProjectShare).values(
                workspace_id=current_workspace_id(),
                project_id=project.id,
                user_id=user_id,
                level=level,
                created_at=0,
            )
        )


def test_it_implements_the_access_provider_protocol(provider: SqlProjectShareProvider) -> None:
    assert isinstance(provider, ProjectAccessProvider)


def test_grants_apply_only_while_the_project_has_factory_on(
    db_uri: str, provider: SqlProjectShareProvider, make_project: Any
) -> None:
    project = make_project()
    provider.grant(project, EDITOR, LEVEL_EDIT, actor=OWNER)
    assert provider.level(project, OWNER) == LEVEL_MANAGE
    assert provider.level(project, EDITOR) == LEVEL_EDIT
    assert provider.level(project, VIEWER) is None
    assert provider.levels([project.id], EDITOR) == {project.id: LEVEL_EDIT}

    settings = SqlAlchemyFactorySettingsStore(db_uri)
    off = settings.update(project.id, actor_user_id=OWNER, changes={"enabled": False})
    assert off is not None
    assert provider.level(off, OWNER) == LEVEL_MANAGE
    assert provider.level(off, EDITOR) is None
    assert provider.levels([project.id], EDITOR) == {}
    assert provider.shared_with_me(EDITOR, after=None, limit=10).items == []
    # The grant is kept, and comes back when the owner turns Factory on again.
    assert [grant.user_id for grant in provider.grants(off, after=None, limit=10).items] == [
        EDITOR
    ]
    settings.update(project.id, actor_user_id=OWNER, changes={"enabled": True})
    assert provider.levels([project.id], EDITOR) == {project.id: LEVEL_EDIT}


def test_only_the_owner_or_a_manager_can_share(
    provider: SqlProjectShareProvider, make_project: Any
) -> None:
    project = make_project()
    _refused(ErrorCode.FORBIDDEN, provider.grant, project, VIEWER, LEVEL_READ, actor=EDITOR)
    provider.grant(project, MANAGER, LEVEL_MANAGE, actor=OWNER)
    provider.grant(project, EDITOR, LEVEL_EDIT, actor=MANAGER)
    _refused(ErrorCode.FORBIDDEN, provider.grant, project, VIEWER, LEVEL_READ, actor=EDITOR)
    _refused(ErrorCode.FORBIDDEN, provider.revoke, project, MANAGER, actor=EDITOR)
    # A missing actor is nobody, not the grantee or the owner, unless the server is
    # single-user and the project has no owner either.
    nobody = cast(str, None)
    _refused(ErrorCode.FORBIDDEN, provider.grant, project, VIEWER, LEVEL_MANAGE, actor=nobody)
    _refused(ErrorCode.FORBIDDEN, provider.revoke, project, MANAGER, actor=nobody)
    single_user = make_project(owner=None)
    provider.grant(single_user, VIEWER, LEVEL_READ, actor=nobody)
    assert provider.level(single_user, VIEWER) == LEVEL_READ
    _refused(ErrorCode.INVALID_INPUT, provider.revoke, project, OWNER, actor=MANAGER)
    assert provider.level(project, VIEWER) is None
    # Only READ, EDIT and MANAGE are grantable: not the session owner level or COMMENT.
    for user, level in (
        (OWNER, LEVEL_READ),
        (VIEWER, LEVEL_OWNER),
        (VIEWER, LEGACY_COMMENT_LEVEL),
        (VIEWER, 0),
        (VIEWER, 99),
        ("", LEVEL_READ),
    ):
        _refused(ErrorCode.INVALID_INPUT, provider.grant, project, user, level, actor=OWNER)
    # Regranting replaces the level; anyone may leave on their own.
    provider.grant(project, EDITOR, LEVEL_READ, actor=MANAGER)
    assert provider.level(project, EDITOR) == LEVEL_READ
    provider.revoke(project, EDITOR, actor=EDITOR)
    assert provider.level(project, EDITOR) is None
    provider.revoke(project, EDITOR, actor=OWNER)
    _refused(
        ErrorCode.NOT_FOUND,
        provider.grant,
        Project(id=uuid.uuid4().hex, name="Gone", user_id=OWNER, created_at=0),
        VIEWER,
        LEVEL_READ,
        actor=OWNER,
    )
    # A manager's grant gives no authority while Factory is off.
    off = make_project(factory_on=False)
    _refused(ErrorCode.FORBIDDEN, provider.grant, off, VIEWER, LEVEL_READ, actor=MANAGER)


def test_listings_page_by_key_and_skip_grants_that_dont_apply(
    provider: SqlProjectShareProvider, make_project: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = sorted((make_project() for _ in range(4)), key=lambda project: project.id)
    for project in shared:
        provider.grant(project, VIEWER, LEVEL_READ, actor=OWNER)
    dark = make_project(factory_on=False)
    provider.grant(dark, VIEWER, LEVEL_READ, actor=OWNER)

    orphan = shared.pop(0)
    with provider._engine.begin() as connection:
        connection.execute(sa.delete(SqlProject).where(SqlProject.id == orphan.id))
    source_ids = sorted([project.id for project in shared] + [dark.id, orphan.id])
    cursor = source_ids[source_ids.index(orphan.id) - 1] if source_ids.index(orphan.id) else None
    orphan_page = provider.shared_with_me(VIEWER, after=cursor, limit=1)
    assert orphan_page.items == []
    assert orphan_page.next_cursor == orphan.id

    seen, cursor = [], None
    while True:
        page = provider.shared_with_me(VIEWER, after=cursor, limit=2)
        seen.extend(page.items)
        if page.next_cursor is None:
            break
        cursor = page.next_cursor
    assert seen == [project.id for project in shared]

    project = shared[0]
    for user in (EDITOR, MANAGER):
        provider.grant(project, user, LEVEL_EDIT, actor=OWNER)
    first = provider.grants(project, after=None, limit=2)
    rest = provider.grants(project, after=first.next_cursor, limit=2)
    assert [grant.user_id for grant in first.items + rest.items] == sorted(
        [EDITOR, MANAGER, VIEWER]
    )
    assert rest.next_cursor is None and first.items[0].granted_by == OWNER
    with pytest.raises(ValueError):
        provider.levels([uuid.uuid4().hex] * (MAX_LEVELS_BATCH + 1), VIEWER)
    with pytest.raises(ValueError):
        provider.shared_with_me(VIEWER, after=None, limit=0)

    monkeypatch.setattr(share_provider, "DELETE_BATCH", 2)
    with pytest.raises(OmnigentError) as retry:
        provider.on_project_deleted(project)
    assert retry.value.code == ErrorCode.CONFLICT
    assert len(provider.grants(project, after=None, limit=10).items) == 1
    provider.on_project_deleted(project)
    assert provider.grants(project, after=None, limit=10).items == []
    assert provider.level(shared[1], VIEWER) == LEVEL_READ


def test_session_levels_follow_the_session_project(
    db_uri: str, provider: SqlProjectShareProvider, make_project: Any
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    project, dark = make_project(), make_project(factory_on=False)
    for user, level in ((MANAGER, LEVEL_MANAGE), (EDITOR, LEVEL_EDIT), (VIEWER, LEVEL_READ)):
        provider.grant(project, user, level, actor=OWNER)
    provider.grant(dark, EDITOR, LEVEL_EDIT, actor=OWNER)

    def filed(target: Project | None) -> str:
        conversation = conversations.create_conversation(title="work")
        if target is not None:
            conversations.set_conversation_project(conversation.id, target.id)
        return conversation.id

    in_project, in_dark, unfiled = filed(project), filed(dark), filed(None)
    sessions = [in_project, in_dark, unfiled, "not-a-session"]
    # MANAGE, the owner's included, confers EDIT; the owner's own sessions come from owning them.
    assert provider.session_levels(OWNER, sessions) == {in_project: LEVEL_EDIT}
    assert provider.session_levels(MANAGER, sessions) == {in_project: LEVEL_EDIT}
    assert provider.session_levels(EDITOR, sessions) == {in_project: LEVEL_EDIT}
    assert provider.session_levels(VIEWER, sessions) == {in_project: LEVEL_READ}
    assert provider.session_levels("stranger@example.com", sessions) == {}


def test_the_owners_manage_is_not_a_grant(
    provider: SqlProjectShareProvider, make_project: Any
) -> None:
    project = make_project()
    provider.grant(project, MANAGER, LEVEL_MANAGE, actor=OWNER)
    # Nobody can grant the owner a level, which would lower their MANAGE, or revoke it.
    for actor in (OWNER, MANAGER):
        for level in GRANTABLE_LEVELS:
            _refused(ErrorCode.INVALID_INPUT, provider.grant, project, OWNER, level, actor=actor)
        _refused(ErrorCode.INVALID_INPUT, provider.revoke, project, OWNER, actor=actor)
    # A stray stored row naming the owner neither lowers their MANAGE nor gets listed.
    _store_share(provider, project, OWNER, LEVEL_READ)
    assert provider.level(project, OWNER) == LEVEL_MANAGE
    assert provider.levels([project.id], OWNER) == {}
    assert provider.shared_with_me(OWNER, after=None, limit=10).items == []
    assert [grant.user_id for grant in provider.grants(project, after=None, limit=10).items] == [
        MANAGER
    ]


def test_a_stored_legacy_comment_level_reads_as_no_access(
    db_uri: str, provider: SqlProjectShareProvider, make_project: Any
) -> None:
    project = make_project()
    _store_share(provider, project, VIEWER, LEGACY_COMMENT_LEVEL)
    conversations = SqlAlchemyConversationStore(db_uri)
    session_id = conversations.create_conversation(title="work").id
    conversations.set_conversation_project(session_id, project.id)

    assert provider.level(project, VIEWER) is None
    assert provider.levels([project.id], VIEWER) == {}
    assert provider.shared_with_me(VIEWER, after=None, limit=10).items == []
    assert provider.grants(project, after=None, limit=10).items == []
    assert provider.session_levels(VIEWER, [session_id]) == {}
    _refused(ErrorCode.FORBIDDEN, provider.grant, project, EDITOR, LEVEL_READ, actor=VIEWER)
    # Granting a real level replaces the stale row.
    provider.grant(project, VIEWER, LEVEL_READ, actor=OWNER)
    assert provider.level(project, VIEWER) == LEVEL_READ


def test_a_manager_is_refused_every_owner_only_write_the_owner_can_make(
    db_uri: str, provider: SqlProjectShareProvider, make_project: Any
) -> None:
    """Owner-only rules check ``projects.user_id``, so MANAGE alone never passes them."""
    project = make_project()
    provider.grant(project, MANAGER, LEVEL_MANAGE, actor=OWNER)
    assert provider.level(project, MANAGER) == provider.level(project, OWNER) == LEVEL_MANAGE
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    runner = identities.create_identity(
        project.id, actor_user_id=OWNER, name="Runner", session_overrides={"agent_id": "a1"}
    )
    retiree = identities.create_identity(project.id, actor_user_id=OWNER, name="Retiree")
    assert identities.update_identity(
        project.id, LEAD_IDENTITY_UUID, actor_user_id=MANAGER, instructions="Coordinate reviews."
    )
    assert identities.delete_identity(project.id, retiree.id, actor_user_id=MANAGER)

    owner_only_writes: list[Any] = [
        lambda actor: settings.update(
            project.id, actor_user_id=actor, changes={"board_readers": [uuid.uuid4().hex]}
        ),
        lambda actor: identities.get_lead(project.id, actor_user_id=actor),
        lambda actor: identities.create_identity(
            project.id,
            actor_user_id=actor,
            name=f"Runner for {actor}",
            session_overrides={"agent_id": "a2"},
        ),
        lambda actor: identities.update_identity(
            project.id, runner.id, actor_user_id=actor, session_overrides={"agent_id": actor}
        ),
        # Last, since it ends the Manager's grant.
        lambda actor: settings.update(project.id, actor_user_id=actor, changes={"enabled": False}),
    ]
    for write in owner_only_writes:
        _refused(ErrorCode.FORBIDDEN, write, MANAGER)
        assert write(OWNER)
    # With Factory off the stored MANAGE grant gives no authority; the owner still shares.
    _refused(ErrorCode.FORBIDDEN, provider.grant, project, VIEWER, LEVEL_READ, actor=MANAGER)
    provider.grant(project, VIEWER, LEVEL_READ, actor=OWNER)


def test_grants_are_scoped_to_their_workspace(
    provider: SqlProjectShareProvider, make_project: Any
) -> None:
    with workspace_scope(1):
        project = make_project()
        provider.grant(project, EDITOR, LEVEL_EDIT, actor=OWNER)
    with workspace_scope(2):
        assert provider.level(project, EDITOR) is None
        assert provider.levels([project.id], EDITOR) == {}
        assert provider.shared_with_me(EDITOR, after=None, limit=10).items == []


@pytest.fixture(autouse=True)
def _default_workspace() -> Iterator[None]:
    with workspace_scope(0):
        yield


@pytest.fixture
def access_queries(provider: SqlProjectShareProvider) -> Iterator[list[str]]:
    queries: list[str] = []

    def record(
        connection: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        queries.append(statement)

    sa.event.listen(provider._engine, "before_cursor_execute", record)
    try:
        yield queries
    finally:
        sa.event.remove(provider._engine, "before_cursor_execute", record)


def test_enabled_without_a_lead_does_not_grant_access(
    db_uri: str, provider: SqlProjectShareProvider, make_project: Any
) -> None:
    project = make_project()
    provider.grant(project, MANAGER, LEVEL_MANAGE, actor=OWNER)
    conversations = SqlAlchemyConversationStore(db_uri)
    session_id = conversations.create_conversation(title="work").id
    conversations.set_conversation_project(session_id, project.id)
    # Simulate config accepted by an older server without the reserved Lead row.
    with provider._engine.begin() as connection:
        connection.execute(
            sa.delete(SqlProjectIdentity).where(
                SqlProjectIdentity.workspace_id == current_workspace_id(),
                SqlProjectIdentity.project_id == project.id,
                SqlProjectIdentity.id == LEAD_IDENTITY_UUID,
            )
        )
    # An ordinary identity cannot establish owner opt-in either.
    SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project.id, actor_user_id=OWNER, name="Runner"
    )
    assert provider.level(project, MANAGER) is None
    assert provider.levels([project.id], MANAGER) == {}
    assert provider.shared_with_me(MANAGER, after=None, limit=10).items == []
    assert provider.session_levels(MANAGER, [session_id]) == {}
    assert provider.session_levels(OWNER, [session_id]) == {}
    _refused(ErrorCode.FORBIDDEN, provider.grant, project, VIEWER, LEVEL_READ, actor=MANAGER)


@pytest.mark.parametrize("path", ["levels", "listing", "sessions"])
@pytest.mark.parametrize("enabled", [True, False, None])
def test_batches_read_leads_once_only_when_enabled(
    db_uri: str,
    provider: SqlProjectShareProvider,
    make_project: Any,
    access_queries: list[str],
    path: str,
    enabled: bool | None,
) -> None:
    projects = [make_project(factory_on=enabled is not None) for _ in range(4)]
    if enabled is False:
        settings = SqlAlchemyFactorySettingsStore(db_uri)
        for project in projects:
            settings.update(project.id, actor_user_id=OWNER, changes={"enabled": False})
    conversations = SqlAlchemyConversationStore(db_uri)
    session_ids = []
    for project in projects:
        provider.grant(project, VIEWER, LEVEL_READ, actor=OWNER)
        session_id = conversations.create_conversation(title="work").id
        conversations.set_conversation_project(session_id, project.id)
        session_ids.append(session_id)
    access_queries.clear()
    if path == "levels":
        result = provider.levels([project.id for project in projects], VIEWER)
        expected = {project.id: LEVEL_READ for project in projects}
    elif path == "listing":
        result = provider.shared_with_me(VIEWER, after=None, limit=10).items
        expected = sorted(project.id for project in projects)
    else:
        result = provider.session_levels(VIEWER, session_ids)
        expected = dict.fromkeys(session_ids, LEVEL_READ)
    assert result == (expected if enabled else ([] if path == "listing" else {}))
    assert sum("project_identities" in query for query in access_queries) == (1 if enabled else 0)
    assert not any(
        query.lstrip().upper().startswith("BEGIN IMMEDIATE") for query in access_queries
    )


@pytest.mark.parametrize("enabled", [False, None])
def test_single_project_without_enabled_does_not_read_identities(
    db_uri: str,
    provider: SqlProjectShareProvider,
    make_project: Any,
    access_queries: list[str],
    enabled: bool | None,
) -> None:
    project = make_project(factory_on=enabled is False)
    if enabled is False:
        project = SqlAlchemyFactorySettingsStore(db_uri).update(
            project.id, actor_user_id=OWNER, changes={"enabled": False}
        )
        assert project is not None
    provider.grant(project, VIEWER, LEVEL_READ, actor=OWNER)
    access_queries.clear()
    assert provider.level(project, VIEWER) is None
    assert access_queries == []


@pytest.mark.parametrize("has_lead", [True, False])
@pytest.mark.parametrize("operation", ["grant", "revoke"])
def test_manager_uses_the_write_connection(
    provider: SqlProjectShareProvider,
    make_project: Any,
    monkeypatch: pytest.MonkeyPatch,
    has_lead: bool,
    operation: str,
) -> None:
    project = make_project()
    provider.grant(project, MANAGER, LEVEL_MANAGE, actor=OWNER)
    provider.grant(project, VIEWER, LEVEL_READ, actor=OWNER)
    if not has_lead:
        with provider._engine.begin() as connection:
            connection.execute(
                sa.delete(SqlProjectIdentity).where(
                    SqlProjectIdentity.workspace_id == current_workspace_id(),
                    SqlProjectIdentity.project_id == project.id,
                    SqlProjectIdentity.id == LEAD_IDENTITY_UUID,
                )
            )
    identities = provider._settings._identities
    identity_session = Mock(wraps=identities._session)
    monkeypatch.setattr(identities, "_session", identity_session)
    checkouts = []

    def record_checkout(connection: Any, record: Any, proxy: Any) -> None:
        checkouts.append(connection)

    def change_share() -> None:
        if operation == "grant":
            provider.grant(project, VIEWER, LEVEL_EDIT, actor=MANAGER)
        else:
            provider.revoke(project, VIEWER, actor=MANAGER)

    sa.event.listen(provider._engine, "checkout", record_checkout)
    try:
        if has_lead:
            change_share()
        else:
            _refused(ErrorCode.FORBIDDEN, change_share)
    finally:
        sa.event.remove(provider._engine, "checkout", record_checkout)
    identity_session.assert_not_called()
    assert len(checkouts) == 1
    assert provider.level(project, VIEWER) == (
        LEVEL_EDIT if has_lead and operation == "grant" else None
    )
