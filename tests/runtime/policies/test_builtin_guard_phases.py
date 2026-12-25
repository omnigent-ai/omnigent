"""
The built-in approval guards decide the same on every phase with ``on=[TOOL_CALL]``.

``__ask_on_add_policy``, ``__ask_on_scheduled_task_change`` and
``__check_scheduled_task_change`` used to self-select (``on=None``), so the engine
dispatched them on every phase, and their callables ALLOWed everything but a tool
call. They now declare ``Phase.TOOL_CALL``. This table runs each guard both ways
through a real :class:`PolicyEngine` over every phase, with and without a matching
tool call, and requires identical decisions.
"""

from __future__ import annotations

import dataclasses
import itertools
from typing import Any

import pytest

from omnigent.policies.builtins.safety import (
    PI_NATIVE_ASK_BRIDGED_TOOLS,
    SCHEDULED_TASK_APPROVAL_TOOLS,
)
from omnigent.policies.function import resolve_function_policy
from omnigent.policies.types import EvaluationContext, PolicyResult
from omnigent.runtime.policies.builder import (
    _ASK_BEFORE_PI_BRIDGED_CHANGES_SPEC,
    _ASK_BEFORE_PI_CHANGES_SPEC,
    _ASK_ON_ADD_POLICY_SPEC,
    _ASK_ON_SCHEDULED_TASK_CHANGE_SPEC,
    _CHECK_SCHEDULED_TASK_CHANGE_SPEC,
)
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.spec.types import FunctionPolicySpec, Phase, PhaseSelector, PolicyAction
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_GUARDS = [
    _ASK_BEFORE_PI_BRIDGED_CHANGES_SPEC,
    _ASK_BEFORE_PI_CHANGES_SPEC,
    _ASK_ON_ADD_POLICY_SPEC,
    _ASK_ON_SCHEDULED_TASK_CHANGE_SPEC,
    _CHECK_SCHEDULED_TASK_CHANGE_SPEC,
]

_VALID_TASK = {
    "name": "nightly triage",
    "prompt": "Triage new issues.",
    "permission_mode": None,
    "rrule": "FREQ=DAILY;BYHOUR=9",
}
# Well-formed arguments for each gated tool; a reminder takes a message and a time.
_VALID_ARGUMENTS: dict[str, dict[str, Any]] = {
    "sys_reminder_set": {"message": "check the deploy", "delay_seconds": 1800},
    "sys_scheduled_task_update": {**_VALID_TASK, "scheduled_task_id": "sched_0123456789abcdef"},
}

# (tool name, arguments): every gated tool with a well-formed and a malformed call,
# sys_add_policy, and calls the guards don't gate.
_CALLS: list[tuple[str | None, dict[str, Any]]] = [
    ("sys_add_policy", {"name": "block_exports", "handler": "omnigent.policies.x"}),
    *[
        (tool, _VALID_ARGUMENTS.get(tool, _VALID_TASK))
        for tool in sorted(SCHEDULED_TASK_APPROVAL_TOOLS)
    ],
    *[(tool, {}) for tool in sorted(SCHEDULED_TASK_APPROVAL_TOOLS)],
    *[(tool, {"project_id": "p2"}) for tool in sorted(PI_NATIVE_ASK_BRIDGED_TOOLS)],
    ("github__search", {"q": "is:open"}),
    (None, {}),
]


def _contents(tool: str | None, arguments: dict[str, Any]) -> list[object]:
    """Payloads to evaluate on every phase: a tool call's, a result's and a message's."""
    return [
        {"name": tool, "arguments": arguments},
        {"result": "done"},
        {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
    ]


def _engine(spec: FunctionPolicySpec, store: SqlAlchemyConversationStore) -> PolicyEngine:
    return PolicyEngine(
        policies=[resolve_function_policy(spec)],
        label_defs={},
        ask_timeout=30,
        conversation_id="d1c7d2f3a4b54c6d8e9f0a1b2c3d4e5f",
        initial_labels={},
        conversation_store=store,
    )


def _decision(result: PolicyResult) -> tuple[object, ...]:
    return (
        result.action,
        result.reason,
        result.data,
        result.set_labels,
        result.state_updates,
        getattr(result, "deciding_policies", None),
    )


@pytest.mark.parametrize("spec", _GUARDS, ids=[s.name for s in _GUARDS])
async def test_guard_decides_the_same_on_every_phase(
    spec: FunctionPolicySpec, db_uri: str
) -> None:
    """Self-selecting (as before) and TOOL_CALL-selected guards agree everywhere."""
    assert spec.on == [PhaseSelector(Phase.TOOL_CALL)], spec.name
    store = SqlAlchemyConversationStore(db_uri)
    before = _engine(dataclasses.replace(spec, on=None), store)
    after = _engine(spec, store)
    compared = 0
    gated_on_tool_calls = 0
    gated_tools: set[str | None] = set()
    for phase, (tool, arguments) in itertools.product(list(Phase), _CALLS):
        for content in _contents(tool, arguments):
            ctx = EvaluationContext(phase=phase, content=content, tool_name=tool)
            old = await before.evaluate(ctx, read_only=True)
            new = await after.evaluate(ctx, read_only=True)
            assert _decision(new) == _decision(old), (spec.name, phase, tool, arguments, content)
            compared += 1
            if phase == Phase.TOOL_CALL and old.action != PolicyAction.ALLOW:
                gated_on_tool_calls += 1
                gated_tools.add(tool)
            if phase != Phase.TOOL_CALL:
                assert old.action == PolicyAction.ALLOW, (spec.name, phase, tool)
    assert compared == len(list(Phase)) * len(_CALLS) * 3
    # The table isn't vacuous: each guard gates its tools' calls, reminders included.
    assert gated_on_tool_calls > 0, spec.name
    if spec is _ASK_ON_ADD_POLICY_SPEC:
        expected = {"sys_add_policy"}
    elif spec is _ASK_BEFORE_PI_BRIDGED_CHANGES_SPEC:
        expected = set(PI_NATIVE_ASK_BRIDGED_TOOLS)
        # Only these: a scheduled-task change gets the review's card alone.
        assert gated_tools == expected, sorted(gated_tools)
    elif spec in (_ASK_ON_SCHEDULED_TASK_CHANGE_SPEC, _CHECK_SCHEDULED_TASK_CHANGE_SPEC):
        # A plain delete is allowed.
        expected = set(SCHEDULED_TASK_APPROVAL_TOOLS) - {"sys_scheduled_task_delete"}
    else:
        expected = set(SCHEDULED_TASK_APPROVAL_TOOLS)
    assert expected <= gated_tools, (spec.name, sorted(expected - gated_tools))
