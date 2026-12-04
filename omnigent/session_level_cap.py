"""The server-owned session cap label and its client-write reservation."""

from collections.abc import Iterable

from omnigent.errors import ErrorCode, OmnigentError

# The server writes this immutable cap when creating a session.
TURN_LEVEL_CAP_LABEL = "omnigent.turn_level_cap"


def reject_level_cap_labels(keys: Iterable[str]) -> None:
    """Refuse client or policy writes to the cap, regardless of feature flags."""
    if TURN_LEVEL_CAP_LABEL in keys:
        raise OmnigentError(
            f"label {TURN_LEVEL_CAP_LABEL!r} is server-internal and cannot be set by clients",
            code=ErrorCode.INVALID_INPUT,
        )
