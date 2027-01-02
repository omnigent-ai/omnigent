"""Tests for :class:`SqlAlchemyPermissionStore`.

Exercises all public methods against a real SQLite database
(migrations applied via :func:`get_or_create_engine`), following the
same pattern used by :mod:`tests.stores.test_comment_store`.

The ``db_uri`` fixture in the root conftest creates a fresh per-test
SQLite file and tears it down automatically.
"""

from __future__ import annotations

import re
import uuid

import pytest
from sqlalchemy import and_, event, insert, select, update
from sqlalchemy.orm import Session

from omnigent.db.account_authority import account_checks_scope
from omnigent.db.db_models import (
    SqlSessionPermission,
    SqlUser,
    SqlWorkflowShare,
    current_workspace_id,
    workspace_scope,
)
from omnigent.entities import (
    ResolvedAccess,
    ScheduledTaskPermission,
    SessionPermission,
    WorkflowPermission,
)
from omnigent.errors import ErrorCode, OmnigentError, StaleCursorError
from omnigent.server import session_sharing
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_LOCAL,
    RESERVED_USER_PUBLIC,
)
from omnigent.server.sharing_settings import (
    PublicSharingMaxLevel,
    public_sharing_policy_scope,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.permission_store import (
    MAX_GRANTS_PAGE_SIZE,
    MAX_SHARED_SCHEDULED_TASKS_PAGE_SIZE,
    MAX_SHARED_WORKFLOWS_PAGE_SIZE,
    PermissionStore,
)
from omnigent.stores.permission_store import sqlalchemy_store as permission_module
from omnigent.stores.permission_store.sqlalchemy_store import (
    SqlAlchemyPermissionStore,
)
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from omnigent.stores.workflow_store import WorkflowStore
from tests._helpers.statements import recorded_statements
from tests.stores.conftest import requires_sqlite_d1_simulation


@pytest.fixture()
def store(db_uri: str) -> SqlAlchemyPermissionStore:
    """A fresh :class:`SqlAlchemyPermissionStore` backed by the test SQLite DB.

    :param db_uri: Per-test SQLite URI from the root conftest fixture.
    :returns: A ready-to-use :class:`SqlAlchemyPermissionStore` instance.
    """
    return SqlAlchemyPermissionStore(db_uri)


# ── helpers ──────────────────────────────────────────────────────────────────


def _ensure_user(store: SqlAlchemyPermissionStore, user_id: str) -> None:
    """Create a user row so FK constraints on session_permissions are satisfied.

    :param store: The permission store to use.
    :param user_id: The user identifier to ensure, e.g. ``"alice@test.com"``.
    """
    store.ensure_user(user_id)


def _create_conversation(db_uri: str) -> str:
    """Create a conversation and return its id.

    Needed because ``session_permissions.conversation_id`` has a FK to
    ``conversations.id``.

    :param db_uri: SQLite URI for the conversation store.
    :returns: The id of the newly created conversation.
    """
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv = conv_store.create_conversation()
    return conv.id


def _create_scheduled_task(db_uri: str, owner: str = "owner@example.com") -> str:
    """Create a scheduled task and return its id; grants refuse a missing task."""
    task = SqlAlchemyScheduledTaskStore(db_uri).create(
        uuid.uuid4().hex, "job", "hello", "FREQ=DAILY", owner, uuid.uuid4().hex, "UTC"
    )
    return task.id


def _create_workflow(db_uri: str, owner: str = "owner@example.com") -> str:
    """Save a workflow and return its id; grants refuse a missing workflow."""
    workflow = WorkflowStore(db_uri).create(
        user_id=owner, name=f"flow {uuid.uuid4().hex[:8]}", description="d", steps=[]
    )
    return workflow.id


@pytest.fixture()
def wider_workflow_grant_levels(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow Edit as well as Read, as a widened allowlist would, to exercise level changes."""
    monkeypatch.setattr(
        session_sharing, "WORKFLOW_GRANT_LEVELS", frozenset({LEVEL_READ, LEVEL_EDIT})
    )


@pytest.fixture()
def wider_scheduled_task_grant_levels(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow Edit as well as Read, as a widened allowlist would, to exercise level changes."""
    monkeypatch.setattr(
        session_sharing, "SCHEDULED_TASK_GRANT_LEVELS", frozenset({LEVEL_READ, LEVEL_EDIT})
    )


# ── grant ────────────────────────────────────────────────────────────────────


def test_grant_creates_permission(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """``grant`` creates a new permission row and returns a SessionPermission.

    If this fails, the INSERT or upsert path is broken or the returned
    entity does not match the input values.
    """
    _ensure_user(store, "alice@test.com")
    conv_id = _create_conversation(db_uri)

    result = store.grant("alice@test.com", conv_id, level=2)

    # The returned entity must be a real SessionPermission with correct values.
    assert isinstance(result, SessionPermission), (
        f"Expected SessionPermission, got {type(result).__name__}. "
        "grant() must return the domain entity, not the ORM row."
    )
    assert result.user_id == "alice@test.com", (
        f"user_id mismatch: expected 'alice@test.com', got {result.user_id!r}"
    )
    assert result.conversation_id == conv_id, (
        f"conversation_id mismatch: expected {conv_id!r}, got {result.conversation_id!r}"
    )
    # level=2 means edit access.
    assert result.level == 2, (
        f"Expected level 2 (edit), got {result.level}. "
        "The level was not written or returned correctly."
    )


def test_grant_is_persisted_and_retrievable(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """A grant created by ``grant`` is immediately visible via ``get``.

    Confirms the row was actually written to the DB, not just returned
    in-memory.
    """
    _ensure_user(store, "bob@test.com")
    conv_id = _create_conversation(db_uri)

    store.grant("bob@test.com", conv_id, level=1)
    fetched = store.get("bob@test.com", conv_id)

    # The grant must be retrievable after creation.
    assert fetched is not None, (
        "get() returned None for a grant that was just created. "
        "The row was not persisted or get() is not querying correctly."
    )
    assert fetched.user_id == "bob@test.com"
    assert fetched.conversation_id == conv_id
    assert fetched.level == 1, (
        f"Expected level 1 (read), got {fetched.level}. The level was persisted incorrectly."
    )


def test_grant_upsert_upgrades_level(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """Granting to the same (user, session) pair overwrites the level upward.

    The upsert must update the existing row, not fail with a unique
    constraint violation or silently ignore the new level.
    """
    _ensure_user(store, "carol@test.com")
    conv_id = _create_conversation(db_uri)

    store.grant("carol@test.com", conv_id, level=1)
    upgraded = store.grant("carol@test.com", conv_id, level=3)

    # The returned entity must reflect the new level.
    assert upgraded.level == 3, (
        f"Expected level 3 (manage) after upgrade, got {upgraded.level}. "
        "The upsert ON CONFLICT DO UPDATE is not overwriting the level."
    )

    # Also verify via get() to confirm persistence.
    fetched = store.get("carol@test.com", conv_id)
    assert fetched is not None
    assert fetched.level == 3, (
        f"Expected persisted level 3, got {fetched.level}. "
        "The upsert returned the new level but did not persist it."
    )


def test_grant_upsert_downgrades_level(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """Granting to the same (user, session) pair can also downgrade the level.

    The ABC contract says "can upgrade AND downgrade" -- this verifies
    the downgrade direction.
    """
    _ensure_user(store, "dave@test.com")
    conv_id = _create_conversation(db_uri)

    store.grant("dave@test.com", conv_id, level=3)
    downgraded = store.grant("dave@test.com", conv_id, level=1)

    assert downgraded.level == 1, (
        f"Expected level 1 (read) after downgrade, got {downgraded.level}. "
        "The upsert is not overwriting the level on downgrade."
    )

    fetched = store.get("dave@test.com", conv_id)
    assert fetched is not None
    assert fetched.level == 1, f"Expected persisted level 1 after downgrade, got {fetched.level}."


@pytest.mark.parametrize("implementation", ["store", "default"])
@pytest.mark.parametrize("held", [None, LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE])
def test_grant_if_absent_writes_only_a_missing_grant(
    store: SqlAlchemyPermissionStore, db_uri: str, implementation: str, held: int | None
) -> None:
    """Adds a grant when the grantee has none and never changes an existing one.

    ``default`` runs the base class's read-then-grant fallback on the same store.
    """
    owner = SqlAlchemyPermissionStore if implementation == "store" else PermissionStore
    _ensure_user(store, "erin@example.com")
    _ensure_user(store, RESERVED_USER_PUBLIC)
    conv_id = _create_conversation(db_uri)
    store.grant(RESERVED_USER_PUBLIC, conv_id, LEVEL_READ)
    if held is not None:
        store.grant("erin@example.com", conv_id, held)
    # Cache Erin's access, which a written grant must evict.
    assert store.resolve_access("erin@example.com", conv_id).user_grant_level == held

    written = owner.grant_if_absent(store, "erin@example.com", conv_id, LEVEL_READ)

    assert written is (held is None)
    expected = held if held is not None else LEVEL_READ
    assert store.get("erin@example.com", conv_id) == SessionPermission(
        "erin@example.com", conv_id, expected
    )
    assert store.resolve_access("erin@example.com", conv_id).user_grant_level == expected


@pytest.mark.parametrize(
    ("committed", "requested"),
    [(LEVEL_EDIT, LEVEL_READ), (LEVEL_READ, LEVEL_MANAGE)],
    ids=["stronger-committed", "weaker-committed"],
)
def test_grant_if_absent_keeps_a_grant_committed_after_its_check(
    store: SqlAlchemyPermissionStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    committed: int,
    requested: int,
) -> None:
    """The insert leaves a row a concurrent writer committed after the existence check."""
    if store._engine.dialect.name in ("sqlite", "mysql"):
        pytest.skip("SQLite's write lock and MySQL's gap lock block the concurrent grant")
    _ensure_user(store, "erin@example.com")
    conv_id = _create_conversation(db_uri)
    build_insert = permission_module._upsert_grant

    def grant_by_hand_first(*args: object, **kwargs: object) -> object:
        monkeypatch.setattr(permission_module, "_upsert_grant", build_insert)
        # Commits on its own connection while the call's transaction is open.
        SqlAlchemyPermissionStore(db_uri).grant("erin@example.com", conv_id, committed)
        return build_insert(*args, **kwargs)

    monkeypatch.setattr(permission_module, "_upsert_grant", grant_by_hand_first)
    # Without account checks, as under external auth, no account lock orders the writers.
    with account_checks_scope(False):
        written = store.grant_if_absent("erin@example.com", conv_id, requested)

    assert written is False

    assert store.get("erin@example.com", conv_id) == SessionPermission(
        "erin@example.com", conv_id, committed
    )


def test_grant_with_public_sentinel(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """``grant`` with the ``__public__`` sentinel user_id works like any other user.

    The __public__ sentinel represents public read access. It must be
    treatable as a normal user_id from the store's perspective.
    """
    _ensure_user(store, "__public__")
    conv_id = _create_conversation(db_uri)

    result = store.grant("__public__", conv_id, level=1)

    assert result.user_id == "__public__", f"Expected user_id '__public__', got {result.user_id!r}"
    assert result.level == 1

    # Verify it round-trips through get().
    fetched = store.get("__public__", conv_id)
    assert fetched is not None, (
        "get() returned None for __public__ grant. "
        "The __public__ sentinel is not persisting as a normal user_id."
    )
    assert fetched.level == 1


@pytest.mark.parametrize(
    ("existing_level", "requested_level", "expected_level"),
    [(None, 1, 1), (1, 2, 2), (1, 1, 1), (2, 1, 2), (3, 1, 3), (4, 1, 4)],
)
def test_grant_ensures_minimum_level(
    store: SqlAlchemyPermissionStore,
    db_uri: str,
    existing_level: int | None,
    requested_level: int,
    expected_level: int,
) -> None:
    """Invitations create or upgrade access without replacing a stronger grant."""
    user_id = "recipient@example.com"
    _ensure_user(store, user_id)
    conv_id = _create_conversation(db_uri)
    if existing_level is not None:
        store.grant(user_id, conv_id, existing_level)

    result = store.grant(user_id, conv_id, requested_level, ensure_minimum=True)

    assert result.level == expected_level
    fetched = store.get(user_id, conv_id)
    assert fetched is not None
    assert fetched.level == expected_level


# ── revoke ───────────────────────────────────────────────────────────────────


def test_revoke_removes_grant(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """``revoke`` removes the permission row and returns True.

    After revocation, ``get`` must return None for the same (user, session).
    """
    _ensure_user(store, "eve@test.com")
    conv_id = _create_conversation(db_uri)
    store.grant("eve@test.com", conv_id, level=2)

    removed = store.revoke("eve@test.com", conv_id)

    # Must return True when a row was actually deleted.
    assert removed is True, (
        f"Expected True from revoke (row existed), got {removed!r}. "
        "The DELETE did not match the row or rowcount is wrong."
    )

    # The grant must no longer be retrievable.
    fetched = store.get("eve@test.com", conv_id)
    assert fetched is None, (
        f"Expected None after revoke, got {fetched!r}. The row was not actually deleted."
    )


def test_revoke_nonexistent_returns_false(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """``revoke`` returns False when no matching grant exists.

    Must not raise an exception -- the contract says no-op + False.
    """
    conv_id = _create_conversation(db_uri)

    result = store.revoke("nobody@test.com", conv_id)

    assert result is False, (
        f"Expected False for revoking a nonexistent grant, got {result!r}. "
        "revoke() should return False, not raise, when no row matches."
    )


@pytest.mark.parametrize("implementation", ["store", "default"])
@pytest.mark.parametrize("held", [None, LEVEL_READ, LEVEL_EDIT])
def test_revoke_if_level_removes_only_a_grant_still_at_that_level(
    store: SqlAlchemyPermissionStore, db_uri: str, implementation: str, held: int | None
) -> None:
    """Removes a Read grant, and leaves a grant at another level or a missing one alone.

    ``default`` runs the base class's read-then-revoke fallback on the same store.
    """
    owner = SqlAlchemyPermissionStore if implementation == "store" else PermissionStore
    _ensure_user(store, "erin@example.com")
    conv_id = _create_conversation(db_uri)
    if held is not None:
        store.grant("erin@example.com", conv_id, held)
    # Cache Erin's access, which a removal must evict.
    assert store.resolve_access("erin@example.com", conv_id).user_grant_level == held

    removed = owner.revoke_if_level(store, "erin@example.com", conv_id, LEVEL_READ)

    assert removed is (held == LEVEL_READ)
    kept = None if held == LEVEL_READ else held
    assert store.get("erin@example.com", conv_id) == (
        SessionPermission("erin@example.com", conv_id, kept) if kept is not None else None
    )
    assert store.resolve_access("erin@example.com", conv_id).user_grant_level == kept


# ── get ──────────────────────────────────────────────────────────────────────


def test_get_returns_grant_if_exists(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """``get`` returns the SessionPermission for an existing grant."""
    _ensure_user(store, "fay@test.com")
    conv_id = _create_conversation(db_uri)
    store.grant("fay@test.com", conv_id, level=3)

    fetched = store.get("fay@test.com", conv_id)

    assert fetched is not None, "get() returned None for an existing grant"
    assert isinstance(fetched, SessionPermission), (
        f"Expected SessionPermission, got {type(fetched).__name__}"
    )
    assert fetched.user_id == "fay@test.com"
    assert fetched.conversation_id == conv_id
    assert fetched.level == 3, (
        f"Expected level 3 (manage), got {fetched.level}. "
        "The level was not read correctly from the DB."
    )


def test_get_returns_none_for_missing(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """``get`` returns None when no grant exists for the (user, session) pair."""
    conv_id = _create_conversation(db_uri)

    result = store.get("ghost@test.com", conv_id)

    assert result is None, (
        f"Expected None for a nonexistent grant, got {result!r}. "
        "get() should return None, not raise, for missing grants."
    )


# ── list_for_session ─────────────────────────────────────────────────────────


def test_list_for_session_returns_all_grants(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """``list_for_session`` returns all grants on a given session."""
    _ensure_user(store, "alice@test.com")
    _ensure_user(store, "bob@test.com")
    conv_id = _create_conversation(db_uri)

    store.grant("alice@test.com", conv_id, level=1)
    store.grant("bob@test.com", conv_id, level=3)

    grants, next_cursor = store.list_for_session(conv_id)

    # Both grants must be present.
    assert len(grants) == 2, (
        f"Expected 2 grants for session, got {len(grants)}. "
        "list_for_session is not returning all grants."
    )
    assert next_cursor is None
    user_ids = {g.user_id for g in grants}
    assert user_ids == {"alice@test.com", "bob@test.com"}, (
        f"Expected users alice and bob, got {user_ids}"
    )
    # Verify content, not just structure.
    by_user = {g.user_id: g for g in grants}
    assert by_user["alice@test.com"].level == 1
    assert by_user["bob@test.com"].level == 3


def test_list_for_session_empty(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """``list_for_session`` returns [] for a session with no grants."""
    conv_id = _create_conversation(db_uri)

    grants, next_cursor = store.list_for_session(conv_id)

    assert grants == [], f"Expected [] for a session with no grants, got {grants!r}"
    assert next_cursor is None


def test_list_for_session_isolation(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """Grants on session A are invisible to ``list_for_session`` for session B.

    The conversation_id must act as an isolation boundary.
    """
    _ensure_user(store, "alice@test.com")
    conv_a = _create_conversation(db_uri)
    conv_b = _create_conversation(db_uri)

    store.grant("alice@test.com", conv_a, level=2)

    b_grants, next_cursor = store.list_for_session(conv_b)
    assert b_grants == [], (
        f"Expected no grants for conv_b, got {b_grants}. "
        "Grants are leaking across session boundaries."
    )
    assert next_cursor is None


def test_list_for_session_pagination(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """``list_for_session`` pages through grants via the user_id cursor."""
    conv_id = _create_conversation(db_uri)
    # Zero-padded so lexical order is deterministic and predictable.
    user_ids = [f"user{i:02d}@test.com" for i in range(5)]
    for uid in user_ids:
        _ensure_user(store, uid)
        store.grant(uid, conv_id, level=1)

    # First page: limit=2 → 2 grants + a cursor (the last returned user_id).
    page1, cursor1 = store.list_for_session(conv_id, limit=2)
    assert [g.user_id for g in page1] == user_ids[:2]
    assert cursor1 == user_ids[1]

    # Second page continues after the cursor.
    page2, cursor2 = store.list_for_session(conv_id, limit=2, after_user_id=cursor1)
    assert [g.user_id for g in page2] == user_ids[2:4]
    assert cursor2 == user_ids[3]

    # Final page returns the remainder with a null cursor.
    page3, cursor3 = store.list_for_session(conv_id, limit=2, after_user_id=cursor2)
    assert [g.user_id for g in page3] == user_ids[4:]
    assert cursor3 is None


# ── list_for_user ────────────────────────────────────────────────────────────


def test_list_for_user_returns_all_grants(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """``list_for_user`` returns all grants for a given user across sessions."""
    _ensure_user(store, "alice@test.com")
    conv_1 = _create_conversation(db_uri)
    conv_2 = _create_conversation(db_uri)

    store.grant("alice@test.com", conv_1, level=1)
    store.grant("alice@test.com", conv_2, level=3)

    grants = store.list_for_user("alice@test.com")

    # Alice has 2 grants, one per session.
    assert len(grants) == 2, (
        f"Expected 2 grants for alice, got {len(grants)}. "
        "list_for_user is not returning all grants."
    )
    conv_ids = {g.conversation_id for g in grants}
    assert conv_ids == {conv_1, conv_2}, (
        f"Expected conversation ids {conv_1!r} and {conv_2!r}, got {conv_ids}"
    )


def test_list_for_user_empty(store: SqlAlchemyPermissionStore) -> None:
    """``list_for_user`` returns [] for a user with no grants."""
    result = store.list_for_user("nobody@test.com")

    assert result == [], f"Expected [] for a user with no grants, got {result!r}"


def test_list_for_user_isolation(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """Grants for user A are invisible to ``list_for_user`` for user B.

    The user_id must act as an isolation boundary.
    """
    _ensure_user(store, "alice@test.com")
    _ensure_user(store, "bob@test.com")
    conv_id = _create_conversation(db_uri)

    store.grant("alice@test.com", conv_id, level=2)

    bob_grants = store.list_for_user("bob@test.com")
    assert bob_grants == [], (
        f"Expected no grants for bob, got {bob_grants}. Grants are leaking across user boundaries."
    )


# ── ensure_user ──────────────────────────────────────────────────────────────


def test_ensure_user_creates_user(store: SqlAlchemyPermissionStore) -> None:
    """``ensure_user`` creates a user row if the user does not exist.

    After calling ensure_user, the user must be visible to is_admin.
    """
    store.ensure_user("newuser@test.com")

    # Non-admin user: is_admin should return False.
    assert store.is_admin("newuser@test.com") is False, (
        "Expected is_admin=False for a regular user created by ensure_user"
    )


def test_ensure_user_is_idempotent(store: SqlAlchemyPermissionStore) -> None:
    """Calling ``ensure_user`` twice for the same user_id does not raise.

    The upsert must be a no-op on the second call, not a unique constraint
    violation.
    """
    store.ensure_user("repeat@test.com")
    # Second call must not raise.
    store.ensure_user("repeat@test.com")

    # The user must still exist and be non-admin.
    assert store.is_admin("repeat@test.com") is False


def test_ensure_user_does_not_overwrite_admin_flag(
    store: SqlAlchemyPermissionStore,
) -> None:
    """Calling ``ensure_user(is_admin=False)`` after an admin was created preserves admin.

    The upsert uses ON CONFLICT DO NOTHING, so a second call with
    different is_admin must not overwrite the existing row.
    """
    store.ensure_user("local", is_admin=True)
    # Second call with default is_admin=False.
    store.ensure_user("local")

    # The admin flag must be preserved from the first call.
    assert store.is_admin("local") is True, (
        "Expected is_admin=True to be preserved. "
        "ensure_user ON CONFLICT DO NOTHING must not overwrite the admin flag."
    )


# ── list_users ───────────────────────────────────────────────────────────────


def test_list_users_returns_real_users_with_admin_flag(
    store: SqlAlchemyPermissionStore,
) -> None:
    """``list_users`` returns every real user with the admin flag set.

    Backs the OIDC/header admin user list — the analog of the
    accounts-mode ``account_store.list_users()``.
    """
    store.ensure_user("alice@test.com", is_admin=True)
    store.ensure_user("bob@test.com")

    users = {u.id: u for u in store.list_users()}
    assert set(users) == {"alice@test.com", "bob@test.com"}
    assert users["alice@test.com"].is_admin is True
    assert users["bob@test.com"].is_admin is False
    # Header/OIDC rows have no password — the Account shape must reflect that.
    assert users["bob@test.com"].has_password is False


def test_list_users_excludes_reserved_sentinels(
    store: SqlAlchemyPermissionStore,
) -> None:
    """``list_users`` hides the ``local`` and ``__public__`` sentinels.

    They aren't real, actionable actors, matching
    ``account_store.list_users()`` so the admin list is identical
    across auth modes.
    """
    store.ensure_user("local", is_admin=True)
    store.ensure_user("__public__")
    store.ensure_user("real@test.com")

    ids = {u.id for u in store.list_users()}
    assert ids == {"real@test.com"}


def test_list_users_empty(store: SqlAlchemyPermissionStore) -> None:
    """``list_users`` returns an empty list when there are no real users."""
    assert store.list_users() == []


# ── is_admin ─────────────────────────────────────────────────────────────────


def test_is_admin_true_for_admin_user(store: SqlAlchemyPermissionStore) -> None:
    """``is_admin`` returns True for a user with the admin flag set."""
    store.ensure_user("superadmin@test.com", is_admin=True)

    assert store.is_admin("superadmin@test.com") is True


def test_is_admin_false_for_nonexistent_user(store: SqlAlchemyPermissionStore) -> None:
    """``is_admin`` returns False for a user_id that does not exist in the DB.

    Must not raise -- the contract says "False for nonexistent."
    """
    assert store.is_admin("doesnotexist@test.com") is False, (
        "Expected False for a nonexistent user, not an exception."
    )


# ── has_any_grants ───────────────────────────────────────────────────────────


def test_has_any_grants_true_when_grants_exist(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """``has_any_grants`` returns True when at least one grant exists on the session."""
    _ensure_user(store, "alice@test.com")
    conv_id = _create_conversation(db_uri)

    store.grant("alice@test.com", conv_id, level=1)

    assert store.has_any_grants(conv_id) is True, (
        "Expected True after granting a permission, got False. "
        "The EXISTS query is not finding the row."
    )


def test_has_any_grants_false_when_no_grants(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """``has_any_grants`` returns False when no grants exist on the session."""
    conv_id = _create_conversation(db_uri)

    assert store.has_any_grants(conv_id) is False, (
        "Expected False for a session with no grants, got True."
    )


def test_has_any_grants_false_after_revoke(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """``has_any_grants`` returns False after the only grant is revoked.

    Verifies that revoke actually removes the row so the EXISTS query
    correctly returns False.
    """
    _ensure_user(store, "alice@test.com")
    conv_id = _create_conversation(db_uri)

    store.grant("alice@test.com", conv_id, level=1)
    store.revoke("alice@test.com", conv_id)

    assert store.has_any_grants(conv_id) is False, (
        "Expected False after revoking the only grant, got True. "
        "The revoke did not delete the row."
    )


# ── cascade delete ───────────────────────────────────────────────────────────


def test_permissions_not_auto_deleted_when_conversation_deleted(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """Without DB FK cascade, deleting a conversation leaves its permission rows intact.

    The application (delete_conversation) is responsible for explicitly
    deleting session_permissions rows when a conversation is removed.
    """
    _ensure_user(store, "alice@test.com")
    _ensure_user(store, "bob@test.com")
    conv_id = _create_conversation(db_uri)

    store.grant("alice@test.com", conv_id, level=2)
    store.grant("bob@test.com", conv_id, level=1)

    assert store.has_any_grants(conv_id) is True, "Pre-condition: grants must exist"

    # Delete the conversation directly — no FK cascade fires.
    from sqlalchemy import delete as sa_delete

    from omnigent.db.db_models import SqlConversation
    from omnigent.db.utils import get_or_create_engine, make_managed_session_maker

    engine = get_or_create_engine(db_uri)
    session_maker = make_managed_session_maker(engine)
    with session_maker() as session:
        session.execute(sa_delete(SqlConversation).where(SqlConversation.id == conv_id))

    # Grants remain — the application must clean them up explicitly.
    assert store.has_any_grants(conv_id) is True, (
        "Without FK cascade, permission rows must persist after conversation deletion."
    )


def test_cascade_delete_does_not_affect_other_sessions(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """CASCADE delete of one conversation does not remove grants on another.

    Grants on session B must survive when session A is deleted.
    """
    _ensure_user(store, "alice@test.com")
    conv_a = _create_conversation(db_uri)
    conv_b = _create_conversation(db_uri)

    store.grant("alice@test.com", conv_a, level=1)
    store.grant("alice@test.com", conv_b, level=2)

    # Delete conv_a.
    from sqlalchemy import delete as sa_delete

    from omnigent.db.db_models import SqlConversation
    from omnigent.db.utils import get_or_create_engine, make_managed_session_maker

    engine = get_or_create_engine(db_uri)
    session_maker = make_managed_session_maker(engine)
    with session_maker() as session:
        session.execute(sa_delete(SqlConversation).where(SqlConversation.id == conv_a))

    # conv_b's grant must survive.
    fetched = store.get("alice@test.com", conv_b)
    assert fetched is not None, (
        "Expected grant on conv_b to survive after deleting conv_a, but get() returned None."
    )
    assert fetched.level == 2


# ── list_conversations accessible_by filter ──────────────────────────────────


def test_list_conversations_user_with_direct_grant_sees_session(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """A user with a direct grant sees their session via ``list_conversations(accessible_by=...)``.

    The ACL filter in list_conversations must include sessions where the
    user has a direct permission row.
    """
    _ensure_user(store, "alice@test.com")
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv = conv_store.create_conversation()

    store.grant("alice@test.com", conv.id, level=2)

    page = conv_store.list_conversations(
        accessible_by="alice@test.com",
        kind=None,
    )

    # Alice has a direct grant, so the session must appear.
    conv_ids = {c.id for c in page.data}
    assert conv.id in conv_ids, (
        f"Expected conv {conv.id!r} to be visible to alice via direct grant, "
        f"but list_conversations returned {conv_ids}."
    )


def test_list_conversations_user_with_no_grants_sees_nothing(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """A user with no grants sees no sessions via ``list_conversations(accessible_by=...)``.

    The ACL filter must exclude sessions where the user has no permission row.
    """
    _ensure_user(store, "alice@test.com")
    _ensure_user(store, "bob@test.com")
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv = conv_store.create_conversation()

    # Only alice has a grant.
    store.grant("alice@test.com", conv.id, level=2)

    page = conv_store.list_conversations(
        accessible_by="bob@test.com",
        kind=None,
    )

    # Bob has no grants -- he must see nothing.
    conv_ids = {c.id for c in page.data}
    assert conv.id not in conv_ids, (
        f"Expected conv {conv.id!r} to be invisible to bob (no grant), "
        f"but list_conversations returned it."
    )


def test_list_conversations_public_only_grants_hidden_from_sidebar(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """Sessions with only a ``__public__`` grant are NOT listed for other users.

    The ``accessible_by`` filter only matches direct user grants so that
    public-only sessions don't clutter every user's sidebar.  Public
    sessions remain accessible by direct URL — they just aren't listed.
    """
    _ensure_user(store, "__public__")
    _ensure_user(store, "stranger@test.com")
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv = conv_store.create_conversation()

    store.grant("__public__", conv.id, level=1)

    page = conv_store.list_conversations(
        accessible_by="stranger@test.com",
        kind=None,
    )

    conv_ids = {c.id for c in page.data}
    assert conv.id not in conv_ids, (
        f"Expected conv {conv.id!r} to be hidden from stranger (public-only grant), "
        f"but list_conversations returned it."
    )


def test_list_conversations_multiple_users_see_correct_sessions(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """Multiple users with different grants see only their own sessions.

    Alice sees conv_a and conv_shared. Bob sees conv_b and conv_shared.
    Neither sees the other's private session.
    """
    _ensure_user(store, "alice@test.com")
    _ensure_user(store, "bob@test.com")
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv_a = conv_store.create_conversation()
    conv_b = conv_store.create_conversation()
    conv_shared = conv_store.create_conversation()

    store.grant("alice@test.com", conv_a.id, level=3)
    store.grant("bob@test.com", conv_b.id, level=3)
    store.grant("alice@test.com", conv_shared.id, level=2)
    store.grant("bob@test.com", conv_shared.id, level=1)

    alice_page = conv_store.list_conversations(
        accessible_by="alice@test.com",
        kind=None,
    )
    bob_page = conv_store.list_conversations(
        accessible_by="bob@test.com",
        kind=None,
    )

    alice_ids = {c.id for c in alice_page.data}
    bob_ids = {c.id for c in bob_page.data}

    # Alice sees conv_a and conv_shared.
    assert conv_a.id in alice_ids, "Alice must see her private session conv_a"
    assert conv_shared.id in alice_ids, "Alice must see conv_shared"
    assert conv_b.id not in alice_ids, "Alice must NOT see Bob's private session conv_b"

    # Bob sees conv_b and conv_shared.
    assert conv_b.id in bob_ids, "Bob must see his private session conv_b"
    assert conv_shared.id in bob_ids, "Bob must see conv_shared"
    assert conv_a.id not in bob_ids, "Bob must NOT see Alice's private session conv_a"


def test_list_conversations_direct_grant_required_public_alone_hidden(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """Only sessions with a direct user grant appear; public-only sessions are hidden.

    ``conv_direct`` and ``conv_both`` have Alice-specific grants and must
    appear. ``conv_public`` has only a ``__public__`` grant and must NOT
    appear — the sidebar only shows sessions the user explicitly has
    access to.
    """
    _ensure_user(store, "alice@test.com")
    _ensure_user(store, "__public__")
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv_direct = conv_store.create_conversation()
    conv_public = conv_store.create_conversation()
    conv_both = conv_store.create_conversation()

    store.grant("alice@test.com", conv_direct.id, level=2)
    store.grant("__public__", conv_public.id, level=1)
    store.grant("alice@test.com", conv_both.id, level=3)
    store.grant("__public__", conv_both.id, level=1)

    page = conv_store.list_conversations(
        accessible_by="alice@test.com",
        kind=None,
    )

    visible_ids = {c.id for c in page.data}

    assert conv_direct.id in visible_ids, "Alice must see conv_direct (direct grant)"
    assert conv_public.id not in visible_ids, (
        "Alice must NOT see conv_public (public-only, no direct grant)"
    )
    assert conv_both.id in visible_ids, (
        "Alice must see conv_both (has a direct grant alongside the public one)"
    )


# ── resolve_access ───────────────────────────────────────────────────────────


def test_resolve_access_direct_grant_only(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """``resolve_access`` reports the user's own grant and no public grant.

    Proves the bundled read returns the same data the separate
    ``is_admin`` + ``get`` calls would, so callers can derive both the
    access decision and the displayed level from one round-trip.
    """
    _ensure_user(store, "alice@test.com")
    conv_id = _create_conversation(db_uri)
    store.grant("alice@test.com", conv_id, level=2)

    resolved = store.resolve_access("alice@test.com", conv_id)

    assert resolved.is_admin is False, "alice is not an admin"
    # The user's direct grant is edit (2); no __public__ grant exists.
    assert resolved.user_grant_level == 2, (
        f"expected user_grant_level 2, got {resolved.user_grant_level}"
    )
    assert resolved.public_grant_level is None, (
        f"expected no public grant, got {resolved.public_grant_level}"
    )


def test_resolve_access_separates_user_and_public_grants(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """Both the user grant and a differing ``__public__`` grant are returned.

    This is the case that distinguishes access (satisfied by either) from
    the displayed level (prefers the user's own grant): a low user grant
    alongside a higher public grant must surface BOTH levels so the policy
    layer can apply each rule correctly.
    """
    _ensure_user(store, "alice@test.com")
    _ensure_user(store, "__public__")
    conv_id = _create_conversation(db_uri)
    store.grant("alice@test.com", conv_id, level=1)  # user: read
    store.grant("__public__", conv_id, level=3)  # public: manage

    resolved = store.resolve_access("alice@test.com", conv_id)

    assert resolved.is_admin is False
    assert resolved.user_grant_level == 1, (
        f"user's own grant must be read (1), got {resolved.user_grant_level}"
    )
    assert resolved.public_grant_level == 3, (
        f"public grant must be manage (3), got {resolved.public_grant_level}"
    )


def test_resolve_access_public_grant_only(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """A user with no own grant but a ``__public__`` grant surfaces only public.

    Pins the public-fallback path at the store layer: when the caller has
    no direct grant, ``user_grant_level`` is ``None`` while the
    ``__public__`` grant level is still reported, so the policy layer can
    allow access (and display the public level) off this single read.
    """
    _ensure_user(store, "stranger@test.com")
    _ensure_user(store, "__public__")
    conv_id = _create_conversation(db_uri)
    store.grant("__public__", conv_id, level=1)  # public: read

    resolved = store.resolve_access("stranger@test.com", conv_id)

    assert resolved.is_admin is False
    assert resolved.user_grant_level is None, (
        f"caller has no direct grant, got {resolved.user_grant_level}"
    )
    assert resolved.public_grant_level == 1, (
        f"public grant must be read (1), got {resolved.public_grant_level}"
    )


def test_session_grant_rejects_aliases_of_the_public_key(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    grantee = "__públic__"
    _ensure_user(store, grantee)
    conversation_id = _create_conversation(db_uri)

    if store._engine.dialect.name == "mysql":
        with pytest.raises(OmnigentError) as rejected:
            store.grant(grantee, conversation_id, LEVEL_READ)
        assert rejected.value.code == ErrorCode.INVALID_INPUT
        assert store.list_for_session(conversation_id)[0] == []
    else:
        store.grant(grantee, conversation_id, LEVEL_READ)
        assert store.get(grantee, conversation_id) is not None
    assert store.get(RESERVED_USER_PUBLIC, conversation_id) is None


def test_resolve_access_admin_flag(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """``resolve_access`` reflects the admin flag with no grants present.

    An admin with no explicit grant must still be reported as admin so the
    policy layer can apply the admin bypass.
    """
    store.ensure_user("root@test.com", is_admin=True)
    conv_id = _create_conversation(db_uri)

    resolved = store.resolve_access("root@test.com", conv_id)

    assert resolved.is_admin is True, "admin flag must be reported"
    assert resolved.user_grant_level is None, "admin has no explicit grant here"
    assert resolved.public_grant_level is None


def test_resolve_access_no_grants_no_admin(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """A user with no grant and no admin flag resolves to all-empty.

    This is the deny case: every field falsy so the policy layer denies
    (and the route 404s to avoid leaking session existence).
    """
    _ensure_user(store, "stranger@test.com")
    conv_id = _create_conversation(db_uri)

    resolved = store.resolve_access("stranger@test.com", conv_id)

    assert resolved.is_admin is False
    assert resolved.user_grant_level is None
    assert resolved.public_grant_level is None


def test_resolve_access_none_user(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """``resolve_access(None, ...)`` short-circuits to an all-empty snapshot.

    Unauthenticated callers never touch the DB and resolve to no access.
    """
    conv_id = _create_conversation(db_uri)

    resolved = store.resolve_access(None, conv_id)

    assert resolved.is_admin is False
    assert resolved.user_grant_level is None
    assert resolved.public_grant_level is None


@pytest.mark.parametrize(
    ("registered", "admin", "deleted"),
    [(False, False, False), (True, False, False), (True, True, False), (True, True, True)],
    ids=["external", "registered", "admin", "deleted-admin"],
)
def test_resolve_access_reads_only_three_scalars_in_one_statement(
    store: SqlAlchemyPermissionStore,
    db_uri: str,
    registered: bool,
    admin: bool,
    deleted: bool,
) -> None:
    principal = "reader@example.test"
    if registered:
        store.ensure_user(principal, is_admin=admin)
    conv_id = _create_conversation(db_uri)
    store.grant(principal, conv_id, LEVEL_EDIT)
    store.grant(RESERVED_USER_PUBLIC, conv_id, LEVEL_READ)
    if deleted:
        with Session(store._engine) as session:
            session.execute(
                update(SqlUser)
                .where(
                    SqlUser.workspace_id == current_workspace_id(),
                    SqlUser.id == principal,
                )
                .values(deleted_at=1)
            )
            session.commit()

    with recorded_statements(engines=[store._engine]) as statements:
        resolved = store.resolve_access(principal, conv_id)
        assert store.resolve_access(principal, conv_id) == resolved
    assert resolved == ResolvedAccess(
        is_admin=admin and not deleted,
        user_grant_level=LEVEL_EDIT,
        public_grant_level=LEVEL_READ,
    )
    reads = [statement for statement in statements if statement.startswith("SELECT ")]
    assert len(reads) == 1, reads
    assert "users.password_hash" not in reads[0]
    assert "users.account_generation" not in reads[0]

    store._resolve_cache_ttl_s = 0
    with workspace_scope(current_workspace_id() + 1):
        with recorded_statements(engines=[store._engine]) as statements:
            assert store.resolve_access(principal, conv_id) == ResolvedAccess(False, None, None)
    assert len([statement for statement in statements if statement.startswith("SELECT ")]) == 1


def test_resolve_access_keeps_database_principal_comparison(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    principal = "reader@example.test"
    store.ensure_user(principal, is_admin=True)
    conv_id = _create_conversation(db_uri)
    store.grant(principal, conv_id, LEVEL_EDIT)
    store.grant(RESERVED_USER_PUBLIC, conv_id, LEVEL_READ)

    case_insensitive = store._engine.dialect.name == "mysql"
    assert store.resolve_access(principal.upper(), conv_id) == ResolvedAccess(
        is_admin=case_insensitive,
        user_grant_level=LEVEL_EDIT if case_insensitive else None,
        public_grant_level=LEVEL_READ,
    )
    assert store.resolve_access(RESERVED_USER_PUBLIC, conv_id) == ResolvedAccess(
        False, LEVEL_READ, LEVEL_READ
    )
    with recorded_statements(engines=[store._engine]) as statements:
        assert store.resolve_access(None, conv_id) == ResolvedAccess(False, None, None)
    assert statements == []


# ── reassign_user_grants (local→admin migration on first-run accounts setup) ──


def test_reassign_user_grants_moves_grants_to_target(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """All of the source user's grants move to the target user.

    The single-user-local continuity case: the reserved ``local`` user's
    pre-accounts sessions are handed to the freshly-created admin.
    """
    _ensure_user(store, "local")
    conv_a = _create_conversation(db_uri)
    conv_b = _create_conversation(db_uri)
    store.grant("local", conv_a, level=2)
    store.grant("local", conv_b, level=2)

    moved = store.reassign_user_grants("local", "alice")

    assert moved == 2
    # Both sessions are now the admin's; none remain under "local".
    assert {p.conversation_id for p in store.list_for_user("alice")} == {conv_a, conv_b}
    assert store.list_for_user("local") == []
    # The destination user row was created so the FK held; reassign does not
    # set admin (that's the caller's job via ensure_user), so it's non-admin.
    assert store.is_admin("alice") is False


def test_reassign_user_grants_dedups_when_target_already_has_grant(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """A conversation the target already holds isn't duplicated; the source
    grant is dropped and not counted as moved."""
    _ensure_user(store, "local")
    _ensure_user(store, "alice")
    conv = _create_conversation(db_uri)
    store.grant("local", conv, level=2)
    store.grant("alice", conv, level=2)

    moved = store.reassign_user_grants("local", "alice")

    assert moved == 0  # already present → dropped, not moved
    assert [p.conversation_id for p in store.list_for_user("alice")] == [conv]
    assert store.list_for_user("local") == []


# ── check_access ──────────────────────────────────────────────────────────────


def test_check_access_direct_grant(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """check_access returns True when user has a direct grant at or above required level."""
    _ensure_user(store, "alice")
    conv = _create_conversation(db_uri)
    store.grant("alice", conv, level=2)

    assert store.check_access("alice", conv, required_level=1) is True
    assert store.check_access("alice", conv, required_level=2) is True
    assert store.check_access("alice", conv, required_level=3) is False


def test_check_access_public_grant_fallback(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """check_access falls back to __public__ grant when user has no direct grant."""
    from omnigent.server.auth import RESERVED_USER_PUBLIC

    _ensure_user(store, "alice")
    _ensure_user(store, RESERVED_USER_PUBLIC)
    conv = _create_conversation(db_uri)
    store.grant(RESERVED_USER_PUBLIC, conv, level=1)

    assert store.check_access("alice", conv, required_level=1) is True
    assert store.check_access("alice", conv, required_level=2) is False


def test_check_access_none_user(store: SqlAlchemyPermissionStore) -> None:
    """check_access returns False when user_id is None."""
    assert store.check_access(None, "483e55280c4ee1d3ddf0492148f9eeb5", required_level=1) is False


def test_check_access_no_grants(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """check_access returns False when user has no grants and no public access."""
    _ensure_user(store, "alice")
    conv = _create_conversation(db_uri)
    assert store.check_access("alice", conv, required_level=1) is False


# ── get_permission_level ──────────────────────────────────────────────────────


def test_get_permission_level_direct_grant(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """get_permission_level returns the user's direct grant level."""
    _ensure_user(store, "alice")
    conv = _create_conversation(db_uri)
    store.grant("alice", conv, level=3)

    assert store.get_permission_level("alice", conv) == 3


def test_get_permission_level_admin_gets_owner(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """get_permission_level returns LEVEL_OWNER for admin users."""
    from omnigent.server.auth import LEVEL_OWNER

    store.ensure_user("admin_user", is_admin=True)
    conv = _create_conversation(db_uri)

    assert store.get_permission_level("admin_user", conv) == LEVEL_OWNER


def test_get_permission_level_public_fallback(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """get_permission_level falls back to public grant when no direct grant."""
    from omnigent.server.auth import RESERVED_USER_PUBLIC

    _ensure_user(store, "alice")
    _ensure_user(store, RESERVED_USER_PUBLIC)
    conv = _create_conversation(db_uri)
    store.grant(RESERVED_USER_PUBLIC, conv, level=1)

    assert store.get_permission_level("alice", conv) == 1


def test_get_permission_level_none_user(store: SqlAlchemyPermissionStore) -> None:
    """get_permission_level returns None for None user_id."""
    assert store.get_permission_level(None, "483e55280c4ee1d3ddf0492148f9eeb5") is None


def test_get_permission_level_no_grants(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """get_permission_level returns None when no grants exist."""
    _ensure_user(store, "alice")
    conv = _create_conversation(db_uri)
    assert store.get_permission_level("alice", conv) is None


@pytest.mark.parametrize(
    ("direct", "public"),
    [(None, None), (LEVEL_EDIT, None), (None, LEVEL_MANAGE), (LEVEL_READ, LEVEL_EDIT)],
)
@pytest.mark.parametrize("ceiling", list(PublicSharingMaxLevel))
def test_get_permission_level_reads_grants_together(
    store: SqlAlchemyPermissionStore,
    db_uri: str,
    direct: int | None,
    public: int | None,
    ceiling: PublicSharingMaxLevel,
) -> None:
    user = "viewer@example.test"
    _ensure_user(store, user)
    conversation_id = _create_conversation(db_uri)
    if direct is not None:
        store.grant(user, conversation_id, direct)
    if public is not None:
        store.grant(RESERVED_USER_PUBLIC, conversation_id, public)
    levels = [value for value in (direct, min(public, ceiling.level) if public else None) if value]

    with public_sharing_policy_scope(lambda: ceiling), recorded_statements(db_uri) as statements:
        assert store.get_permission_level(user, conversation_id) == (
            max(levels) if levels else None
        )

    reads = [statement for statement in statements if statement.lstrip().startswith("SELECT")]
    assert len(reads) == 2, reads
    assert all("password_hash" not in statement for statement in reads)
    store.revoke(user, conversation_id)
    store.revoke(RESERVED_USER_PUBLIC, conversation_id)
    assert store.get_permission_level(user, conversation_id) is None


def test_get_permission_level_preserves_custom_grant_lookup(db_uri: str) -> None:
    conversation_id = _create_conversation(db_uri)

    class MappedPermissions(SqlAlchemyPermissionStore):
        def get(self, user_id: str, session_id: str) -> SessionPermission | None:
            return super().get(
                user_id, conversation_id if session_id == "session-alias" else session_id
            )

    store = MappedPermissions(db_uri)
    store.grant("viewer@example.test", conversation_id, LEVEL_EDIT)
    assert store.get_permission_level("viewer@example.test", "session-alias") == LEVEL_EDIT
    store.revoke("viewer@example.test", conversation_id)
    assert store.get_permission_level("viewer@example.test", "session-alias") is None


# ── set_admin ─────────────────────────────────────────────────────────────────


def test_set_admin_promotes_user(store: SqlAlchemyPermissionStore) -> None:
    """set_admin(user, True) makes the user an admin."""
    store.ensure_user("bob")
    assert store.is_admin("bob") is False
    store.set_admin("bob", True)
    assert store.is_admin("bob") is True


def test_set_admin_demotes_user(store: SqlAlchemyPermissionStore) -> None:
    """set_admin(user, False) removes admin status."""
    store.ensure_user("carol", is_admin=True)
    assert store.is_admin("carol") is True
    store.set_admin("carol", False)
    assert store.is_admin("carol") is False


# ── list_for_sessions (bulk) ──────────────────────────────────────────────────


@pytest.mark.parametrize("keyset", [False, True], ids=["all", "keyset"])
def test_list_for_sessions_returns_grouped_grants(
    store: SqlAlchemyPermissionStore, db_uri: str, keyset: bool
) -> None:
    """list_for_sessions returns grants grouped by conversation_id."""
    _ensure_user(store, "alice")
    _ensure_user(store, "bob")
    conv_a = _create_conversation(db_uri)
    conv_b = _create_conversation(db_uri)
    store.grant("alice", conv_a, level=2)
    store.grant("bob", conv_a, level=1)
    store.grant("alice", conv_b, level=3)

    result = store.list_for_sessions([conv_a, conv_b])
    assert len(result[conv_a]) == 2
    assert len(result[conv_b]) == 1
    assert result[conv_b][0].user_id == "alice"

    if keyset:
        conversations = SqlAlchemyConversationStore(db_uri)
        for index in range(100):
            store.grant(f"Reader-{index:03}@example.com", conv_a, LEVEL_READ)
        with recorded_statements(db_uri) as owner_statements:
            conversations.get_session_owner_bounded(conv_a)
        grants = (
            select(SqlSessionPermission.user_id, SqlSessionPermission.level)
            .where(SqlSessionPermission.workspace_id == current_workspace_id())
            .where(SqlSessionPermission.conversation_id == conv_a)
            .order_by(SqlSessionPermission.user_id)
            .limit(101)
            .subquery()
        )
        expected_owner_statement = select(
            grants.c.user_id, grants.c.level, SqlUser.deleted_at
        ).outerjoin(
            SqlUser,
            and_(
                SqlUser.workspace_id == current_workspace_id(),
                SqlUser.id == grants.c.user_id,
            ),
        )
        owner_reads = [sql for sql in owner_statements if sql.lstrip().startswith("SELECT")]
        assert owner_reads == [
            str(expected_owner_statement.compile(dialect=store._engine.dialect))
        ], owner_reads
        snapshot = conversations.get_session_owner_bounded(conv_a, include_grants=True)
        assert not snapshot.complete and snapshot.grants is not None
        with recorded_statements(db_uri) as statements:
            remaining = store.list_for_sessions(
                [conv_a, conv_b], after_user_ids={conv_a: snapshot.grants[-1].user_id}
            )
        reads = [sql for sql in statements if sql.lstrip().startswith("SELECT")]
        assert len(reads) == 1 and "NOT IN" not in reads[0], reads
        assert "session_permissions.user_id >" in reads[0]
        assert len(remaining[conv_a]) == 1
        assert remaining[conv_b] == result[conv_b]
        assert {grant.user_id for grant in remaining[conv_a]}.isdisjoint(
            grant.user_id for grant in snapshot.grants
        )
        assert {grant.user_id for grant in (*snapshot.grants, *remaining[conv_a])} == {
            grant.user_id for grant in store.list_for_sessions([conv_a])[conv_a]
        }
        for viewer in (
            "Reader-000@example.com",
            "reader-000@example.com",
            "Reader-050a@example.com",
            "zz-reader@example.com",
            remaining[conv_a][0].user_id,
        ):
            cursor_snapshot = conversations.get_session_owner_bounded(
                conv_a, include_grants=True, cursor_viewer=viewer
            )
            granted = store.get(viewer, conv_a) is not None
            with recorded_statements(db_uri) as cursor_reads:
                if granted:
                    conversations.list_conversations(
                        after=conv_a,
                        accessible_by=viewer,
                        cursor_positions={},
                        cursor_grants={conv_a: cursor_snapshot},
                    )
                else:
                    with pytest.raises(StaleCursorError):
                        conversations.list_conversations(
                            after=conv_a,
                            accessible_by=viewer,
                            cursor_positions={},
                            cursor_grants={conv_a: cursor_snapshot},
                        )
            point_reads = [
                sql
                for sql in cursor_reads
                if sql.lstrip().startswith("SELECT session_permissions.conversation_id")
                and "session_permissions.conversation_id =" in sql
            ]
            assert len(point_reads) == (cursor_snapshot.cursor_granted is None), point_reads
        return

    for user_id in {grant.user_id for grants in result.values() for grant in grants}:
        assert store.list_for_sessions([conv_a, conv_b], user_id=user_id) == {
            conversation_id: [grant for grant in grants if grant.user_id == user_id]
            for conversation_id, grants in result.items()
        }


def test_list_for_sessions_empty_input(store: SqlAlchemyPermissionStore) -> None:
    """list_for_sessions with empty list returns empty dict."""
    assert store.list_for_sessions([]) == {}


def test_list_for_sessions_no_grants(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """list_for_sessions returns empty lists for conversations with no grants."""
    conv = _create_conversation(db_uri)
    result = store.list_for_sessions([conv])
    assert result == {conv: []}


# ── resolve_access short-lived cache ──────────────────────────────────────────


def _checkout_counter(store: SqlAlchemyPermissionStore) -> tuple[list[int], object]:
    """Count pool checkouts on the store's engine.

    Attach *after* any setup writes so only the reads under test are counted.

    :returns: ``(count, detach)`` — a one-element list incremented per checkout,
        and a zero-arg callable that removes the listener.
    """
    count = [0]

    def _on_checkout(_dbapi: object, _record: object, _proxy: object) -> None:
        count[0] += 1

    event.listen(store._engine, "checkout", _on_checkout)
    return count, lambda: event.remove(store._engine, "checkout", _on_checkout)


def _assert_resolve_cache_index(store: SqlAlchemyPermissionStore) -> None:
    expected: dict[str, set[tuple[str, int, str, str | None]]] = {}
    for key in store._resolve_cache:
        expected.setdefault(key[0], set()).add(key)
    assert {
        session_id: bucket.keys
        for session_id, bucket in store._resolve_cache_keys_by_session.items()
    } == expected
    for bucket in store._resolve_cache_keys_by_session.values():
        assert 0 < len(bucket.keys) <= bucket.high_watermark < 2 * len(bucket.keys)


def test_resolve_access_caches_positive_result(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """A repeat resolve for a granted user is served from cache — no DB checkout."""
    _ensure_user(store, "alice@test.com")
    conv_id = _create_conversation(db_uri)
    store.grant("alice@test.com", conv_id, level=2)

    count, detach = _checkout_counter(store)
    try:
        first = store.resolve_access("alice@test.com", conv_id)
        second = store.resolve_access("alice@test.com", conv_id)
    finally:
        detach()

    assert first.user_grant_level == 2
    assert second == first
    assert count[0] == 1, f"second resolve must hit cache (no checkout), got {count[0]}"


def test_resolve_access_cache_keeps_workspaces_apart(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """A session id can repeat across workspaces (two imports of one external session);
    a decision cached in one isn't served in another."""
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    conv_id = _create_conversation(db_uri)
    _ensure_user(store, "alice@test.com")
    store.grant("alice@test.com", conv_id, level=4)
    with workspace_scope(7):
        SqlAlchemyConversationStore(db_uri).create_conversation(conversation_id=conv_id)
        _ensure_user(store, "alice@test.com")

    assert store.resolve_access("alice@test.com", conv_id).user_grant_level == 4
    with workspace_scope(7):
        assert store.resolve_access("alice@test.com", conv_id).user_grant_level is None
        assert not store.check_access("alice@test.com", conv_id, 1)
    # Each workspace's own decision is still cached and evicted by a write to the id.
    assert store.resolve_access("alice@test.com", conv_id).user_grant_level == 4
    _assert_resolve_cache_index(store)
    store.revoke("alice@test.com", conv_id)
    assert store.resolve_access("alice@test.com", conv_id).user_grant_level is None


def test_resolve_access_does_not_cache_no_access(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """A no-access result is never cached, so a freshly granted user is
    authorized on their very next request rather than after the TTL."""
    _ensure_user(store, "bob@test.com")
    conv_id = _create_conversation(db_uri)

    denied = store.resolve_access("bob@test.com", conv_id)
    assert denied.user_grant_level is None

    store.grant("bob@test.com", conv_id, level=1)
    # No stale "deny" is cached — the grant is visible immediately.
    granted = store.resolve_access("bob@test.com", conv_id)
    assert granted.user_grant_level == 1


def test_grant_evicts_resolve_cache(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """Re-granting at a new level evicts the cached decision."""
    _ensure_user(store, "carol@test.com")
    conv_id = _create_conversation(db_uri)
    store.grant("carol@test.com", conv_id, level=1)

    assert store.resolve_access("carol@test.com", conv_id).user_grant_level == 1
    store.grant("carol@test.com", conv_id, level=3)
    assert store.resolve_access("carol@test.com", conv_id).user_grant_level == 3


def test_revoke_evicts_resolve_cache(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """A revoke evicts the cache so the removed user is denied on the next check."""
    _ensure_user(store, "dave@test.com")
    conv_id = _create_conversation(db_uri)
    store.grant("dave@test.com", conv_id, level=2)

    assert store.resolve_access("dave@test.com", conv_id).user_grant_level == 2
    store.revoke("dave@test.com", conv_id)
    assert store.resolve_access("dave@test.com", conv_id).user_grant_level is None


def test_revoking_public_grant_evicts_all_users_for_session(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """The shared __public__ grant is session-scoped, so revoking it evicts
    every user's cached decision for that session."""
    _ensure_user(store, "erin@test.com")
    conv_id = _create_conversation(db_uri)
    store.grant(RESERVED_USER_PUBLIC, conv_id, level=1)

    # erin has no personal grant but is allowed via the public grant — cached.
    assert store.resolve_access("erin@test.com", conv_id).public_grant_level == 1
    store.revoke(RESERVED_USER_PUBLIC, conv_id)
    assert store.resolve_access("erin@test.com", conv_id).public_grant_level is None


@pytest.mark.parametrize("session_count", [1, 32])
def test_session_cache_invalidation_does_not_scan_other_sessions(
    store: SqlAlchemyPermissionStore, db_uri: str, session_count: int
) -> None:
    store._resolve_cache_clock = lambda: 0.0
    compared_sessions: list[str] = []

    class CountingSessionId(str):
        def __eq__(self, other: object) -> bool:
            compared_sessions.append(str(self))
            return super().__eq__(other)

        __hash__ = str.__hash__

    sessions = [CountingSessionId(_create_conversation(db_uri)) for _ in range(session_count)]
    for conversation_id in sessions:
        store.grant(RESERVED_USER_PUBLIC, conversation_id, LEVEL_READ)
    for conversation_id in sessions:
        assert store.resolve_access("alice", conversation_id).public_grant_level == LEVEL_READ
    target = str(sessions[0])
    assert store.resolve_access("bob", sessions[0]).public_grant_level == LEVEL_READ

    compared_sessions.clear()
    assert store.revoke(RESERVED_USER_PUBLIC, target)
    assert len(compared_sessions) <= 2
    assert all(conversation_id == target for conversation_id in compared_sessions)
    assert len(store._resolve_cache) == session_count - 1

    with recorded_statements(engines=[store._engine]) as statements:
        for conversation_id in sessions[1:]:
            assert store.resolve_access("alice", conversation_id).public_grant_level == LEVEL_READ
    assert statements == []
    for user_id in ("alice", "bob"):
        assert store.resolve_access(user_id, target).public_grant_level is None


def test_set_admin_evicts_resolve_cache(store: SqlAlchemyPermissionStore, db_uri: str) -> None:
    """Flipping the admin flag evicts cached decisions across all sessions."""
    _ensure_user(store, "frank@test.com")
    store.set_admin("frank@test.com", True)
    conv_id = _create_conversation(db_uri)

    assert store.resolve_access("frank@test.com", conv_id).is_admin is True
    store.set_admin("frank@test.com", False)
    assert store._resolve_cache_keys_by_session == {}
    assert store.resolve_access("frank@test.com", conv_id).is_admin is False


def test_resolve_access_cache_expires_after_ttl(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """Once the TTL elapses the entry is dropped and the next resolve re-reads."""
    now = [1000.0]
    store._resolve_cache_clock = lambda: now[0]
    _ensure_user(store, "grace@test.com")
    conv_id = _create_conversation(db_uri)
    store.grant("grace@test.com", conv_id, level=2)

    count, detach = _checkout_counter(store)
    try:
        store.resolve_access("grace@test.com", conv_id)  # miss → read + cache
        store.resolve_access("grace@test.com", conv_id)  # hit
        assert count[0] == 1, "within TTL the repeat must be a cache hit"
        now[0] += store._resolve_cache_ttl_s + 1.0
        assert store._resolve_cache_lookup(conv_id, "grace@test.com") is None
        assert store._resolve_cache_keys_by_session == {}
        store.resolve_access("grace@test.com", conv_id)  # expired → re-read
        assert count[0] == 2, "after TTL the entry must be re-read from the DB"
    finally:
        detach()


def test_resolve_access_cache_disabled_when_ttl_zero(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """With the cache disabled every resolve reads the DB (no staleness at all)."""
    store._resolve_cache_ttl_s = 0.0
    _ensure_user(store, "heidi@test.com")
    conv_id = _create_conversation(db_uri)
    store.grant("heidi@test.com", conv_id, level=2)

    count, detach = _checkout_counter(store)
    try:
        store.resolve_access("heidi@test.com", conv_id)
        store.resolve_access("heidi@test.com", conv_id)
    finally:
        detach()
    assert count[0] == 2, "a disabled cache must read on every call"
    assert store._resolve_cache_keys_by_session == {}


def test_reassign_user_grants_evicts_resolve_cache(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """Moving grants between users evicts both users' cached decisions."""
    _ensure_user(store, "local")
    _ensure_user(store, "alice@test.com")
    conv_id = _create_conversation(db_uri)
    store.grant("local", conv_id, level=3)

    assert store.resolve_access("local", conv_id).user_grant_level == 3  # cached
    store.reassign_user_grants("local", "alice@test.com")
    assert store._resolve_cache_keys_by_session == {}
    # The grant moved: local must be denied and alice granted, both fresh.
    assert store.resolve_access("local", conv_id).user_grant_level is None
    assert store.resolve_access("alice@test.com", conv_id).user_grant_level == 3


def test_resolve_access_cache_refuses_store_racing_a_write(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """A reader whose rows predate a revoke must not re-cache that stale positive.

    The read and the eviction are separate operations, so a resolve that read
    the old grant can finish *after* the revoke evicted. Storing then would
    keep the removed user authorized for a full TTL on the very instance that
    performed the revoke. The generation guard drops that store instead.
    """
    _ensure_user(store, "judy@test.com")
    conv_id = _create_conversation(db_uri)
    store.grant("judy@test.com", conv_id, level=2)

    original_store = store._resolve_cache_store

    def _revoke_then_store(
        conversation_id: str, user_id: str, access: object, generation: int
    ) -> None:
        """Land the revoke between this reader's DB read and its cache store."""
        store.revoke(user_id, conversation_id)
        original_store(conversation_id, user_id, access, generation)  # type: ignore[arg-type]

    store._resolve_cache_store = _revoke_then_store  # type: ignore[assignment]
    racing = store.resolve_access("judy@test.com", conv_id)
    store._resolve_cache_store = original_store  # type: ignore[assignment]

    # The read legitimately saw the pre-revoke grant...
    assert racing.user_grant_level == 2
    # ...but it must not have been cached on top of the revoke's eviction.
    assert len(store._resolve_cache) == 0, "a read racing a write must not re-poison the cache"
    assert store._resolve_cache_keys_by_session == {}
    assert store.resolve_access("judy@test.com", conv_id).user_grant_level is None


def test_resolve_access_cache_evicts_least_recently_used_over_cap(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """The LRU entry cap bounds the cache — the oldest entry is dropped and
    must be re-read, so a long-lived replica cannot grow it without limit."""
    store._resolve_cache_max_entries = 2
    _ensure_user(store, "ivan@test.com")
    # Distinct conversations so grants don't evict each other's cache entries.
    conv_a = _create_conversation(db_uri)
    conv_b = _create_conversation(db_uri)
    conv_c = _create_conversation(db_uri)
    for conv_id in (conv_a, conv_b, conv_c):
        store.grant("ivan@test.com", conv_id, level=1)

    # Populate in order a, b, c → with cap 2, conv_a (oldest) is evicted.
    for conv_id in (conv_a, conv_b, conv_c):
        store.resolve_access("ivan@test.com", conv_id)
    assert len(store._resolve_cache) == 2, "cache must not exceed its entry cap"
    assert set(store._resolve_cache_keys_by_session) == {conv_b, conv_c}

    count, detach = _checkout_counter(store)
    try:
        store.resolve_access("ivan@test.com", conv_a)  # evicted → re-read
        store.resolve_access("ivan@test.com", conv_c)  # still cached → hit
    finally:
        detach()
    assert count[0] == 1, f"only the LRU-evicted entry should re-read, got {count[0]}"


def test_resolve_cache_index_keeps_other_viewers_after_lru_eviction(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    store._resolve_cache_clock = lambda: 0.0
    store._resolve_cache_max_entries = 2
    target, other = [_create_conversation(db_uri) for _ in range(2)]
    for conversation_id in (target, other):
        store.grant(RESERVED_USER_PUBLIC, conversation_id, LEVEL_READ)
    for user_id in ("alice", "bob"):
        store.resolve_access(user_id, target)
    store.resolve_access("alice", other)

    assert {
        session_id: bucket.keys
        for session_id, bucket in store._resolve_cache_keys_by_session.items()
    } == {
        target: {(target, 0, "bob", None)},
        other: {(other, 0, "alice", None)},
    }
    _assert_resolve_cache_index(store)
    store.revoke(RESERVED_USER_PUBLIC, target)
    assert store.resolve_access("bob", target).public_grant_level is None
    with recorded_statements(engines=[store._engine]) as statements:
        assert store.resolve_access("alice", other).public_grant_level == LEVEL_READ
    assert statements == []


def test_session_cache_index_tracks_replaced_entries_and_account_generations(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    from omnigent.db.account_authority import account_authority_scope

    store._resolve_cache_clock = lambda: 0.0
    conv_id = _create_conversation(db_uri)
    store.grant(RESERVED_USER_PUBLIC, conv_id, LEVEL_READ)
    for generation in ("first", "second"):
        with account_authority_scope("alice", generation):
            access = store.resolve_access("alice", conv_id)
            # Concurrent readers can both cache the same key after their reads.
            store._resolve_cache_store(
                conv_id, "alice", access, store._resolve_cache_generation_now()
            )
    assert {
        session_id: bucket.keys
        for session_id, bucket in store._resolve_cache_keys_by_session.items()
    } == {conv_id: {(conv_id, 0, "alice", "first"), (conv_id, 0, "alice", "second")}}
    _assert_resolve_cache_index(store)
    assert len(store._resolve_cache) == 2

    store.revoke(RESERVED_USER_PUBLIC, conv_id)
    assert store._resolve_cache_keys_by_session == {}
    for generation in ("first", "second"):
        with account_authority_scope("alice", generation):
            assert store.resolve_access("alice", conv_id).public_grant_level is None


def test_resolve_cache_index_compacts_after_viewer_churn(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    store._resolve_cache_clock = lambda: 0.0
    cap = store._resolve_cache_max_entries = 2048
    sessions = [_create_conversation(db_uri) for _ in range(32)]
    for session_id in sessions:
        store.grant(RESERVED_USER_PUBLIC, session_id, LEVEL_READ)
    access = ResolvedAccess(False, None, LEVEL_READ)
    generation = store._resolve_cache_generation_now()

    for phase, session_id in enumerate(sessions):
        # Keep one viewer from each earlier session while evicting its other viewers.
        for previous in sessions[:phase]:
            assert store._resolve_cache_lookup(previous, "viewer-0") == access
        for viewer in range(cap - phase):
            store._resolve_cache_store(session_id, f"viewer-{viewer}", access, generation)
        assert len(store._resolve_cache) == cap
        _assert_resolve_cache_index(store)
        assert (
            sum(bucket.high_watermark for bucket in store._resolve_cache_keys_by_session.values())
            == cap
        )

    for session_id in sessions:
        assert store._resolve_cache_lookup(session_id, "viewer-0") == access
        sampled = store._resolve_cache_generation_now()
        assert store.revoke(RESERVED_USER_PUBLIC, session_id)
        store._resolve_cache_store(session_id, "in-flight-viewer", access, sampled)
        assert store._resolve_cache_lookup(session_id, "in-flight-viewer") is None
        assert store.resolve_access("viewer-0", session_id).public_grant_level is None
        assert session_id not in store._resolve_cache_keys_by_session
        _assert_resolve_cache_index(store)
    assert store._resolve_cache == {}
    assert store._resolve_cache_keys_by_session == {}


def test_resolve_cache_index_rebuilds_after_half_its_viewers_expire(
    store: SqlAlchemyPermissionStore,
) -> None:
    now = [0.0]
    store._resolve_cache_clock = lambda: now[0]
    session_id = uuid.uuid4().hex
    access = ResolvedAccess(False, None, LEVEL_READ)
    generation = store._resolve_cache_generation_now()
    for viewer in range(4):
        store._resolve_cache_store(session_id, f"viewer-{viewer}", access, generation)
    now[0] = 1.0
    for viewer in range(4, 8):
        store._resolve_cache_store(session_id, f"viewer-{viewer}", access, generation)
    bucket = store._resolve_cache_keys_by_session[session_id]
    original_keys = bucket.keys
    now[0] = store._resolve_cache_ttl_s

    for viewer in range(3):
        assert store._resolve_cache_lookup(session_id, f"viewer-{viewer}") is None
        assert bucket.keys is original_keys
        assert bucket.high_watermark == 8
        _assert_resolve_cache_index(store)
    assert store._resolve_cache_lookup(session_id, "viewer-3") is None
    assert bucket.keys is not original_keys
    assert bucket.high_watermark == len(bucket.keys) == 4
    _assert_resolve_cache_index(store)
    for viewer in range(4, 8):
        assert store._resolve_cache_lookup(session_id, f"viewer-{viewer}") == access

    now[0] += 1.0
    for viewer in range(4, 8):
        assert store._resolve_cache_lookup(session_id, f"viewer-{viewer}") is None
        _assert_resolve_cache_index(store)
    assert store._resolve_cache == {}
    assert store._resolve_cache_keys_by_session == {}


# ── validate_grants (default) ─────────────────────────────────────────────────


def test_validate_grants_default_keeps_order_and_creates_no_users(
    store: SqlAlchemyPermissionStore,
) -> None:
    """The base default accepts every grant in input order and writes nothing."""
    grants = [("bob@example.com", 1), ("alice@example.com", 2), ("__public__", 1)]
    assert store.validate_grants(grants) == grants
    assert store.validate_grants([]) == []
    assert store.user_exists("bob@example.com") is False


# ── scheduled task grants ────────────────────────────────────────────────────


@pytest.mark.usefixtures("wider_scheduled_task_grant_levels")
def test_scheduled_task_grant_upserts_and_revoke_removes(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """A grant overwrites its level either way, and revoke reports whether it removed one."""
    task_id = _create_scheduled_task(db_uri)
    _ensure_user(store, "alice@example.com")

    assert store.supports_scheduled_task_grants is True
    from tests._helpers.statements import recorded_statements

    # Ordinary grant admission keeps the same bounded statements when privacy checks change.
    with recorded_statements(db_uri) as statements:
        granted = store.grant_for_scheduled_task("alice@example.com", task_id, LEVEL_READ)
    assert [
        next(
            table
            for table in ("scheduled_task_shares", "scheduled_tasks", "users")
            if table in sql
        )
        for sql in statements
        if sql.startswith(("SELECT", "INSERT", "UPDATE", "DELETE"))
    ] == ["users", "scheduled_tasks", "scheduled_task_shares", "scheduled_task_shares"]
    assert granted == ScheduledTaskPermission("alice@example.com", task_id, LEVEL_READ)
    store.grant_for_scheduled_task("alice@example.com", task_id, LEVEL_EDIT)
    assert store.list_for_scheduled_task(task_id)[0][0].level == LEVEL_EDIT
    store.grant_for_scheduled_task("alice@example.com", task_id, LEVEL_READ)
    assert store.list_for_scheduled_task(task_id) == (
        [ScheduledTaskPermission("alice@example.com", task_id, LEVEL_READ)],
        None,
    )

    assert store.revoke_for_scheduled_task("alice@example.com", task_id) is True
    assert store.revoke_for_scheduled_task("alice@example.com", task_id) is False
    assert store.list_for_scheduled_task(task_id) == ([], None)


def test_list_for_scheduled_task_pages_by_user_id(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """Pages follow the exclusive user_id cursor and exclude other tasks' grants."""
    task_id, other_task_id = _create_scheduled_task(db_uri), _create_scheduled_task(db_uri)
    user_ids = [f"user{i:02d}@example.com" for i in range(5)]
    for user_id in reversed(user_ids):
        _ensure_user(store, user_id)
        store.grant_for_scheduled_task(user_id, task_id, 1)
    store.grant_for_scheduled_task("user00@example.com", other_task_id, 1)

    pages: list[list[str]] = []
    cursors: list[str | None] = []
    cursor = None
    while True:
        page, cursor = store.list_for_scheduled_task(task_id, limit=2, after_user_id=cursor)
        pages.append([grant.user_id for grant in page])
        cursors.append(cursor)
        if cursor is None:
            break
    assert pages == [user_ids[:2], user_ids[2:4], user_ids[4:]]
    assert cursors == [user_ids[1], user_ids[3], None]
    for limit in (0, -1, MAX_GRANTS_PAGE_SIZE + 1):
        with pytest.raises(OmnigentError) as caught:
            store.list_for_scheduled_task(task_id, limit=limit)
        assert caught.value.code == ErrorCode.INVALID_INPUT
    assert len(store.list_for_scheduled_task(task_id, limit=MAX_GRANTS_PAGE_SIZE)[0]) == 5


@pytest.mark.usefixtures("wider_scheduled_task_grant_levels")
def test_resolve_scheduled_task_access_returns_highest_principal_level(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """The caller's ID and groups resolve to the highest level any of them holds."""
    task_id, other_task_id = _create_scheduled_task(db_uri), _create_scheduled_task(db_uri)
    for user_id, level in (("alice@example.com", 1), ("editors", 2)):
        _ensure_user(store, user_id)
        store.grant_for_scheduled_task(user_id, task_id, level)

    assert store.resolve_scheduled_task_access(["alice@example.com", "editors"], task_id) == 2
    assert store.resolve_scheduled_task_access(["alice@example.com", "viewers"], task_id) == 1
    assert store.resolve_scheduled_task_access(["bob@example.com"], task_id) is None
    assert store.resolve_scheduled_task_access([], task_id) is None
    assert store.resolve_scheduled_task_access(["editors"], other_task_id) is None


def test_tasks_shared_with_a_caller_page_once_each_across_principals(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """Pages walk task IDs past the cursor; a task granted to two principals lists once."""
    task_ids = sorted(_create_scheduled_task(db_uri) for _ in range(5))
    other_task_id = _create_scheduled_task(db_uri)
    for user_id in ("alice@example.com", "team", "bob@example.com"):
        _ensure_user(store, user_id)
    for task_id in task_ids[:3]:
        store.grant_for_scheduled_task("alice@example.com", task_id, LEVEL_READ)
    for task_id in task_ids[2:]:
        store.grant_for_scheduled_task("team", task_id, LEVEL_READ)
    store.grant_for_scheduled_task("bob@example.com", other_task_id, LEVEL_READ)

    principals = ["team", "alice@example.com", "team"]
    pages: list[list[str]] = []
    cursors: list[str | None] = []
    cursor = None
    while True:
        page, cursor = store.list_scheduled_tasks_shared_with(
            principals, limit=2, after_scheduled_task_id=cursor
        )
        pages.append(page)
        cursors.append(cursor)
        if cursor is None:
            break
    assert pages == [task_ids[:2], task_ids[2:4], task_ids[4:]]
    assert cursors == [task_ids[1], task_ids[3], None]
    assert store.list_scheduled_tasks_shared_with(["alice@example.com"], limit=3) == (
        task_ids[:3],
        None,
    )
    assert store.list_scheduled_tasks_shared_with(["carol@example.com"]) == ([], None)
    assert store.list_scheduled_tasks_shared_with([]) == ([], None)
    for limit in (0, MAX_SHARED_SCHEDULED_TASKS_PAGE_SIZE + 1):
        with pytest.raises(OmnigentError) as caught:
            store.list_scheduled_tasks_shared_with(principals, limit=limit)
        assert caught.value.code == ErrorCode.INVALID_INPUT


def test_tasks_shared_with_a_caller_skip_deleted_tasks_without_stalling(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """A deleted or purged task's leftover grant is skipped, and the cursor moves past it."""
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    deleted, purged, live = sorted(_create_scheduled_task(db_uri) for _ in range(3))
    _ensure_user(store, "alice@example.com")
    for task_id in (deleted, purged, live):
        store.grant_for_scheduled_task("alice@example.com", task_id, LEVEL_READ)
    assert tasks.update(deleted, state="deleted")
    assert tasks.delete(purged)

    first = store.list_scheduled_tasks_shared_with(["alice@example.com"], limit=2)
    assert first == ([], purged)
    assert store.list_scheduled_tasks_shared_with(
        ["alice@example.com"], limit=2, after_scheduled_task_id=first[1]
    ) == ([live], None)


def test_tasks_shared_with_a_caller_are_scoped_to_the_workspace(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    with workspace_scope(101):
        task_id = _create_scheduled_task(db_uri)
        _ensure_user(store, "alice@example.com")
        store.grant_for_scheduled_task("alice@example.com", task_id, LEVEL_READ)

    with workspace_scope(102):
        assert store.list_scheduled_tasks_shared_with(["alice@example.com"]) == ([], None)
    with workspace_scope(101):
        assert store.list_scheduled_tasks_shared_with(["alice@example.com"]) == ([task_id], None)


def test_delete_for_scheduled_task_removes_only_that_tasks_grants(
    store: SqlAlchemyPermissionStore, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Grants go in batches that each commit on their own, until a batch comes back empty."""
    task_id, other_task_id = _create_scheduled_task(db_uri), _create_scheduled_task(db_uri)
    user_ids = [f"user{i}@example.com" for i in range(5)]
    for user_id in user_ids:
        _ensure_user(store, user_id)
        store.grant_for_scheduled_task(user_id, task_id, 1)
    store.grant_for_scheduled_task("user0@example.com", other_task_id, 1)
    monkeypatch.setattr(store, "_cleanup_batch_size", 2)
    batch_deletions: list[int] = []
    run_write_transaction = permission_module.run_write_transaction

    def recording_transaction(session_maker, operation_name, callback, **kwargs):
        result = run_write_transaction(session_maker, operation_name, callback, **kwargs)
        batch_deletions.append(result[1])
        return result

    monkeypatch.setattr(permission_module, "run_write_transaction", recording_transaction)

    assert store.delete_for_scheduled_task(task_id) == 5
    # Each committed transaction deletes at most one batch.
    assert max(batch_deletions) <= 2
    assert len([count for count in batch_deletions if count]) >= 3
    assert store.delete_for_scheduled_task(task_id) == 0
    assert store.list_for_scheduled_task(task_id) == ([], None)
    assert store.list_for_scheduled_task(other_task_id) == (
        [ScheduledTaskPermission("user0@example.com", other_task_id, 1)],
        None,
    )


def test_every_scheduled_task_is_shareable_by_default(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """Only a store that cannot keep some automation's grants reports it unshareable."""
    task_id = _create_scheduled_task(db_uri)
    assert store.scheduled_task_shareable(task_id) is True
    assert PermissionStore.scheduled_task_shareable(store, task_id) is True


def test_scheduled_task_grant_refuses_a_missing_or_deleted_task(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """A grant on a missing or deleted task would outlive it, since no foreign key cascades."""
    deleted_task_id = _create_scheduled_task(db_uri)
    assert SqlAlchemyScheduledTaskStore(db_uri).update(deleted_task_id, state="deleted")
    _ensure_user(store, "alice@example.com")

    for task_id in (uuid.uuid4().hex, deleted_task_id):
        with pytest.raises(OmnigentError) as caught:
            store.grant_for_scheduled_task("alice@example.com", task_id, 1)
        assert caught.value.code == ErrorCode.NOT_FOUND
        assert store.list_for_scheduled_task(task_id) == ([], None)


@pytest.mark.parametrize(
    ("user_id", "level", "storable"),
    [
        ("x" * 128, LEVEL_READ, True),
        ("x" * 129, LEVEL_READ, False),
        ("alice@example.com", LEVEL_EDIT, False),
        ("alice@example.com", LEVEL_OWNER, False),
        (RESERVED_USER_PUBLIC, LEVEL_READ, False),
        ("__PUBLIC__", LEVEL_READ, False),
        (RESERVED_USER_LOCAL, LEVEL_READ, False),
    ],
    ids=["widest-id", "over-wide-id", "edit", "owner-level", "public", "public-variant", "local"],
)
def test_scheduled_task_grant_refuses_what_the_store_must_not_hold(
    store: SqlAlchemyPermissionStore, db_uri: str, user_id: str, level: int, storable: bool
) -> None:
    """IDs fit the column on every engine; grants are Read only and never public or local."""
    task_id = _create_scheduled_task(db_uri)
    if storable:
        _ensure_user(store, user_id)
        store.grant_for_scheduled_task(user_id, task_id, level)
    else:
        with pytest.raises(OmnigentError) as caught:
            store.grant_for_scheduled_task(user_id, task_id, level)
        assert caught.value.code == ErrorCode.INVALID_INPUT
    assert store.list_for_scheduled_task(task_id)[0] == (
        [ScheduledTaskPermission(user_id, task_id, level)] if storable else []
    )


def test_scheduled_task_grants_follow_the_key_collation(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """MySQL's keys fold case and accents: a grantee's variant merges into one grant, and
    variants of the owner or a reserved ID are refused. An owner variant's run-session
    grant would overwrite the owner's own session grant."""
    task_id = _create_scheduled_task(db_uri, owner="alice@example.com")
    accent_variants = ["__públic__", "lócal"]
    for user_id in (
        "bob@example.com",
        "Bob@example.com",
        "alice@example.com",
        "Alice@example.com",
        *accent_variants,
    ):
        _ensure_user(store, user_id)
        try:
            store.grant_for_scheduled_task(user_id, task_id, LEVEL_READ)
        except OmnigentError as error:
            assert error.code == ErrorCode.INVALID_INPUT, error

    folds_case = store._engine.dialect.name == "mysql"
    grants, _ = store.list_for_scheduled_task(task_id)
    assert {grant.user_id for grant in grants} == (
        {"bob@example.com"}
        if folds_case
        else {"bob@example.com", "Bob@example.com", "Alice@example.com", *accent_variants}
    )
    assert store.resolve_scheduled_task_access(["BOB@example.com"], task_id) == (
        LEVEL_READ if folds_case else None
    )


def test_scheduled_task_grants_are_scoped_to_the_workspace(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    with workspace_scope(101):
        task_id = _create_scheduled_task(db_uri)
        _ensure_user(store, "alice@example.com")
        store.grant_for_scheduled_task("alice@example.com", task_id, 1)

    with workspace_scope(102):
        with pytest.raises(OmnigentError) as caught:
            store.grant_for_scheduled_task("alice@example.com", task_id, 1)
        assert caught.value.code == ErrorCode.NOT_FOUND
        assert store.list_for_scheduled_task(task_id) == ([], None)
        assert store.resolve_scheduled_task_access(["alice@example.com"], task_id) is None
        assert store.revoke_for_scheduled_task("alice@example.com", task_id) is False
        assert store.delete_for_scheduled_task(task_id) == 0

    with workspace_scope(101):
        assert store.resolve_scheduled_task_access(["alice@example.com"], task_id) == 1


def _minimal_store(**methods: object) -> PermissionStore:
    """A store implementing only the abstract methods, as no-ops unless given in *methods*."""
    stubs: dict[str, object] = {
        name: lambda self, *args, **kwargs: None for name in PermissionStore.__abstractmethods__
    }
    return type("MinimalPermissionStore", (PermissionStore,), {**stubs, **methods})("unused://")


def test_store_without_scheduled_task_grants_keeps_safe_defaults() -> None:
    """A subclass without scheduled task grants still instantiates and holds or grants none."""
    scheduled_task_methods = {
        "grant_for_scheduled_task",
        "revoke_for_scheduled_task",
        "list_for_scheduled_task",
        "resolve_scheduled_task_access",
        "delete_for_scheduled_task",
        "caller_principals",
        "list_scheduled_tasks_shared_with",
    }
    assert not scheduled_task_methods & PermissionStore.__abstractmethods__
    minimal = _minimal_store()

    assert minimal.supports_scheduled_task_grants is False
    with pytest.raises(OmnigentError) as caught:
        minimal.grant_for_scheduled_task("alice@example.com", "task", 1)
    assert caught.value.code == ErrorCode.FORBIDDEN
    assert minimal.revoke_for_scheduled_task("alice@example.com", "task") is False
    assert minimal.list_for_scheduled_task("task") == ([], None)
    assert minimal.resolve_scheduled_task_access(["alice@example.com"], "task") is None
    assert minimal.delete_for_scheduled_task("task") == 0
    # The caller alone, and no automation shared with them.
    assert minimal.caller_principals("alice@example.com") == ["alice@example.com"]
    assert minimal.list_scheduled_tasks_shared_with(["alice@example.com"]) == ([], None)


# ── workflow grants ──────────────────────────────────────────────────────────


@pytest.mark.usefixtures("wider_workflow_grant_levels")
def test_workflow_grants_upsert_page_resolve_and_revoke(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """A grant overwrites its level, pages by user_id, resolves the highest principal level,
    and revoke reports whether it removed one."""
    workflow_id, other_workflow_id = _create_workflow(db_uri), _create_workflow(db_uri)
    user_ids = [f"user{i:02d}@example.com" for i in range(5)]
    for user_id in [*reversed(user_ids), "editors"]:
        _ensure_user(store, user_id)
    assert store.supports_workflow_grants is True
    assert store.workflow_shareable(workflow_id) is True
    for user_id in reversed(user_ids):
        assert store.grant_for_workflow(user_id, workflow_id, LEVEL_READ) == WorkflowPermission(
            user_id, workflow_id, LEVEL_READ
        )
    store.grant_for_workflow("user00@example.com", other_workflow_id, LEVEL_READ)
    store.grant_for_workflow("user00@example.com", workflow_id, LEVEL_EDIT)
    store.grant_for_workflow("editors", workflow_id, LEVEL_EDIT)

    pages: list[list[str]] = []
    cursor = None
    while True:
        page, cursor = store.list_for_workflow(workflow_id, limit=2, after_user_id=cursor)
        pages.append([grant.user_id for grant in page])
        if cursor is None:
            break
    assert pages == [["editors", user_ids[0]], user_ids[1:3], user_ids[3:]]
    assert store.list_for_workflow(other_workflow_id) == (
        [WorkflowPermission("user00@example.com", other_workflow_id, LEVEL_READ)],
        None,
    )
    for limit in (0, MAX_GRANTS_PAGE_SIZE + 1):
        with pytest.raises(OmnigentError) as caught:
            store.list_for_workflow(workflow_id, limit=limit)
        assert caught.value.code == ErrorCode.INVALID_INPUT

    assert store.resolve_workflow_access(["user01@example.com", "editors"], workflow_id) == 2
    assert store.resolve_workflow_access(["user01@example.com", "viewers"], workflow_id) == 1
    assert store.resolve_workflow_access(["bob@example.com"], workflow_id) is None
    assert store.resolve_workflow_access([], workflow_id) is None

    store.grant_for_workflow("user00@example.com", workflow_id, LEVEL_READ)
    assert store.resolve_workflow_access(["user00@example.com"], workflow_id) == LEVEL_READ
    assert store.revoke_for_workflow("user00@example.com", workflow_id) is True
    assert store.revoke_for_workflow("user00@example.com", workflow_id) is False
    assert store.resolve_workflow_access(["user00@example.com"], workflow_id) is None
    assert store.resolve_workflow_access(["user00@example.com"], other_workflow_id) == 1


def test_workflows_shared_with_a_caller_page_once_each_and_skip_deleted_ones(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """Pages walk workflow IDs past the cursor; a workflow granted to two principals lists
    once, and a deleted workflow's leftover grant is skipped without stalling the cursor."""
    workflows = WorkflowStore(db_uri)
    workflow_ids = sorted(_create_workflow(db_uri) for _ in range(5))
    for user_id in ("alice@example.com", "team", "bob@example.com"):
        _ensure_user(store, user_id)
    for workflow_id in workflow_ids[:3]:
        store.grant_for_workflow("alice@example.com", workflow_id, LEVEL_READ)
    for workflow_id in workflow_ids[2:]:
        store.grant_for_workflow("team", workflow_id, LEVEL_READ)
    store.grant_for_workflow("bob@example.com", _create_workflow(db_uri), LEVEL_READ)

    principals = ["team", "alice@example.com", "team"]
    pages: list[list[str]] = []
    cursors: list[str | None] = []
    cursor = None
    while True:
        page, cursor = store.list_workflows_shared_with(
            principals, limit=2, after_workflow_id=cursor
        )
        pages.append(page)
        cursors.append(cursor)
        if cursor is None:
            break
    assert pages == [workflow_ids[:2], workflow_ids[2:4], workflow_ids[4:]]
    assert cursors == [workflow_ids[1], workflow_ids[3], None]
    assert store.list_workflows_shared_with(["carol@example.com"]) == ([], None)
    assert store.list_workflows_shared_with([]) == ([], None)
    for limit in (0, MAX_SHARED_WORKFLOWS_PAGE_SIZE + 1):
        with pytest.raises(OmnigentError) as caught:
            store.list_workflows_shared_with(principals, limit=limit)
        assert caught.value.code == ErrorCode.INVALID_INPUT

    # The grants outlive their deleted workflows until delete_for_workflow runs.
    assert workflows.delete(workflow_ids[0], user_id="owner@example.com")
    assert workflows.delete(workflow_ids[1], user_id="owner@example.com")
    first = store.list_workflows_shared_with(["alice@example.com"], limit=2)
    assert first == ([], workflow_ids[1])
    assert store.list_workflows_shared_with(
        ["alice@example.com"], limit=2, after_workflow_id=first[1]
    ) == ([workflow_ids[2]], None)


def test_delete_for_workflow_removes_only_that_workflows_grants(
    store: SqlAlchemyPermissionStore, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Grants go in batches that each commit on their own, until a batch comes back empty."""
    workflow_id, other_workflow_id = _create_workflow(db_uri), _create_workflow(db_uri)
    user_ids = [f"user{i}@example.com" for i in range(5)]
    for user_id in user_ids:
        _ensure_user(store, user_id)
        store.grant_for_workflow(user_id, workflow_id, LEVEL_READ)
    store.grant_for_workflow("user0@example.com", other_workflow_id, LEVEL_READ)
    monkeypatch.setattr(store, "_cleanup_batch_size", 2)
    batch_deletions: list[int] = []
    run_write_transaction = permission_module.run_write_transaction

    def recording_transaction(session_maker, operation_name, callback, **kwargs):
        result = run_write_transaction(session_maker, operation_name, callback, **kwargs)
        batch_deletions.append(result[1])
        return result

    monkeypatch.setattr(permission_module, "run_write_transaction", recording_transaction)

    assert store.delete_for_workflow(workflow_id) == 5
    assert max(batch_deletions) <= 2
    assert len([count for count in batch_deletions if count]) >= 3
    assert store.delete_for_workflow(workflow_id) == 0
    assert store.list_for_workflow(workflow_id) == ([], None)
    assert store.list_for_workflow(other_workflow_id) == (
        [WorkflowPermission("user0@example.com", other_workflow_id, LEVEL_READ)],
        None,
    )


def test_workflow_grant_cleanup_reads_only_the_batchs_grants(
    store: SqlAlchemyPermissionStore,
) -> None:
    """A cleanup batch reads O(batch) grant rows however many other grants the workspace has."""
    if store._engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL execution-plan regression")
    # Other workflows' grants sit on both sides of the deleted ones in key order.
    deleting = [f"{index:032x}" for index in (20_000, 20_001)]
    rows = [
        {
            "workspace_id": 0,
            "workflow_id": f"{index:032x}",
            "user_id": f"u{index % 97}",
            "level": 1,
        }
        for index in range(1_000, 41_000)
        if index not in (20_000, 20_001)
    ] + [
        {"workspace_id": 0, "workflow_id": workflow_id, "user_id": f"g{n:03d}", "level": 1}
        for workflow_id in deleting
        for n in range(80)
    ]
    with store._engine.begin() as connection:
        connection.execute(insert(SqlWorkflowShare), rows)
        connection.exec_driver_sql("ANALYZE workflow_shares")
    plans: list[str] = []

    def explain(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT workflow_shares."):
            explained = conn.exec_driver_sql("EXPLAIN ANALYZE " + statement, parameters)
            plans.append("\n".join(row[0] for row in explained))

    event.listen(store._engine, "before_cursor_execute", explain)
    try:
        with Session(store._engine) as session:
            assert (
                permission_module.delete_grants_on_workflows(session, deleting, batch_size=100)
                == 100
            )
            session.rollback()
    finally:
        event.remove(store._engine, "before_cursor_execute", explain)
    assert plans
    for plan in plans:
        # Rows each step actually read, and any a filter threw away.
        examined = [int(n) for n in re.findall(r"actual time=[\d.]+\.\.[\d.]+ rows=(\d+)", plan)]
        assert examined and max(examined) <= 100, plan
        assert "Rows Removed by Filter" not in plan, plan
    # One read per workflow: 80 grants, then the batch's last 20.
    assert len(plans) == 2, plans


@pytest.mark.parametrize(
    ("user_id", "level", "storable"),
    [
        ("x" * 128, LEVEL_READ, True),
        ("x" * 129, LEVEL_READ, False),
        ("alice@example.com", LEVEL_EDIT, False),
        ("alice@example.com", LEVEL_OWNER, False),
        (RESERVED_USER_PUBLIC, LEVEL_READ, False),
        ("__PUBLIC__", LEVEL_READ, False),
        (RESERVED_USER_LOCAL, LEVEL_READ, False),
        ("owner@example.com", LEVEL_READ, False),
    ],
    ids=[
        "widest-id",
        "over-wide-id",
        "edit",
        "owner-level",
        "public",
        "public-variant",
        "local",
        "owner",
    ],
)
def test_workflow_grant_refuses_what_the_store_must_not_hold(
    store: SqlAlchemyPermissionStore, db_uri: str, user_id: str, level: int, storable: bool
) -> None:
    """IDs fit the column on every engine; grants are Read only, never to the owner, and
    never public or local."""
    workflow_id = _create_workflow(db_uri, owner="owner@example.com")
    if storable:
        _ensure_user(store, user_id)
        store.grant_for_workflow(user_id, workflow_id, level)
    else:
        with pytest.raises(OmnigentError) as caught:
            store.grant_for_workflow(user_id, workflow_id, level)
        assert caught.value.code == ErrorCode.INVALID_INPUT
    assert store.list_for_workflow(workflow_id)[0] == (
        [WorkflowPermission(user_id, workflow_id, level)] if storable else []
    )


def test_workflow_grant_refuses_a_missing_workflow_and_follows_the_key_collation(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    """No foreign key cascades, so a grant on a missing workflow would outlive nothing.
    MySQL's keys fold case and accents: a grantee's variant merges into one grant, and
    variants of the owner or a reserved ID are refused."""
    _ensure_user(store, "alice@example.com")
    with pytest.raises(OmnigentError) as missing:
        store.grant_for_workflow("alice@example.com", uuid.uuid4().hex, LEVEL_READ)
    assert missing.value.code == ErrorCode.NOT_FOUND

    workflow_id = _create_workflow(db_uri, owner="alice@example.com")
    accent_variants = ["__públic__", "lócal"]
    for user_id in ("bob@example.com", "Bob@example.com", "Alice@example.com", *accent_variants):
        _ensure_user(store, user_id)
        try:
            store.grant_for_workflow(user_id, workflow_id, LEVEL_READ)
        except OmnigentError as error:
            assert error.code == ErrorCode.INVALID_INPUT, error
    folds_case = store._engine.dialect.name == "mysql"
    grants, _ = store.list_for_workflow(workflow_id)
    assert {grant.user_id for grant in grants} == (
        {"bob@example.com"}
        if folds_case
        else {"bob@example.com", "Bob@example.com", "Alice@example.com", *accent_variants}
    )


def test_workflow_grants_are_scoped_to_the_workspace(
    store: SqlAlchemyPermissionStore, db_uri: str
) -> None:
    with workspace_scope(101):
        workflow_id = _create_workflow(db_uri)
        _ensure_user(store, "alice@example.com")
        store.grant_for_workflow("alice@example.com", workflow_id, LEVEL_READ)

    with workspace_scope(102):
        with pytest.raises(OmnigentError) as caught:
            store.grant_for_workflow("alice@example.com", workflow_id, LEVEL_READ)
        assert caught.value.code == ErrorCode.NOT_FOUND
        assert store.list_for_workflow(workflow_id) == ([], None)
        assert store.resolve_workflow_access(["alice@example.com"], workflow_id) is None
        assert store.list_workflows_shared_with(["alice@example.com"]) == ([], None)
        assert store.revoke_for_workflow("alice@example.com", workflow_id) is False
        assert store.delete_for_workflow(workflow_id) == 0

    with workspace_scope(101):
        assert store.resolve_workflow_access(["alice@example.com"], workflow_id) == LEVEL_READ
        assert store.list_workflows_shared_with(["alice@example.com"]) == ([workflow_id], None)


def test_store_without_workflow_grants_keeps_safe_defaults() -> None:
    """A subclass without workflow grants still instantiates and holds or grants none."""
    workflow_methods = {
        "workflow_shareable",
        "grant_for_workflow",
        "revoke_for_workflow",
        "list_for_workflow",
        "resolve_workflow_access",
        "list_workflows_shared_with",
        "delete_for_workflow",
    }
    assert not workflow_methods & PermissionStore.__abstractmethods__
    minimal = _minimal_store()

    assert minimal.supports_workflow_grants is False
    assert minimal.workflow_shareable("flow") is True
    with pytest.raises(OmnigentError) as caught:
        minimal.grant_for_workflow("alice@example.com", "flow", LEVEL_READ)
    assert caught.value.code == ErrorCode.FORBIDDEN
    assert minimal.revoke_for_workflow("alice@example.com", "flow") is False
    assert minimal.list_for_workflow("flow") == ([], None)
    assert minimal.resolve_workflow_access(["alice@example.com"], "flow") is None
    assert minimal.list_workflows_shared_with(["alice@example.com"]) == ([], None)
    assert minimal.delete_for_workflow("flow") == 0
    assert minimal.deleted_accounts(["alice@example.com"]) == set()


def test_direct_session_reads_default_to_the_stores_reads() -> None:
    """A store whose reads are already direct needs no overrides; ``__public__`` stays public."""
    grant = SessionPermission("alice@example.com", "conv", LEVEL_READ)
    reads: list[tuple[object, ...]] = []

    def get(self: PermissionStore, user_id: str, conversation_id: str) -> SessionPermission:
        reads.append(("get", user_id, conversation_id))
        return grant

    def list_for_session(
        self: PermissionStore, conversation_id: str, *, limit: int, after_user_id: str | None
    ) -> tuple[list[SessionPermission], str | None]:
        reads.append(("list", conversation_id, limit, after_user_id))
        return [grant], "alice@example.com"

    store = _minimal_store(get=get, list_for_session=list_for_session)

    assert store.get_direct("alice@example.com", "conv") is grant
    assert store.list_direct_for_session("conv", limit=5, after_user_id="aaron@example.com") == (
        [grant],
        "alice@example.com",
    )
    assert store.list_direct_for_session("conv", limit=5) == ([grant], "alice@example.com")
    assert reads == [
        ("get", "alice@example.com", "conv"),
        ("list", "conv", 5, "aaron@example.com"),
        ("list", "conv", 5, None),
    ]
    assert store.public_grantees() == frozenset({RESERVED_USER_PUBLIC})


def test_conditional_write_defaults_check_only_the_sessions_own_grant() -> None:
    """Access through a group or admin rights neither blocks a grant nor is revoked."""
    effective = SessionPermission("alice@example.com", "conv", LEVEL_READ)
    writes: list[tuple[str, ...]] = []

    def grant(self: PermissionStore, user_id: str, conversation_id: str, level: int) -> None:
        writes.append(("grant", user_id, conversation_id))

    def revoke(self: PermissionStore, user_id: str, conversation_id: str) -> bool:
        writes.append(("revoke", user_id, conversation_id))
        return True

    store = _minimal_store(
        get=lambda self, user_id, conversation_id: effective,
        get_direct=lambda self, user_id, conversation_id: None,
        grant=grant,
        revoke=revoke,
    )

    assert store.grant_if_absent("alice@example.com", "conv", LEVEL_READ) is True
    assert store.revoke_if_level("alice@example.com", "conv", LEVEL_READ) is False
    assert writes == [("grant", "alice@example.com", "conv")]


@pytest.mark.parametrize(
    "user_id,with_after,case",
    [
        (user_id, with_after, case)
        for user_id in (None, "z@example.test")
        for with_after in (False, True)
        for case in ("at-limit", "over-limit", "flag-off", "sqlite")
        if case not in ("flag-off", "sqlite") or (user_id == "z@example.test" and with_after)
    ]
    + [(None, True, "mixed-cursors")],
)
@requires_sqlite_d1_simulation
def test_session_permissions_d1_bind_limit(store, db_uri, monkeypatch, user_id, with_after, case):
    """D1 bind-limit batches preserve grants and cursor filters."""
    from omnigent.server.feature_flags import Feature
    from tests._helpers.bind_limits import record_bound_statements
    from tests._helpers.import_host_harness import serving_features

    fixed = 1 + (user_id is not None)
    at_limit = (100 - fixed) // (3 if with_after else 1)
    count = 52 if case == "mixed-cursors" else at_limit + (case != "at-limit")
    conversations = SqlAlchemyConversationStore(db_uri)
    ids = [conversations.create_conversation().id for _ in range(count)]
    for user in ("a@example.test", "z@example.test"):
        store.ensure_user(user)
        for cid in ids:
            store.grant(user, cid, LEVEL_READ)
    cursor_ids = ids[::2] if case == "mixed-cursors" else ids
    after = dict.fromkeys(cursor_ids, "a@example.test") if with_after else None
    if after is not None:
        after["missing"] = "z@example.test"
    monkeypatch.setattr(
        store._engine.dialect, "name", "sqlite" if case == "sqlite" else "cloudflare_d1"
    )
    with serving_features(set()) as active:
        with record_bound_statements([store._engine]) as baseline:
            expected = store.list_for_sessions(ids, user_id=user_id, after_user_ids=after)
        if case != "flag-off":
            active.add(Feature.BOUNDED_STORE_READS)
        with record_bound_statements([store._engine]) as statements:
            actual = store.list_for_sessions(ids, user_id=user_id, after_user_ids=after)
    assert actual == expected
    assert list(actual) == ids
    for cid, grants in actual.items():
        expected_users = (
            ["z@example.test"]
            if (after and cid in after) or user_id
            else ["a@example.test", "z@example.test"]
        )
        assert sorted(grant.user_id for grant in grants) == expected_users
        assert all(grant.conversation_id == cid and grant.level == LEVEL_READ for grant in grants)
    reads = [s for s in statements if s.sql.startswith("SELECT")]
    if case == "at-limit":
        assert [(s.sql, s.parameters) for s in statements] == [
            (s.sql, s.parameters) for s in baseline
        ]
    if case in ("at-limit", "over-limit", "mixed-cursors"):
        assert max(len(s.parameters) for s in statements) <= 100
        assert len(reads) == (1 if case == "at-limit" else 2)
    else:
        assert [(s.sql, s.parameters) for s in statements] == [
            (s.sql, s.parameters) for s in baseline
        ]
        assert len(reads) == 1
