"""The session owner lookup picks the rank-sort reference's grant.

The reference ranks every live, non-public grant by level rank, the lowest user id
breaking a tie. The lookup must agree for every mix of levels and account states,
with comment sharing off or on.

With comment sharing off, the lookup is one read for any grants, and a tie on rank
may go to either grantee. With it on, it settles a live owner or a session with no
grants in one read, reads the lower levels' first grants and then the later pages
of levels that have one from ``ix_session_permissions_conversation_level`` without
sorting, and fails rather than answer from a lower level once it has spent its
grant budget skipping deleted and public grantees.
"""

from __future__ import annotations

import itertools
import random
import re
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
from omnigent.stores.conversation_store import sqlalchemy_store
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

_INDEX = "ix_session_permissions_conversation_level"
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
    """Rank the whole grant set: the pick the indexed lookup must reproduce."""
    ranked = _ranked(grants, owner_only=owner_only)
    return ranked[0][1] if ranked else None


def _store(db_uri: str, *, comment_sharing: bool) -> SqlAlchemyConversationStore:
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.comment_sharing_enabled = lambda: comment_sharing
    return conversations


def _seed(
    db_uri: str, grants: Grants, *, comment_sharing: bool = True
) -> tuple[SqlAlchemyConversationStore, str, dict[str, str]]:
    """Store the grants as rows, as legacy data or any writer may have left them."""
    conversations = _store(db_uri, comment_sharing=comment_sharing)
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


@pytest.fixture
def small_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pages of 2 grants and a budget of 5, so a few grants exercise both bounds."""
    monkeypatch.setattr(sqlalchemy_store, "_SESSION_OWNER_PAGE_SIZE", 2)
    monkeypatch.setattr(sqlalchemy_store, "_SESSION_OWNER_SCAN_BUDGET", 5)


def _assert_matches_reference(
    db_uri: str, grants: Grants, *, comment_sharing: bool = True
) -> None:
    conversations, conv_id, ids = _seed(db_uri, grants, comment_sharing=comment_sharing)
    for owner_only in (False, True):
        expected = _reference(grants, owner_only=owner_only)
        found = conversations.get_session_owner_authority(conv_id, owner_only=owner_only)
        context = f"grants={grants} owner_only={owner_only} comment_sharing={comment_sharing}"
        if expected is None:
            assert found is None, context
        else:
            assert found is not None, context
            if not comment_sharing:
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


_COMMENT_SHARING = pytest.mark.parametrize(
    "comment_sharing", [pytest.param(False, id="sharing-off"), pytest.param(True, id="sharing-on")]
)


@_COMMENT_SHARING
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
def test_owner_matches_the_rank_sort_reference(
    db_uri: str, grants: Grants, comment_sharing: bool
) -> None:
    _assert_matches_reference(db_uri, grants, comment_sharing=comment_sharing)


@_COMMENT_SHARING
def test_owner_matches_the_rank_sort_reference_on_generated_mixes(
    db_uri: str, comment_sharing: bool
) -> None:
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
            comment_sharing=comment_sharing,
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


@pytest.mark.usefixtures("small_budget")
@pytest.mark.parametrize(
    "grants",
    [
        pytest.param(
            {
                "a1": (LEVEL_OWNER, DELETED),
                "a2": (LEVEL_OWNER, DELETED),
                "a3": (LEVEL_OWNER, DELETED),
                "b1": (LEVEL_OWNER, LIVE),
                "a0": (LEVEL_MANAGE, LIVE),
            },
            id="pages-past-deleted-owners",
        ),
        pytest.param(
            {
                "a1": (LEVEL_OWNER, DELETED),
                "a2": (LEVEL_OWNER, DELETED),
                "a3": (LEVEL_OWNER, DELETED),
                "b1": (LEVEL_MANAGE, DELETED),
                "b2": (LEVEL_MANAGE, LIVE),
                "a0": (LEVEL_EDIT, LIVE),
            },
            id="answer-is-the-budgets-last-grant",
        ),
        pytest.param(
            {
                # However the public id collates, b1 follows two skipped grants.
                RESERVED_USER_PUBLIC: (LEVEL_EDIT, EXTERNAL),
                "a1": (LEVEL_EDIT, DELETED),
                "a2": (LEVEL_EDIT, DELETED),
                "b1": (LEVEL_EDIT, EXTERNAL),
                "a0": (LEVEL_READ, LIVE),
            },
            id="public-and-deleted-grantees-skipped-across-pages",
        ),
    ],
)
def test_owner_pages_past_skipped_grantees_within_the_budget(db_uri: str, grants: Grants) -> None:
    _assert_matches_reference(db_uri, grants)


_DELETED_OWNERS: Grants = {f"a{i}": (LEVEL_OWNER, DELETED) for i in range(1, 6)}


@pytest.mark.usefixtures("small_budget")
@pytest.mark.parametrize(
    ("grants", "owner_only_answer"),
    [
        pytest.param(
            {**_DELETED_OWNERS, "z1": (LEVEL_OWNER, LIVE), "b1": (LEVEL_MANAGE, LIVE)},
            ValueError,
            id="live-owner-past-the-budget",
        ),
        pytest.param(
            {**_DELETED_OWNERS, "b1": (LEVEL_MANAGE, LIVE)},
            ValueError,
            id="owner-level-unsettled",
        ),
        pytest.param(
            {
                "a1": (LEVEL_OWNER, DELETED),
                **{f"b{i}": (LEVEL_MANAGE, DELETED) for i in range(1, 5)},
                "c1": (LEVEL_EDIT, LIVE),
            },
            None,
            id="budget-spent-below-the-owner-level",
        ),
    ],
)
def test_owner_lookup_fails_rather_than_answer_from_a_lower_level(
    db_uri: str, grants: Grants, owner_only_answer: type[ValueError] | None
) -> None:
    conversations, conv_id, _ = _seed(db_uri, grants)
    # The reference would name a live grantee; one past the budget must not be guessed.
    assert _reference(grants, owner_only=False) is not None
    with pytest.raises(ValueError, match="budget"):
        conversations.get_session_owner_authority(conv_id)
    with pytest.raises(ValueError, match="budget"):
        conversations.get_session_owner(conv_id)
    if owner_only_answer is None:
        # The owner level fit in the budget, so an owner-only read still settles.
        assert _reference(grants, owner_only=True) is None
        assert conversations.get_session_owner_authority(conv_id, owner_only=True) is None
    else:
        with pytest.raises(owner_only_answer, match="budget"):
            conversations.get_session_owner_authority(conv_id, owner_only=True)


def test_owner_lookup_budget_counts_every_grant_it_reads(db_uri: str) -> None:
    budget = sqlalchemy_store._SESSION_OWNER_SCAN_BUDGET
    conversations = _store(db_uri, comment_sharing=True)
    conv_id = conversations.create_conversation().id
    prefix = uuid.uuid4().hex[:8]
    # Deleted owners sorting before the live owner fill all but the budget's last grant.
    ids = _grant(
        db_uri,
        conv_id,
        prefix,
        {
            **{f"d{i:05d}": (LEVEL_OWNER, DELETED) for i in range(budget - 1)},
            "z00000": (LEVEL_OWNER, LIVE),
            "a00000": (LEVEL_MANAGE, LIVE),
        },
    )
    assert conversations.get_session_owner(conv_id) == ids["z00000"]
    assert conversations.get_session_owner(conv_id, owner_only=True) == ids["z00000"]

    # One more deleted owner moves the live owner past the budget.
    _grant(db_uri, conv_id, prefix, {f"d{budget - 1:05d}": (LEVEL_OWNER, DELETED)})
    for owner_only in (False, True):
        with pytest.raises(ValueError, match="budget"):
            conversations.get_session_owner_authority(conv_id, owner_only=owner_only)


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


def _owner_reads(
    db_uri: str,
    conversations: SqlAlchemyConversationStore,
    conv_id: str,
    *,
    owner_only: bool = False,
) -> tuple[str | None, list[tuple[str, Any]]]:
    """The session's owner, with the grant reads that found it."""
    engine = get_or_create_engine(db_uri)
    reads: list[tuple[str, Any]] = []

    def record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
        if statement.lstrip().upper().startswith("SELECT") and "session_permissions" in statement:
            reads.append((statement, parameters))

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        return conversations.get_session_owner(conv_id, owner_only=owner_only), reads
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)


def test_each_owner_read_seeks_the_level_index(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sqlalchemy_store, "_SESSION_OWNER_PAGE_SIZE", 5)
    levels = sorted((level for level in LEVEL_RANKS if level != LEVEL_OWNER), key=level_rank)
    # Many grants at every level below owner, and no owner. The first seven
    # managers are deleted, so the manager level takes two keyset pages.
    # Managers sort first, so the other levels' grants follow the keyset cursor:
    # a range from it on the primary key or the conversation index reads them
    # too, and only the level index reads the managers alone.
    grants: Grants = {
        f"{letter}{i:03d}": (level, DELETED if level == LEVEL_MANAGE and i < 7 else EXTERNAL)
        for letter, level in zip("abcd", reversed(levels), strict=True)
        for i in range(50)
    }
    conversations, ownerless, ids = _seed(db_uri, grants)
    _, owned, owned_ids = _seed(db_uri, {**grants, "z000": (LEVEL_OWNER, EXTERNAL)})
    ungranted = conversations.create_conversation().id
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

    # A live first owner grant, and a session with no grants, are settled by the
    # first read alone, whatever other grants the session has.
    owner, owned_reads = _owner_reads(db_uri, conversations, owned)
    assert owner == owned_ids["z000"]
    assert len(owned_reads) == 1, owned_reads
    no_owner, ungranted_reads = _owner_reads(db_uri, conversations, ungranted)
    assert no_owner is None
    assert len(ungranted_reads) == 1, ungranted_reads

    manager = next(f"a{i:03d}" for i in range(50) if grants[f"a{i:03d}"][1] != DELETED)
    answer, reads = _owner_reads(db_uri, conversations, ownerless)
    assert answer == ids[manager]
    # The first read finds no owner grant, and the session's first grant: a
    # reader's, the lowest stored level. The second read takes the manager, editor
    # and commenter levels' first grants and finds a deleted first manager. So only
    # the manager level is paged, from after that grant: a full page of deleted
    # managers, then the page with the answer.
    assert len(reads) == 4, reads
    # keyset_after writes the cursor as `(session_permissions.user_id) > (?)`, bare on MySQL.
    cursor = re.compile(r"\(?session_permissions\.user_id\)? >")
    assert [bool(cursor.search(statement)) for statement, _ in reads] == [
        False,
        False,
        True,
        True,
    ], reads
    # The first page starts after the second read's manager.
    first_page = reads[2][1]
    cursors = first_page.values() if isinstance(first_page, dict) else first_page
    assert ids["a000"] in cursors, reads
    # The session with no grants has an empty range on either index, so its plan
    # isn't checked: MySQL may then seek its owner level on the conversation index.
    every_read = [*owned_reads, *reads]
    with engine.connect() as connection:
        plans = [
            _explain(connection, statement, parameters) for statement, parameters in every_read
        ]
    # Two seeks in each first read, one per lower level still unread in the
    # second, then one per page.
    for plan, seeks in zip(plans, [2, 2, 3, 1, 1], strict=True):
        assert plan.count(_INDEX) == seeks, plan
        # Each seek's equality prefix leaves user_id in index order: nothing sorts.
        assert "TEMP B-TREE" not in plan, plan
        assert "sort" not in plan.lower() and "top-k" not in plan.lower(), plan


def test_owner_lookup_reads_no_level_below_the_lowest_stored(db_uri: str) -> None:
    """A level stored below the session's lowest grant has none, so it isn't read.

    Stored levels don't follow rank: a commenter's is stored above every other.
    """
    # The first read's lowest grant is a live commenter's. No other level below
    # owner is stored at or above it, so nothing more is read.
    conversations, commented, ids = _seed(db_uri, {"c000": (LEVEL_COMMENT, LIVE)})
    owner, reads = _owner_reads(db_uri, conversations, commented)
    assert owner == ids["c000"]
    assert len(reads) == 1, reads
    # A deleted editor's is the lowest grant, so the second read takes only the
    # manager and commenter levels' first grants, not the reader level's. The
    # editor level is then paged after its deleted grant, and the commenter answers.
    conversations, edited, ids = _seed(
        db_uri, {"e000": (LEVEL_EDIT, DELETED), "c000": (LEVEL_COMMENT, LIVE)}
    )
    owner, reads = _owner_reads(db_uri, conversations, edited)
    assert owner == ids["c000"]
    assert len(reads) == 3, reads
    assert reads[1][0].upper().count("UNION ALL") == 1, reads


@pytest.mark.parametrize(
    ("grants", "reads_with_sharing_on"),
    [
        pytest.param({"a1": (LEVEL_OWNER, LIVE), "b1": (LEVEL_READ, LIVE)}, 1, id="owner"),
        pytest.param({"a1": (LEVEL_READ, LIVE)}, 2, id="ownerless-reader"),
        pytest.param({}, 1, id="no-grants"),
        pytest.param(
            {"a1": (LEVEL_COMMENT, LIVE), "b1": (LEVEL_READ, LIVE)}, 2, id="ownerless-commenter"
        ),
        pytest.param(
            {"a1": (LEVEL_COMMENT, LIVE), "b1": (LEVEL_EDIT, LIVE)}, 2, id="editor-over-commenter"
        ),
        pytest.param(
            {"a1": (LEVEL_COMMENT, LIVE), "z1": (LEVEL_OWNER, LIVE)}, 1, id="owner-over-commenter"
        ),
        pytest.param(
            {"a1": (LEVEL_OWNER, DELETED), "b1": (LEVEL_OWNER, LIVE)}, 2, id="deleted-first-owner"
        ),
        pytest.param(
            {"a1": (LEVEL_READ, DELETED), "b1": (LEVEL_READ, LIVE)}, 3, id="deleted-first-reader"
        ),
        pytest.param(
            {RESERVED_USER_PUBLIC: (LEVEL_EDIT, EXTERNAL), "z1": (LEVEL_READ, LIVE)},
            3,
            id="public-grant-first",
        ),
    ],
)
def test_owner_read_count_with_comment_sharing_off_and_on(
    db_uri: str, grants: Grants, reads_with_sharing_on: int
) -> None:
    """With comment sharing off, any grants take one read; with it on, the bounded reads."""
    for comment_sharing, owner_only in itertools.product((False, True), (False, True)):
        conversations, conv_id, ids = _seed(db_uri, grants, comment_sharing=comment_sharing)
        owner, reads = _owner_reads(db_uri, conversations, conv_id, owner_only=owner_only)
        expected = _reference(grants, owner_only=owner_only)
        context = (comment_sharing, owner_only, reads)
        assert owner == (None if expected is None else ids[expected]), context
        # An owner-only read with comment sharing on pages the owner level alone, in one page here.
        expected_reads = reads_with_sharing_on if comment_sharing and not owner_only else 1
        assert len(reads) == expected_reads, context


@pytest.mark.usefixtures("small_budget")
def test_owner_read_with_comment_sharing_off_has_no_grant_budget(db_uri: str) -> None:
    # More deleted owners sort before the live one than the bounded reads may skip.
    grants: Grants = {**_DELETED_OWNERS, "z1": (LEVEL_OWNER, LIVE), "b1": (LEVEL_MANAGE, LIVE)}
    conversations, conv_id, ids = _seed(db_uri, grants, comment_sharing=False)
    for owner_only in (False, True):
        owner, reads = _owner_reads(db_uri, conversations, conv_id, owner_only=owner_only)
        assert owner == ids["z1"]
        assert len(reads) == 1, reads
    conversations.comment_sharing_enabled = lambda: True
    with pytest.raises(ValueError, match="budget"):
        conversations.get_session_owner(conv_id)


@pytest.mark.usefixtures("small_budget")
def test_owner_read_without_a_comment_sharing_gate_reads_as_with_it_off(db_uri: str) -> None:
    # Past the budget for the bounded reads, as in the test above.
    grants: Grants = {**_DELETED_OWNERS, "z1": (LEVEL_OWNER, LIVE), "b1": (LEVEL_MANAGE, LIVE)}
    _, conv_id, ids = _seed(db_uri, grants, comment_sharing=False)
    ungated = SqlAlchemyConversationStore(db_uri)
    assert ungated.comment_sharing_enabled is None
    for owner_only in (False, True):
        owner, reads = _owner_reads(db_uri, ungated, conv_id, owner_only=owner_only)
        assert owner == ids["z1"]
        assert len(reads) == 1, reads
    found = ungated.get_session_owner_authority(conv_id)
    assert found is not None
    assert found.generation is not None
    assert found.generation == _generation(db_uri, ids["z1"])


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


def test_owner_read_with_comment_sharing_off_orders_by_stored_level_without_comment_grants(
    db_uri: str,
) -> None:
    """Without a comment grant, ranks order grants as their stored levels do.

    So with comment sharing off, the one-statement read picks what a stored-level order
    picks, or a grantee tied with it on that level, since both leave a tie to the database.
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
        conversations, conv_id, ids = _seed(db_uri, grants, comment_sharing=False)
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
