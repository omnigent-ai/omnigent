"""What each user keeps for a gadget lives in their own files, ``gadgets/<gadget id>/``:
their drafts, records of its viewer collections and gadget session."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.gadgets.access import TEMPLATE_ONLY, GadgetPermissions, PermissionStoreGadgetAccess
from omnigent.gadgets.service import GadgetService
from omnigent.server.auth import LEVEL_READ
from omnigent.server.session_sharing import LEVEL_GADGET_TEMPLATE
from omnigent.stores.gadget_store import Conflict, NotFound
from omnigent.stores.gadget_store.local import LocalGadgetStore
from tests.gadgets.conftest import EDIT, READ, Fixture, GrantedAccess, person
from tests.gadgets.grant_store import GadgetGrantStore

CARDS = {"cards": {"type": "object"}, "progress": {"type": "object"}}


def draft(service: GadgetService, app: dict, html: str = "<main>v1</main>") -> dict:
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


def published(gadgets: Fixture) -> dict:
    owner = gadgets.service(1)
    app = owner.create("Synthetic board")
    created = draft(owner, app)
    return owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})


def user_folder(gadgets: Fixture, user: int, app: dict) -> list[Path]:
    """Every file *user* keeps for *app*, in their own files."""
    root = gadgets.store._user_dir(person(user)) / "gadgets" / app["id"]
    return [path for path in root.rglob("*") if path.is_file()]


def test_each_editor_sees_and_builds_on_only_their_own_drafts(gadgets: Fixture) -> None:
    app = published(gadgets)
    gadgets.access.share(app, 2, EDIT)
    gadgets.access.share(app, 3, EDIT)
    owner, alice, bob = gadgets.service(1), gadgets.service(2), gadgets.service(3)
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


def test_an_editor_publishes_their_own_draft_and_no_one_elses(gadgets: Fixture) -> None:
    app = published(gadgets)
    gadgets.access.share(app, 2, EDIT)
    gadgets.access.share(app, 3, EDIT)
    alice, bob = gadgets.service(2), gadgets.service(3)
    hers = draft(alice, app, "<main>alice</main>")

    with pytest.raises(NotFound):
        bob.publish(app["id"], {"revision_id": hers["id"], "if_version": app["version"]})
    done = alice.publish(app["id"], {"revision_id": hers["id"], "if_version": app["version"]})

    assert done["published_revision"] == hers["id"]
    # Published, it's in the gadget's code/ for everyone who can read it.
    assert bob.content(app["id"])["html"] == "<main>alice</main>"
    assert gadgets.revision_path(app, hers["id"]).exists()
    # A second publisher still holding the old version is refused.
    his = draft(bob, app, "<main>bob</main>")
    with pytest.raises(Conflict):
        bob.publish(app["id"], {"revision_id": his["id"], "if_version": app["version"]})
    assert bob.get(app["id"])["published_revision"] == hers["id"]
    # Already stale, it copied nothing into the gadget's code/.
    assert not gadgets.revision_path(app, his["id"]).exists()


def test_a_viewer_reaches_no_ones_drafts_or_gadget_session(gadgets: Fixture) -> None:
    app = published(gadgets)
    gadgets.access.share(app, 2, READ)
    owner, viewer = gadgets.service(1), gadgets.service(2)
    pending = draft(owner, app, "<main>unpublished</main>")
    owner.set_gadget_session(app["id"], {"session_id": "s_owner"})

    with pytest.raises(NotFound):
        viewer.get_revision(app["id"], pending["id"])
    assert viewer.get_gadget_session(app["id"])["session_id"] is None
    assert owner.get_gadget_session(app["id"])["session_id"] == "s_owner"
    # Neither is in the gadget's files, which is all a store backed by folder permissions
    # gives a Can view grant: they're in the owner's own files.
    gadget_files = [
        path for path in (gadgets.root / "gadgets" / app["id"]).rglob("*") if path.is_file()
    ]
    assert not [path for path in gadget_files if pending["id"] in path.name]
    assert not [path for path in gadget_files if "s_owner" in path.read_text(errors="ignore")]
    mine = user_folder(gadgets, 1, app)
    assert [path for path in mine if f"/drafts/{pending['id']}.json" in str(path)]
    assert [path for path in mine if "/session/" in str(path)]


def test_the_viewer_secret_stays_in_the_gadgets_shared_bookkeeping(gadgets: Fixture) -> None:
    app = published(gadgets)
    gadgets.access.share(app, 2, READ)
    first, again = gadgets.service(2).content(app["id"]), gadgets.service(2).content(app["id"])
    other = gadgets.service(1).content(app["id"])

    assert first["viewer"]["id"] == again["viewer"]["id"] != other["viewer"]["id"]
    salt = gadgets.root / "gadgets" / app["id"] / "files" / "data" / "_sessions" / "meta"
    assert list(salt.rglob("*.json"))


def test_a_deleted_gadgets_folder_goes_the_next_time_its_user_asks_for_it(
    gadgets: Fixture,
) -> None:
    app = published(gadgets)
    gadgets.access.share(app, 2, READ)
    owner, viewer = gadgets.service(1), gadgets.service(2)
    viewer.rpc(
        app["id"],
        app["published_revision"],
        "data.v1.create",
        {"collection": "progress", "id": "p1", "value": {}, "operation_id": "p1"},
    )
    draft(owner, app, "<main>pending</main>")
    assert user_folder(gadgets, 2, app)

    owner.delete(app["id"])
    # The deleter's own folder goes with the gadget; the viewer's stays until they ask.
    assert not user_folder(gadgets, 1, app)
    assert user_folder(gadgets, 2, app)
    with pytest.raises(NotFound):
        viewer.content(app["id"])
    assert not user_folder(gadgets, 2, app)


def test_an_opened_gadget_deleted_since_loses_its_folder_when_the_list_prunes_it(
    gadgets: Fixture,
) -> None:
    from tests.gadgets.test_gadget_opened import UnlistedAccess

    access = UnlistedAccess(gadgets.store)
    access.grants = gadgets.access.grants
    gadgets.access = access
    app = published(gadgets)
    gadgets.access.share(app, 2, READ)
    viewer = gadgets.service(2)
    viewer.content(app["id"])
    viewer.rpc(
        app["id"],
        app["published_revision"],
        "data.v1.create",
        {"collection": "progress", "id": "p1", "value": {}, "operation_id": "p1"},
    )
    gadgets.service(1).delete(app["id"])
    assert user_folder(gadgets, 2, app)

    assert viewer.shared()["items"] == []
    assert not user_folder(gadgets, 2, app)


class _RacingAccess(GrantedAccess):
    """Grants that don't take the gadget's lock: one lands between a mode change's check
    for grants and its save."""

    def __init__(self, store: LocalGadgetStore, landing: GadgetPermissions) -> None:
        super().__init__(store)
        self.landing = landing
        self.pending: dict | None = None

    def has_grants(self, gadget_id: str) -> bool:
        found = super().has_grants(gadget_id)
        if self.pending is not None:
            self.share(self.pending, 2, self.landing)
            self.pending = None
        return found

    def has_grants_outside_mode(self, gadget_id: str, mode: str) -> bool:
        # Template mode takes only template use; gadget mode everything else.
        return any(
            app == gadget_id and (permissions == TEMPLATE_ONLY) != (mode == "template")
            for (_, app), permissions in self.grants.items()
        )


def test_a_grant_of_the_old_mode_landing_during_a_mode_change_undoes_it(tmp_path: Path) -> None:
    gadgets = Fixture(tmp_path / "gadgets")
    gadgets.access = _RacingAccess(gadgets.store, READ)
    owner = gadgets.service(1)
    app = owner.create("Synthetic board")
    gadgets.access.pending = app

    with pytest.raises(Conflict) as refused:
        owner.set_share_mode(app["id"], {"mode": "template"})

    assert refused.value.reason == "busy"
    # Still a gadget, so the Can view grant that landed means what it was given for.
    assert owner.get(app["id"])["share_mode"] == "gadget"


def test_a_grant_of_the_new_mode_landing_during_a_mode_change_keeps_it(tmp_path: Path) -> None:
    gadgets = Fixture(tmp_path / "gadgets")
    gadgets.access = _RacingAccess(gadgets.store, TEMPLATE_ONLY)
    owner = gadgets.service(1)
    app = owner.create("Synthetic board")
    gadgets.access.pending = app

    assert owner.set_share_mode(app["id"], {"mode": "template"})["share_mode"] == "template"


def test_the_permission_store_checks_grant_levels_against_a_mode(
    db_uri: str, tmp_path: Path
) -> None:
    store = LocalGadgetStore(str(tmp_path / "gadgets"))
    grants = GadgetGrantStore(db_uri)
    access = PermissionStoreGadgetAccess(store, grants)
    gadget = store.create(person(1), "Board")
    assert not access.has_grants_outside_mode(gadget.id, "template")

    grants.grant_for_gadget(person(2), gadget.id, LEVEL_READ)
    assert access.has_grants_outside_mode(gadget.id, "template")
    assert not access.has_grants_outside_mode(gadget.id, "gadget")
    grants.revoke_for_gadget(person(2), gadget.id)
    grants.grant_for_gadget(person(2), gadget.id, LEVEL_GADGET_TEMPLATE)
    assert access.has_grants_outside_mode(gadget.id, "gadget")
    assert not access.has_grants_outside_mode(gadget.id, "template")


def test_a_mode_change_whose_recheck_fails_is_undone(tmp_path: Path) -> None:
    class FailingCheck(GrantedAccess):
        def has_grants_outside_mode(self, gadget_id: str, mode: str) -> bool:
            raise OSError("grants unreadable")

    gadgets = Fixture(tmp_path / "gadgets")
    gadgets.access = FailingCheck(gadgets.store)
    owner = gadgets.service(1)
    app = owner.create("Synthetic board")

    with pytest.raises(OSError):
        owner.set_share_mode(app["id"], {"mode": "template"})
    assert owner.get(app["id"])["share_mode"] == "gadget"
