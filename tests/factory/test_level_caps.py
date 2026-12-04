"""Cap ordering is independent of HTTP, stores and delivery queues."""

import pytest

from omnigent.factory.notifications import session_takes_capped_turn
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ


@pytest.mark.parametrize(
    ("session_cap", "turn_cap", "accepted"),
    [
        (None, LEVEL_EDIT, False),
        (None, LEVEL_READ, False),
        (str(LEVEL_MANAGE), LEVEL_EDIT, False),
        (str(LEVEL_EDIT), LEVEL_READ, False),
        (str(LEVEL_EDIT), LEVEL_EDIT, True),
        (str(LEVEL_READ), LEVEL_EDIT, True),
    ],
)
def test_a_capped_turn_requires_a_destination_capped_as_low(
    session_cap: str | None, turn_cap: int, accepted: bool
) -> None:
    assert session_takes_capped_turn(session_cap, turn_cap) is accepted
