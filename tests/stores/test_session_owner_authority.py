"""The session owner lookup picks the rank-sort reference's grant from indexed seeks.

The reference ranks every live, non-public grant by level rank, the lowest user id
breaking a tie. The lookup must agree for every mix of levels and account states,
answer at any grant count, and read each level from
``ix_session_permissions_conversation_level`` without sorting.
"""

from __future__ import annotations

import random
import uuid
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import SqlSessionPermission, SqlUser, current_workspace_id
from omnigent.db.utils import get_or_create_engine
from omnigent.server.auth import (
    LEVEL_COMMENT,
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_RANKS,
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
    level_rank,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

_INDEX = "ix_session_permissions_conversation_level"
LIVE, DELETED, EXTERNAL = "live", "deleted", "external"
# Grantee name -> (stored level, account state). Names share one length and use
# only lowercase letters and digits, so every collation orders them as Python does.
Grants = dict[str, tuple[int, str]]


def _reference(grants: Grants, *, owner_only: bool) -> str | None:
    """Rank the whole grant set: the pick the indexed lookup must reproduce."""
    ranked = sorted(
        (-level_rank(level), name)
        for name, (level, state) in grants.items()
        if name != RESERVED_USER_PUBLIC
        and state != DELETED
        and (not owner_only or level == LEVEL_OWNER)
    )
    return ranked[0][1] if ranked else None


def _seed(db_uri: str, grants: Grants) -> tuple[SqlAlchemyConversationStore, str, dict[str, str]]:
    """Store the grants as rows, as legacy data or any writer may have left them."""
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    conv_id = conversations.create_conversation().id
    # Shared databases keep users across sessions, so each session gets its own names.
    prefix = uuid.uuid4().hex[:8]
    ids = {
        name: name if name == RESERVED_USER_PUBLIC else f"{prefix}{name}@example.test"
        for name in grants
    }
    for name, (_, state) in grants.items():
        if state != EXTERNAL and name != RESERVED_USER_PUBLIC:
            permissions.ensure_user(ids[name])
    deleted = [ids[name] for name, (_, state) in grants.items() if state == DELETED]
    with get_or_create_engine(db_uri).begin() as connection:
        if grants:
            connection.execute(
                sa.insert(SqlSessionPermission),
                [
                    {
                        "workspace_id": current_workspace_id(),
                        "conversation_id": conv_id,
                        "user_id": ids[name],
                        "level": level,
                    }
                    for name, (level, _) in grants.items()
                ],
            )
        if deleted:
            connection.execute(
                sa.update(SqlUser)
                .where(SqlUser.workspace_id == current_workspace_id(), SqlUser.id.in_(deleted))
                .values(deleted_at=1)
            )
    return conversations, conv_id, ids


def _generation(db_uri: str, user_id: str) -> str | None:
    with get_or_create_engine(db_uri).connect() as connection:
        return connection.execute(
            sa.select(SqlUser.account_generation).where(
                SqlUser.workspace_id == current_workspace_id(), SqlUser.id == user_id
            )
        ).scalar_one_or_none()


def _assert_matches_reference(db_uri: str, grants: Grants) -> None:
    conversations, conv_id, ids = _seed(db_uri, grants)
    for owner_only in (False, True):
        expected = _reference(grants, owner_only=owner_only)
        found = conversations.get_session_owner_authority(conv_id, owner_only=owner_only)
        context = f"grants={grants} owner_only={owner_only}"
        if expected is None:
            assert found is None, context
        else:
            assert found is not None, context
            assert found.user_id == ids[expected], context
            # An external identity has no user row and so no generation.
            assert found.generation == _generation(db_uri, ids[expected]), context
            assert found.workspace_id == current_workspace_id(), context
        assert conversations.get_session_owner(conv_id, owner_only=owner_only) == (
            None if expected is None else ids[expected]
        ), context


@pytest.mark.parametrize(
    "grants",
    [
        pytest.param({}, id="no-grants"),
        pytest.param({"a1": (LEVEL_OWNER, LIVE)}, id="owner"),
        pytest.param(
            {
                "a1": (LEVEL_MANAGE, LIVE),
                "b1": (LEVEL_EDIT, LIVE),
                "c1": (LEVEL_COMMENT, LIVE),
                "d1": (LEVEL_READ, LIVE),
                "z1": (LEVEL_OWNER, LIVE),
            },
            id="owner-sorts-after-every-lower-level",
        ),
        pytest.param(
            {"b1": (LEVEL_OWNER, LIVE), "a1": (LEVEL_OWNER, EXTERNAL)}, id="owners-tie-on-user-id"
        ),
        pytest.param(
            {"a1": (LEVEL_OWNER, DELETED), "b1": (LEVEL_OWNER, LIVE)}, id="deleted-owner-skipped"
        ),
        pytest.param(
            {"a1": (LEVEL_OWNER, EXTERNAL), "b1": (LEVEL_MANAGE, LIVE)}, id="external-owner"
        ),
        pytest.param(
            {"a1": (LEVEL_OWNER, DELETED), "b1": (LEVEL_EDIT, LIVE), "z1": (LEVEL_MANAGE, LIVE)},
            id="no-live-owner-takes-the-manager",
        ),
        pytest.param(
            {"a1": (LEVEL_MANAGE, DELETED), "b1": (LEVEL_EDIT, LIVE)}, id="deleted-manager-skipped"
        ),
        pytest.param(
            {"a1": (LEVEL_READ, LIVE), "b1": (LEVEL_COMMENT, LIVE)}, id="comment-over-read"
        ),
        pytest.param(
            {"a1": (LEVEL_COMMENT, LIVE), "b1": (LEVEL_EDIT, LIVE)}, id="edit-over-comment"
        ),
        pytest.param(
            {"b1": (LEVEL_EDIT, EXTERNAL), "a1": (LEVEL_EDIT, LIVE), "c1": (LEVEL_READ, LIVE)},
            id="editors-tie-on-user-id",
        ),
        pytest.param(
            {RESERVED_USER_PUBLIC: (LEVEL_EDIT, EXTERNAL), "z1": (LEVEL_READ, LIVE)},
            id="public-grant-is-never-the-owner",
        ),
        pytest.param({RESERVED_USER_PUBLIC: (LEVEL_READ, EXTERNAL)}, id="public-only"),
        pytest.param(
            {"a1": (LEVEL_OWNER, DELETED), "b1": (LEVEL_READ, DELETED)}, id="every-account-deleted"
        ),
    ],
)
def test_owner_matches_the_rank_sort_reference(db_uri: str, grants: Grants) -> None:
    _assert_matches_reference(db_uri, grants)


def test_owner_matches_the_rank_sort_reference_on_generated_mixes(db_uri: str) -> None:
    rng = random.Random(20261222)
    names = [f"{letter}{digit}" for letter in "abcdef" for digit in "12"]
    for _ in range(40):
        chosen = rng.sample([*names, RESERVED_USER_PUBLIC], rng.randint(1, 7))
        _assert_matches_reference(
            db_uri,
            {
                name: (
                    rng.choice(list(LEVEL_RANKS)),
                    EXTERNAL
                    if name == RESERVED_USER_PUBLIC
                    else rng.choice((LIVE, DELETED, EXTERNAL)),
                )
                for name in chosen
            },
        )


def test_owner_lookup_answers_at_any_grant_count(db_uri: str) -> None:
    # Far more grants than a bounded read takes, all sorting before the answer.
    readers = {f"r{i:05d}": (LEVEL_READ, EXTERNAL) for i in range(10_001)}
    conversations, owned, owned_ids = _seed(db_uri, {**readers, "z00000": (LEVEL_OWNER, LIVE)})
    for owner_only in (False, True):
        assert (
            conversations.get_session_owner(owned, owner_only=owner_only) == (owned_ids["z00000"])
        )

    conversations, ownerless, ownerless_ids = _seed(
        db_uri, {**readers, "z00000": (LEVEL_MANAGE, LIVE)}
    )
    assert conversations.get_session_owner(ownerless) == ownerless_ids["z00000"]
    assert conversations.get_session_owner(ownerless, owner_only=True) is None


def _explain(connection: sa.Connection, statement: str, parameters: Any) -> str:
    dialect = connection.dialect.name
    if dialect == "sqlite":
        rows = connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)
        return "\n".join(row[3] for row in rows)
    if dialect == "mysql":
        # The table format: MySQL runs a one-row derived table while planning, and
        # the tree format then shows only its result, not the access that read it.
        rows = connection.exec_driver_sql("EXPLAIN " + statement, parameters).mappings()
        return "\n".join(
            f"{row['select_type']} {row['table']} {row['type']} {row['key']} {row['Extra'] or ''}"
            for row in rows
        )
    # On a test-sized table PostgreSQL may rather sort a level's few rows than
    # walk them in index order. Pricing out every plan shape that reads a level
    # unordered leaves a sort in the plan unless the index supplies the order.
    settings = ("enable_seqscan", "enable_bitmapscan", "enable_hashjoin", "enable_sort")
    if dialect == "postgresql":
        for setting in settings:
            connection.exec_driver_sql(f"SET {setting} = off")
    try:
        rows = connection.exec_driver_sql("EXPLAIN " + statement, parameters)
        return "\n".join(str(row[0]) for row in rows)
    finally:
        if dialect == "postgresql":
            for setting in settings:
                connection.exec_driver_sql(f"RESET {setting}")


def test_each_owner_read_seeks_the_level_index(db_uri: str) -> None:
    levels = [level for level in LEVEL_RANKS if level != LEVEL_OWNER]
    # Many grants at every level below owner, and no owner, so both reads run.
    grants: Grants = {
        f"{letter}{i:03d}": (level, EXTERNAL)
        for letter, level in zip("abcd", levels, strict=True)
        for i in range(50)
    }
    conversations, ownerless, _ = _seed(db_uri, grants)
    _seed(db_uri, {**grants, "z000": (LEVEL_OWNER, EXTERNAL)})
    engine = get_or_create_engine(db_uri)
    if engine.dialect.name != "sqlite":
        # Shared test databases empty the table between tests, so its statistics
        # may still describe an empty table, which a full scan would win.
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "ANALYZE TABLE session_permissions"
                if engine.dialect.name == "mysql"
                else "ANALYZE session_permissions"
            )

    reads: list[tuple[str, Any]] = []

    def record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
        if statement.lstrip().upper().startswith("SELECT") and "session_permissions" in statement:
            reads.append((statement, parameters))

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        assert conversations.get_session_owner(ownerless) is not None
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)

    # The owner seek, then one statement with a seek per lower level.
    assert len(reads) == 2, reads
    with engine.connect() as connection:
        plans = [_explain(connection, statement, parameters) for statement, parameters in reads]
    for plan, seeks in zip(plans, (1, len(levels)), strict=True):
        assert plan.count(_INDEX) == seeks, plan
        # Each seek's equality prefix leaves user_id in index order: nothing sorts.
        assert "TEMP B-TREE" not in plan, plan
        assert "sort" not in plan.lower() and "top-k" not in plan.lower(), plan
