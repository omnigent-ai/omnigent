"""Tests for agent entity dataclasses."""

from __future__ import annotations

from omnigent.entities.agent import Agent


def test_agent_minimal() -> None:
    agent = Agent(
        id="ag_abc123",
        created_at=1700000000,
        name="research-agent",
        bundle_location="ag_abc123/a1b2c3d4",
    )
    assert agent.id == "ag_abc123"
    assert agent.name == "research-agent"
    assert agent.version == 1
    assert agent.description is None
    assert agent.updated_at is None
    assert agent.session_id is None
