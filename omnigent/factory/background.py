"""Deployment-provided principal scopes for Factory background content reads."""

import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext

from omnigent.db.account_authority import account_authority_scope
from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.db.envelope import EnvelopeCipherUnavailableError, EnvelopeWorkspaceError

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


@contextmanager
def project_background_scope(workspace_id: int, owner_id: str | None) -> Iterator[None]:
    """Run in the project's workspace as its owner without loading an account generation."""
    with background_scope(workspace_id), account_authority_scope(owner_id, None):
        yield
