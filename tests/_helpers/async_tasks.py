"""Read suspended await chains for asynchronous test diagnostics."""

from __future__ import annotations


def format_await_chain(awaitable: object) -> list[str]:
    """Return file:line:function entries for nested coroutines and generators."""
    frames: list[str] = []
    current = awaitable
    while current is not None:
        frame = (
            getattr(current, "cr_frame", None)
            or getattr(current, "gi_frame", None)
            or getattr(current, "ag_frame", None)
        )
        if frame is not None:
            frames.append(f"{frame.f_code.co_filename}:{frame.f_lineno}:{frame.f_code.co_name}")
        current = (
            getattr(current, "cr_await", None)
            or getattr(current, "gi_yieldfrom", None)
            or getattr(current, "ag_await", None)
        )
    return frames
