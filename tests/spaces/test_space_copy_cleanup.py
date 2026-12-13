"""A copy that fails after its space is created cleans it up even past the write deadline."""

from __future__ import annotations

import time

import pytest

from omnigent.spaces import service as service_module
from omnigent.stores.space_store.deadline import write_fence
from tests.spaces.conftest import Fixture
from tests.spaces.test_space_templates import revision


def test_a_copy_that_fails_past_its_deadline_leaves_no_space(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = spaces.service(1)
    app = owner.create("Board")
    created = revision(owner, app)
    app = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})

    def slow_failure(self, *arguments, **keywords):  # type: ignore[no-untyped-def]
        # The copy's space exists by now; the failure comes after the 2 s deadline has passed.
        time.sleep(2.5)
        raise OSError("publish failed")

    monkeypatch.setattr(service_module.SpaceService, "_publish", slow_failure)

    with pytest.raises(OSError), write_fence(2.0, lambda: True):
        owner.copy(app["id"], {"name": "Copy"})

    assert [item["name"] for item in owner.list_owned()["items"]] == ["Board"]
