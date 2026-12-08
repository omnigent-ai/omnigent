"""A server secret kept in a file in the data directory, so it outlives the process."""

from __future__ import annotations

import os
import secrets
from pathlib import Path


def load_or_create_secret(path: Path, *, size: int = 32) -> bytes:
    """The hex secret in *path*, creating it, readable only by its owner, on first use.

    Two processes that create it at once agree: the one that loses the race reads the winner's.

    :param path: The key file, e.g. ``<data-dir>/session-credential.key``.
    :param size: Bytes in a new secret.
    :returns: The secret's bytes.
    :raises OSError: The file can't be read or created.
    """
    try:
        return bytes.fromhex(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_hex(size)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return bytes.fromhex(path.read_text(encoding="ascii").strip())
    with os.fdopen(descriptor, "w", encoding="ascii") as handle:
        handle.write(key)
    return bytes.fromhex(key)
