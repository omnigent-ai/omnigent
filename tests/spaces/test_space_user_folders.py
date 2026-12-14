"""What each user keeps for a space lives in their own files, ``spaces/<space id>/``:
their drafts, records of its viewer collections and space session."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.server.auth import LEVEL_READ
from omnigent.server.session_sharing import LEVEL_SPACE_TEMPLATE
from omnigent.spaces.access import PermissionStoreSpaceAccess
from omnigent.spaces.service import SpaceService
from omnigent.stores.space_store import Conflict, NotFound
from omnigent.stores.space_store.local import LocalSpaceStore
from tests.spaces.conftest import EDIT, ON_EACH_STORE, READ, Fixture, person
from tests.spaces.grant_store import SpaceGrantStore

CARDS = {"cards": {"type": "object"}, "progress": {"type": "object"}}


def draft(service: SpaceService, app: dict, html: str = "<main>v1</main>") -> dict:
    return service.create_revision(
        app["id"],
        {
            "html": html,
            "sdk_version": 1,
            "capabilities": ["data.read", "data.write"],
            "collections": CARDS,
            "collection_scopes": {"progress": "viewer"},
        },
    )


def published(spaces: Fixture) -> dict:
    owner = spaces.service(1)
    app = owner.create("Synthetic board")
    created = draft(owner, app)
    return owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})


def user_folder(spaces: Fixture, user: int, app: dict) -> list[str]:
    """Every file *user* keeps for *app*, in their own files."""
    return spaces.user_folder(person(user), app)


def test_each_editor_sees_and_builds_on_only_their_own_drafts(spaces: Fixture) -> None:
    app = published(spaces)
    spaces.access.share(app, 2, EDIT)
    spaces.access.share(app, 3, EDIT)
    owner, alice, bob = spaces.service(1), spaces.service(2), spaces.service(3)
    hers = draft(alice, app, "<main>alice</main>")

    assert alice.get_revision(app["id"], hers["id"])["html"] == "<main>alice</main>"
    for other in (owner, bob):
        with pytest.raises(NotFound):
            other.get_revision(app["id"], hers["id"])
        with pytest.raises(NotFound):
            other.create_revision(app["id"], {"base_revision_id": hers["id"], "edits": []})
    # Building on the published revision works for anyone who may publish.
    bob.create_revision(
        app["id"],
        {
            "base_revision_id": app["published_revision"],
            "edits": [{"old": "v1", "new": "bob"}],
        },
    )


def test_an_editor_publishes_their_own_draft_and_no_one_elses(spaces: Fixture) -> None:
    app = published(spaces)
    spaces.access.share(app, 2, EDIT)
    spaces.access.share(app, 3, EDIT)
    alice, bob = spaces.service(2), spaces.service(3)
    hers = draft(alice, app, "<main>alice</main>")

    with pytest.raises(NotFound):
        bob.publish(app["id"], {"revision_id": hers["id"], "if_version": app["version"]})
    done = alice.publish(app["id"], {"revision_id": hers["id"], "if_version": app["version"]})

    assert done["published_revision"] == hers["id"]
    # Published, it's in the space's code/ for everyone who can read it.
    assert bob.content(app["id"])["html"] == "<main>alice</main>"
    assert spaces.revision_path(app, hers["id"]).exists()
    # A second publisher still holding the old version is refused.
    his = draft(bob, app, "<main>bob</main>")
    with pytest.raises(Conflict):
        bob.publish(app["id"], {"revision_id": his["id"], "if_version": app["version"]})
    assert bob.get(app["id"])["published_revision"] == hers["id"]
    # Already stale, it copied nothing into the space's code/.
    assert not spaces.revision_path(app, his["id"]).exists()


def test_a_viewer_reaches_no_ones_drafts_or_space_session(spaces: Fixture) -> None:
    app = published(spaces)
    spaces.access.share(app, 2, READ)
    owner, viewer = spaces.service(1), spaces.service(2)
    pending = draft(owner, app, "<main>unpublished</main>")
    owner.set_space_session(app["id"], {"session_id": "s_owner"})

    with pytest.raises(NotFound):
        viewer.get_revision(app["id"], pending["id"])
    assert viewer.get_space_session(app["id"])["session_id"] is None
    assert owner.get_space_session(app["id"])["session_id"] == "s_owner"
    # Neither is in the space's files, which is all a store backed by folder permissions
    # gives a Can view grant: they're in the owner's own files. The check is
    # the raw snapshot: no file of the space, live or retired, holds them.
    raw = spaces.snapshot()
    space_files = [path for path in raw if path.startswith(f"spaces/{app['id']}/")]
    assert not [path for path in space_files if pending["id"] in path.rsplit("/", 1)[-1]]
    assert not [path for path in space_files if b"s_owner" in raw[path]]
    mine = user_folder(spaces, 1, app)
    assert [path for path in mine if f"/drafts/{pending['id']}.json" in path]
    assert [path for path in mine if "/session/" in path]


def test_the_viewer_secret_stays_in_the_spaces_shared_bookkeeping(spaces: Fixture) -> None:
    app = published(spaces)
    spaces.access.share(app, 2, READ)
    first, again = spaces.service(2).content(app["id"]), spaces.service(2).content(app["id"])
    other = spaces.service(1).content(app["id"])

    assert first["viewer"]["id"] == again["viewer"]["id"] != other["viewer"]["id"]
    salt = spaces.store.space_files(app["id"])
    assert "viewer-salt" in salt.list_paths("data/_sessions/meta")
    revisions = salt.list_paths("data/_sessions/meta/viewer-salt")
    assert [name for name in revisions if name.endswith(".json")], revisions


@ON_EACH_STORE
def test_a_deleted_spaces_folder_goes_the_next_time_its_user_asks_for_it(
    spaces: Fixture,
) -> None:
    app = published(spaces)
    spaces.access.share(app, 2, READ)
    owner, viewer = spaces.service(1), spaces.service(2)
    viewer.rpc(
        app["id"],
        app["published_revision"],
        "data.v1.create",
        {"collection": "progress", "id": "p1", "value": {}, "operation_id": "p1"},
    )
    draft(owner, app, "<main>pending</main>")
    assert user_folder(spaces, 2, app)

    owner.delete(app["id"])
    # The deleter's own folder goes with the space; the viewer's stays until they ask.
    assert not user_folder(spaces, 1, app)
    assert user_folder(spaces, 2, app)
    with pytest.raises(NotFound):
        viewer.content(app["id"])
    assert not user_folder(spaces, 2, app)
    if spaces.layout.fake is not None:
        # The deferred cleanup removes the folders physically, not just
        # from the logical view — through the bounded drain helper, so a
        # stalled cleanup fails rather than hanging.
        from tests.stores.fake_databricks_files import SpaceStoreCase

        SpaceStoreCase(
            kind="volume", store=spaces.store, fake=spaces.layout.fake
        ).drain_to_completion()
        from tests.spaces.conftest import _user_key

        key = _user_key(person(2), None)
        assert not [
            path
            for path, entry in spaces.layout.fake.tree().items()
            if not entry.is_directory and f"/users/{key}/spaces/{app['id']}/" in path
        ]


def test_an_opened_space_deleted_since_loses_its_folder_when_the_list_prunes_it(
    spaces: Fixture,
) -> None:
    from tests.spaces.test_space_opened import UnlistedAccess

    access = UnlistedAccess(spaces.store)
    access.grants = spaces.access.grants
    spaces.access = access
    app = published(spaces)
    spaces.access.share(app, 2, READ)
    viewer = spaces.service(2)
    viewer.content(app["id"])
    viewer.rpc(
        app["id"],
        app["published_revision"],
        "data.v1.create",
        {"collection": "progress", "id": "p1", "value": {}, "operation_id": "p1"},
    )
    spaces.service(1).delete(app["id"])
    assert user_folder(spaces, 2, app)

    assert viewer.shared()["items"] == []
    assert not user_folder(spaces, 2, app)


def test_the_permission_store_checks_grant_levels_against_a_mode(
    db_uri: str, tmp_path: Path
) -> None:
    store = LocalSpaceStore(str(tmp_path / "spaces"))
    grants = SpaceGrantStore(db_uri)
    access = PermissionStoreSpaceAccess(store, grants)
    space = store.create(person(1), "Board")
    assert not access.has_grants_outside_mode(space.id, "template")

    grants.grant_for_space(person(2), space.id, LEVEL_READ)
    assert access.has_grants_outside_mode(space.id, "template")
    assert not access.has_grants_outside_mode(space.id, "space")
    grants.revoke_for_space(person(2), space.id)
    grants.grant_for_space(person(2), space.id, LEVEL_SPACE_TEMPLATE)
    assert access.has_grants_outside_mode(space.id, "space")
    assert not access.has_grants_outside_mode(space.id, "template")
