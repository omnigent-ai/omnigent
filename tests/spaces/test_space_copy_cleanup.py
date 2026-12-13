"""A copy that fails after its space is created cleans it up even past the write deadline."""

from __future__ import annotations

import pytest

from omnigent.stores.space_store.deadline import WriteDeadlineExceeded, write_fence
from tests.spaces.conftest import Fixture, late_on_the_third_staged_file
from tests.spaces.test_space_templates import revision


def test_a_copy_whose_write_passes_its_deadline_leaves_no_space(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = spaces.service(1)
    app = owner.create("Board")
    created = revision(owner, app)
    app = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})

    # Staging: the owner's head, the copy's metadata, then its settings. The deadline passes as the
    # settings are written, after the copy exists, so its cleanup must run.
    late_on_the_third_staged_file(monkeypatch)
    with pytest.raises(WriteDeadlineExceeded), write_fence(0.2, lambda: True):
        owner.copy(app["id"], {"name": "Copy"})

    assert [item["name"] for item in owner.list_owned()["items"]] == ["Board"]
