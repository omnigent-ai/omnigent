"""What deleting a project removes from the beta tables.

Every document, event and queue item under a project's own scope goes by
primary-key prefix (the store's ``delete_project``). A kind kept outside the
project's scope expires (a TTL); the registry refuses one without. A workspace-wide
claim the project's documents held stays until the retention sweep releases it, and
another project can take it over meanwhile, since its holder is gone. Queue items
for a deleted project are dropped when a worker claims them, since the gate is then
closed.
"""

from __future__ import annotations

from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore


def delete_project_batch(store: SqlAlchemyBetaFactoryStore, project_id: str) -> int:
    """Delete one bounded batch of a deleted project's beta rows; 0 once none are left."""
    return store.delete_project(project_id)


def delete_project(
    store: SqlAlchemyBetaFactoryStore, project_id: str, *, max_batches: int
) -> bool:
    """Delete a project's beta rows in up to *max_batches* batches; whether all went.

    Whatever is left, the deleted-project sweep removes later through
    :func:`delete_project_batch`.
    """
    return any(not delete_project_batch(store, project_id) for _ in range(max_batches))
