"""Cached lifecycle checks read what the store holds, and a failed create leaves no space."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from omnigent.spaces.service import SpaceService, SpaceViewer
from omnigent.stores.space_store import deadline as deadline_module
from omnigent.stores.space_store.cache import SpaceCache
from omnigent.stores.space_store.deadline import WriteDeadlineExceeded, write_fence
from omnigent.stores.space_store.group_commit import GroupCommit
from tests.spaces.conftest import Fixture, person
from tests.spaces.test_space_templates import revision


def test_a_discard_checks_the_publication_the_store_holds_not_a_cached_absence(
    spaces: Fixture,
) -> None:
    owner = spaces.service(1)
    app = owner.create("Board")
    cache = SpaceCache(commit=GroupCommit(linger_seconds=0))
    cached = SpaceService(spaces.store, spaces.access, SpaceViewer(person(1)), None, cache=cache)
    cached.get(app["id"])  # the cache now answers for the space's publication from memory

    created = revision(owner, app)
    owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})

    # The publication was made without this cache; the discard must see it, so nothing is deleted.
    assert cached.discard_unbuilt(app["id"]) == {"id": app["id"], "deleted": False}
    assert owner.get(app["id"])["name"] == "Board"


def test_a_create_whose_write_passes_its_deadline_leaves_no_space(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.space_store import local as local_module

    # Staging: the owner's head, the space's metadata, then its settings. The clock passes the
    # deadline as the settings are staged, so the settings write is refused after the space exists.
    now = [0.0]
    monkeypatch.setattr(deadline_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    real_staged = local_module._staged
    staged = [0]

    def staged_then_late(directory, data):  # type: ignore[no-untyped-def]
        path = real_staged(directory, data)
        staged[0] += 1
        if staged[0] == 3:
            now[0] = 5.0
        return path

    monkeypatch.setattr(local_module, "_staged", staged_then_late)
    service = spaces.service(1)

    with pytest.raises(WriteDeadlineExceeded), write_fence(0.2, lambda: True):
        service.create("Board")

    assert staged[0] == 3  # the refusal came from the settings write, after the space existed
    assert service.list_owned()["items"] == []
