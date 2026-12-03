"""Recently opened shared spaces: "Shared with you" where shares can't be listed."""

from __future__ import annotations

import pytest

from omnigent.spaces import service as service_module
from tests.spaces.conftest import EDIT, READ, Fixture, GrantedAccess, person
from tests.spaces.test_space_service import publish_board


class UnlistedAccess(GrantedAccess):
    """Grants checked one space at a time, as a store backed by folder permissions does,
    with nothing that lists what is shared with someone."""

    @property
    def lists_shared(self) -> bool:
        return False

    def shared_with(self, viewer_id, *, limit=100, cursor=None):  # type: ignore[no-untyped-def]
        raise AssertionError("an unlisted store is never asked to list shares")


@pytest.fixture(autouse=True)
def _ticking_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each open a second after the last: the list orders opens by time, and ties by ID."""
    clock = iter(range(1_000_000, 2_000_000))
    monkeypatch.setattr(service_module.time, "time", lambda: next(clock))


@pytest.fixture
def unlisted(spaces: Fixture) -> Fixture:
    spaces.access = UnlistedAccess(spaces.store)
    return spaces


def opened_ids(service) -> list[str]:  # type: ignore[no-untyped-def]
    current = service._shelf.get("opened", "all")
    return [item["space_id"] for item in current.value["items"]] if current else []


def test_shared_with_you_is_the_spaces_the_viewer_opened(unlisted: Fixture) -> None:
    owner = unlisted.service(1)
    first, second = publish_board(owner), publish_board(owner)
    unlisted.access.share(first, 2, READ)
    unlisted.access.share(second, 2, READ)
    reader = unlisted.service(2)
    assert reader.shared()["items"] == []

    reader.content(first["id"])
    reader.content(second["id"])

    shared = reader.shared()["items"]
    assert [item["id"] for item in shared] == [second["id"], first["id"]]
    # Old clients know only "user" and "group"; opened_at marks the opened list.
    assert {item["shared_via"] for item in shared} == {"user"}
    assert all(isinstance(item["opened_at"], int) for item in shared)
    assert shared[0]["owner_email"] == person(1)
    # The owner's own opens are never recorded.
    owner.content(first["id"])
    assert opened_ids(owner) == []


def test_revoked_and_deleted_spaces_drop_out_and_are_forgotten(
    unlisted: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Restore window passed: a deleted space is gone for good, not kept for an undo.
    monkeypatch.setattr(service_module, "SPACE_RESTORE_WINDOW_S", 0)
    owner = unlisted.service(1)
    kept, revoked, deleted = (publish_board(owner) for _ in range(3))
    for app in (kept, revoked, deleted):
        unlisted.access.share(app, 2, READ)
    reader = unlisted.service(2)
    for app in (kept, revoked, deleted):
        reader.content(app["id"])

    del unlisted.access.grants[person(2), revoked["id"]]
    owner.delete(deleted["id"])
    # Past its window, it is only gone once the purge removes it.
    owner.list_owned()

    assert [item["id"] for item in reader.shared()["items"]] == [kept["id"]]
    assert opened_ids(reader) == [kept["id"]]


def test_the_list_keeps_the_most_recent_and_doesnt_rewrite_on_every_open(
    unlisted: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_module, "MAX_OPENED_SPACES", 2)
    owner = unlisted.service(1)
    apps = [publish_board(owner) for _ in range(3)]
    for app in apps:
        unlisted.access.share(app, 2, READ)
    reader = unlisted.service(2)
    for app in apps:
        reader.content(app["id"])
    assert opened_ids(reader) == [apps[2]["id"], apps[1]["id"]]

    before = reader._shelf.get("opened", "all").version
    reader.content(apps[2]["id"])
    assert reader._shelf.get("opened", "all").version == before
    # Opening an older one again brings it to the front.
    reader.content(apps[1]["id"])
    assert opened_ids(reader) == [apps[1]["id"], apps[2]["id"]]


def test_shared_pages_through_the_opened_list(unlisted: Fixture) -> None:
    owner = unlisted.service(1)
    apps = [publish_board(owner) for _ in range(3)]
    for app in apps:
        unlisted.access.share(app, 2, READ)
    reader = unlisted.service(2)
    for app in apps:
        reader.content(app["id"])

    first = reader.shared(limit=2)
    rest = reader.shared(limit=2, cursor=first["next_cursor"])
    assert [item["id"] for item in first["items"] + rest["items"]] == [
        app["id"] for app in reversed(apps)
    ]
    assert rest["next_cursor"] is None


def test_a_listing_store_still_lists_its_shares(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = publish_board(owner)
    spaces.access.share(app, 2, READ)
    # Listed without ever being opened.
    assert [item["id"] for item in spaces.service(2).shared()["items"]] == [app["id"]]


def test_a_shelf_that_cant_be_written_never_fails_an_open(
    unlisted: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = unlisted.service(1)
    kept, revoked = publish_board(owner), publish_board(owner)
    unlisted.access.share(kept, 2, READ)
    unlisted.access.share(revoked, 2, READ)
    reader = unlisted.service(2)
    reader.content(kept["id"])
    reader.content(revoked["id"])
    del unlisted.access.grants[person(2), revoked["id"]]

    def full_disk(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(service_module.SpaceService, "_save_shelf", full_disk)
    assert reader.content(kept["id"])["revision_id"]
    # The prune can't be saved, and the revoked space still isn't shown.
    assert [item["id"] for item in reader.shared()["items"]] == [kept["id"]]


def test_shared_pages_without_skipping_when_one_is_revoked_between_pages(
    unlisted: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = unlisted.service(1)
    apps = [publish_board(owner) for _ in range(3)]
    for app in apps:
        unlisted.access.share(app, 2, READ)
    reader = unlisted.service(2)
    for app in reversed(apps):  # Opened last is listed first: A, B, C.
        reader.content(app["id"])
    a, b, c = (app["id"] for app in apps)

    first = reader.shared(limit=1)
    assert [item["id"] for item in first["items"]] == [a]
    del unlisted.access.grants[person(2), a]
    seen, cursor = [], first["next_cursor"]
    while cursor is not None:
        page = reader.shared(limit=1, cursor=cursor)
        seen += [item["id"] for item in page["items"]]
        cursor = page["next_cursor"]
    assert seen == [b, c]


@pytest.mark.parametrize(
    "cursor", ["².abc", "1" * 40 + ".abc", "abc", "12.", ".abc", "12." + "a" * 70, 7]
)
def test_a_malformed_cursor_is_invalid_input(unlisted: Fixture, cursor: object) -> None:
    from omnigent.stores.space_store import InvalidInput

    with pytest.raises(InvalidInput):
        unlisted.service(2).shared(cursor=cursor)
    with pytest.raises(InvalidInput):
        unlisted.service(2).templates(cursor=cursor)


def test_a_trashed_space_keeps_the_viewers_entry_and_folder_until_it_is_restored(
    unlisted: Fixture,
) -> None:
    owner = unlisted.service(1)
    app = publish_board(owner)
    unlisted.access.share(app, 2, EDIT)
    reader = unlisted.service(2)
    reader.content(app["id"])
    # The viewer's own space session for the space, kept in their folder.
    reader.set_space_session(app["id"], {"session_id": "s_read"})
    folder = unlisted.store._user_dir(person(2)) / "spaces" / app["id"]
    assert folder.exists()

    owner.delete(app["id"])
    # Hidden from the list while trashed, but neither the entry nor the folder is pruned.
    assert reader.shared()["items"] == []
    assert opened_ids(reader) == [app["id"]]
    assert folder.exists()

    owner.restore(app["id"])
    assert [item["id"] for item in reader.shared()["items"]] == [app["id"]]
    assert reader.get_space_session(app["id"])["session_id"] == "s_read"


def test_a_shared_list_racing_an_undo_keeps_the_restored_viewers_entry_and_folder(
    unlisted: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = unlisted.service(1)
    app = publish_board(owner)
    unlisted.access.share(app, 2, EDIT)
    reader = unlisted.service(2)
    reader.content(app["id"])
    reader.set_space_session(app["id"], {"session_id": "s_read"})
    owner.delete(app["id"])
    folder = unlisted.store._user_dir(person(2)) / "spaces" / app["id"]
    real_get_many = unlisted.store.get_many
    raced: list[bool] = []

    def get_many_racing_an_undo(space_ids):  # type: ignore[no-untyped-def]
        # The lookup misses the trashed space; Undo puts it back before the list decides.
        if not raced:
            raced.append(True)
            owner.restore(app["id"])
            return {}
        return real_get_many(space_ids)

    monkeypatch.setattr(unlisted.store, "get_many", get_many_racing_an_undo)
    assert reader.shared()["items"] == []
    monkeypatch.setattr(unlisted.store, "get_many", real_get_many)

    assert opened_ids(reader) == [app["id"]]
    assert folder.exists()
    assert [item["id"] for item in reader.shared()["items"]] == [app["id"]]
