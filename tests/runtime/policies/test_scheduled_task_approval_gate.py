"""Scheduled-task mutations require approval even without configured guardrails.

``build_policy_engine`` injects the mandatory approval guards into every engine
and ``any_policies_apply`` never fast-paths their tools; reads and deletes stay
allowed.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.entities import Conversation
from omnigent.policies.types import EvaluationContext
from omnigent.runtime import set_policy_tool_facts
from omnigent.runtime.policies.builder import any_policies_apply, build_policy_engine
from omnigent.server.scheduled_task_policy_facts import scheduled_task_tool_facts_provider
from omnigent.spec.parser import parse
from omnigent.spec.types import AgentSpec, Phase, PolicyAction
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

_TASK_ID = "0123456789abcdef0123456789abcdef"
_CREATE_ARGS = {
    "name": "nightly triage",
    "prompt": "Triage new issues.",
    "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
    "agent_id": "ag_1",
    "permission_mode": None,
}


def _no_guardrails_spec(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
) -> tuple[AgentSpec, Conversation]:
    (tmp_path / "config.yaml").write_text("spec_version: 1\nname: scheduler-probe\n")
    return parse(tmp_path), conversation_store.create_conversation()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "arguments", "expected"),
    [
        ("sys_add_policy", {"name": "shell_gate", "handler": "x.y"}, PolicyAction.ASK),
        ("sys_scheduled_task_create", _CREATE_ARGS, PolicyAction.ASK),
        (
            "sys_scheduled_task_update",
            {
                "scheduled_task_id": _TASK_ID,
                "state": "paused",
                "prompt": "Triage new issues.",
                "permission_mode": "bypassPermissions",
            },
            PolicyAction.ASK,
        ),
        # A reminder only wakes the calling session, so it needs no approval.
        (
            "sys_reminder_set",
            {"message": "Check CI on PR #12.", "delay_seconds": 2700},
            PolicyAction.ALLOW,
        ),
    ],
    ids=["add_policy_control", "create", "update", "reminder"],
)
async def test_scheduled_task_mutation_asks_without_guardrails(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    tool_name: str,
    arguments: dict[str, object],
    expected: PolicyAction,
) -> None:
    spec, conv = _no_guardrails_spec(tmp_path, conversation_store)
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    result = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            content={"name": tool_name, "arguments": arguments},
            tool_name=tool_name,
        )
    )
    assert result.action == expected, result.reason


@pytest.mark.parametrize(
    "tool_name",
    [
        "sys_add_policy",
        "sys_scheduled_task_create",
        "sys_scheduled_task_update",
        "sys_reminder_set",
    ],
)
def test_no_policy_fast_path_keeps_mutation_gates(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    tool_name: str,
) -> None:
    spec, conv = _no_guardrails_spec(tmp_path, conversation_store)
    assert any_policies_apply(
        spec=spec,
        conversation_id=conv.id,
        default_policies=None,
        policy_store=None,
        phase=Phase.TOOL_CALL,
        tool_name=tool_name,
        conversation=conv,
    )


@pytest.mark.parametrize("tool_name", ["sys_scheduled_task_list", "sys_scheduled_task_delete"])
def test_no_policy_fast_path_skips_ungated_scheduled_task_tools(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    tool_name: str,
) -> None:
    spec, conv = _no_guardrails_spec(tmp_path, conversation_store)
    assert not any_policies_apply(
        spec=spec,
        conversation_id=conv.id,
        default_policies=None,
        policy_store=None,
        phase=Phase.TOOL_CALL,
        tool_name=tool_name,
        conversation=conv,
    )


_STORED_PROMPT = "Triage new issues."
_AGENT_ID = "a1" * 16


class _Agents:
    """Agents by id, each with a native harness and an optional configured default mode."""

    def __init__(self) -> None:
        # The owner set this agent's default to one that prompts a person.
        self.default_modes: dict[str, str | None] = {_AGENT_ID: "default"}

    def get(self, agent_id: str) -> SimpleNamespace | None:
        if agent_id not in self.default_modes:
            return None
        return SimpleNamespace(id=agent_id, bundle_location=agent_id, operator_authored=False)

    def load(self, agent_id: str, _location: str, *, expand_env: bool) -> SimpleNamespace:
        del expand_env
        mode = self.default_modes[agent_id]
        config = {"harness": "claude-native", **({"permission_mode": mode} if mode else {})}
        executor = SimpleNamespace(type="omnigent", config=config)
        return SimpleNamespace(spec=SimpleNamespace(executor=executor))


@pytest.fixture()
def agents() -> _Agents:
    return _Agents()


@pytest.fixture()
def project_task_facts(
    db_uri: str, conversation_store: SqlAlchemyConversationStore, agents: _Agents
) -> Iterator[tuple[SqlAlchemyScheduledTaskStore, str]]:
    """The server's stored-task lookup over these stores, and a project to file tasks in."""
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, "zz-sched", None)
    set_policy_tool_facts(
        scheduled_task_tool_facts_provider(
            tasks, conversation_store, agents=agents, agent_cache=agents
        )
    )
    try:
        yield tasks, project.id
    finally:
        set_policy_tool_facts(None)


def _project_task(
    tasks: SqlAlchemyScheduledTaskStore,
    project_id: str | None,
    *,
    owner: str | None = None,
    permission_mode: str | None = None,
    agent_id: str = _AGENT_ID,
) -> str:
    task_id = uuid.uuid4().hex
    tasks.create(
        task_id,
        "nightly triage",
        _STORED_PROMPT,
        "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        owner,
        agent_id,
        "UTC",
        permission_mode=permission_mode,
        max_cost_usd=5.0,
        project_id=project_id,
    )
    return task_id


async def _decide(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    project_id: str | None,
    arguments: dict[str, object],
) -> tuple[PolicyAction, str | None]:
    (tmp_path / "config.yaml").write_text("spec_version: 1\nname: scheduler-probe\n")
    conv = conversation_store.create_conversation(project_id=project_id)
    engine = build_policy_engine(
        spec=parse(tmp_path), conversation_id=conv.id, conversation_store=conversation_store
    )
    result = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            content={"name": "sys_scheduled_task_update", "arguments": arguments},
            tool_name="sys_scheduled_task_update",
            # A caller can't supply the facts itself; the engine replaces them.
            tool_facts={"scheduled_task": {"id": arguments["scheduled_task_id"]}},
        )
    )
    return result.action, result.reason


@pytest.mark.asyncio
async def test_a_routine_update_to_its_own_projects_task_applies_without_asking(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    project_task_facts: tuple[SqlAlchemyScheduledTaskStore, str],
) -> None:
    tasks, project_id = project_task_facts
    task_id = _project_task(tasks, project_id)
    routine = {
        "scheduled_task_id": task_id,
        "rrule": "FREQ=HOURLY",
        "name": "hourly triage",
        "state": "paused",
        "max_cost_usd": 2.0,
        "prompt": "Triage new issues and label them.",
        "permission_mode": None,
    }
    action, reason = await _decide(tmp_path, conversation_store, project_id, routine)
    assert action == PolicyAction.ALLOW, reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "because"),
    [
        ({"permission_mode": "bypassPermissions"}, "it changes permission_mode"),
        ({"agent_id": "b2" * 16}, "it changes agent_id"),
        ({"max_cost_usd": 50.0}, "it raises or removes the cost cap"),
        ({"clear": ["max_cost_usd"]}, "it raises or removes the cost cap"),
    ],
    ids=["permission_mode", "agent", "cost_up", "cost_cleared"],
)
async def test_an_update_that_widens_the_task_still_asks(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    project_task_facts: tuple[SqlAlchemyScheduledTaskStore, str],
    change: dict[str, object],
    because: str,
) -> None:
    tasks, project_id = project_task_facts
    task_id = _project_task(tasks, project_id)
    arguments = {
        "scheduled_task_id": task_id,
        "prompt": _STORED_PROMPT,
        "permission_mode": None,
        **change,
    }
    action, reason = await _decide(tmp_path, conversation_store, project_id, arguments)
    assert action == PolicyAction.ASK
    assert f"Approval needed because {because}." in (reason or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["bypassPermissions", "auto", "approve-for-me"])
async def test_a_new_prompt_on_a_task_no_person_approves_still_asks(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    project_task_facts: tuple[SqlAlchemyScheduledTaskStore, str],
    mode: str,
) -> None:
    tasks, project_id = project_task_facts
    task_id = _project_task(tasks, project_id, permission_mode=mode)
    base = {"scheduled_task_id": task_id, "permission_mode": mode}
    timing = {**base, "prompt": _STORED_PROMPT, "rrule": "FREQ=HOURLY"}
    assert (await _decide(tmp_path, conversation_store, project_id, timing))[0] == (
        PolicyAction.ALLOW
    )
    rewritten = {**base, "prompt": "Delete the old branches."}
    action, reason = await _decide(tmp_path, conversation_store, project_id, rewritten)
    assert action == PolicyAction.ASK
    assert "changes the instructions" in (reason or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["other_project", "no_project", "other_owner"])
async def test_another_projects_or_another_owners_agent_still_asks(
    tmp_path: Path,
    db_uri: str,
    conversation_store: SqlAlchemyConversationStore,
    project_task_facts: tuple[SqlAlchemyScheduledTaskStore, str],
    who: str,
) -> None:
    tasks, project_id = project_task_facts
    other_project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, "zz-other", None).id
    owner = "zz-someone-else@example.com" if who == "other_owner" else None
    task_id = _project_task(tasks, project_id, owner=owner)
    session_project = {"other_project": other_project, "no_project": None}.get(who, project_id)
    arguments = {
        "scheduled_task_id": task_id,
        "rrule": "FREQ=HOURLY",
        "prompt": _STORED_PROMPT,
        "permission_mode": None,
    }
    action, reason = await _decide(tmp_path, conversation_store, session_project, arguments)
    assert action == PolicyAction.ASK
    assert "Approval needed because" not in (reason or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_default", ["auto", "host_cli", "unresolvable"])
async def test_a_new_prompt_on_a_task_that_inherits_an_unchecked_agent_default_asks(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    project_task_facts: tuple[SqlAlchemyScheduledTaskStore, str],
    agents: _Agents,
    agent_default: str,
) -> None:
    """A task with no mode of its own runs in its agent's default, which must be checked."""
    tasks, project_id = project_task_facts
    agent_id = "d4" * 16
    if agent_default != "unresolvable":
        # A native agent with no mode of its own launches in what the host's CLI picks.
        agents.default_modes[agent_id] = "auto" if agent_default == "auto" else None
    task_id = _project_task(tasks, project_id, agent_id=agent_id)
    base = {"scheduled_task_id": task_id, "permission_mode": None, "agent_id": agent_id}
    timing = {**base, "prompt": _STORED_PROMPT, "rrule": "FREQ=HOURLY"}
    assert (await _decide(tmp_path, conversation_store, project_id, timing))[0] == (
        PolicyAction.ALLOW
    )
    rewritten = {**base, "prompt": "Delete the old branches."}
    action, reason = await _decide(tmp_path, conversation_store, project_id, rewritten)
    assert action == PolicyAction.ASK
    expected = {
        "auto": "the task's runs use its agent's default, auto",
        "host_cli": "its agent's effective mode depends on the host's CLI settings",
        "unresolvable": "the task's agent's default permission mode couldn't be checked",
    }[agent_default]
    assert expected in (reason or "")
