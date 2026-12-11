"""Working-copy comparisons served from the latest snapshot commit instead of the working tree.

With the ``working_copy_snapshot`` flag on, a comparison whose head is the working copy lists
the files that differ between its base and the snapshot, as for any committed head, so no
request walks the working tree or reads its files. Before the first snapshot for the current
HEAD exists, it lists the committed changes alone, and a capture runs in the background.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

from connectrpc.code import Code
from connectrpc.errors import ConnectError

from omnigent.api.workspace.v1alpha1.workspace_pb2 import (
    COMPARISON_PROBLEM_MULTIPLE_REPOSITORIES,
    NESTED_REPOSITORY_HANDLING_AS_MULTIPLE_REPOSITORIES,
    NESTED_REPOSITORY_HANDLING_UNSPECIFIED,
    NestedRepositoryHandling,
)
from omnigent.api.workspace.v1alpha1.workspace_pb2 import WorkingCopySnapshot as SnapshotMessage
from omnigent.host.workspace_git import snapshot_store, snapshots
from omnigent.host.workspace_git.runner import Deadline, GitError, GitRepository
from omnigent.host.workspace_git.snapshot_capture import WorkingCopySnapshot
from omnigent.host.workspace_git.working_copy import (
    ComparisonBase,
    ComparisonUnavailableError,
    WorkingCopyChanges,
)


def _store_view(store: GitRepository, repository: GitRepository) -> GitRepository:
    """The store, seen from the folder the request compared, so paths stay relative to it."""
    return dataclasses.replace(
        store, working_directory=repository.working_directory, prefix=repository.prefix
    )


async def snapshot_changes(
    repository: GitRepository,
    base: ComparisonBase,
    workspace: Path,
    deadline: Deadline,
    *,
    nested_repositories: NestedRepositoryHandling = NESTED_REPOSITORY_HANDLING_UNSPECIFIED,
) -> WorkingCopyChanges | None:
    """List a working-copy comparison from the snapshot, or ``None`` to list the working tree.

    ``None`` when the flag is off, or when captures of this checkout fail and no snapshot
    of its HEAD exists.

    :param repository: The checkout, at the folder the request compared.
    :param base: The resolved comparison; its head is HEAD.
    :param workspace: The workspace the request reads, for the store's sandbox check.
    :param nested_repositories: How to answer a snapshot holding an untracked repository
        under the folder; an older client leaves it unset and gets it as one changed entry.
    """
    from omnigent.host.workspace_git.comparison import list_revision_changes

    manager = snapshots.working_copy_snapshots()
    if manager is None:
        return None
    # The store's check first, so a store found changed is captured again right away.
    store = await manager.store_for(repository)
    latest = manager.latest(repository, workspace)
    current = latest is not None and latest.head == base.head
    if not current and manager.failing(repository):
        # Captures fail here, e.g. the store would be in the workspace: list the working tree
        # as without snapshots, rather than committed changes that would look clean.
        return None
    message = SnapshotMessage(capturing=manager.capturing(repository))
    reader, head = repository, base.head
    if (
        nested_repositories == NESTED_REPOSITORY_HANDLING_AS_MULTIPLE_REPOSITORIES
        and latest is not None
        and current
        and _nested_repository_under(latest, repository)
    ):
        # As the live listing answers: Automatic then lists each repository's changes.
        raise ComparisonUnavailableError(COMPARISON_PROBLEM_MULTIPLE_REPOSITORIES)
    if latest is not None and current and _usable(latest, store):
        _finished(message, latest, repository)
        if latest.commit is not None and store is not None:
            reader, head = _store_view(store, repository), latest.commit
    committed = dataclasses.replace(base, head=head, head_is_working_copy=False)
    try:
        changes = await list_revision_changes(reader, committed, deadline)
    except GitError as error:
        if reader is repository or not snapshot_store.is_missing_object_error(error):
            raise
        # The user's gc pruned an object the snapshot shares: committed changes for now,
        # which read as pending, never as finished, while a capture starts again.
        manager.mark_objects_missing(repository)
        manager.latest(repository, workspace)
        message = SnapshotMessage(capturing=manager.capturing(repository))
        changes = await list_revision_changes(
            repository, dataclasses.replace(committed, head=base.head), deadline
        )
    changes.base = dataclasses.replace(base, snapshot=message)
    return changes


async def snapshot_reader(
    repository: GitRepository, commit: str, deadline: Deadline
) -> GitRepository | None:
    """The store to read ``commit`` from, when it's one of this checkout's kept snapshots.

    :returns: ``None`` for a commit of the checkout itself, read from there.
    :raises ConnectError: FAILED_PRECONDITION for a snapshot no longer kept, so the client
        lists the comparison again, as for any comparison that changed since it was listed.
    """
    manager = snapshots.working_copy_snapshots()
    if manager is None:
        return None
    store = await manager.store_for(repository)
    if store is not None and commit in manager.kept(repository):
        return _store_view(store, repository)
    found = await repository.run_unchecked(
        ["cat-file", "-e", f"{commit}^{{commit}}"], deadline=deadline
    )
    if found.success:
        return None
    raise ConnectError(
        Code.FAILED_PRECONDITION, "That snapshot of the working copy has been replaced"
    )


def _nested_repository_under(latest: WorkingCopySnapshot, repository: GitRepository) -> bool:
    """Whether the snapshot holds an untracked repository inside the folder compared."""
    return any(path.startswith(repository.prefix) for path in latest.nested_repositories)


async def working_copy_entry(
    repository: GitRepository, head: str, workspace: Path
) -> SnapshotMessage | None:
    """The working copy as a commit above ``head``, for the Diffs page's commit list."""
    manager = snapshots.working_copy_snapshots()
    if manager is None:
        return None
    store = await manager.store_for(repository)
    latest = manager.latest(repository, workspace)
    if (latest is None or latest.head != head) and manager.failing(repository):
        return None  # no snapshot to offer, nor one coming
    message = SnapshotMessage(capturing=manager.capturing(repository))
    if latest is not None and latest.head == head and _usable(latest, store):
        _finished(message, latest, repository)
    return message


def _usable(latest: WorkingCopySnapshot | None, store: GitRepository | None) -> bool:
    """Whether ``latest`` can be served: a clean capture, or a commit its store still has.

    A snapshot whose store was evicted, or failed its check, isn't: its response must read
    as pending, not as a finished capture that found nothing.
    """
    return latest is not None and (latest.commit is None or store is not None)


def _finished(
    message: SnapshotMessage, latest: WorkingCopySnapshot, repository: GitRepository
) -> None:
    """Describe ``latest`` in ``message`` as a finished capture of ``repository``'s folder."""
    message.captured_at_unix = int(latest.captured_at)
    message.skipped_files = latest.skipped_under(repository.prefix)
    message.commit = latest.commit or ""
