"""Import optional heavy modules on first use without holding the event loop."""

from __future__ import annotations

import asyncio
import importlib
import sys
from types import ModuleType

_imported: set[str] = set()


async def import_off_loop(name: str) -> ModuleType:
    """Return module *name*, importing it in a worker thread the first time.

    Later calls read ``sys.modules`` directly, so a warm caller never waits for
    the default executor.

    :param name: Dotted module name, e.g. ``"mcp.client.streamable_http"``.
    :returns: The imported module.
    """
    if name not in _imported or name not in sys.modules:
        await asyncio.to_thread(importlib.import_module, name)
        _imported.add(name)
    return sys.modules[name]
