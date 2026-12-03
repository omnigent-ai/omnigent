"""Startup cleanup marker validity without a server or database."""

import pytest

from omnigent.entities.conversation import Conversation
from omnigent.server.startup_inputs import STARTUP_STOPPING_LABEL, _stop_in_progress


@pytest.mark.parametrize(
    ("marker", "active"),
    [
        (None, False),
        ("0:expired", False),
        ("malformed", False),
        ("100:live", True),
        ("105:clock-ahead", True),
        ("200:future", False),
    ],
)
def test_stop_marker_validity(
    marker: str | None, active: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("omnigent.server.startup_inputs.time.time", lambda: 100.0)
    labels = {} if marker is None else {STARTUP_STOPPING_LABEL: marker}
    assert (
        _stop_in_progress(
            Conversation(
                id="a" * 32,
                created_at=0,
                updated_at=0,
                root_conversation_id="a" * 32,
                labels=labels,
            )
        )
        is active
    )
