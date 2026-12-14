"""A copy that fails after its space is created cleans it up even past the write deadline."""

from __future__ import annotations

import pytest

from omnigent.spaces.service import SpaceService, SpaceViewer
from omnigent.stores.space_store import NotFound
from omnigent.stores.space_store.cache import SpaceCache
from omnigent.stores.space_store.deadline import WriteDeadlineExceeded, write_fence
from omnigent.stores.space_store.group_commit import GroupCommit
from tests.spaces.conftest import Fixture, late_on_the_third_staged_file, person
from tests.spaces.test_space_templates import revision


def test_a_copy_whose_write_passes_its_deadline_leaves_no_space(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = SpaceCache(commit=GroupCommit(linger_seconds=0))
    owner = SpaceService(spaces.store, spaces.access, SpaceViewer(person(1)), cache=cache)
    reader = SpaceService(spaces.store, spaces.access, SpaceViewer(person(1)), cache=cache)
    app = owner.create("Board")
    created = revision(owner, app)
    app = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})
    warmed: list[str] = []

    def warm_the_destination() -> None:
        # The copy exists and is paused; a cached reader finds it and reads it into the cache.
        for item in reader.list_owned()["items"]:
            if item["name"] == "Copy":
                warmed.append(item["id"])
                reader.get(item["id"])

    # Staging: the owner's head, the copy's metadata, then its settings. The deadline passes as the
    # settings are written, after the copy exists, so its cleanup must run.
    late_on_the_third_staged_file(monkeypatch, warm_the_destination)
    with pytest.raises(WriteDeadlineExceeded), write_fence(0.2, lambda: True):
        owner.copy(app["id"], {"name": "Copy"})

    assert [item["name"] for item in owner.list_owned()["items"]] == ["Board"]
    assert len(warmed) == 1
    # The rollback removed the destination, so the cached reader must not answer for it.
    with pytest.raises(NotFound):
        # A later request gets its own service, so nothing this one resolved carries over.
        SpaceService(spaces.store, spaces.access, SpaceViewer(person(1)), cache=cache).get(
            warmed[0]
        )
