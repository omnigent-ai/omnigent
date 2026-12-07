"""Project sharing over ``project_shares``: who holds which level, and only while Factory is on."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import Mock

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import (
    SqlPreference,
    SqlProject,
    SqlProjectIdentity,
    SqlProjectShare,
    current_workspace_id,
    workspace_scope,
)
from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import share_provider
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.seen import seen_keys
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.access import (
    GRANTABLE_LEVELS,
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_READ,
    MAX_LEVELS_BATCH,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

OWNER = "owner@example.com"
MANAGER = "manager@example.com"
EDITOR = "editor@example.com"
VIEWER = "viewer@example.com"
MEMBER = "Mémber@example.test"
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


@pytest.fixture(autouse=True)
def _default_workspace() -> Iterator[None]:
    with workspace_scope(0):
        yield


def test_grant_pages_are_capped_and_resume_without_losing_a_share(
    provider: SqlProjectShareProvider, make_project: Any
) -> None:
    """Grant pagination enforces its public cap and resumes after the last returned row."""
    project = make_project()
    users = [
        f"reader-{index:03d}@example.test" for index in range(share_provider.SHARE_PAGE_MAX + 1)
    ]
    with provider._engine.begin() as connection:
        connection.execute(
            sa.insert(SqlProjectShare),
            [
                {
                    "workspace_id": current_workspace_id(),
                    "project_id": project.id,
                    "user_id": user,
                    "level": LEVEL_READ,
                    "created_at": 0,
                }
                for user in users
            ],
        )
    first = provider.grants(project, after=None, limit=share_provider.SHARE_PAGE_MAX + 10)
    assert len(first.items) == share_provider.SHARE_PAGE_MAX
    assert first.next_cursor == users[-2]
    rest = provider.grants(project, after=first.next_cursor, limit=share_provider.SHARE_PAGE_MAX)
    assert [grant.user_id for grant in first.items + rest.items] == users
    assert rest.next_cursor is None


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
        provider.session_levels(VIEWER, [uuid.uuid4().hex] * (MAX_LEVELS_BATCH + 1))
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

    for index in range(100):
        _store_share(provider, shared[1], f"member{index:03}@example.com", LEVEL_READ)
    clamped = provider.grants(shared[1], after=None, limit=101)
    assert len(clamped.items) == 100
    assert clamped.next_cursor == "member099@example.com"
    remainder = provider.grants(shared[1], after=clamped.next_cursor, limit=101)
    assert [grant.user_id for grant in remainder.items] == [VIEWER]
    assert remainder.next_cursor is None

    variant, exact = sorted((make_project(), make_project()), key=lambda item: item.id)
    provider.grant(variant, MEMBER.lower(), LEVEL_READ, actor=OWNER)
    provider.grant(exact, MEMBER, LEVEL_EDIT, actor=OWNER)
    first = provider.shared_with_me(MEMBER, after=None, limit=1)
    found = list(first.items)
    if first.next_cursor is not None:
        assert first.items == [] and first.next_cursor == variant.id
        rest = provider.shared_with_me(MEMBER, after=first.next_cursor, limit=1)
        found.extend(rest.items)
        assert rest.next_cursor is None
    assert found == [exact.id]
    assert provider.shared_with_me(MEMBER, after=None, limit=2).items == [exact.id]
    with provider._engine.begin() as connection:
        connection.execute(
            sa.insert(SqlPreference),
            [
                {"user_id": MEMBER, "key": key, "value": "seen"}
                for target in (variant, exact)
                for key in seen_keys(target.id)
            ],
        )
    for target in (variant, exact):
        provider.on_project_deleted(target)
        with provider._session("verify_share_cleanup_preference") as session:
            for key in seen_keys(target.id):
                preference = session.get(SqlPreference, (current_workspace_id(), MEMBER, key))
                assert (preference is not None) is (target is variant)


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


@pytest.mark.parametrize("user", [MEMBER, "mémber@example.test", "Member@example.test", VIEWER])
def test_share_identity_is_exact_for_project_and_session_access(
    db_uri: str, provider: SqlProjectShareProvider, make_project: Any, user: str, subtests: Any
) -> None:
    """A real-dialect security grid catches collation-based access and cross-user mutation."""
    project = make_project()
    provider.grant(project, MEMBER, LEVEL_MANAGE, actor=OWNER)
    conversation = SqlAlchemyConversationStore(db_uri).create_conversation(project_id=project.id)
    expected = LEVEL_MANAGE if user == MEMBER else None
    shared = {project.id: expected} if expected is not None else {}
    sessions = {conversation.id: LEVEL_EDIT} if expected is not None else {}
    for scope, actual, wanted in [
        ("level", provider.level(project, user), expected),
        ("cleanup", provider.cleanup_level(project, user), expected),
        ("levels", provider.levels([project.id], user), shared),
        ("shared", provider.shared_with_me(user, after=None, limit=1).items, list(shared)),
        ("sessions", provider.session_levels(user, [conversation.id]), sessions),
    ]:
        with subtests.test(scope=scope):
            assert actual == wanted
    if expected is None:
        with subtests.test(scope="manager-authorization"):
            _refused(ErrorCode.FORBIDDEN, provider.grant, project, EDITOR, LEVEL_READ, actor=user)
        provider.revoke(project, EDITOR, actor=OWNER)
        if provider._engine.dialect.name == "mysql" and user != VIEWER:
            with subtests.test(scope="colliding-grant-target"):
                _refused(
                    ErrorCode.CONFLICT, provider.grant, project, user, LEVEL_READ, actor=OWNER
                )
    with provider._engine.begin() as connection:
        connection.execute(
            sa.insert(SqlPreference),
            [{"user_id": MEMBER, "key": key, "value": "seen"} for key in seen_keys(project.id)],
        )
    provider.revoke(project, user, actor=user)
    with subtests.test(scope="revoke-share-target"):
        assert provider.level(project, MEMBER) == (None if user == MEMBER else LEVEL_MANAGE)
    with provider._session("verify_seen_preference") as session:
        for key in seen_keys(project.id):
            preference = session.get(SqlPreference, (current_workspace_id(), MEMBER, key))
            with subtests.test(scope="revoke-preference-target", key=key):
                assert (preference is None) is (user == MEMBER)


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


@pytest.mark.parametrize("cleanup", ["revoke", "share-batch", "project", "project-batches"])
def test_read_marker_cleanup_includes_import_overflow(
    db_uri: str,
    provider: SqlProjectShareProvider,
    make_project: Any,
    cleanup: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grant cleanup removes both documents so a later grant cannot revive old read state."""
    from omnigent.factory.seen import (
        IMPORT_OVERFLOW_PREFIX,
        SEEN_MARKERS_MAX,
        SqlAlchemyFactorySeenStore,
    )

    project = make_project()
    user = OWNER if cleanup == "project" else VIEWER
    provider.grant(project, VIEWER, LEVEL_READ, actor=OWNER)
    seen = SqlAlchemyFactorySeenStore(db_uri)

    def fill(state, now):
        for index in range(SEEN_MARKERS_MAX + 1):
            state.mark(f"{index:032x}:{uuid.uuid4().hex}", 1, now + index)

    users = [user]
    if cleanup == "project-batches":
        monkeypatch.setattr(share_provider, "DELETE_BATCH", 2)
        users += ["first@example.com", "second@example.com"]
        for member in users[1:]:
            provider.grant(project, member, LEVEL_READ, actor=OWNER)
    for member in users:
        seen.update(member, project.id, fill)
    if cleanup == "revoke":
        provider.revoke(project, user, actor=OWNER)
    elif cleanup == "share-batch":
        provider.on_project_deleted(project)
    else:
        from omnigent.factory.runtime import FactoryRuntime

        projects = SqlAlchemyProjectStore(db_uri)
        factory = FactoryRuntime(db_uri, enabled_for=lambda _: True, access_provider=provider)
        if cleanup == "project-batches":
            with pytest.raises(OmnigentError) as retry:
                projects.delete(project.id, user_id=OWNER)
            assert retry.value.code == ErrorCode.CONFLICT
        cleanup_users = factory.project_cleanup_users(project)
        assert projects.delete(project.id, user_id=OWNER)
        assert factory.delete_project_data(project, user_ids=cleanup_users)
    with seen._session("inspect_revoked_read_markers") as session:
        assert all(
            session.get(
                SqlPreference,
                (current_workspace_id(), member, IMPORT_OVERFLOW_PREFIX + project.id),
            )
            is None
            for member in users
        )
    assert all(seen.get(member, project.id).seen == {} for member in users)
