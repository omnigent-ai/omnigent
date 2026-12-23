"""The process-wide gate on in-memory image decoding, shared by sessions and Factory."""

from __future__ import annotations

import asyncio


def image_admission_gate() -> asyncio.Semaphore:
    """Return the semaphore that limits concurrent in-memory image decoding."""
    from omnigent.server.routes.sessions.routes_resources import _get_image_compression_gate

    return _get_image_compression_gate()
