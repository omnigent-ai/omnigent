"""What each user keeps for a space lives in their own files, ``spaces/<space id>/``:
their drafts, records of its viewer collections and space session."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.server.auth import LEVEL_READ
from omnigent.server.session_sharing import LEVEL_SPACE_TEMPLATE
from omnigent.spaces.access import TEMPLATE_ONLY, PermissionStoreSpaceAccess, SpacePermissions
from omnigent.spaces.service import SpaceService
from omnigent.stores.space_store import Conflict, NotFound
from omnigent.stores.space_store.local import LocalSpaceStore
from tests.spaces.conftest import EDIT, READ, Fixture, GrantedAccess, person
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


def user_folder(spaces: Fixture, user: int, app: dict) -> list[Path]:
    """Every file *user* keeps for *app*, in their own files."""
    root = spaces.store._user_dir(person(user)) / "spaces" / app["id"]
    return [path for path in root.rglob("*") if path.is_file()]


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
    # gives a Can view grant: they're in the owner's own files.
    space_files = [
        path for path in (spaces.root / "spaces" / app["id"]).rglob("*") if path.is_file()
    ]
    assert not [path for path in space_files if pending["id"] in path.name]
    assert not [path for path in space_files if "s_owner" in path.read_text(errors="ignore")]
    mine = user_folder(spaces, 1, app)
    assert [path for path in mine if f"/drafts/{pending['id']}.json" in str(path)]
    assert [path for path in mine if "/session/" in str(path)]


def test_the_viewer_secret_stays_in_the_spaces_shared_bookkeeping(spaces: Fixture) -> None:
    app = published(spaces)
    spaces.access.share(app, 2, READ)
    first, again = spaces.service(2).content(app["id"]), spaces.service(2).content(app["id"])
    other = spaces.service(1).content(app["id"])

    assert first["viewer"]["id"] == again["viewer"]["id"] != other["viewer"]["id"]
    salt = spaces.root / "spaces" / app["id"] / "files" / "data" / "_sessions" / "meta"
    assert list(salt.rglob("*.json"))


def test_a_deleted_spaces_folders_wait_for_its_purge_then_go_as_their_users_ask(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    import omnigent.spaces.service as service_module

    # The restore window has passed by the time the space is purged.
    monkeypatch.setattr(service_module, "SPACE_RESTORE_WINDOW_S", 0)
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
    # Kept while the space is trashed, so a restore brings it back with them.
    assert user_folder(spaces, 1, app)
    assert user_folder(spaces, 2, app)
    # The purge the deleter's next request runs drops the deleter's own folder; the viewer's
    # goes the next time they ask for the space.
    owner.list_owned()
    assert not user_folder(spaces, 1, app)
    assert user_folder(spaces, 2, app)
    with pytest.raises(NotFound):
        viewer.content(app["id"])
    assert not user_folder(spaces, 2, app)


def test_an_opened_space_deleted_since_loses_its_folder_when_the_list_prunes_it(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    import omnigent.spaces.service as service_module
    from tests.spaces.test_space_opened import UnlistedAccess

    # Its restore window has passed: a space in its window keeps its folder (see
    # test_space_opened).
    monkeypatch.setattr(service_module, "SPACE_RESTORE_WINDOW_S", 0)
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
    # Past its window, the purge removes the space and the list then prunes the viewer's folder.
    spaces.service(1).list_owned()

    assert viewer.shared()["items"] == []
    assert not user_folder(spaces, 2, app)


class _RacingAccess(GrantedAccess):
    """Grants that don't take the space's lock: one lands between a mode change's check
    for grants and its save."""

    def __init__(self, store: LocalSpaceStore, landing: SpacePermissions) -> None:
        super().__init__(store)
        self.landing = landing
        self.pending: dict | None = None

    def has_grants(self, space_id: str) -> bool:
        found = super().has_grants(space_id)
        if self.pending is not None:
            self.share(self.pending, 2, self.landing)
            self.pending = None
        return found

    def has_grants_outside_mode(self, space_id: str, mode: str) -> bool:
        # Template mode takes only template use; space mode everything else.
        return any(
            app == space_id and (permissions == TEMPLATE_ONLY) != (mode == "template")
            for (_, app), permissions in self.grants.items()
        )


def test_a_grant_of_the_old_mode_landing_during_a_mode_change_undoes_it(tmp_path: Path) -> None:
    spaces = Fixture(tmp_path / "spaces")
    spaces.access = _RacingAccess(spaces.store, READ)
    owner = spaces.service(1)
    app = owner.create("Synthetic board")
    spaces.access.pending = app

    with pytest.raises(Conflict) as refused:
        owner.set_share_mode(app["id"], {"mode": "template"})

    assert refused.value.reason == "busy"
    # Still a space, so the Can view grant that landed means what it was given for.
    assert owner.get(app["id"])["share_mode"] == "space"


def test_a_grant_of_the_new_mode_landing_during_a_mode_change_keeps_it(tmp_path: Path) -> None:
    spaces = Fixture(tmp_path / "spaces")
    spaces.access = _RacingAccess(spaces.store, TEMPLATE_ONLY)
    owner = spaces.service(1)
    app = owner.create("Synthetic board")
    spaces.access.pending = app

    assert owner.set_share_mode(app["id"], {"mode": "template"})["share_mode"] == "template"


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


def test_a_mode_change_whose_recheck_fails_is_undone(tmp_path: Path) -> None:
    class FailingCheck(GrantedAccess):
        def has_grants_outside_mode(self, space_id: str, mode: str) -> bool:
            raise OSError("grants unreadable")

    spaces = Fixture(tmp_path / "spaces")
    spaces.access = FailingCheck(spaces.store)
    owner = spaces.service(1)
    app = owner.create("Synthetic board")

    with pytest.raises(OSError):
        owner.set_share_mode(app["id"], {"mode": "template"})
    assert owner.get(app["id"])["share_mode"] == "space"


def test_a_purge_run_by_another_user_removes_the_owners_folder(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    import omnigent.spaces.service as service_module

    monkeypatch.setattr(service_module, "SPACE_RESTORE_WINDOW_S", 0)
    app = published(spaces)
    draft(spaces.service(1), app, "<main>pending</main>")
    spaces.service(1).delete(app["id"])
    assert user_folder(spaces, 1, app)

    # Someone else's request runs the purge: the owner's folder goes with the space.
    spaces.service(3).list_owned()
    assert not user_folder(spaces, 1, app)
