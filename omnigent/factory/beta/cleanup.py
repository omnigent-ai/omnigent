"""What deleting a project removes from the beta tables, kind by kind.

Every document, event and queue item under a project's own scope goes by
primary-key prefix (the store's ``delete_project``). A kind kept outside the
project's scope either expires (a TTL) or names the project document that owns it
(``DocKind.owned_by``), and goes here with that document; the registry refuses a
kind with neither. Owned documents go first, while their owners still exist. Queue
items for a deleted project are dropped when a worker claims them, since the gate
is then closed.
"""

from __future__ import annotations

from omnigent.factory.beta.kinds import DOC_KINDS
from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore


def delete_project_batch(store: SqlAlchemyBetaFactoryStore, project_id: str) -> int:
    """Delete one bounded batch of a deleted project's beta rows; 0 once none are left.

    Each owned kind's documents go first, with their owners, then the rows under the
    project's own scope.
    """
    for name, kind in DOC_KINDS.items():
        owner = kind.owned_by
        if owner is not None and (
            removed := store.delete_with_reverse_docs(
                project_id, owner.kind, reverse_kind=name, key_field=owner.key_field
            )
        ):
            return removed
    return store.delete_project(project_id)


def delete_project(
    store: SqlAlchemyBetaFactoryStore, project_id: str, *, max_batches: int
) -> bool:
    """Delete a project's beta rows in up to *max_batches* batches; whether all went.

    Whatever is left, the deleted-project sweep removes later through
    :func:`delete_project_batch`.
    """
    return any(not delete_project_batch(store, project_id) for _ in range(max_batches))
