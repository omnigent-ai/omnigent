"""Tests for policy entity dataclass."""

from __future__ import annotations

from omnigent.entities.policy import Policy


def test_policy_minimal() -> None:
    pol = Policy(
        id="pol_abc123",
        name="block_push",
        session_id="conv_1",
        scope="session",
        created_at=1700000000,
        type="python",
        handler="omnigent.policies.builtins.safety.block_push",
    )
    assert pol.id == "pol_abc123"
    assert pol.name == "block_push"
    assert pol.session_id == "conv_1"
    assert pol.scope == "session"
    assert pol.type == "python"
    assert pol.handler == "omnigent.policies.builtins.safety.block_push"
    assert pol.factory_params is None
    assert pol.enabled is True
    assert pol.updated_at is None
    assert pol.created_by is None
