"""Stable failure codes for local-session import, shared by host, server, and clients.

Every way an import can fail maps to one of these strings so the UI and CLI can
show a specific, actionable message (and decide whether "retry" can help)
instead of a generic "stopped unexpectedly". They ride on the wire next to the
existing fields — ``code``/``retryable`` on stream ``failed``/``error`` events,
``import_code``/``retryable`` inside HTTP error bodies (whose ``code`` stays the
global :class:`~omnigent.errors.ErrorCode` for older clients) — so a client that
predates them keeps working off ``reason``/``message`` alone.
"""

from __future__ import annotations

from collections.abc import Mapping

from omnigent.errors import ErrorCode, OmnigentError


class ImportErrorCode:
    """Machine-readable import failure codes (stable wire strings)."""

    SESSION_TOO_LARGE = "session_too_large"
    ALREADY_IMPORTED = "already_imported"
    # The source session's earlier import never finished, so it is neither imported
    # nor a duplicate; only ``--force`` replaces the half-written row.
    IMPORT_INCOMPLETE = "import_incomplete"
    HOST_OFFLINE = "host_offline"
    HOST_UNREACHABLE = "host_unreachable"
    HOST_DISCONNECTED = "host_disconnected"
    HOST_UNRESPONSIVE = "host_unresponsive"
    SESSION_UNREADABLE = "session_unreadable"
    SESSION_SAVE_TIMEOUT = "session_save_timeout"
    # The host couldn't list or read its local sessions (it says why).
    HOST_READ_FAILED = "host_read_failed"
    ENCRYPTION_UNAVAILABLE = "encryption_unavailable"
    # Client-side only: the response stream broke before its terminal event.
    STREAM_INTERRUPTED = "stream_interrupted"
    INVALID_REQUEST = "invalid_request"
    INTERNAL = "internal"
    # The session store denied the caller permission to save the session (e.g. its folder).
    SESSION_SAVE_DENIED = "session_save_denied"
    # The machine hasn't been connected to this Omnigent server; user must run a connect
    # command first.
    HOST_NOT_CONNECTED = "host_not_connected"


# Whether re-running the same import can succeed without the user changing
# anything first. Drives the UI's "Retry failed" affordance.
_RETRYABLE: Mapping[str, bool] = {
    ImportErrorCode.SESSION_TOO_LARGE: False,
    ImportErrorCode.ALREADY_IMPORTED: False,
    # Re-running without ``--force`` meets the same half-written row.
    ImportErrorCode.IMPORT_INCOMPLETE: False,
    ImportErrorCode.HOST_OFFLINE: True,
    ImportErrorCode.HOST_UNREACHABLE: True,
    ImportErrorCode.HOST_DISCONNECTED: True,
    ImportErrorCode.HOST_UNRESPONSIVE: True,
    ImportErrorCode.SESSION_UNREADABLE: False,
    ImportErrorCode.SESSION_SAVE_TIMEOUT: True,
    # The same transcripts fail the same way until something on the machine changes.
    ImportErrorCode.HOST_READ_FAILED: False,
    # Key-service denials are usually transient.
    ImportErrorCode.ENCRYPTION_UNAVAILABLE: True,
    ImportErrorCode.STREAM_INTERRUPTED: True,
    ImportErrorCode.INVALID_REQUEST: False,
    ImportErrorCode.INTERNAL: True,
    ImportErrorCode.SESSION_SAVE_DENIED: False,
    ImportErrorCode.HOST_NOT_CONNECTED: False,
}


def import_code_is_retryable(code: str) -> bool:
    """Whether retrying an import that failed with *code* can succeed as-is.

    Unknown codes (a newer peer's) count as retryable: offering a retry that
    fails again is cheaper than hiding one that would have worked.
    """
    return _RETRYABLE.get(code, True)


class LocalImportError(OmnigentError):
    """An import failure with a stable import code and a user-facing message.

    ``code`` stays a global :class:`~omnigent.errors.ErrorCode` (it picks the
    HTTP status and fault attribution); ``import_code`` is the finer-grained
    import vocabulary clients branch on. ``http_status`` overrides the code's
    default for classifications that have no global equivalent (413 for an
    oversized session, 503 for a storage timeout). ``fields`` carries extra
    machine-readable fields (e.g. ``host_name``) and is merged into the error
    body next to ``import_code``/``retryable``.
    """

    def __init__(
        self,
        message: str,
        *,
        import_code: str,
        code: str = ErrorCode.CONFLICT,
        http_status: int | None = None,
        fields: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(
            message,
            code=code,
            fields={
                "import_code": import_code,
                "retryable": import_code_is_retryable(import_code),
                **(fields or {}),
            },
        )
        self.import_code = import_code
        self._http_status_override = http_status

    @property
    def http_status(self) -> int:
        """The override when set, else the global code's status."""
        if self._http_status_override is not None:
            return self._http_status_override
        return super().http_status

    @property
    def retryable(self) -> bool:
        """Whether retrying this import as-is can succeed."""
        return import_code_is_retryable(self.import_code)


__all__ = [
    "ImportErrorCode",
    "LocalImportError",
    "import_code_is_retryable",
]
