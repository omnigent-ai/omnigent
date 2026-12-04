"""Server-owned cap metadata and its client-write reservation."""

from collections.abc import Iterable

from omnigent.errors import ErrorCode, OmnigentError

# The server writes this immutable cap when creating a session.
TURN_LEVEL_CAP_LABEL = "omnigent.turn_level_cap"
TURN_ROUTING_REPLAY_LABEL = "omnigent.turn_level_cap.routing_replay"


def reject_level_cap_labels(keys: Iterable[str]) -> None:
    """Refuse client or policy writes to cap metadata, regardless of feature flags."""
    present = set(keys)
    for key in (TURN_LEVEL_CAP_LABEL, TURN_ROUTING_REPLAY_LABEL):
        if key in present:
            raise OmnigentError(
                f"label {key!r} is server-internal and cannot be set by clients",
                code=ErrorCode.INVALID_INPUT,
            )
