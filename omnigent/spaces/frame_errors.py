"""Error reports a space frame sends for its own document, as enumerated values only.

The frame's SDK and its host report an error by category and detail, and the server accepts
exactly the values below. A report carries no message, stack, URL, source text or record data.
The web app keeps the same table in ``web/src/spaces/sdk/spaceProtocol.ts`` as
``SPACE_FRAME_ERROR_DETAILS``; change both together.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from omnigent.stores.space_store import InvalidInput

_ERROR_CODES: Final = frozenset(
    {
        "INVALID_ARGUMENT",
        "NOT_FOUND",
        "CONFLICT",
        "PERMISSION_DENIED",
        "UNAUTHENTICATED",
        "UNSUPPORTED",
        "UNAVAILABLE",
        "DEADLINE_EXCEEDED",
        "CANCELLED",
        "RESOURCE_EXHAUSTED",
        "REVISION_CHANGED",
        "DATA_LOSS",
        "CONSTRAINT_VIOLATION",
        "DISPOSED",
        "INTERNAL",
        "other",
    }
)

FRAME_ERROR_DETAILS: Final[Mapping[str, frozenset[str]]] = {
    "script_error": frozenset(
        {"Error", "TypeError", "ReferenceError", "SyntaxError", "RangeError", "other"}
    ),
    "policy_blocked": frozenset(
        {
            "default-src",
            "script-src",
            "style-src",
            "img-src",
            "font-src",
            "media-src",
            "connect-src",
            "frame-src",
            "child-src",
            "worker-src",
            "object-src",
            "form-action",
            "manifest-src",
            "base-uri",
            "other",
        }
    ),
    "rpc_failed": _ERROR_CODES,
    "revision_changed": frozenset({"REVISION_CHANGED"}),
    # A category with no details: its report carries no detail at all.
    "connect_timeout": frozenset(),
    "consent_declined": frozenset({"sessions_read"}),
    "protocol_violations": frozenset({"protocol_violations"}),
}

_FIELDS: Final = frozenset({"category", "detail"})


def frame_error_fields(body: Mapping[str, object]) -> tuple[str, str | None]:
    """The ``(category, detail)`` of a frame error report, or :class:`InvalidInput`.

    The body has exactly the fields ``category`` and, for a category that takes one, ``detail``.
    Both must be enumerated values.
    """
    if not set(body) <= _FIELDS:
        raise InvalidInput("A frame error report has only category and detail")
    category = body.get("category")
    if not isinstance(category, str) or category not in FRAME_ERROR_DETAILS:
        raise InvalidInput("Unknown frame error category")
    details = FRAME_ERROR_DETAILS[category]
    detail = body.get("detail")
    if not details:
        if "detail" in body:
            raise InvalidInput("This frame error category takes no detail")
        return category, None
    if not isinstance(detail, str) or detail not in details:
        raise InvalidInput("Unknown frame error detail")
    return category, detail
