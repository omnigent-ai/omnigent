"""Seed a published Space straight into a Space store, without a server."""

from __future__ import annotations

from omnigent.spaces.documents import ImmutableDocumentStore, StoreLimits
from omnigent.stores.space_store import SpaceStore


def space_state(store: SpaceStore, space_id: str) -> ImmutableDocumentStore:
    """The Space's ``code/state`` documents (settings, publication)."""
    return ImmutableDocumentStore(store.space_files(space_id), "code/state", limits=StoreLimits())


def publish_space(store: SpaceStore, space_id: str, owner: str) -> None:
    """Mark the Space as having a published revision."""
    space_state(store, space_id).create(
        "publication", "current", {"revision_id": "r1"}, "publish", owner
    )


def published_space(
    store: SpaceStore, name: str = "overview", *, owner: str, registration: str | None = None
) -> str:
    """Create a Space owned by *owner* (under *registration*) and publish it; returns its ID."""
    space = store.create(owner, name, owner_registration=registration)
    publish_space(store, space.id, owner)
    return space.id


def template_space(store: SpaceStore, name: str = "template", *, owner: str) -> str:
    """Create a published Space shared as a template; returns its ID."""
    space_id = published_space(store, name, owner=owner)
    space_state(store, space_id).create("settings", "current", {"mode": "template"}, "mode", owner)
    return space_id
