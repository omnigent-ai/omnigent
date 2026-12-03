"""Deployment-provided principal scopes for Factory background content reads."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.db.envelope import EnvelopeCipherUnavailableError, EnvelopeWorkspaceError

BackgroundScope = Callable[[int], AbstractContextManager[None]]
_provider: BackgroundScope | None = None


class BackgroundScopeUnavailableError(EnvelopeCipherUnavailableError):
    """A workspace's background principal could not be created or entered."""


def set_background_scope(provider: BackgroundScope | None) -> None:
    """Set the principal provider; None restores plain workspace scopes.

    Providers must not block: notification workers enter them on the event loop.
    Creation or entry may raise EnvelopeCipherUnavailableError for a workspace outage.
    The wrapper binds the workspace; providers must not change it.
    """
    global _provider
    _provider = provider


@contextmanager
def background_scope(workspace_id: int) -> Iterator[None]:
    """Bind the workspace and its optional nonblocking background principal.

    Only unavailable errors from provider creation or entry are reclassified.
    Worker body, context exit, and workspace mismatch errors propagate unchanged.
    """
    with workspace_scope(workspace_id), ExitStack() as stack:
        try:
            if _provider is not None:
                stack.enter_context(_provider(workspace_id))
        except EnvelopeCipherUnavailableError as exc:
            raise BackgroundScopeUnavailableError("background principal unavailable") from exc
        if current_workspace_id() != workspace_id:
            raise EnvelopeWorkspaceError("background provider changed its workspace")
        yield
