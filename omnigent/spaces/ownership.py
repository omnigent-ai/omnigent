"""Which server process owns a space, and the routing key clients send for it.

A deployment that runs several server processes can route every request for one space to
one of them (the owner), so the owner can keep the space's data in memory (see
:mod:`omnigent.stores.space_store.cache`). The server asks a :class:`SpaceOwnership` whether
it owns a space; a process that does not own it refuses the space's requests with
``wrong_replica`` and the routing key, and the client retries with that key.

OSS runs one process, so the default :class:`SingleProcessOwnership` owns every space. A
deployment that routes spaces replaces it through ``create_app(space_ownership=...)``, and may
override :meth:`SpaceOwnership.routing_key` to match its own router.
"""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod

__all__ = [
    "ROUTING_KEY_LENGTH",
    "SingleProcessOwnership",
    "SpaceOwnership",
    "routing_key",
]

ROUTING_KEY_LENGTH = 32


def routing_key(workspace_id: int | str | None, space_id: str) -> str:
    """The key that routes a space's requests: 32 lowercase hex characters.

    It hashes the workspace and the space, so the same space ID in two workspaces routes
    apart. Clients send it back as the ``X-Databricks-Omnigent-Slice-Key`` header.
    """
    digest = hashlib.sha256(f"{workspace_id or ''}:{space_id}".encode()).hexdigest()
    return digest[:ROUTING_KEY_LENGTH]


class SpaceOwnership(ABC):
    """Answers whether this server process owns a space."""

    @abstractmethod
    def owns(self, space_id: str) -> bool | None:
        """``True`` when this process owns the space, ``False`` when another does.

        ``None`` means the process cannot tell: the space is served without the owner's
        cache, and nothing is refused.
        """

    def routing_key(self, workspace_id: int | str | None, space_id: str) -> str:
        """The key a client sends for the space; overridable to match the deployment's router."""
        return routing_key(workspace_id, space_id)


class SingleProcessOwnership(SpaceOwnership):
    """The OSS default: one process, which owns every space."""

    def owns(self, space_id: str) -> bool | None:  # noqa: ARG002
        return True
