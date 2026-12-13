"""The workspace API's Unix socket, bound before its service is loaded.

The host names this socket in its hello, but serving it needs the workspace
service's imports. Binding is cheap, so the host binds first, registers with the
server, and starts serving afterwards; a caller that connects in between waits
in the listen backlog.
"""

from __future__ import annotations

import contextlib
import importlib.util
import logging
import shutil
import socket
import tempfile
from dataclasses import dataclass
from pathlib import Path

from omnigent.host.workspace_tokens import new_token_key

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkspaceSocketBinding:
    """A listening workspace socket that nothing serves yet.

    :param path: The socket, inside a directory only this user can enter.
    :param token_key: Key the server signs this socket's tokens with.
    :param sock: The bound, listening socket.
    """

    path: Path
    token_key: str
    sock: socket.socket

    def discard(self) -> None:
        """Close the socket and remove its directory (best-effort)."""
        with contextlib.suppress(OSError):
            self.sock.close()
        shutil.rmtree(self.path.parent, ignore_errors=True)


def workspace_api_installed() -> bool:
    """Return whether `omnigent[workspace-api]` is installed, without importing it."""
    try:
        return importlib.util.find_spec("connectrpc") is not None
    except (ImportError, ValueError):
        return False


def bind_workspace_socket() -> WorkspaceSocketBinding | None:
    """Bind a fresh owner-only Unix socket for the workspace API.

    :returns: The binding, or ``None`` when the socket could not be created.
        Direct access is an optimization, so the host carries on without it.
    """
    directory: Path | None = None
    try:
        # mkdtemp's directory is mode 0700, so no other user can reach the socket.
        directory = Path(tempfile.mkdtemp(prefix="omnigent-workspace-"))
        path = directory / "workspace.sock"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(path))
            path.chmod(0o600)
            sock.listen()
        except OSError:
            sock.close()
            raise
    except (OSError, AttributeError):  # AttributeError: no AF_UNIX on this platform
        _logger.warning(
            "Workspace socket could not be created; direct access is off", exc_info=True
        )
        if directory is not None:
            shutil.rmtree(directory, ignore_errors=True)
        return None
    return WorkspaceSocketBinding(path=path, token_key=new_token_key(), sock=sock)
