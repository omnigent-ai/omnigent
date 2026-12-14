"""Shared setup for the space service tests: a local store and explicit grants."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.runtime.space_data_stream import Cursor, SpaceUpdateHub
from omnigent.spaces.access import (
    FULL_ACCESS,
    NO_ACCESS,
    TEMPLATE_ONLY,
    SharedPage,
    SharedSpace,
    SpaceAccess,
    SpacePermissions,
)
from omnigent.spaces.progress import SessionStateReader
from omnigent.spaces.service import SpaceService, SpaceViewer
from omnigent.stores.space_store import Space, SpaceFiles
from omnigent.stores.space_store.local import LocalSpaceStore

READ = SpacePermissions(read=True)
DATA_EDIT = SpacePermissions(read=True, write_data=True)
EDIT = SpacePermissions(read=True, write_data=True, publish=True)


def person(number: int) -> str:
    return f"person{number}@example.com"


class GrantedAccess(SpaceAccess):
    """Owners get everything; anyone else exactly the permissions a test grants them."""

    def __init__(self, store: LocalSpaceStore) -> None:
        self.store = store
        self.grants: dict[tuple[str, str], SpacePermissions] = {}

    def share(self, space: dict, user: int, permissions: SpacePermissions) -> None:
        self.grants[person(user), space["id"]] = permissions

    def permissions(self, viewer_id: str, space: Space) -> SpacePermissions:
        if viewer_id == space.owner_id:
            return FULL_ACCESS
        return self.grants.get((viewer_id, space.id), NO_ACCESS)

    def shared_with(
        self, viewer_id: str, *, limit: int = 100, cursor: str | None = None
    ) -> SharedPage:
        ids = sorted(app for user, app in self.grants if user == viewer_id)
        ids = [app for app in ids if cursor is None or app > cursor]
        found = self.store.get_many(ids[:limit])
        more = ids[limit - 1] if len(ids) > limit else None
        return SharedPage(
            [SharedSpace(found[app], "user") for app in ids[:limit] if app in found], more
        )

    def forget(self, space_id: str) -> None:
        self.grants = {key: value for key, value in self.grants.items() if key[1] != space_id}

    def has_grants_outside_mode(self, space_id: str, mode: str) -> bool:
        # A template takes only "Can use as template" grants.
        return mode == "template" and any(
            app == space_id and permissions != TEMPLATE_ONLY
            for (_, app), permissions in self.grants.items()
        )

    def can_use_template(self, viewer_id, template_id, owner_id, owner_registration=None):  # type: ignore[no-untyped-def]
        # This store's template IDs are its space IDs.
        found = self.grants.get((viewer_id, template_id), NO_ACCESS)
        return found.use_template or found.read


class HookedFiles(SpaceFiles):
    """A space's real files, with test hooks before a create and after a listing."""

    def __init__(self, inner: SpaceFiles, store: HookedStore) -> None:
        self.inner = inner
        self.store = store

    def exclusive(self, name: str):  # type: ignore[override]
        # The wrapped store's real lock, so tests exercise its exclusion, unless a test
        # models a store without one.
        if not self.store.locks:
            return super().exclusive(name)
        return self.inner.exclusive(name)

    def read_json(self, path: str) -> dict:
        return self.inner.read_json(path)

    def create_json(self, path: str, value: dict) -> None:
        if self.store.before_create is not None:
            self.store.before_create(path)
        self.inner.create_json(path, value)

    def list_paths(self, path: str) -> list[str]:
        entries = self.inner.list_paths(path)
        if self.store.after_list is not None:
            self.store.after_list(path, entries)
        return entries

    def list_page(self, path: str, *, after: str | None, limit: int) -> tuple[list[str], bool]:
        # The wrapped store's paged read, so service scenarios exercise it.
        names, more = self.inner.list_page(path, after=after, limit=limit)
        if self.store.after_list is not None:
            self.store.after_list(path, names)
        return names, more

    def mkdirs(self, path: str) -> None:
        self.inner.mkdirs(path)

    @property
    def supports_delete(self) -> bool:  # type: ignore[override]
        return self.inner.supports_delete

    def delete_tree(self, path: str) -> None:
        self.inner.delete_tree(path)


class HookedStore(LocalSpaceStore):
    before_create: Callable[[str], None] | None = None
    locks = True
    after_list: Callable[[str, list[str]], None] | None = None

    def space_files(self, space_id: str) -> SpaceFiles:
        return HookedFiles(super().space_files(space_id), self)

    def user_files(self, user_id: str, *, owner_registration: str | None = None) -> SpaceFiles:
        # Each user's own files take the same hooks: drafts, viewer records and space
        # sessions live there.
        return HookedFiles(
            super().user_files(user_id, owner_registration=owner_registration), self
        )


class Fixture:
    """A store, its grants and a service per person."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.store = HookedStore(str(root))
        self.access = GrantedAccess(self.store)

    def service(self, user: int = 1, sessions: SessionStateReader | None = None) -> SpaceService:
        return SpaceService(self.store, self.access, SpaceViewer(person(user)), sessions)

    def snapshot(self) -> dict[str, bytes]:
        """Every stored file, to show a refused request wrote nothing."""
        return {
            str(path.relative_to(self.root)): path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }

    def revision_path(self, app: dict, revision_id: str) -> Path:
        return (
            self.root
            / "spaces"
            / app["id"]
            / "files"
            / "code"
            / "revisions"
            / f"{revision_id}.json"
        )


@pytest.fixture
def spaces(tmp_path: Path) -> Fixture:
    return Fixture(tmp_path / "spaces")


def late_on_the_third_staged_file(
    monkeypatch: pytest.MonkeyPatch, while_late: Callable[[], None] | None = None, nth: int = 3
) -> None:
    """Make the deadline pass while the *nth* temp file of an operation is written, then run
    *while_late* there, still inside the write. Only the file-open boundary is patched; the
    store's staging and its fence checks run unchanged."""
    from omnigent.stores.space_store import deadline as deadline_module

    now = [0.0]
    monkeypatch.setattr(deadline_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    real_fdopen = os.fdopen
    staged = [0]

    def counting_fdopen(fd, mode="r", *args, **keywords):  # type: ignore[no-untyped-def]
        if "w" in mode:
            staged[0] += 1
            if staged[0] == nth:
                now[0] = 5.0
                if while_late is not None:
                    while_late()
        return real_fdopen(fd, mode, *args, **keywords)

    monkeypatch.setattr(os, "fdopen", counting_fdopen)


def watch(hub: SpaceUpdateHub, space_id: str, viewer: SpaceViewer) -> Cursor:
    """Register a socket of *viewer* on *space_id* and take the cursor its stream reads, as the
    update route does. Call on the event loop."""
    hub.subscribe(space_id, viewer.user_id, viewer.key)
    return hub.cursor(space_id, viewer.key)


async def delivered(cursor: Cursor) -> list[tuple[str, str, str, bool]]:
    """The changes the hub has appended to *cursor*'s logs, in sequence order, as
    ``(scope, collection, id, deleted)``. Changes published from the loop thread land once the
    loop runs its callbacks, so a few turns come first."""
    for _ in range(3):
        await asyncio.sleep(0)
    events = sorted([*cursor.space.entries, *cursor.viewer.entries], key=lambda e: e["seq"])
    return [(e["scope"], e["collection"], e["id"], e["deleted"]) for e in events]
