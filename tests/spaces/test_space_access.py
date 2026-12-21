"""PermissionStoreSpaceAccess: owners, grant levels, groups and deleted owners."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ
from omnigent.server.session_sharing import LEVEL_SPACE_TEMPLATE
from omnigent.spaces.access import (
    FULL_ACCESS,
    NO_ACCESS,
    PermissionStoreSpaceAccess,
    SharedPage,
    SpacePermissions,
    workspace_registrations,
)
from omnigent.spaces.accounts import DeletedAccountSpaces
from omnigent.spaces.service import SpaceService, SpaceViewer
from omnigent.stores.space_store import NotFound
from omnigent.stores.space_store.local import LocalSpaceStore
from tests.spaces.grant_store import SpaceGrantStore

ALICE, BOB, CAROL = "alice@example.com", "bob@example.com", "carol@example.com"


class _GroupStore(SpaceGrantStore):
    """Carol belongs to ``team``; a deployment's directory would answer this."""

    deleted: frozenset[str] = frozenset()

    def caller_principals(self, user_id: str) -> list[str]:
        return [user_id, "team"] if user_id == CAROL else [user_id]

    def deleted_accounts(self, user_ids: Sequence[str]) -> set[str]:
        return {user_id for user_id in user_ids if user_id in self.deleted}


@pytest.fixture()
def setup(db_uri: str, tmp_path: Path) -> tuple[LocalSpaceStore, _GroupStore]:
    grants = _GroupStore(db_uri)
    for user in (BOB, CAROL, "team"):
        grants.ensure_user(user)
    return LocalSpaceStore(str(tmp_path)), grants


@pytest.mark.parametrize(
    ("level", "expected"),
    [
        (LEVEL_SPACE_TEMPLATE, SpacePermissions(use_template=True)),
        (LEVEL_READ, SpacePermissions(read=True, use_template=True)),
        (
            LEVEL_EDIT,
            SpacePermissions(read=True, write_data=True, publish=True, use_template=True),
        ),
        (LEVEL_MANAGE, FULL_ACCESS),
    ],
)
def test_grant_levels_map_to_space_permissions(
    setup: tuple[LocalSpaceStore, _GroupStore], level: int, expected: SpacePermissions
) -> None:
    store, grants = setup
    access = PermissionStoreSpaceAccess(store, grants)
    space = store.create(ALICE, "Board")
    assert access.permissions(ALICE, space) == FULL_ACCESS
    assert access.permissions(BOB, space) == NO_ACCESS
    grants.grant_for_space(BOB, space.id, level)
    assert access.permissions(BOB, space) == expected


def test_shared_spaces_come_through_a_user_or_a_group_grant(
    setup: tuple[LocalSpaceStore, _GroupStore],
) -> None:
    store, grants = setup
    access = PermissionStoreSpaceAccess(store, grants)
    direct, grouped, gone = (store.create(ALICE, name) for name in ("Direct", "Grouped", "Gone"))
    own = store.create(CAROL, "Own")
    grants.grant_for_space(CAROL, direct.id, LEVEL_READ)
    grants.grant_for_space("team", grouped.id, LEVEL_EDIT)
    grants.grant_for_space(CAROL, gone.id, LEVEL_READ)
    grants.grant_for_space(CAROL, own.id, LEVEL_READ)
    store.delete(gone.id)

    shared = {item.space.id: item.shared_via for item in access.shared_with(CAROL).items}
    assert shared == {direct.id: "user", grouped.id: "group"}
    assert access.permissions(CAROL, grouped).publish is True
    assert access.shared_with(BOB) == SharedPage([], None)

    # A deleted owner's spaces stop being shared at once.
    grants.deleted = frozenset({ALICE})
    assert access.shared_with(CAROL).items == []
    assert access.permissions(CAROL, direct) == NO_ACCESS

    access.forget(direct.id)
    assert grants.list_for_space(direct.id) == ([], None)


def test_without_a_permission_store_spaces_stay_private(tmp_path: Path) -> None:
    store = LocalSpaceStore(str(tmp_path))
    access = PermissionStoreSpaceAccess(store, None)
    space = store.create(ALICE, "Board")
    assert access.permissions(ALICE, space) == FULL_ACCESS
    assert access.permissions(BOB, space) == NO_ACCESS
    assert access.shared_with(BOB) == SharedPage([], None)
    access.forget(space.id)


def _all_shared(access: PermissionStoreSpaceAccess, viewer: str, limit: int) -> list[list[str]]:
    """Every page of what is shared with *viewer*, as space IDs."""
    pages, cursor = [], None
    while True:
        page = access.shared_with(viewer, limit=limit, cursor=cursor)
        pages.append([item.space.id for item in page.items])
        cursor = page.next_cursor
        if cursor is None:
            return pages


def test_the_shared_list_pages_through_every_grant(
    setup: tuple[LocalSpaceStore, _GroupStore],
) -> None:
    store, grants = setup
    access = PermissionStoreSpaceAccess(store, grants)
    spaces = [store.create(ALICE, f"Board {n}") for n in range(5)]
    for space in spaces:
        grants.grant_for_space(CAROL, space.id, LEVEL_READ)
    pages = _all_shared(access, CAROL, limit=2)
    assert [len(page) for page in pages] == [2, 2, 1]
    assert sorted([item for page in pages for item in page]) == sorted(
        space.id for space in spaces
    )


def test_grants_for_spaces_this_store_lacks_are_skipped_and_kept(
    setup: tuple[LocalSpaceStore, _GroupStore], tmp_path: Path
) -> None:
    store, grants = setup
    access = PermissionStoreSpaceAccess(store, grants)
    gone = [store.create(ALICE, f"Gone {n}") for n in range(2)]
    live = [store.create(ALICE, f"Live {n}") for n in range(2)]
    # Another server's spaces, granted in the same permission store.
    other = LocalSpaceStore(str(tmp_path / "other"))
    elsewhere = [other.create(ALICE, f"Elsewhere {n}") for n in range(2)]
    for space in [*gone, *live, *elsewhere]:
        grants.grant_for_space(CAROL, space.id, LEVEL_READ)
    for space in gone:
        # Deleted as the routes do: the grants go first.
        access.forget(space.id)
        store.delete(space.id)

    # Short or empty pages still continue, so every live space is reached.
    shared = {item for page in _all_shared(access, CAROL, limit=2) for item in page}
    assert shared == {space.id for space in live}
    for space in gone:
        assert grants.list_for_space(space.id) == ([], None)
    # A read that misses here doesn't delete the other server's grants.
    other_access = PermissionStoreSpaceAccess(other, grants)
    shared_there = {item for page in _all_shared(other_access, CAROL, limit=2) for item in page}
    assert shared_there == {space.id for space in elsewhere}


def test_permissions_for_several_spaces_match_one_at_a_time(
    setup: tuple[LocalSpaceStore, _GroupStore],
) -> None:
    store, grants = setup
    access = PermissionStoreSpaceAccess(store, grants)
    own, shared, private = (store.create(owner, "x") for owner in (CAROL, ALICE, ALICE))
    grants.grant_for_space(CAROL, shared.id, LEVEL_EDIT)
    spaces = [own, shared, private]
    expected = {space.id: access.permissions(CAROL, space) for space in spaces}
    assert access.permissions_many(CAROL, spaces) == expected
    assert expected[own.id] == FULL_ACCESS and expected[private.id] == NO_ACCESS
    grants.deleted = frozenset({ALICE})
    assert access.permissions_many(CAROL, spaces)[shared.id] == NO_ACCESS


class _DecimalIdStore(LocalSpaceStore):
    """A store naming spaces with decimal IDs, as a deployment's own store may."""

    def __init__(self, location: str) -> None:
        super().__init__(location)
        self._next = 102717306144392

    def _new_id(self) -> str:
        self._next += 1
        return str(self._next)


def test_grants_and_account_cleanup_work_for_a_store_without_uuid_ids(
    db_uri: str, tmp_path: Path
) -> None:
    store = _DecimalIdStore(str(tmp_path))
    grants = _GroupStore(db_uri)
    for user in (BOB, CAROL):
        grants.ensure_user(user)
    access = PermissionStoreSpaceAccess(store, grants)
    board, report = store.create(ALICE, "Board"), store.create(ALICE, "Report")
    assert board.id.isdigit()
    grants.grant_for_space(BOB, board.id, LEVEL_EDIT)
    grants.grant_for_space(CAROL, report.id, LEVEL_READ)
    assert access.permissions(BOB, board).write_data is True
    assert [item.space.id for item in access.shared_with(BOB).items] == [board.id]

    # Deleting Alice's account removes her spaces and every grant on them.
    DeletedAccountSpaces(store, access).delete_owned(ALICE, None)
    assert store.get(board.id) is None and store.get(report.id) is None
    assert grants.list_for_space(board.id) == ([], None)
    assert grants.resolve_space_access([CAROL], report.id) is None
    assert access.shared_with(BOB) == SharedPage([], None)


@pytest.mark.parametrize("registered", [False, True])
def test_a_space_belongs_to_its_owner_only_in_the_workspace_it_was_made_in(
    setup: tuple[LocalSpaceStore, _GroupStore], registered: bool
) -> None:
    # One user ID in two workspaces of one server, sharing one space store: with no account
    # row (an externally provisioned user) or the same registration in both.
    store, grants = setup
    access = PermissionStoreSpaceAccess(store, grants)

    def service() -> SpaceService:
        registration = workspace_registrations(grants, [ALICE])[ALICE]
        return SpaceService(store, access, SpaceViewer(ALICE, registration), None)

    if registered:
        # A registered account in each workspace, made at the same time: the same
        # registration in both, so only the workspace tells the spaces apart.
        from sqlalchemy import update

        from omnigent.db.db_models import SqlUser

        for workspace in (1, 2):
            with workspace_scope(workspace):
                grants.ensure_user(ALICE)
                with grants._session("test_register") as session:
                    session.execute(
                        update(SqlUser)
                        .where(SqlUser.workspace_id == workspace, SqlUser.id == ALICE)
                        .values(created_at=1_700_000_000)
                    )
        with workspace_scope(1):
            assert workspace_registrations(grants, [ALICE])[ALICE] is not None
    with workspace_scope(1):
        made = service().create("Board")
        assert access.permissions(ALICE, store.get(made["id"])) == FULL_ACCESS
    with workspace_scope(2):
        space = store.get(made["id"])
        assert space is not None
        assert access.permissions(ALICE, space) == NO_ACCESS
        other = service()
        assert other.list_owned()["items"] == []
        # Hidden, as any space the viewer can't see.
        with pytest.raises(NotFound):
            other.get(made["id"])
        with pytest.raises(NotFound):
            other.delete(made["id"])
    with workspace_scope(1):
        assert service().get(made["id"])["id"] == made["id"]


def test_a_template_of_an_old_registration_isnt_usable_after_the_owner_registers_again(
    setup: tuple[LocalSpaceStore, _GroupStore],
) -> None:
    """A template stored with no owner registration (an account without one) stops being
    usable once the username has a new registration, as ordinary access does."""
    store, grants = setup
    access = PermissionStoreSpaceAccess(store, grants)
    template_id = "0" * 32
    grants.grant_for_space(BOB, template_id, LEVEL_SPACE_TEMPLATE)
    assert access.can_use_template(BOB, template_id, ALICE, None) is True

    # Alice's username registered again: a live account with a registration now.
    real = grants.account_registrations
    grants.account_registrations = lambda ids: {  # type: ignore[method-assign]
        **real(ids),
        **({ALICE: "r1767225600"} if ALICE in ids else {}),
    }
    assert access.can_use_template(BOB, template_id, ALICE, None) is False


def test_registrations_are_read_a_bounded_number_to_a_statement_and_once_per_block(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The SQL store reads each account as a column of its own, so many accounts are read a
    # bounded number to a statement; within one block each account is read at most once, and an
    # account found missing is remembered as missing, not read again.
    from omnigent.server.accounts_store import SqlAlchemyAccountStore
    from omnigent.spaces import access as access_module
    from omnigent.spaces.access import account_registrations, one_registration_read
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from tests._helpers.statements import recorded_statements

    store = SqlAlchemyPermissionStore(db_uri)
    accounts = SqlAlchemyAccountStore(db_uri)
    users = [f"user{number}@example.com" for number in range(5)]
    for user in users:
        accounts.create_user_with_password(user, "password-hash")
    expected = store.account_registrations(users)
    monkeypatch.setattr(access_module, "REGISTRATIONS_PER_READ", 2)
    with recorded_statements(db_uri) as statements, one_registration_read():
        first = account_registrations(store, [*users, "nobody@example.com"])
        again = account_registrations(store, [*users, "nobody@example.com"])
    selects = [
        statement for statement in statements if statement.lstrip().upper().startswith("SELECT")
    ]

    assert first == again == expected and set(expected) == set(users)
    assert len(selects) == 3  # six accounts, two to a statement; the second read reads none
