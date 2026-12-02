"""What deleting a project removes from the beta tables, kind by kind.

Every document and event under a project's own scope goes by
primary-key prefix (the store's ``delete_project``). A kind kept outside the
project's scope either expires (a TTL) or names the project document that owns it
(``DocKind.owned_by``), and goes here with that document; the registry refuses a
kind with neither. Owned documents go first, while their owners still exist.
Queue items use a separate primary-key walk in the deleted-project sweep, so
cleanup does not depend on consumers running or a project having other beta rows.
"""

from __future__ import annotations

from omnigent.factory.beta.kinds import DOC_KINDS
from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore


def delete_project_batch(store: SqlAlchemyBetaFactoryStore, project_id: str) -> int:
    """Delete one bounded batch of project-indexed beta rows; 0 once none are left.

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
    """Run up to *max_batches* of project-indexed cleanup; whether it finished.

    Whatever is left, the deleted-project sweep removes later through
    :func:`delete_project_batch`. Queue rows are always left to the queue sweep.
    """
    return any(not delete_project_batch(store, project_id) for _ in range(max_batches))
