"""Tests for the accounts → OIDC identity remap.

Covers :func:`omnigent.server.identity_migration.remap_identities` and
``build_domain_mapping`` against a real SQLite database, plus the
``omnigent debug migrate-accounts-to-oidc`` CLI wrapper via Click's
``CliRunner``.

The load-bearing properties: every user-id-bearing column is repointed,
``is_admin`` survives the move, dry runs mutate nothing, grant
collisions merge to the higher level, and an existing distinct NEW id
is refused without ``--force``.
"""

from __future__ import annotations

import shutil

import pytest
from click.testing import CliRunner
from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.cli import cli
from omnigent.db.db_models import (
    SqlAccountToken,
    SqlComment,
    SqlCommentReply,
    SqlHost,
    SqlPolicy,
    SqlUser,
)
from omnigent.db.enum_codecs import (
    encode_account_token_kind,
    encode_comment_status,
    encode_host_status,
    encode_policy_scope,
    encode_policy_type,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.server import identity_migration
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.identity_migration import build_domain_mapping, remap_identities
from omnigent.server.passwords import hash_password
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.spaces.grant_store import SpaceGrantStore


def _conversation(db_uri: str) -> str:
    """Create a conversation and return its id (FK target for grants)."""
    return SqlAlchemyConversationStore(db_uri).create_conversation().id


# ── build_domain_mapping ──────────────────────────────────────────


def test_build_domain_mapping_skips_emails_and_reserved(db_uri: str) -> None:
    """Bare usernames map to ``user@domain``; emails / reserved are skipped.

    A user already keyed by email needs no remap, and the ``local`` /
    ``__public__`` sentinels must never be rewritten.
    """
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    account_store.create_user_with_password("bob", hash_password("password123"))
    account_store.create_user_with_password("carol@already.com", hash_password("password123"))
    # The "local" sentinel row is created by migrations; ensure it exists.
    SqlAlchemyPermissionStore(db_uri).ensure_user("local", is_admin=True)

    engine = get_or_create_engine(db_uri)
    mapping = build_domain_mapping(engine, "example.com")

    assert mapping == {"alice": "alice@example.com", "bob": "bob@example.com"}


def test_build_domain_mapping_strips_leading_at(db_uri: str) -> None:
    """A ``--domain @example.com`` value is tolerated (leading @ stripped)."""
    SqlAlchemyAccountStore(db_uri).create_user_with_password("alice", hash_password("password123"))
    mapping = build_domain_mapping(get_or_create_engine(db_uri), "@example.com")
    assert mapping == {"alice": "alice@example.com"}


# ── remap_identities: the core move ───────────────────────────────


def test_remap_moves_user_grant_and_admin(db_uri: str) -> None:
    """A committed remap moves the user row + grant and preserves is_admin."""
    account_store = SqlAlchemyAccountStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"), is_admin=True)
    conv_id = _conversation(db_uri)
    perm_store.grant("alice", conv_id, level=3)

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
    )

    assert report.committed is True
    # Old principal is gone; new one exists and kept admin.
    assert account_store.get_user("alice") is None
    new_user = account_store.get_user("alice@example.com")
    assert new_user is not None
    assert new_user.is_admin is True
    # The grant moved to the new id at the same level.
    moved = perm_store.get("alice@example.com", conv_id)
    assert moved is not None and moved.level == 3
    assert perm_store.get("alice", conv_id) is None


def _space_service(db_uri: str, store, user: str):  # type: ignore[no-untyped-def]
    """*user*'s space service, with the viewer the space routes would resolve."""
    from omnigent.spaces.access import PermissionStoreSpaceAccess
    from omnigent.spaces.service import SpaceService, SpaceViewer

    permissions = SpaceGrantStore(db_uri)
    registration = permissions.account_registrations([user]).get(user)
    access = PermissionStoreSpaceAccess(store, permissions)
    return SpaceService(store, access, SpaceViewer(user, registration))


def test_remap_refuses_a_user_with_spaces_and_leaves_them_reachable(db_uri: str, tmp_path) -> None:
    """Spaces live outside these tables, so a user holding them is refused, not stranded."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    accounts = SqlAlchemyAccountStore(db_uri)
    permissions = SpaceGrantStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    accounts.create_user_with_password("bob", hash_password("password123"))
    accounts.create_user_with_password("carol", hash_password("password123"))
    board = _space_service(db_uri, store, "alice").create("Synthetic board")
    _space_service(db_uri, store, "alice").pin(board["id"], {"pinned": True})
    permissions.grant_for_space("bob", board["id"], 2)

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com", "carol": "carol@example.com"},
        dry_run=False,
        space_store=store,
    )

    assert report.refused_spaces == ["alice -> alice@example.com"]
    # Carol has no space data, so her remap goes ahead in the same run.
    assert account_store_ids(db_uri) >= {"alice", "carol@example.com"}
    assert accounts.get_user("carol") is None
    # Alice keeps her space, her pin and her collaborator.
    alice = _space_service(db_uri, store, "alice")
    assert [item["id"] for item in alice.list_owned()["items"]] == [board["id"]]
    assert [item["id"] for item in alice.shelf()["pinned"]] == [board["id"]]
    assert [item["id"] for item in _space_service(db_uri, store, "bob").shared()["items"]] == [
        board["id"]
    ]


def test_remap_refuses_a_user_whose_only_shelf_entry_is_a_hidden_space(
    db_uri: str, tmp_path
) -> None:
    """A space someone shares, shown beside a session and then hidden, is still the user's
    shelf history: the user is refused, not stranded."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    accounts = SqlAlchemyAccountStore(db_uri)
    permissions = SpaceGrantStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    accounts.create_user_with_password("bob", hash_password("password123"))
    board = _space_service(db_uri, store, "bob").create("Synthetic board")
    permissions.grant_for_space("alice", board["id"], 1)
    alice = _space_service(db_uri, store, "alice")
    alice.link_session(board["id"], "a" * 32, {"linked": True})
    alice.link_session(board["id"], "a" * 32, {"linked": False})

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
        space_store=store,
    )

    assert report.refused_spaces == ["alice -> alice@example.com"]


@pytest.mark.parametrize("left", ["pinned", "shown_beside_a_session"])
def test_remap_goes_ahead_once_a_user_deleted_a_space_still_on_their_shelf(
    db_uri: str, tmp_path, left: str
) -> None:
    """Deleting the space is enough: the shelf keeping its ID strands nothing."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    alice = _space_service(db_uri, store, "alice")
    board = alice.create("Synthetic board")
    if left == "pinned":
        alice.pin(board["id"], {"pinned": True})
    else:
        alice.link_session(board["id"], "a" * 32, {"linked": True})
    alice.delete(board["id"])

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
        space_store=store,
    )

    assert report.refused_spaces == []


def test_remap_goes_ahead_once_a_user_deleted_their_spaces_and_cleared_the_shelf(
    db_uri: str, tmp_path
) -> None:
    """Following the refusal's advice works: unpinned, hidden and deleted, nothing of the
    user's is left to strand, even though the shelf keeps its emptied documents."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    alice = _space_service(db_uri, store, "alice")
    board = alice.create("Synthetic board")
    alice.pin(board["id"], {"pinned": True})

    def remap() -> list[str]:
        report = remap_identities(
            get_or_create_engine(db_uri),
            {"alice": "alice@example.com"},
            dry_run=False,
            space_store=store,
        )
        return report.refused_spaces

    assert remap() == ["alice -> alice@example.com"]
    alice.pin(board["id"], {"pinned": False})
    alice.delete(board["id"])

    assert remap() == []
    assert accounts.get_user("alice@example.com") is not None


@pytest.mark.parametrize("sessions", [49, 50, 51, 201, 260])
def test_remap_goes_ahead_after_spaces_were_shown_and_hidden_beside_many_sessions(
    db_uri: str, tmp_path, sessions: int
) -> None:
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    alice = _space_service(db_uri, store, "alice")
    board = alice.create("Synthetic board")
    for n in range(sessions):
        session_id = f"s{n:03d}" + "0" * 28
        alice.link_session(board["id"], session_id, {"linked": True})
        alice.link_session(board["id"], session_id, {"linked": False})
    alice.delete(board["id"])

    def remap(dry_run: bool) -> list[str]:
        report = remap_identities(
            get_or_create_engine(db_uri),
            {"alice": "alice@example.com"},
            dry_run=dry_run,
            space_store=store,
        )
        return report.refused_spaces

    def session_documents() -> int:
        total, cursor = 0, None
        while True:
            page = alice._shelf.list("sessions", limit=50, cursor=cursor)
            total += len(page.items)
            cursor = page.next_cursor
            if cursor is None:
                return total

    # A dry run predicts the real run, and writes nothing: the documents are still there after it.
    assert session_documents() == sessions
    assert remap(dry_run=True) == []
    assert session_documents() == sessions
    assert remap(dry_run=False) == []
    assert session_documents() == 0
    assert accounts.get_user("alice@example.com") is not None


def account_store_ids(db_uri: str) -> set[str]:
    """Every user ID in the default workspace."""
    with Session(get_or_create_engine(db_uri)) as session:
        return set(session.execute(select(SqlUser.id)).scalars())


def test_remap_repoints_comments_policies_tokens_hosts(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every user-id-bearing column is repointed, not just users/grants."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    engine = get_or_create_engine(db_uri)

    # Seed one row per referencing table keyed on "alice".
    with Session(engine) as s:
        s.add(
            SqlComment(
                id="747618b4b2dd94383e50ddf180ceddc3",
                conversation_id="8af356d908005a65f872c246158c6293",
                path="a.py",
                start_index=0,
                end_index=1,
                body="hi",
                status=encode_comment_status("draft"),
                created_at=1,
                # created_at scaled to epoch-µs, matching the store's invariant.
                updated_at=1_000_000,
                created_by="alice",
            )
        )
        s.add(
            SqlPolicy(
                id="12a6858438cb1aa1b9e00dc79bb04dd9",
                name="p",
                session_id=None,
                scope=encode_policy_scope("default"),
                created_at=1,
                type=encode_policy_type("python"),
                handler="x.y",
                created_by="alice",
            )
        )
        s.add(
            SqlAccountToken(
                id="tok_1",
                kind=encode_account_token_kind("invite"),
                user_id=None,
                created_by="alice",
                created_at=1,
                expires_at=10_000_000_000,
            )
        )
        s.add(
            SqlHost(
                user_id="alice",
                name="laptop",
                host_id="a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1",
                status=encode_host_status("offline"),
                created_at=1,
                updated_at=1,
            )
        )
        s.commit()

    from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore

    comments = SqlAlchemyCommentStore(db_uri)
    second = comments.add("8af356d908005a65f872c246158c6293", "b.py", "Why?", 0, 1)
    for index in range(4):
        comments.add_reply(
            second.id, second.conversation_id, f"Answer {index}", created_by="alice"
        )
    reply = comments.add_reply(
        "747618b4b2dd94383e50ddf180ceddc3",
        "8af356d908005a65f872c246158c6293",
        "Answer",
        created_by="alice",
    )
    assert reply is not None

    def reply_authors() -> list[str | None]:
        with Session(engine) as session:
            return sorted(session.execute(select(SqlCommentReply.created_by)).scalars(), key=str)

    # Two replies per batch: five replies take three batches.
    monkeypatch.setattr("omnigent.server.identity_migration._REPLY_AUTHOR_BATCH", 2)
    preview = remap_identities(engine, {"alice": "alice@example.com"}, dry_run=True)
    assert preview.per_table_at_least == {"comment_replies": 2}
    assert reply_authors() == ["alice"] * 5

    # Interrupt the post-commit move after its first batch commits.
    batches = 0
    real_scope = identity_migration._reply_author_scope

    def interrupt_second_batch(old_id: str) -> tuple:
        nonlocal batches
        batches += 1
        if batches == 2:
            raise RuntimeError("connection lost")
        return real_scope(old_id)

    with monkeypatch.context() as patch:
        patch.setattr(identity_migration, "_reply_author_scope", interrupt_second_batch)
        with pytest.raises(RuntimeError, match="connection lost"):
            remap_identities(engine, {"alice": "alice@example.com"}, dry_run=False)
    assert reply_authors() == ["alice"] * 3 + ["alice@example.com"] * 2

    # The old user row is gone, yet a rerun finishes the move with exact counts.
    resumed = remap_identities(engine, {"alice": "alice@example.com"}, dry_run=False)
    assert resumed.skipped_missing == ["alice"]
    assert resumed.per_table == {"comment_replies": 3}
    assert resumed.per_table_at_least == {}
    assert reply_authors() == ["alice@example.com"] * 5

    with Session(engine) as s:
        assert (
            s.get(
                SqlCommentReply, (0, reply.conversation_id, reply.comment_id, reply.id)
            ).created_by
            == "alice@example.com"
        )
        assert (
            s.get(
                SqlComment,
                (0, "8af356d908005a65f872c246158c6293", "747618b4b2dd94383e50ddf180ceddc3"),
            ).created_by
            == "alice@example.com"
        )
        assert (
            s.get(SqlPolicy, (0, "12a6858438cb1aa1b9e00dc79bb04dd9")).created_by
            == "alice@example.com"
        )
        assert s.get(SqlAccountToken, (0, "tok_1")).created_by == "alice@example.com"
        host_owners = s.execute(select(SqlHost.user_id)).scalars().all()
        assert host_owners == ["alice@example.com"]


def test_remap_refuses_host_name_collision_with_tombstone(db_uri: str) -> None:
    account_store = SqlAlchemyAccountStore(db_uri)
    for user_id in (
        "alice",
        "alice@example.com",
        "bob",
        "bob@example.com",
    ):
        account_store.create_user_with_password(user_id, hash_password("password123"))
    engine = get_or_create_engine(db_uri)
    hosts = [
        SqlHost(
            user_id="alice",
            name="old-tombstone",
            host_id="07d47e6d61e34c79a4fab73c1a1b8790",
            status=encode_host_status("offline"),
            created_at=1,
            updated_at=1,
            sandbox_provider="modal",
            sandbox_id="old-tombstone-sandbox",
            deleted_at=1,
        ),
        SqlHost(
            user_id="alice@example.com",
            name="old-tombstone",
            host_id="5a719585ea684939a0dc82fd321b8348",
            status=encode_host_status("online"),
            created_at=1,
            updated_at=1,
            sandbox_provider="modal",
            sandbox_id="new-live-sandbox",
        ),
        SqlHost(
            user_id="bob",
            name="new-tombstone",
            host_id="dfe6c207feec41cbaf6b91fafbf7a334",
            status=encode_host_status("online"),
            created_at=1,
            updated_at=1,
            sandbox_provider="modal",
            sandbox_id="old-live-sandbox",
        ),
        SqlHost(
            user_id="bob@example.com",
            name="new-tombstone",
            host_id="a017ff8f65044b01a68be30a7b4f75cc",
            status=encode_host_status("offline"),
            created_at=1,
            updated_at=1,
            sandbox_provider="modal",
            sandbox_id="new-tombstone-sandbox",
            deleted_at=1,
        ),
    ]
    expected_hosts = {
        host.host_id: (host.user_id, host.sandbox_id, host.deleted_at) for host in hosts
    }
    with Session(engine) as session:
        session.add_all(hosts)
        session.commit()

    report = remap_identities(
        engine,
        {
            "alice": "alice@example.com",
            "bob": "bob@example.com",
        },
        dry_run=False,
        force=True,
    )

    assert report.refused == [
        "alice -> alice@example.com",
        "bob -> bob@example.com",
    ]
    for user_id in ("alice", "alice@example.com", "bob", "bob@example.com"):
        assert account_store.get_user(user_id) is not None
    with Session(engine) as session:
        persisted = {
            host.host_id: (host.user_id, host.sandbox_id, host.deleted_at)
            for host in session.execute(select(SqlHost)).scalars()
        }
    assert persisted == expected_hosts


def test_dry_run_mutates_nothing_but_reports(db_uri: str) -> None:
    """A dry run reports would-change counts but leaves the DB untouched."""
    account_store = SqlAlchemyAccountStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"), is_admin=True)
    conv_id = _conversation(db_uri)
    perm_store.grant("alice", conv_id, level=3)

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=True,
    )

    assert report.committed is False
    # Report still reflects what *would* change.
    assert report.per_table.get("session_permissions") == 1
    assert report.per_table.get("users") == 1
    # But nothing actually moved.
    assert account_store.get_user("alice") is not None
    assert account_store.get_user("alice@example.com") is None
    assert perm_store.get("alice", conv_id) is not None


def test_grant_collision_merges_to_higher_level(db_uri: str) -> None:
    """When NEW already has a grant on the same conversation, levels merge to max."""
    account_store = SqlAlchemyAccountStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    account_store.create_user_with_password("alice@example.com", hash_password("password123"))
    conv_id = _conversation(db_uri)
    perm_store.grant("alice", conv_id, level=3)  # old has manage
    perm_store.grant("alice@example.com", conv_id, level=1)  # new has read

    # NEW exists distinctly → needs force to merge.
    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
        force=True,
    )

    assert report.committed is True
    merged = perm_store.get("alice@example.com", conv_id)
    assert merged is not None and merged.level == 3  # max(3, 1)
    assert perm_store.get("alice", conv_id) is None


def test_refuses_existing_new_without_force(db_uri: str) -> None:
    """Mapping onto an existing distinct NEW id is refused unless --force."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    account_store.create_user_with_password("alice@example.com", hash_password("password123"))

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
        force=False,
    )

    assert report.refused == ["alice -> alice@example.com"]
    # Both rows untouched.
    assert account_store.get_user("alice") is not None
    assert account_store.get_user("alice@example.com") is not None


def test_skipped_missing_old_user(db_uri: str) -> None:
    """An old id with no users row is recorded in skipped_missing."""
    report = remap_identities(
        get_or_create_engine(db_uri),
        {"ghost": "ghost@example.com"},
        dry_run=False,
    )
    assert report.skipped_missing == ["ghost"]
    assert report.per_table == {}


# ── CLI wrapper ───────────────────────────────────────────────────


def test_cli_dry_run_by_default(db_uri: str) -> None:
    """``migrate-to-oidc`` without --commit is a dry run that changes nothing."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"), is_admin=True)

    result = CliRunner().invoke(
        cli,
        ["debug", "migrate-accounts-to-oidc", db_uri, "--domain", "example.com"],
    )

    assert result.exit_code == 0, result.output
    assert "DRY RUN" in result.output
    assert "alice  ->  alice@example.com" in result.output
    # Surfaces the IdP-email-mismatch reminder so the operator verifies
    # the targets match what their IdP returns before committing.
    assert "must match the email your IdP returns" in result.output
    # No --commit → unchanged.
    assert account_store.get_user("alice") is not None
    assert account_store.get_user("alice@example.com") is None


def test_cli_commit_applies(db_uri: str) -> None:
    """``--commit`` applies the remap."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"), is_admin=True)

    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--commit",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "COMMITTED" in result.output
    assert account_store.get_user("alice") is None
    assert account_store.get_user("alice@example.com") is not None


def test_cli_reports_a_user_refused_for_their_spaces(db_uri: str, tmp_path) -> None:
    """``--space-dir`` names the server's spaces, and a refused user is reported."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    _space_service(db_uri, store, "alice").create("Synthetic board")

    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--space-dir",
            str(tmp_path / "spaces"),
            "--commit",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "REFUSED (has spaces" in result.output
    assert account_store.get_user("alice") is not None


@pytest.mark.parametrize("kind", ["missing", "file"])
def test_cli_refuses_a_space_dir_that_is_not_a_directory(db_uri: str, tmp_path, kind: str) -> None:
    """A mistyped ``--space-dir`` fails before anything changes, instead of skipping the
    space check and cutting a space owner off from their spaces."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    space = _space_service(db_uri, store, "alice").create("Synthetic board")
    wrong = tmp_path / "spacez"
    if kind == "file":
        wrong.write_text("not a directory")

    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--space-dir",
            str(wrong),
            "--commit",
        ],
    )

    assert result.exit_code != 0
    assert "--space-dir" in result.output
    assert account_store.get_user("alice") is not None
    assert account_store.get_user("alice@example.com") is None
    assert _space_service(db_uri, store, "alice").get(space["id"])["id"] == space["id"]
    assert not wrong.is_dir()


def test_cli_dry_run_writes_nothing_in_the_space_dir(db_uri: str, tmp_path) -> None:
    """The space check only reads: a dry run leaves the directory byte for byte as it was,
    stale index entries included."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    root = tmp_path / "spaces"
    store = LocalSpaceStore(str(root))
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("bob", hash_password("password123"))
    service = _space_service(db_uri, store, "bob")
    # A marker whose space is gone: an ordinary owner page would repair it away.
    gone = service.create("Synthetic gone")
    shutil.rmtree(root / "spaces" / gone["id"])

    def snapshot() -> dict[str, bytes]:
        return {
            str(path.relative_to(root)): path.read_bytes() if path.is_file() else b"<dir>"
            for path in sorted(root.rglob("*"))
        }

    before = snapshot()
    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--space-dir",
            str(root),
        ],
    )

    assert result.exit_code == 0, result.output
    assert snapshot() == before


def test_cli_finds_the_spaces_where_the_servers_config_keeps_them(db_uri: str, tmp_path) -> None:
    """``--config`` checks the space location the server itself uses, so a space owner
    on a server whose spaces live outside the default directory is refused."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    config = tmp_path / "server" / "config.yaml"
    config.parent.mkdir()
    config.write_text("space_location: custom-spaces\n")
    store = LocalSpaceStore(str(config.parent / "custom-spaces"))
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    space = _space_service(db_uri, store, "alice").create("Synthetic board")

    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--config",
            str(config),
            "--commit",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "REFUSED (has spaces" in result.output
    assert account_store.get_user("alice") is not None
    assert _space_service(db_uri, store, "alice").get(space["id"])["id"] == space["id"]


def test_a_retired_gadget_location_setting_warns_and_is_ignored(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """A pre-rename ``gadget_location`` setting warns and changes nothing: spaces stay
    where ``space_location`` (or the default) says, never at the old value."""
    from omnigent.cli import _default_space_location, _load_config, _space_location

    config = tmp_path / "config.yaml"
    config.write_text("gadget_location: old-gadgets\n")
    cfg = _load_config(str(config))

    with caplog.at_level("WARNING", logger="omnigent.cli"):
        default = _space_location(cfg, str(config))
        moved = _space_location(
            {"gadget_location": "old-gadgets", "space_location": "new-spaces"}, None
        )

    assert default == _default_space_location()
    assert moved == "new-spaces"
    assert (
        "gadget_location has been retired; use space_location (the old value is ignored)"
        in caplog.text
    )


@pytest.mark.parametrize("config_text", ["port: 8000\n", "space_location: missing\n"])
def test_cli_stops_when_the_config_does_not_name_an_existing_space_directory(
    db_uri: str, tmp_path, monkeypatch: pytest.MonkeyPatch, config_text: str
) -> None:
    """A config without space_location leaves the location to the server's data
    directory, which this process can't see, and a named one must exist: either way the
    command changes nothing rather than skip the check."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    # The server's data directory differs from the migration's.
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "migration-data"))
    store = LocalSpaceStore(str(tmp_path / "server-data" / "spaces"))
    config = tmp_path / "server" / "config.yaml"
    config.parent.mkdir()
    config.write_text(config_text)
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    space = _space_service(db_uri, store, "alice").create("Synthetic board")

    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--config",
            str(config),
            "--commit",
        ],
    )

    assert result.exit_code != 0
    assert "space" in result.output
    assert account_store.get_user("alice") is not None
    assert account_store.get_user("alice@example.com") is None
    assert _space_service(db_uri, store, "alice").get(space["id"])["id"] == space["id"]


@pytest.mark.parametrize("has_default_dir", [False, True], ids=["no_default", "default"])
def test_cli_without_a_space_option_works_as_before_spaces(
    db_uri: str, tmp_path, monkeypatch: pytest.MonkeyPatch, has_default_dir: bool
) -> None:
    """The command's form from before spaces still runs: it checks this machine's default
    space directory when there is one, and otherwise warns that spaces went unchecked."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    account_store.create_user_with_password("bob", hash_password("password123"))
    if has_default_dir:
        store = LocalSpaceStore(str(tmp_path / "data" / "spaces"))
        _space_service(db_uri, store, "alice").create("Synthetic board")

    result = CliRunner().invoke(
        cli,
        ["debug", "migrate-accounts-to-oidc", db_uri, "--domain", "example.com", "--commit"],
    )

    assert result.exit_code == 0, result.output
    assert account_store.get_user("bob@example.com") is not None
    if has_default_dir:
        # Alice owns a space there, so she is refused rather than cut off from it.
        assert "REFUSED (has spaces" in result.output
        assert account_store.get_user("alice") is not None
        assert "WARNING" not in result.output
    else:
        assert "space owners were not checked" in result.output
        assert account_store.get_user("alice@example.com") is not None


def test_cli_refuses_no_spaces_with_a_space_location(db_uri: str, tmp_path) -> None:
    """--no-spaces can't be combined with a location: one of them would be ignored."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--no-spaces",
            "--space-dir",
            str(tmp_path),
        ],
    )
    assert result.exit_code != 0
    assert "--no-spaces" in result.output


def test_cli_requires_a_mapping(db_uri: str) -> None:
    """With neither --domain nor --map, the command errors (nothing to do)."""
    result = CliRunner().invoke(cli, ["debug", "migrate-accounts-to-oidc", db_uri])
    assert result.exit_code != 0
    assert "nothing to migrate" in result.output


def test_cli_map_overrides_domain(db_uri: str) -> None:
    """An explicit --map pair wins over the --domain-derived mapping."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))

    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--map",
            "alice=alice@corp.com",
            "--no-spaces",
            "--commit",
        ],
    )

    assert result.exit_code == 0, result.output
    assert account_store.get_user("alice@corp.com") is not None
    assert account_store.get_user("alice@example.com") is None


@pytest.mark.parametrize("bad", ["aliceonly", "=new", "old="])
def test_cli_rejects_malformed_map(db_uri: str, bad: str) -> None:
    """``--map`` without a valid OLD=NEW shape is rejected."""
    result = CliRunner().invoke(cli, ["debug", "migrate-accounts-to-oidc", db_uri, "--map", bad])
    assert result.exit_code != 0


def test_remap_refuses_a_user_with_records_in_another_users_space(
    db_uri: str, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What they keep for other people's spaces (viewer-collection records, drafts, space
    sessions) is in their own files, under the old name; a marker their first such folder
    wrote says so in one read, without listing every space they worked on."""
    from omnigent.spaces.service import _mark_space_folders
    from omnigent.stores.space_store.local import LocalSpaceFiles, LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    registration = _space_service(db_uri, store, "alice").viewer.registration
    _mark_space_folders(store.user_files("alice", owner_registration=registration))
    listed: list[str] = []
    real = LocalSpaceFiles.list_page

    def list_page(self, path, **kwargs):  # type: ignore[no-untyped-def]
        listed.append(path)
        return real(self, path, **kwargs)

    monkeypatch.setattr(LocalSpaceFiles, "list_page", list_page)

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
        space_store=store,
    )

    assert report.refused_spaces == ["alice -> alice@example.com"]
    assert not [path for path in listed if path.startswith("spaces")]
