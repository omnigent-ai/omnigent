"""Execution budgets preserve time spent working across bounded approval waits."""

import asyncio

import pytest

from omnigent.runtime import tool_call_deadline as deadlines


def test_execution_budget_preserves_consumed_time_and_bounds_a_stuck_approval(monkeypatch):
    now = 0.0
    monkeypatch.setattr(deadlines, "monotonic", lambda: now)
    deadline = deadlines.ToolCallDeadline(300)
    now = 100
    with deadline.pause(86400):
        now = 1000
        assert deadline.remaining() == 200
        with deadline.pause(86400):
            now = 1100
        assert deadline.remaining() == 200
        now = 86550
        assert deadline.remaining() == 150
    now = 86600
    assert deadline.remaining() == 100


@pytest.mark.asyncio
async def test_inherited_context_cannot_pause_the_parent_calls_budget(monkeypatch):
    now = 0.0
    monkeypatch.setattr(deadlines, "monotonic", lambda: now)
    deadline = deadlines.ToolCallDeadline(300)

    async def child():
        nonlocal now
        with deadlines.pause_tool_call_deadline(86400):
            now = 100
            assert deadline.remaining() == 200

    with deadlines.bind_tool_call_deadline(deadline):
        await asyncio.create_task(child())
        with deadlines.pause_tool_call_deadline(86400):
            now = 200
            assert deadline.remaining() == 200
    with deadlines.pause_tool_call_deadline(86400):
        now = 250
        assert deadline.remaining() == 150


@pytest.mark.parametrize(
    ("tool_timeout", "expected"),
    [(0, 300), (-5, 300), (120, 300), (900, 915), (99999, 7215)],
)
def test_tool_timeout_raises_the_budget_up_to_its_limit(monkeypatch, tool_timeout, expected):
    monkeypatch.setattr(deadlines, "monotonic", lambda: 0.0)
    deadline = deadlines.ToolCallDeadline(300, margin=15, limit=7215)
    deadline.cover(tool_timeout)
    assert deadline.seconds == expected
    assert deadline.remaining() == expected


@pytest.mark.asyncio
async def test_only_the_owning_task_can_raise_its_calls_budget():
    deadline = deadlines.ToolCallDeadline(300, margin=15, limit=7215)

    async def child():
        deadlines.cover_tool_call_deadline(900)

    deadlines.cover_tool_call_deadline(900)
    with deadlines.bind_tool_call_deadline(deadline):
        await asyncio.create_task(child())
        assert deadline.seconds == 300
        deadlines.cover_tool_call_deadline(900)
    assert deadline.seconds == 915
