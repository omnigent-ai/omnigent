"""The process-wide gate on in-memory image decoding, shared by sessions and Factory."""

from __future__ import annotations

import asyncio

# Created lazily on the running loop, shared across all in-memory image consumers.
_image_compression_gate: asyncio.Semaphore | None = None


def image_admission_gate() -> asyncio.Semaphore:
    """Return the semaphore that limits concurrent in-memory image decoding."""
    global _image_compression_gate
    if _image_compression_gate is None:
        from omnigent.server.server_config import image_compression_concurrency

        _image_compression_gate = asyncio.Semaphore(image_compression_concurrency())
    return _image_compression_gate
