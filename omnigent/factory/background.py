"""Project ownership and principal scopes for Factory background work."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Iterator,
    Sequence,
)
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager, nullcontext
from typing import TYPE_CHECKING, Any, NamedTuple

from omnigent.db.account_authority import account_authority_scope
from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.db.envelope import EnvelopeCipherUnavailableError, EnvelopeWorkspaceError

if TYPE_CHECKING:
    from omnigent.entities import Project
    from omnigent.factory.runtime import FactoryRuntime

_logger = logging.getLogger(__name__)
OWNED_PROJECTS_TIMEOUT_SECONDS = 2.0

# The hook must answer by project id even after the project has been deleted.
OwnedProjects = Callable[[Sequence[str]], Awaitable[Collection[str]]]
ProjectFilter = Callable[[Sequence[str]], set[str]]
BackgroundScope = Callable[[int], AbstractContextManager[None]]
_provider: BackgroundScope | None = None


class OwnershipResult(NamedTuple):
    """Projects absent from both sets have unknown ownership."""

    owned: set[str]
    not_owned: set[str]


ResolveProjects = Callable[[Sequence[str]], Coroutine[Any, Any, OwnershipResult]]


class ProjectOwnership:
    """Share one outstanding lookup between the server's outbox and retention ticks."""

    def __init__(self) -> None:
        self._pending: asyncio.Task[set[str] | None] | None = None

    def for_tick(self, hook: OwnedProjects) -> ResolveProjects:
        """Try each project once per tick, caching only confirmed answers."""
        checked: set[str] = set()
        owned: set[str] = set()
        not_owned: set[str] = set()
        blocked = self._pending is not None

        async def resolve(project_ids: Sequence[str]) -> OwnershipResult:
            nonlocal blocked
            requested = tuple(dict.fromkeys(key for key in project_ids if key not in checked))
            checked.update(requested)
            if requested and self._pending is not None:
                blocked = True
            if requested and not blocked:
                # A timeout must not cancel a hook whose thread can still be running.
                task = asyncio.create_task(self._lookup(hook, requested))
                self._pending = task
                done, _ = await asyncio.wait([task], timeout=OWNED_PROJECTS_TIMEOUT_SECONDS)
                if done and not task.cancelled():
                    batch = task.result()
                    if batch is not None:
                        owned.update(batch)
                        not_owned.update(set(requested) - batch)
                else:
                    blocked = True
            result = OwnershipResult(
                owned.intersection(project_ids), not_owned.intersection(project_ids)
            )
            _logger.debug(
                "Factory project ownership: owned=%d not_owned=%d",
                len(result.owned),
                len(result.not_owned),
            )
            return result

        return resolve

    def for_sweep(self, hook: OwnedProjects) -> ProjectFilter:
        """Let the retention thread submit each page to the outbox's event loop."""
        loop = asyncio.get_running_loop()
        resolve = self.for_tick(hook)

        def filter_projects(project_ids: Sequence[str]) -> set[str]:
            return asyncio.run_coroutine_threadsafe(resolve(project_ids), loop).result().owned

        return filter_projects

    async def _lookup(self, hook: OwnedProjects, requested: Sequence[str]) -> set[str] | None:
        try:
            return set(requested).intersection(await hook(requested))
        except Exception:  # noqa: BLE001 - Leave the batch untouched without logging hook data.
            return None
        finally:
            self._pending = None


class BackgroundScopeUnavailableError(EnvelopeCipherUnavailableError):
    """A workspace's background principal could not be created or entered."""


def set_background_scope(provider: BackgroundScope | None) -> None:
    """Set the principal provider; None restores plain workspace scopes.

    Providers must not block: notification workers enter them on the event loop.
    Creation or entry may raise EnvelopeCipherUnavailableError for a workspace outage.
    The wrapper binds the workspace; providers must not change it.
    Principal state must propagate through asyncio.to_thread, for example via ContextVar.
    """
    global _provider
    _provider = provider


@contextmanager
def background_scope(workspace_id: int) -> Iterator[None]:
    """Bind the workspace and its optional nonblocking background principal.

    Only unavailable errors from provider creation or entry are reclassified.
    Worker body, context exit, and workspace mismatch errors propagate unchanged.
    """
    with workspace_scope(workspace_id):
        try:
            scope = _provider(workspace_id) if _provider is not None else nullcontext()
            scope.__enter__()
        except EnvelopeCipherUnavailableError as exc:
            raise BackgroundScopeUnavailableError("background principal unavailable") from exc
        try:
            if current_workspace_id() != workspace_id:
                raise EnvelopeWorkspaceError("background provider changed its workspace")
            yield
        except BaseException:
            # Providers clean up, but cannot suppress worker or workspace failures.
            scope.__exit__(*sys.exc_info())
            raise
        else:
            scope.__exit__(None, None, None)


async def project_owner_scope(
    runtime: FactoryRuntime,
    project: Project | None,
    owner_scope: Callable[[str | None], AbstractContextManager[object]] | None = None,
) -> AbstractContextManager[object]:
    """The scope background work enters to act as *project*'s owner.

    A deployment's owner hook binds the owner when it supplies one. Otherwise the owner's
    account is bound at the generation the tickets store reads now, without a
    request-scoped identity lookup; a deleted or unknown owner gets no generation.
    """
    owner_id = project.user_id if project is not None else None
    if owner_scope is not None and project is not None:
        return await asyncio.to_thread(owner_scope, owner_id)
    generation = (
        await asyncio.to_thread(runtime.tickets.notification_owner_generation, owner_id)
        if owner_id is not None
        else None
    )
    return account_authority_scope(owner_id, generation)


@asynccontextmanager
async def project_background_scope(
    runtime: FactoryRuntime,
    workspace_id: int,
    project_id: str,
    *,
    owner_scope: Callable[[str | None], AbstractContextManager[object]] | None = None,
) -> AsyncIterator[Project | None]:
    """Refresh the project gate under the workspace principal, then bind its owner."""
    with background_scope(workspace_id):
        project = await asyncio.to_thread(runtime.project, project_id)
        scope = await project_owner_scope(runtime, project, owner_scope)
        with scope:
            yield project
