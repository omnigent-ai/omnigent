"""Transfer an owned stream listener to a server subprocess without releasing its port."""

from __future__ import annotations

import os
import socket
import subprocess
from collections.abc import Sequence
from contextlib import suppress
from typing import Any

import click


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
        raise click.UsageError("Invalid inherited server listener descriptor")
    try:
        listener = socket.socket(fileno=descriptor)
    except OSError as exc:
        with suppress(OSError):
            os.close(descriptor)
        raise click.UsageError("Inherited listener must be a listening stream socket") from exc
    try:
        if listener.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM:
            raise click.UsageError("Inherited listener must be a stream socket")
        try:
            listening = listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
        except OSError:
            # macOS has no SO_ACCEPTCONN (ENOPROTOOPT). listen() is harmless on a socket that
            # already listens, and makes sure this one does.
            listener.listen(socket.SOMAXCONN)
            listening = True
        if not listening:
            raise click.UsageError("Inherited listener must already be listening")
    except BaseException:
        listener.close()
        raise
    # Keep a later exec'd child from holding the port after this server exits.
    listener.set_inheritable(False)
    return listener
