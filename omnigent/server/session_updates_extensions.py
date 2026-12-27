"""Optional feature-owned watchers on the shared browser updates connection."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any, Protocol


class SessionUpdatesExtension(Protocol):
    """Called under the socket's send lock, except for wait and close."""

    def watch(self, message: dict[str, Any]) -> bool: ...

    def frames(self, *, snapshot: bool = False) -> AsyncGenerator[dict[str, Any], None]: ...

    async def wait(self) -> None: ...

    def close(self) -> None: ...
