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
    # The server's stream time limit ended the import; the sessions saved so far stay saved.
    TIME_LIMIT_REACHED = "time_limit_reached"
    SESSION_UNREADABLE = "session_unreadable"
    # Not a failure: the session holds no history (e.g. the harness was opened and
    # closed without a prompt), so the import reports it as skipped.
    SESSION_EMPTY = "session_empty"
    SESSION_SAVE_TIMEOUT = "session_save_timeout"
    # The host couldn't list or read its local sessions (it says why).
    HOST_READ_FAILED = "host_read_failed"
    # The host's Python was built without SQLite, which its session readers need.
    HOST_PYTHON_MISSING_SQLITE = "host_python_missing_sqlite"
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
    ImportErrorCode.TIME_LIMIT_REACHED: True,
    ImportErrorCode.SESSION_UNREADABLE: False,
    ImportErrorCode.SESSION_EMPTY: False,
    ImportErrorCode.SESSION_SAVE_TIMEOUT: True,
    # The same transcripts fail the same way until something on the machine changes.
    ImportErrorCode.HOST_READ_FAILED: False,
    ImportErrorCode.HOST_PYTHON_MISSING_SQLITE: False,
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


# Import codes that mean "nothing to import" rather than a failure: reported in a
# separate ``skipped`` tally so a successful import doesn't read as broken.
SKIPPED_IMPORT_CODES: frozenset[str] = frozenset({ImportErrorCode.SESSION_EMPTY})

# The loaders' wording for an empty session. Hosts that predate ``session_empty``
# send only this text, so the server classifies it the same way.
_EMPTY_SESSION_REASON_SUFFIX = "has no importable history"


def reports_empty_session(text: object) -> bool:
    """Whether a host-reported failure reason says the session has no history."""
    return isinstance(text, str) and text.rstrip(". ").endswith(_EMPTY_SESSION_REASON_SUFFIX)


MISSING_SQLITE_MESSAGE = (
    "Your machine's Python was built without SQLite (`_sqlite3` is missing), so "
    "`omnigent host` can't read Codex or OpenCode sessions. Fix: install a Python "
    "build with SQLite support, then restart `omnigent host`."
)

# ``fix_commands`` entries: ``label`` says when it applies, ``command`` is exactly
# what to paste into a shell.
MISSING_SQLITE_FIX_COMMANDS: tuple[Mapping[str, str], ...] = (
    {
        "label": "macOS",
        "command": "brew install sqlite && pyenv install --force 3.12",
    },
    {
        "label": "Linux",
        "command": "sudo apt-get install libsqlite3-dev && pyenv install --force 3.12",
    },
)


def mentions_missing_sqlite(text: object) -> bool:
    """Whether a host-reported error says Python's SQLite module is missing.

    A Python built without SQLite fails a read that needs it with
    ``No module named '_sqlite3'`` (or ``'sqlite3'``) as text.
    """
    if not isinstance(text, str):
        return False
    return "No module named '_sqlite3'" in text or "No module named 'sqlite3'" in text


class SessionReadFailure:
    """Why a host could not read one session (stable wire strings).

    Hosts send one of these as ``read_failure`` next to a ``session_unreadable``
    failure. The exception text stays on the host because it holds local paths.
    """

    FILE_MISSING = "file_missing"
    PERMISSION_DENIED = "permission_denied"
    INVALID_ENCODING = "invalid_encoding"
    MALFORMED_RECORD = "malformed_record"
    UNSUPPORTED_FORMAT = "unsupported_format"
    READ_ERROR = "read_error"


SESSION_READ_FAILURE_REASONS: Mapping[str, str] = {
    SessionReadFailure.FILE_MISSING: "This session's transcript file is missing.",
    SessionReadFailure.PERMISSION_DENIED: (
        "`omnigent host` doesn't have permission to read this session's transcript file."
    ),
    SessionReadFailure.INVALID_ENCODING: "This session's transcript isn't valid UTF-8 text.",
    SessionReadFailure.MALFORMED_RECORD: (
        "This session's transcript has a line that couldn't be parsed."
    ),
    SessionReadFailure.UNSUPPORTED_FORMAT: (
        "This session's transcript is in a format this version of Omnigent can't read. "
        "Updating Omnigent on that machine may fix it."
    ),
    SessionReadFailure.READ_ERROR: "This session's transcript couldn't be read from disk.",
}


def missing_sqlite_error() -> LocalImportError:
    """The whole-import failure for a host whose Python lacks SQLite."""
    return LocalImportError(
        MISSING_SQLITE_MESSAGE,
        import_code=ImportErrorCode.HOST_PYTHON_MISSING_SQLITE,
        # 409 like host_offline: the host's state, not the request, is at fault.
        code=ErrorCode.CONFLICT,
        fields={"fix_commands": [dict(fix) for fix in MISSING_SQLITE_FIX_COMMANDS]},
    )


__all__ = [
    "MISSING_SQLITE_FIX_COMMANDS",
    "MISSING_SQLITE_MESSAGE",
    "SESSION_READ_FAILURE_REASONS",
    "SKIPPED_IMPORT_CODES",
    "ImportErrorCode",
    "LocalImportError",
    "SessionReadFailure",
    "import_code_is_retryable",
    "mentions_missing_sqlite",
    "missing_sqlite_error",
    "reports_empty_session",
]
