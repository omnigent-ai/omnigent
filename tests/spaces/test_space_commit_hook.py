"""The document store's commit hook, through the service to a watching socket: each committed
change reaches it once, a replay reaches it never, and what it announces is in storage."""

from __future__ import annotations

import os

import pytest

from omnigent.runtime.space_data_stream import SpaceUpdateHub
from omnigent.spaces.service import SpaceService, SpaceViewer
from tests.spaces.conftest import ON_PRODUCTION_HANDLES, Fixture, delivered, person, watch
from tests.spaces.test_space_service import publish_board, rpc


def _watched_board(spaces: Fixture) -> tuple[SpaceService, dict, SpaceUpdateHub, SpaceViewer]:
    hub = SpaceUpdateHub()
    viewer = SpaceViewer(person(1))
    service = SpaceService(spaces.store, spaces.access, viewer, None, publish=hub.publish)
    return service, publish_board(service), hub, viewer


@ON_PRODUCTION_HANDLES
async def test_each_committed_change_reaches_a_watching_socket_once_and_a_replay_never(
    spaces: Fixture,
) -> None:
    service, app, hub, viewer = _watched_board(spaces)
    cursor = watch(hub, app["id"], viewer)

    created = rpc(service, app, "create", id="c1", value={"title": "Ship"}, operation_id="op-1")
    replayed = rpc(service, app, "create", id="c1", value={"title": "Ship"}, operation_id="op-1")
    assert replayed == created
    assert await delivered(cursor) == [("shared", "cards", "c1", created["version"], False)]
    assert rpc(service, app, "get", id="c1")["version"] == created["version"]

    deleted = rpc(
        service, app, "delete", id="c1", if_version=created["version"], operation_id="op-2"
    )

    # Each change names the version it committed, the delete its tombstone's.
    assert await delivered(cursor) == [
        ("shared", "cards", "c1", created["version"], False),
        ("shared", "cards", "c1", deleted["version"], True),
    ]
    later = SpaceService(spaces.store, spaces.access, viewer)  # a later request reads storage
    assert rpc(later, app, "get", id="c1") is None


@ON_PRODUCTION_HANDLES
async def test_a_committed_create_is_announced_even_when_its_index_write_fails(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, app, hub, viewer = _watched_board(spaces)
    cursor = watch(hub, app["id"], viewer)
    original_link = os.link

    def broken_index(src: str, dst: str) -> None:
        if "/.creates/" in str(dst):
            # The create-index link fails at the filesystem, after the record committed.
            raise OSError("index write stopped")
        original_link(src, dst)

    monkeypatch.setattr(os, "link", broken_index)
    with pytest.raises(OSError):
        rpc(service, app, "create", id="c1", value={"title": "Ship"}, operation_id="op-1")
    monkeypatch.setattr(os, "link", original_link)

    # The record is in storage, so the socket was told about it, at its stored version.
    later = SpaceService(spaces.store, spaces.access, viewer)
    stored = rpc(later, app, "get", id="c1")
    assert stored["value"] == {"title": "Ship"}
    assert await delivered(cursor) == [("shared", "cards", "c1", stored["version"], False)]
