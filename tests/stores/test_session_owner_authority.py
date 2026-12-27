"""The session owner lookup picks the rank-sort reference's grant.

The reference ranks every live, non-public grant by level rank, so a comment grant's
stored 5 ranks below edit's 2, and only an owner grant counts with ``owner_only``.
The lookup must agree for every mix of levels and account states. A tie on rank may
go to either grantee, since the lookup leaves it to the database.
"""

from __future__ import annotations

import random
import uuid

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

LIVE, DELETED, EXTERNAL = "live", "deleted", "external"
# Grantee name -> (stored level, account state). Names share one length and use
# only lowercase letters and digits, so every collation orders them as Python does.
Grants = dict[str, tuple[int, str]]


def _ranked(grants: Grants, *, owner_only: bool) -> list[tuple[int, str]]:
    """The grantees that may be the owner, highest rank first, then by name."""
    return sorted(
        (-level_rank(level), name)
        for name, (level, state) in grants.items()
        if name != RESERVED_USER_PUBLIC
        and state != DELETED
        and (not owner_only or level == LEVEL_OWNER)
    )


def _reference(grants: Grants, *, owner_only: bool) -> str | None:
    """Rank the whole grant set: the pick the lookup must reproduce, up to a tie."""
    ranked = _ranked(grants, owner_only=owner_only)
    return ranked[0][1] if ranked else None


def _seed(db_uri: str, grants: Grants) -> tuple[SqlAlchemyConversationStore, str, dict[str, str]]:
    """Store the grants as rows, as legacy data or any writer may have left them."""
    conversations = SqlAlchemyConversationStore(db_uri)
    conv_id = conversations.create_conversation().id
    # Shared databases keep users across sessions, so each session gets its own names.
    prefix = uuid.uuid4().hex[:8]
    return conversations, conv_id, _grant(db_uri, conv_id, prefix, grants)


def _grant(db_uri: str, conv_id: str, prefix: str, grants: Grants) -> dict[str, str]:
    """Add the grants to the session, with each grantee's user row in its state."""
    permissions = SqlAlchemyPermissionStore(db_uri)
    ids = {
        name: name if name == RESERVED_USER_PUBLIC else f"{prefix}{name}@example.test"
        for name in grants
    }
    live = [
        ids[name]
        for name, (_, state) in grants.items()
        if state == LIVE and name != RESERVED_USER_PUBLIC
    ]
    for user_id in live:
        permissions.ensure_user(user_id)
    deleted = [ids[name] for name, (_, state) in grants.items() if state == DELETED]
    with get_or_create_engine(db_uri).begin() as connection:
        if live:
            # Each live grantee gets its own account generation, so a lookup that
            # returns the wrong one, or none, fails the generation checks.
            connection.execute(
                sa.update(SqlUser)
                .where(
                    SqlUser.workspace_id == current_workspace_id(),
                    SqlUser.id == sa.bindparam("live_id"),
                )
                .values(account_generation=sa.bindparam("live_generation")),
                [{"live_id": user_id, "live_generation": uuid.uuid4().hex} for user_id in live],
            )
        if deleted:
            # One statement, so a test can afford a grant budget's worth of them.
            connection.execute(
                sa.insert(SqlUser),
                [
                    {"workspace_id": current_workspace_id(), "id": user_id, "deleted_at": 1}
                    for user_id in deleted
                ],
            )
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
    return ids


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
            ranked = _ranked(grants, owner_only=owner_only)
            tied = {name for rank, name in ranked if rank == ranked[0][0]}
            expected = next((name for name in tied if ids[name] == found.user_id), expected)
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
        pytest.param({"b1": (LEVEL_OWNER, LIVE), "a1": (LEVEL_OWNER, EXTERNAL)}, id="owners-tie"),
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
            id="editors-tie",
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


def _stored_level_owner(
    db_uri: str, conv_id: str, *, owner_only: bool
) -> tuple[str, int, str | None] | None:
    """The owner by stored level alone, highest first, with no rank table."""
    query = (
        sa.select(
            SqlSessionPermission.user_id, SqlSessionPermission.level, SqlUser.account_generation
        )
        .outerjoin(
            SqlUser,
            sa.and_(
                SqlUser.workspace_id == SqlSessionPermission.workspace_id,
                SqlUser.id == SqlSessionPermission.user_id,
            ),
        )
        .where(SqlSessionPermission.workspace_id == current_workspace_id())
        .where(SqlSessionPermission.conversation_id == conv_id)
        .where(SqlSessionPermission.user_id != RESERVED_USER_PUBLIC)
        .where(SqlUser.deleted_at.is_(None))
        .order_by(SqlSessionPermission.level.desc())
        .limit(1)
    )
    if owner_only:
        query = query.where(SqlSessionPermission.level >= LEVEL_OWNER)
    with get_or_create_engine(db_uri).connect() as connection:
        row = connection.execute(query).one_or_none()
    return None if row is None else (row.user_id, row.level, row.account_generation)


def test_owner_read_orders_by_stored_level_without_comment_grants(
    db_uri: str,
) -> None:
    """Without a comment grant, ranks order grants as their stored levels do.

    So the read picks what a stored-level order picks, or a grantee tied with it on
    that level, since both leave a tie to the database.
    """
    rng = random.Random(20261224)
    names = [f"{letter}{digit}" for letter in "abcdef" for digit in "12"]
    levels = [level for level in LEVEL_RANKS if level != LEVEL_COMMENT]
    for _ in range(40):
        chosen = rng.sample([*names, RESERVED_USER_PUBLIC], rng.randint(1, 7))
        grants: Grants = {
            name: (
                rng.choice(levels),
                EXTERNAL
                if name == RESERVED_USER_PUBLIC
                else rng.choice((LIVE, DELETED, EXTERNAL)),
            )
            for name in chosen
        }
        conversations, conv_id, ids = _seed(db_uri, grants)
        for owner_only in (False, True):
            stored = _stored_level_owner(db_uri, conv_id, owner_only=owner_only)
            found = conversations.get_session_owner_authority(conv_id, owner_only=owner_only)
            context = f"grants={grants} owner_only={owner_only}"
            if stored is None:
                assert found is None, context
                continue
            assert found is not None, context
            stored_user, stored_level, stored_generation = stored
            tied = {
                ids[name]
                for name, (level, state) in grants.items()
                if level == stored_level and name != RESERVED_USER_PUBLIC and state != DELETED
            }
            assert stored_user in tied, context
            assert found.user_id in tied, context
            if found.user_id == stored_user:
                assert found.generation == stored_generation, context
