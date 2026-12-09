"""Denial text names the policy that decided."""

from __future__ import annotations

import pytest

from omnigent.policies.types import PolicyAction, PolicyResult
from omnigent.server.routes._sessions.common import deny_sentinel


def _deny(reason: str | None, policy: str | None = "block_shell") -> PolicyResult:
    return PolicyResult(
        action=PolicyAction.DENY,
        reason=reason,
        deciding_policies=[policy] if policy else None,
    )


def test_denial_reason_names_policy() -> None:
    assert _deny("Shell is blocked.").denial_reason == (
        "Denied by policy 'block_shell': Shell is blocked."
    )


@pytest.mark.parametrize("reason", [None, "", "Denied by policy."])
def test_denial_reason_does_not_repeat_generic_default(reason: str | None) -> None:
    assert _deny(reason).denial_reason == "Denied by policy 'block_shell'."


def test_denial_reason_without_deciding_policy_keeps_old_text() -> None:
    assert _deny("nope", policy=None).denial_reason == "nope"
    assert _deny(None, policy=None).denial_reason == "Denied by policy"


def test_deny_sentinel_does_not_repeat_prefix() -> None:
    named = _deny("Shell is blocked.").denial_reason
    assert deny_sentinel(named) == "[Denied by policy 'block_shell': Shell is blocked.]"
    assert deny_sentinel("tripwire") == "[Denied by policy: tripwire]"


def test_denial_message_always_starts_with_denied_by_policy() -> None:
    assert _deny("nope").denial_message == "Denied by policy 'block_shell': nope"
    assert _deny("nope", policy=None).denial_message == "Denied by policy: nope"
    assert _deny(None, policy=None).denial_message == "Denied by policy: no reason given"


def test_non_string_reason_is_normalized() -> None:
    result = PolicyResult(
        action=PolicyAction.DENY,
        reason=7,  # type: ignore[arg-type]  # a stored policy may return a non-string
        deciding_policies=["block_shell"],
    )
    assert result.denial_reason == "Denied by policy 'block_shell': 7"
    assert result.denial_message == "Denied by policy 'block_shell': 7"
    unnamed = PolicyResult(action=PolicyAction.DENY, reason=7)  # type: ignore[arg-type]
    assert unnamed.denial_reason == "7"
    assert unnamed.denial_message == "Denied by policy: 7"
