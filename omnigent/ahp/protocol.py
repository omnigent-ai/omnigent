"""Wire constants, channel URIs and errors for the Agent Host Protocol.

Only the subset an Omnigent host serves is defined here: the root, session and
chat channels of AHP 1.0. Names follow the TypeScript reference types in
``microsoft/agent-host-protocol`` so a reader can cross-check them.
"""

from __future__ import annotations

from enum import IntFlag
from typing import Any, Final

#: The root channel every connection subscribes to.
ROOT_URI: Final[str] = "ahp-root://"
SESSION_SCHEME: Final[str] = "ahp-session"
CHAT_SCHEME: Final[str] = "ahp-chat"

#: Protocol versions this host speaks, newest first. VS Code offers ``1.0.0``
#: as its stable baseline; the root, session and chat channels used here did
#: not change incompatibly in ``1.1.0``.
SUPPORTED_PROTOCOL_VERSIONS: Final[tuple[str, ...]] = ("1.1.0", "1.0.0")

#: Session label that records the URI a client chose in ``createSession``, so a
#: later connection lists and resolves the session under that same URI.
SESSION_URI_LABEL: Final[str] = "ahp_session_uri"


class JsonRpcErrorCode:
    """Standard JSON-RPC 2.0 error codes."""

    PARSE_ERROR: Final[int] = -32700
    INVALID_REQUEST: Final[int] = -32600
    METHOD_NOT_FOUND: Final[int] = -32601
    INVALID_PARAMS: Final[int] = -32602
    INTERNAL_ERROR: Final[int] = -32603


class AhpErrorCode:
    """AHP-specific error codes (``types/common/errors.ts``)."""

    SESSION_NOT_FOUND: Final[int] = -32001
    PROVIDER_NOT_FOUND: Final[int] = -32002
    SESSION_ALREADY_EXISTS: Final[int] = -32003
    TURN_IN_PROGRESS: Final[int] = -32004
    UNSUPPORTED_PROTOCOL_VERSION: Final[int] = -32005
    AUTH_REQUIRED: Final[int] = -32007
    NOT_FOUND: Final[int] = -32008
    PERMISSION_DENIED: Final[int] = -32009


class SessionStatus(IntFlag):
    """``SessionStatus`` bit flags shared by sessions and chats."""

    IDLE = 1
    ERROR = 1 << 1
    IN_PROGRESS = 1 << 3
    INPUT_NEEDED = (1 << 3) | (1 << 4)
    IS_READ = 1 << 5
    IS_ARCHIVED = 1 << 6


class AhpError(Exception):
    """An error returned to the client as a JSON-RPC error response.

    :param code: JSON-RPC or AHP error code, e.g. ``AhpErrorCode.NOT_FOUND``.
    :param message: Human-readable message, e.g. ``"Unknown session"``.
    :param data: Optional structured ``error.data``, e.g. the protected
        resources of an ``AuthRequired`` error.
    """

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data

    def to_error(self) -> dict[str, Any]:
        """Return the JSON-RPC ``error`` object for this error."""
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            error["data"] = self.data
        return error


def negotiate_protocol_version(offered: object) -> str:
    """Pick the newest offered version this host supports.

    :param offered: The client's ``protocolVersions``, e.g. ``["1.0.0", "0.9.0"]``.
    :returns: The selected version, e.g. ``"1.0.0"``.
    :raises AhpError: ``UnsupportedProtocolVersion`` when nothing matches.
    """
    versions = [v for v in offered if isinstance(v, str)] if isinstance(offered, list) else []
    for supported in SUPPORTED_PROTOCOL_VERSIONS:
        if supported in versions:
            return supported
    raise AhpError(
        AhpErrorCode.UNSUPPORTED_PROTOCOL_VERSION,
        f"None of the offered protocol versions {versions} are supported",
        {"supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS)},
    )


def session_uri(session_id: str) -> str:
    """Return the AHP session URI for an Omnigent session id.

    :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
    :returns: The channel URI, e.g. ``"ahp-session:/conv_abc123"``.
    """
    return f"{SESSION_SCHEME}:/{session_id}"


def chat_uri(session_id: str) -> str:
    """Return the URI of a session's only chat.

    Omnigent sessions have one transcript, so each session has exactly one
    chat, its default chat. The URI is opaque to clients.

    :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
    :returns: The chat URI, e.g. ``"ahp-chat:/conv_abc123"``.
    """
    return f"{CHAT_SCHEME}:/{session_id}"


def uri_path(uri: str, scheme: str) -> str | None:
    """Return the id after ``<scheme>:/`` in *uri*, or ``None`` if it has another shape.

    :param uri: A channel URI, e.g. ``"ahp-session:/conv_abc123"``.
    :param scheme: The expected scheme, e.g. ``"ahp-session"``.
    :returns: The path without the leading slash, e.g. ``"conv_abc123"``.
    """
    prefix = f"{scheme}:/"
    if not uri.startswith(prefix):
        return None
    path = uri[len(prefix) :].lstrip("/")
    if not path or "/" in path or "?" in path or "#" in path:
        return None
    return path
