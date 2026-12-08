"""Take one file sent to a terminal, in memory, for forwarding to the session's own runner.

The runner tunnel carries a request as one frame, so the server reads the whole
file first. It reads only through ``request.stream()`` against the declared
length and the file's cap, and holds at most one file per session and a few per
process, so a body can't grow memory without bound. Nothing is written to disk.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from typing import TYPE_CHECKING

from fastapi import HTTPException
from starlette.requests import ClientDisconnect

from omnigent.terminals.file_names import TERMINAL_FILE_MAX_BYTES

if TYPE_CHECKING:
    from fastapi import Request

    from omnigent.inner.native_attachments import FilesystemAttachmentPolicy

# A body must arrive at least this fast, and gets at least this long, so a stalled or
# trickled upload can't hold a slot: 10 MB gets 40 s.
MIN_READ_BYTES_PER_S = 256 * 1024
MIN_READ_DEADLINE_S = 30.0
# The runner's answers are bounded here too: the tunnel ignores HTTPX timeouts, and a
# runner that stalls mid-write would otherwise keep the slot and the bytes.
RUNNER_PROBE_DEADLINE_S = 10.0
MIN_RUNNER_STAGE_DEADLINE_S = 120.0

# Answered to the page, which words each one; never carries a name or a path.
REFUSAL_MESSAGES = {
    "feature_off": "Files can't be added to terminals on this server.",
    "invalid_name": "This file's name can't be used in a terminal.",
    "unsupported_type": "This type of file can't be added to a terminal.",
    "length_required": "The file's size wasn't sent.",
    "too_large": "Files over 10 MB can't be added to a terminal yet.",
    "incomplete": "The file didn't arrive in full. Try again.",
    "busy": "Another file is still being added.",
    "not_found": "The terminal isn't running.",
    "runner_unavailable": "The terminal's computer isn't connected.",
    "runner_timeout": (
        "The terminal's computer didn't answer in time. If the file got there, "
        "it's removed when the terminal closes."
    ),
    "runner_outdated": "Update Omnigent on the terminal's computer to add files to terminals.",
    "agent_request": "Agents can't send files to terminals.",
    "sandbox_unsupported": "Files can't be added to this sandboxed terminal.",
    "unsupported_platform": "Files can only be added to terminals on macOS and Linux for now.",
    "terminal_quota": "This terminal holds too many added files. Close it to remove them.",
    "runner_quota": "The terminal's computer holds too many added files.",
    "unsafe_anchor": (
        "The terminal's computer has no private place for the file. Omnigent's data folder "
        "there must belong to you and be writable only by you, for example with chmod 700."
    ),
    "changed": "The terminal's files changed while adding this one. Try again.",
    "failed": "The file couldn't be added to the terminal.",
}
# Codes a runner may answer that the page is told about as they are.
RUNNER_REFUSALS = frozenset(
    {
        "not_found",
        "invalid_name",
        "too_large",
        "sandbox_unsupported",
        "unsupported_platform",
        "terminal_quota",
        "runner_quota",
        "unsafe_anchor",
        "changed",
        "failed",
    }
)


def refused(
    status_code: int, code: str, *, headers: dict[str, str] | None = None
) -> HTTPException:
    """The route's refusal, as ``{"detail": {"code", "message"}}``."""
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": REFUSAL_MESSAGES[code]},
        headers=headers,
    )


def terminal_file_cap(name: str, policy: FilesystemAttachmentPolicy) -> int | None:
    """The largest file of this name a terminal takes, or ``None`` when its type is refused.

    The composer's type policy, from the name alone: a client-sent type or the
    bytes are never consulted.

    :param name: The file's name, already parsed, e.g. ``"shot.png"``.
    :param policy: The deployment's filesystem attachment policy.
    :returns: The byte cap, at most :data:`TERMINAL_FILE_MAX_BYTES`.
    """
    from omnigent.runtime.content_resolver import (
        _resolve_content_type,
        attachment_delivery,
        attachment_text_type_for_extension,
        attachment_upload_limit,
    )

    if attachment_delivery(name, None, policy) is None:
        return None
    type_limit = attachment_upload_limit(_resolve_content_type("application/octet-stream", name))
    if type_limit is None:
        text_type = attachment_text_type_for_extension(name)
        type_limit = attachment_upload_limit(text_type) if text_type is not None else None
    return min(type_limit or TERMINAL_FILE_MAX_BYTES, TERMINAL_FILE_MAX_BYTES)


def declared_length(request: Request, cap: int) -> int:
    """The body's declared length, refused when missing, malformed or over *cap*.

    :raises HTTPException: 411 without ``Content-Length``, 400 when it isn't a
        number or comes with a chunked body, 413 over *cap*.
    """
    raw = request.headers.get("content-length")
    if raw is None:
        raise refused(411, "length_required")
    if not raw.isdigit() or "transfer-encoding" in request.headers:
        raise refused(400, "incomplete")
    length = int(raw)
    if length > cap:
        raise refused(413, "too_large")
    return length


def read_deadline_s(length: int) -> float:
    """How long a body of *length* bytes may take to arrive."""
    return max(MIN_READ_DEADLINE_S, length / MIN_READ_BYTES_PER_S)


def runner_stage_deadline_s(length: int) -> float:
    """How long the runner may take to take *length* bytes and answer their path.

    The tunnel carries the bytes as base64, a third more than the file.
    """
    return max(MIN_RUNNER_STAGE_DEADLINE_S, length * 4 / 3 / MIN_READ_BYTES_PER_S)


async def read_body(request: Request, length: int) -> bytes:
    """Read exactly *length* bytes through the body stream, never more, within its deadline.

    :raises HTTPException: 413 once more than *length* arrive, 408 when the body is
        slower than :func:`read_deadline_s` allows, 400 when it ends short or the
        client goes away; nothing read is kept.
    """
    buffer = bytearray(length)
    received = 0
    try:
        async with asyncio.timeout(read_deadline_s(length)):
            async for chunk in request.stream():
                if received + len(chunk) > length:
                    raise refused(413, "too_large")
                buffer[received : received + len(chunk)] = chunk
                received += len(chunk)
    except TimeoutError as exc:
        raise refused(408, "incomplete") from exc
    except ClientDisconnect as exc:
        raise refused(400, "incomplete") from exc
    if received != length:
        raise refused(400, "incomplete")
    content = bytes(buffer)
    del buffer
    return content


class UploadSlots:
    """At most one file in flight per session and per user, and *limit* per process.

    Per user too, so one person's sessions can't take every slot from everyone else.

    :param limit: Files this process holds at once.
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._sessions: set[str] = set()
        self._users: set[str] = set()

    @contextlib.contextmanager
    def hold(self, session_id: str, user_id: str | None) -> Iterator[None]:
        """Hold a slot for *session_id* and *user_id* while one file is read and forwarded.

        :param user_id: The caller, or ``None`` without authentication.
        :raises HTTPException: 429 with ``Retry-After: 1`` when none is free.
        """
        user = user_id or ""
        if (
            session_id in self._sessions
            or user in self._users
            or len(self._sessions) >= self._limit
        ):
            raise refused(429, "busy", headers={"Retry-After": "1"})
        self._sessions.add(session_id)
        self._users.add(user)
        try:
            yield
        finally:
            self._sessions.discard(session_id)
            self._users.discard(user)


_slots: UploadSlots | None = None


def upload_slots() -> UploadSlots:
    """This process's slots, sized from the server config on first use."""
    global _slots
    if _slots is None:
        from omnigent.server.server_config import terminal_file_upload_concurrency

        _slots = UploadSlots(terminal_file_upload_concurrency())
    return _slots
