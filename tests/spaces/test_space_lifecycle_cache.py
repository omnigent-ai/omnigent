"""Cached lifecycle checks read what the store holds, and a failed create leaves no space."""

from __future__ import annotations

import time

import pytest

from omnigent.spaces import service as service_module
from omnigent.spaces.service import SpaceService, SpaceViewer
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
    service = spaces.service(1)

    def slow(self) -> None:  # type: ignore[no-untyped-def]
        # The space exists by now; the next write comes after the 0.2 s deadline has passed.
        time.sleep(0.4)

    monkeypatch.setattr(service_module.SpaceService, "_after_owned_write", slow)

    with pytest.raises(WriteDeadlineExceeded), write_fence(0.2, lambda: True):
        service.create("Board")

    assert service.list_owned()["items"] == []
