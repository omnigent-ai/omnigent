"""A server secret kept in a file in the data directory, so it outlives the process."""

from __future__ import annotations

import contextlib
import os
import secrets
import tempfile
from pathlib import Path


def load_or_create_secret(path: Path, *, size: int = 32) -> bytes:
    """The hex secret in *path*, creating it, readable only by its owner, on first use.

    A new key is written in full before it appears under *path*, so no process ever reads a
    partial one. Two processes that create it at once agree: the one that loses reads the
    winner's.

    :param path: The key file, e.g. ``<data-dir>/session-credential.key``.
    :param size: Bytes in a new secret.
    :returns: The secret's bytes.
    :raises OSError: The file can't be read or created.
    :raises ValueError: The file holds no usable key; it names the file to delete.
    """
    if path.exists():
        return _read_secret(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="ascii") as handle:
            handle.write(secrets.token_hex(size))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        with contextlib.suppress(FileExistsError):
            os.link(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
    return _read_secret(path)


def _read_secret(path: Path) -> bytes:
    text = path.read_text(encoding="ascii").strip()
    try:
        secret = bytes.fromhex(text)
    except ValueError:
        secret = b""
    if not secret:
        raise ValueError(f"{path} holds no usable key; delete it to make a new one")
    return secret
