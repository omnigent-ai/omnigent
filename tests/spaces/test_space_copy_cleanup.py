"""A copy that fails after its space is created cleans it up even past the write deadline."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from omnigent.stores.space_store.deadline import WriteDeadlineExceeded, write_fence
from tests.spaces.conftest import Fixture
from tests.spaces.test_space_templates import revision


def test_a_copy_whose_write_passes_its_deadline_leaves_no_space(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.space_store import deadline as deadline_module
    from omnigent.stores.space_store import local as local_module

    owner = spaces.service(1)
    app = owner.create("Board")
    created = revision(owner, app)
    app = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})

    # Staging: the owner's head, the copy's metadata, then its settings. The clock passes the
    # deadline as the settings are staged, after the copy exists, so its cleanup must run.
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

    with pytest.raises(WriteDeadlineExceeded), write_fence(0.2, lambda: True):
        owner.copy(app["id"], {"name": "Copy"})

    assert staged[0] == 3  # the refusal came from the copy's settings write, after it existed
    assert [item["name"] for item in owner.list_owned()["items"]] == ["Board"]
