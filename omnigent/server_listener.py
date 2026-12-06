"""Transfer an owned TCP listener to a server subprocess without releasing its port."""

from __future__ import annotations

import os
import socket
import subprocess
from collections.abc import Sequence
from typing import Any


def spawn_server_process(
    argv: Sequence[str], *, listener: socket.socket | None = None, **kwargs: Any
) -> subprocess.Popen[bytes]:
    """Spawn a server, optionally handing it a listener the caller still owns."""
    if os.name != "posix" or listener is None:
        # Windows keeps the existing pick-then-bind behavior.
        if listener is not None:
            listener.close()
        return subprocess.Popen(argv, **kwargs)
    listener.listen(2048)
    # Accepted connections inherit this option, so restarts can rebind during TIME_WAIT.
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    inherited = tuple(kwargs.pop("pass_fds", ()))
    return subprocess.Popen(
        [*argv, "--listen-fd", str(listener.fileno())],
        pass_fds=(*inherited, listener.fileno()),
        **kwargs,
    )


def inherited_server_listener(descriptor: int) -> socket.socket:
    """Take ownership of a listener passed by the parent server launcher."""
    if descriptor < 0:
        raise ValueError("Invalid inherited server listener")
    return socket.socket(fileno=descriptor)
