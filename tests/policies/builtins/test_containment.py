"""
Tests for the session containment policy
(:mod:`omnigent.policies.builtins.containment`).

- The decision table runs the callable directly: each group of tools it denies,
  and the parameter that allows the group again.
- The worker journey runs a real :class:`PolicyEngine` over a SQLite store,
  because the created session's ID has to survive an engine rebuild.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from omnigent.policies.builtins.containment import (
    CREATED_SESSIONS_STATE_KEY,
    MAX_CREATED_SESSIONS,
    contain_session,
)
from omnigent.policies.function import resolve_function_policy
from omnigent.policies.registry import get_entry, load_registry, validate_factory_params
from omnigent.policies.types import EvaluationContext
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.spec.types import FunctionPolicySpec, FunctionRef, Phase, PolicyAction
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.policies.builtins.helpers import tool_call_event, tool_result_event

_HANDLER = "omnigent.policies.builtins.containment.contain_session"
_WORKER = "0f5b9f0c2c5d4f6f8f0b3a1c2d3e4f50"
_OTHER_SESSION = "9a8b7c6d5e4f40302010a0b0c0d0e0f0"


@pytest.mark.parametrize(
    ("tool", "arguments", "allowed_by"),
    [
        ("sys_scheduled_task_create", {"name": "nightly"}, "allow_scheduled_task_changes"),
        ("sys_scheduled_task_update", {"scheduled_task_id": "t1"}, "allow_scheduled_task_changes"),
        ("sys_scheduled_task_delete", {"scheduled_task_id": "t1"}, "allow_scheduled_task_changes"),
        ("sys_reminder_set", {"message": "later"}, "allow_scheduled_task_changes"),
        ("sys_timer_set", {"seconds": 60, "repeat": True}, "allow_scheduled_task_changes"),
        ("mcp__omnigent__sys_timer_set", {"seconds": 60}, "allow_scheduled_task_changes"),
        (
            "sys_watch_set",
            {"command": "echo ok", "interval_seconds": 60},
            "allow_scheduled_task_changes",
        ),
        (
            "mcp__omnigent__sys_watch_set",
            {"command": "echo ok", "interval_seconds": 60},
            "allow_scheduled_task_changes",
        ),
        (
            "sys_trigger_subscription_update",
            {"muted_events": ["session.completed"]},
            "allow_scheduled_task_changes",
        ),
        ("sys_add_policy", {"name": "p"}, "allow_policy_changes"),
        ("memory_write", {"path": "/user/x"}, "allow_memory_writes"),
        ("mcp__omnigent__memory_delete", {"path": "/user/x"}, "allow_memory_writes"),
        ("sys_session_message", {"session_id": _OTHER_SESSION}, "allow_other_sessions"),
        (
            "sys_session_get_history",
            {"conversation_id": _OTHER_SESSION},
            "allow_other_sessions",
        ),
        ("sys_journal_read", {"conversation_id": _OTHER_SESSION}, "allow_other_sessions"),
        ("sys_session_create", {"placement": "host", "host_id": "h1"}, "allow_host_placement"),
    ],
)
def test_each_group_is_denied_until_its_parameter_allows_it(
    tool: str, arguments: dict[str, Any], allowed_by: str
) -> None:
    event = tool_call_event(tool, arguments)

    denied = contain_session()(event)
    assert denied is not None and denied["result"] == "DENY"
    assert contain_session(**{allowed_by: True})(event) is None


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("sys_scheduled_task_list", {}),
        ("sys_timer_cancel", {"timer_id": "t1"}),
        ("sys_watch_cancel", {"watch_id": "watch_1"}),
        # With no session named, the journal tool reads the session's own.
        ("sys_journal_read", {}),
        ("sys_journal_read", {"kind": "plan"}),
        ("sys_journal_write_status", {"step": "s1", "status": "done"}),
        ("memory_search", {"query": "x"}),
        ("sys_session_create", {"placement": "same_host", "agent_id": "ag_1"}),
        ("sys_session_create", {"placement": "managed", "agent_id": "ag_1"}),
        ("sys_session_send", {"agent": "researcher", "args": "go"}),
        ("sys_os_shell", {"command": "git push"}),
    ],
)
def test_reads_and_work_inside_the_session_are_left_alone(
    tool: str, arguments: dict[str, Any]
) -> None:
    assert contain_session()(tool_call_event(tool, arguments)) is None


def _engine(
    store: SqlAlchemyConversationStore, conversation_id: str, state: dict[str, Any]
) -> PolicyEngine:
    """A fresh engine over the containment policy, as the server builds per evaluation."""
    spec = FunctionPolicySpec(
        name="contained", on=None, function=FunctionRef(path=_HANDLER, arguments={})
    )
    return PolicyEngine(
        policies=[resolve_function_policy(spec)],
        label_defs={},
        ask_timeout=30,
        conversation_id=conversation_id,
        initial_labels={},
        initial_session_state=state,
        conversation_store=store,
    )


async def _call(engine: PolicyEngine, tool: str, arguments: dict[str, Any]) -> PolicyAction:
    result = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL, tool_name=tool, content={"name": tool, "arguments": arguments}
        )
    )
    return result.action


async def _message(engine: PolicyEngine, session_id: str) -> PolicyAction:
    arguments = {"session_id": session_id, "message": "next item"}
    return await _call(engine, "sys_session_message", arguments)


async def _history(engine: PolicyEngine, conversation_id: str) -> PolicyAction:
    return await _call(engine, "sys_session_get_history", {"conversation_id": conversation_id})


async def test_a_session_keeps_reaching_the_workers_it_created(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation()
    engine = _engine(store, conversation.id, {})
    assert await _message(engine, _WORKER) == PolicyAction.DENY
    assert await _history(engine, _WORKER) == PolicyAction.DENY
    # Its own history is always readable.
    assert await _history(engine, conversation.id) == PolicyAction.ALLOW

    created = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_RESULT,
            tool_name="sys_session_create",
            content={"result": json.dumps({"conversation_id": _WORKER, "title": "item 1"})},
        )
    )
    assert created.action == PolicyAction.ALLOW

    reloaded = store.get_conversation(conversation.id)
    assert reloaded is not None
    assert reloaded.session_state.get(CREATED_SESSIONS_STATE_KEY) == [_WORKER]
    rebuilt = _engine(store, conversation.id, dict(reloaded.session_state))
    assert await _message(rebuilt, _WORKER) == PolicyAction.ALLOW
    assert await _message(rebuilt, _OTHER_SESSION) == PolicyAction.DENY
    assert await _history(rebuilt, _WORKER) == PolicyAction.ALLOW
    assert await _history(rebuilt, _OTHER_SESSION) == PolicyAction.DENY


def test_only_a_successful_create_is_remembered() -> None:
    policy = contain_session()

    def remembered(
        tool: str, result: dict[str, Any], state: dict[str, Any] | None = None
    ) -> list[str] | None:
        """The session IDs kept after the result, or None when nothing changes."""
        updates = (policy(tool_result_event(tool, json.dumps(result), state)) or {}).get(
            "state_updates", []
        )
        return updates[0]["value"] if updates else None

    assert remembered("sys_session_create", {"conversation_id": _WORKER}) == [_WORKER]
    assert remembered("mcp__omnigent__sys_session_create", {"session_id": _WORKER}) == [_WORKER]
    # A refused create names no session the caller owns.
    failed = {"error": "sys_session_create returned 409", "conversation_id": _OTHER_SESSION}
    assert remembered("sys_session_create", failed) is None
    # The session exists when only its first message failed, so it stays reachable.
    undelivered = {
        "conversation_id": _WORKER,
        "status": "created_initial_message_failed",
        "error": "Session created, but its first task was refused or not confirmed",
    }
    assert remembered("sys_session_create", undelivered) == [_WORKER]
    # Another tool's result cannot add a session.
    assert remembered("sys_session_get_history", {"conversation_id": _OTHER_SESSION}) is None


def test_a_long_running_session_remembers_its_newest_workers() -> None:
    policy = contain_session()
    earlier = [f"{n:032x}" for n in range(MAX_CREATED_SESSIONS)]
    full = {CREATED_SESSIONS_STATE_KEY: earlier}
    created = tool_result_event(
        "sys_session_create", json.dumps({"conversation_id": _WORKER}), full
    )

    response = policy(created)

    assert response is not None
    kept = response["state_updates"][0]["value"]
    # The oldest worker makes room for the new one, so the state stops growing.
    assert kept == [*earlier[1:], _WORKER]
    after = {CREATED_SESSIONS_STATE_KEY: kept}

    def message(session_id: str) -> object:
        arguments = {"session_id": session_id, "message": "next"}
        return policy(tool_call_event("sys_session_message", arguments, after))

    assert message(_WORKER) is None
    assert message(earlier[-1]) is None
    forgotten = message(earlier[0])
    assert forgotten is not None and forgotten["result"] == "DENY"


def test_the_registry_offers_the_policy() -> None:
    load_registry()
    entry = get_entry(_HANDLER)

    assert entry is not None and entry.kind == "factory"
    assert validate_factory_params(_HANDLER, None) is None
    assert validate_factory_params(_HANDLER, {"allow_memory_writes": True}) is None
    assert validate_factory_params(_HANDLER, {"allow_everything": True}) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "guard_path",
    [
        "omnigent.policies.builtins.safety.ask_on_scheduled_task_change",
        "omnigent.policies.builtins.safety.check_scheduled_task_change",
    ],
)
async def test_containment_denies_watch_set_composed_with_scheduling_guard(
    db_uri: str, guard_path: str
) -> None:
    """Containment denies ``sys_watch_set`` even when composed with skip-approval guard."""
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation()
    containment_spec = FunctionPolicySpec(
        name="contained", on=None, function=FunctionRef(path=_HANDLER, arguments={})
    )
    guard_spec = FunctionPolicySpec(
        name="sched_guard", on=None, function=FunctionRef(path=guard_path, arguments=None)
    )
    engine = PolicyEngine(
        policies=[resolve_function_policy(containment_spec), resolve_function_policy(guard_spec)],
        label_defs={},
        ask_timeout=30,
        conversation_id=conv.id,
        initial_labels={},
        initial_session_state={},
        conversation_store=store,
    )
    result = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            content={
                "name": "sys_watch_set",
                "arguments": {"command": "echo ok", "interval_seconds": 60},
            },
            tool_name="sys_watch_set",
        )
    )
    assert result.action == PolicyAction.DENY
