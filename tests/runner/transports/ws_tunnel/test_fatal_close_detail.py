"""Fatal tunnel refusals name their cause, and none of them reads as a sign-in problem."""

from __future__ import annotations

import pytest

from omnigent.runner.identity import (
    RUNNER_ID_MISMATCH_REASON,
    TOKEN_NOT_AUTHORIZED_REASON,
    TOKENLESS_DISABLED_REASON,
    TOKENLESS_NOT_LOOPBACK_REASON,
    TOKENLESS_PROXIED_REASON,
    TOKENLESS_TOKEN_BOUND_ID_REASON,
)
from omnigent.runner.transports.ws_tunnel.serve import _fatal_close_detail


@pytest.mark.parametrize(
    "reason",
    [
        TOKENLESS_DISABLED_REASON,
        TOKENLESS_NOT_LOOPBACK_REASON,
        TOKENLESS_PROXIED_REASON,
        TOKENLESS_TOKEN_BOUND_ID_REASON,
        RUNNER_ID_MISMATCH_REASON,
        TOKEN_NOT_AUTHORIZED_REASON,
    ],
)
def test_each_refusal_gets_its_own_message(reason: str) -> None:
    """A known refusal reason yields a message that names it, not the generic protocol hint.

    :param reason: The server's close reason.
    """
    detail = _fatal_close_detail(4004, reason)

    assert "check frame protocol compatibility" not in detail
    assert detail.startswith("(close code 4004: ")


def test_refusal_messages_are_distinct_and_never_point_at_sign_in() -> None:
    """The host's sign-in handling keys on login wording, so none of these may use it."""
    reasons = [
        TOKENLESS_DISABLED_REASON,
        TOKENLESS_NOT_LOOPBACK_REASON,
        TOKENLESS_PROXIED_REASON,
        TOKENLESS_TOKEN_BOUND_ID_REASON,
    ]
    details = [_fatal_close_detail(4004, reason) for reason in reasons]

    assert len(set(details)) == len(details)
    for detail in details:
        lowered = detail.lower()
        assert "sign-in" not in lowered
        assert "login" not in lowered
        assert "re-authenticate" not in lowered


def test_an_unknown_fatal_code_keeps_the_protocol_hint() -> None:
    """Protocol-level fatal codes keep their existing message."""
    assert (
        _fatal_close_detail(4002, None) == "(close code 4002); check frame protocol compatibility"
    )
