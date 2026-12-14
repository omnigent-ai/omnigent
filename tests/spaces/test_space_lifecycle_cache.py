"""Cached lifecycle checks read what the store holds, and a failed create leaves no space."""

from __future__ import annotations

import pytest

from omnigent.spaces.service import SpaceService, SpaceViewer
from omnigent.stores.space_store import NotFound
from omnigent.stores.space_store.cache import SpaceCache
from omnigent.stores.space_store.deadline import WriteDeadlineExceeded, write_fence
from omnigent.stores.space_store.group_commit import GroupCommit
from tests.spaces.conftest import Fixture, late_on_the_third_staged_file, person
from tests.spaces.test_space_templates import publish_template, revision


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


@pytest.mark.parametrize("operation", ["create", "template", "use_template"])
def test_a_creation_whose_write_passes_its_deadline_leaves_no_space(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    # The deadline passes while the third staged file of the creation is written, after the space
    # exists. A cached reader warms that space meanwhile. The cleanup, through its rollback path,
    # must leave no space behind, and the reader must not answer for it.
    template = publish_template(spaces) if operation == "use_template" else None
    user = 2 if operation == "use_template" else 1
    cache = SpaceCache(commit=GroupCommit(linger_seconds=0))
    service = SpaceService(spaces.store, spaces.access, SpaceViewer(person(user)), cache=cache)
    reader = SpaceService(spaces.store, spaces.access, SpaceViewer(person(user)), cache=cache)
    name = "My course" if operation == "use_template" else "Board"
    warmed: list[str] = []

    def warm_the_space() -> None:
        for item in reader.list_owned()["items"]:
            if item["name"] == name:
                warmed.append(item["id"])
                reader.get(item["id"])

    late_on_the_third_staged_file(monkeypatch, warm_the_space)

    with pytest.raises(WriteDeadlineExceeded), write_fence(0.2, lambda: True):
        if operation == "create":
            service.create("Board")
        elif operation == "template":
            service.create("Board", as_template=True)
        else:
            service.use_template(template["template_id"], {"name": "My course"})

    assert service.list_owned()["items"] == []
    assert len(warmed) == 1
    with pytest.raises(NotFound):
        # A later request gets its own service, so nothing this one resolved carries over.
        SpaceService(spaces.store, spaces.access, SpaceViewer(person(user)), cache=cache).get(
            warmed[0]
        )


def test_a_service_that_deleted_a_space_no_longer_answers_for_it(spaces: Fixture) -> None:
    # One request's service remembers the spaces it resolved; deleting one forgets it there too.
    service = SpaceService(
        spaces.store, spaces.access, SpaceViewer(person(1)), memoize_access=True
    )
    app = service.create("Board")
    assert service.get(app["id"])["name"] == "Board"

    service.delete(app["id"])

    with pytest.raises(NotFound):
        service.get(app["id"])
