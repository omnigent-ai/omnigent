"""What deleting a project removes from the beta tables, kind by kind.

Every document, event and queue item under a project's own scope goes by
primary-key prefix (the store's ``delete_project``).
A kind kept outside the project's scope either expires (a TTL) or has a cleaner
here, so a deleted project leaves nothing behind for good. Cleaners run first,
while the project's documents they read still exist. Queue items for a deleted
project are dropped when a worker claims them, since the gate is then closed.
"""

from __future__ import annotations

from collections.abc import Callable

from omnigent.factory.beta.kinds import DOC_KINDS, Scope
from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore

#: Deletes one bounded batch of a deleted project's rows; returns how many went.
Cleaner = Callable[[SqlAlchemyBetaFactoryStore, str], int]


def _delete_with_reverse(source: str, key_field: str, reverse: str) -> Cleaner:
    def clean(store: SqlAlchemyBetaFactoryStore, project_id: str) -> int:
        return store.delete_with_reverse_docs(
            project_id, source, reverse_kind=reverse, key_field=key_field
        )

    return clean


#: Cleaners by the kind they remove.
CLEANERS: dict[str, Cleaner] = {
    # A binding's payload names its channel, and the channel's payload names the
    # project (``project_id``); each binding goes with its channel's claim.
    "slack_channel": _delete_with_reverse("slack_binding", "channel_id", "slack_channel"),
}


def uncleaned_kinds() -> list[str]:
    """Kinds outside a project's scope with neither a TTL nor a cleaner; should be none."""
    return [
        name
        for name, kind in DOC_KINDS.items()
        if kind.scope is not Scope.PROJECT and kind.ttl_days is None and name not in CLEANERS
    ]


def delete_project_batch(store: SqlAlchemyBetaFactoryStore, project_id: str) -> int:
    """Delete one bounded batch of a deleted project's beta rows; 0 once none are left.

    Each cleaner's rows go first, then those under the project's own scope.
    """
    for clean in CLEANERS.values():
        if removed := clean(store, project_id):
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
