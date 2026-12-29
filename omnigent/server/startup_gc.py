"""Keep the cycle collector off while the server imports and builds its startup heap.

Startup allocates a large graph of modules, classes and routes that lives as long as the
server, so each collection pass during it finds almost nothing. The server freezes that heap
right after startup (``_freeze_startup_heap``), and resumes collection once it has.
"""

from __future__ import annotations

import gc

_paused = False


def pause_for_startup() -> bool:
    """Turn the cycle collector off unless it already was; returns whether this call did.

    :returns: ``True`` when this call disabled it, so a matching :func:`resume_after_startup`
        will turn it back on. A process that disabled GC itself keeps it disabled.
    """
    global _paused
    if _paused or not gc.isenabled():
        return False
    gc.disable()
    _paused = True
    return True


def resume_after_startup() -> None:
    """Turn the cycle collector back on if :func:`pause_for_startup` turned it off.

    Safe to call more than once and from any exit path: it does nothing when the pause
    was never taken or was already released.
    """
    global _paused
    if _paused:
        _paused = False
        gc.enable()
