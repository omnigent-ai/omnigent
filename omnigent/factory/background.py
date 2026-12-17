"""Deployment-provided principal scopes for Factory background content reads."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager, nullcontext
from typing import TYPE_CHECKING

from omnigent.db.account_authority import account_authority_scope
from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.db.envelope import EnvelopeCipherUnavailableError, EnvelopeWorkspaceError

if TYPE_CHECKING:
    from omnigent.entities import Project
    from omnigent.factory.runtime import FactoryRuntime

# The hook must answer by project id even after the project has been deleted.
OwnsProject = Callable[[str], bool]
BackgroundScope = Callable[[int], AbstractContextManager[None]]
_provider: BackgroundScope | None = None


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


@asynccontextmanager
async def project_background_scope(
    runtime: FactoryRuntime, workspace_id: int, project_id: str
) -> AsyncIterator[Project | None]:
    """Refresh the project gate under the workspace principal, then bind its owner."""
    with background_scope(workspace_id):
        project = await asyncio.to_thread(runtime.project, project_id)
        owner_id = project.user_id if project is not None else None
        generation = (
            await asyncio.to_thread(runtime.tickets.notification_owner_generation, owner_id)
            if owner_id is not None
            else None
        )
        with account_authority_scope(owner_id, generation):
            yield project
