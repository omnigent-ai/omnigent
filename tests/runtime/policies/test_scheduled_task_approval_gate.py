"""Scheduled-task mutations require approval even without configured guardrails.

``build_policy_engine`` injects the mandatory approval guards into every engine
and ``any_policies_apply`` never fast-paths their tools; reads and deletes stay
allowed.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.entities import Conversation
from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from omnigent.policies.types import EvaluationContext
from omnigent.runtime.policies.builder import any_policies_apply, build_policy_engine
from omnigent.spec.parser import parse
from omnigent.spec.types import AgentSpec, Phase, PolicyAction
from omnigent.stores.conversation_store import CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)

_TASK_ID = "0123456789abcdef0123456789abcdef"
_CLAUDE_LAUNCH_MEMORY_LABEL = "omnigent.claude_native.launch_permission_mode"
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
    ("harness", "mode", "expected"),
    [
        ("claude-native", "auto", PolicyAction.ALLOW),
        ("claude-native", "bypassPermissions", PolicyAction.ALLOW),
        ("codex-native", "approve-for-me", PolicyAction.ALLOW),
        ("codex-native", "full-access", PolicyAction.ALLOW),
        ("codex-native", "bypass", PolicyAction.ALLOW),
        ("cursor-native", "auto-review", PolicyAction.ALLOW),
        ("cursor-native", "yolo", PolicyAction.ALLOW),
        ("antigravity-native", "skip", PolicyAction.ALLOW),
        ("devin-native", "dangerous", PolicyAction.ALLOW),
        ("claude-sdk", "auto", PolicyAction.ALLOW),
        ("claude-sdk", "bypassPermissions", PolicyAction.ALLOW),
        ("claude-sdk", "acceptEdits", PolicyAction.ASK),
        ("claude-sdk", None, PolicyAction.ASK),
        ("claude-native", "plan", PolicyAction.ASK),
        ("claude-native", "default", PolicyAction.ASK),
        ("claude-native", "dontAsk", PolicyAction.ASK),
        ("claude-native", "acceptEdits", PolicyAction.ASK),
        ("codex-native", "read-only", PolicyAction.ASK),
        ("codex-native", "ask-for-approval", PolicyAction.ASK),
        ("pi-native", None, PolicyAction.ASK),
        ("unknown", None, PolicyAction.ASK),
    ],
)
async def test_scheduled_change_uses_the_callers_launch_mode(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    harness: str,
    mode: str | None,
    expected: PolicyAction,
) -> None:
    spec, conv = _no_guardrails_spec(tmp_path, conversation_store)
    conversation_store.update_conversation(
        conv.id,
        harness_override=harness,
        terminal_launch_args=PERMISSION_LAUNCH_ARGS[harness][mode]
        if mode and harness != "claude-sdk"
        else None,
    )
    if mode == "bypass":
        conversation_store.set_labels(conv.id, {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"})
    if harness == "claude-native" and mode:
        # The owner chose this mode, as an owner-created session records.
        conversation_store.set_labels(conv.id, {_CLAUDE_LAUNCH_MEMORY_LABEL: mode})
    engine = build_policy_engine(
        spec=spec, conversation_id=conv.id, conversation_store=conversation_store
    )
    create_expected = (
        PolicyAction.ALLOW if mode == "dontAsk" or harness == "pi-native" else expected
    )
    update = {"scheduled_task_id": _TASK_ID, "state": "paused"}
    for tool, arguments, verdict in (
        ("sys_scheduled_task_create", _CREATE_ARGS, create_expected),
        ("sys_scheduled_task_create", {**_CREATE_ARGS, "session_mode": "continue"}, expected),
        (
            "sys_scheduled_task_create",
            {
                **_CREATE_ARGS,
                "session_mode": "continue",
                "session_id": "peer",
                "reasoning_effort": "medium",
            },
            expected,
        ),
        ("sys_scheduled_task_update", update, expected),
        (
            "sys_scheduled_task_update",
            {
                "scheduled_task_id": _TASK_ID,
                "prompt": _CREATE_ARGS["prompt"],
                "permission_mode": None,
                "reasoning_effort": "medium",
            },
            expected,
        ),
        (
            "sys_scheduled_task_update",
            {
                **update,
                "prompt": "Triage new issues.",
                "permission_mode": None,
                "session_mode": "continue",
                "session_id": conv.id,
            },
            expected,
        ),
    ):
        result = await engine.evaluate(
            EvaluationContext(
                phase=Phase.TOOL_CALL,
                tool_name=tool,
                content={"name": tool, "arguments": arguments},
                guarded_task_change=tool == "sys_scheduled_task_update"
                or arguments.get("session_id") == "peer",
                claude_sdk_preapproved=harness == "claude-sdk"
                and mode in ("auto", "bypassPermissions"),
            )
        )
        assert result.action == verdict, (tool, arguments, result.reason)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["bypassPermissions", "dontAsk"])
async def test_claude_native_mode_without_owner_choice_is_reviewed(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    mode: str,
) -> None:
    spec, conv = _no_guardrails_spec(tmp_path, conversation_store)
    conversation_store.update_conversation(
        conv.id,
        harness_override="claude-native",
        terminal_launch_args=PERMISSION_LAUNCH_ARGS["claude-native"][mode],
    )
    engine = build_policy_engine(
        spec=spec, conversation_id=conv.id, conversation_store=conversation_store
    )
    arguments = {**_CREATE_ARGS, "session_mode": "continue"}
    result = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            tool_name="sys_scheduled_task_create",
            content={"name": "sys_scheduled_task_create", "arguments": arguments},
        )
    )
    assert result.action == PolicyAction.ASK, result.reason


def _admin_approval(event: dict) -> dict:
    return {"result": "ASK", "reason": "Required review"}


def _admin_denial(event: dict) -> dict:
    return {"result": "DENY", "reason": "Disallowed change"}


@pytest.mark.asyncio
@pytest.mark.parametrize("action", [PolicyAction.DENY, PolicyAction.ASK])
@pytest.mark.parametrize("tool", ["sys_scheduled_task_create", "sys_scheduled_task_update"])
async def test_relaxed_mode_keeps_admin_policy(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    action: PolicyAction,
    tool: str,
) -> None:
    from tests.runtime.policies.conftest import make_fixed_function_policy_spec

    spec, conv = _no_guardrails_spec(tmp_path, conversation_store)
    conversation_store.update_conversation(
        conv.id,
        harness_override="claude-native",
        terminal_launch_args=["--permission-mode", "auto"],
    )
    policy = _admin_denial if action == PolicyAction.DENY else _admin_approval
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
        default_policies=[
            make_fixed_function_policy_spec("admin", fn_path=f"{__name__}.{policy.__name__}")
        ],
    )
    args = (
        {**_CREATE_ARGS, "session_mode": "continue", "session_id": "peer"}
        if tool.endswith("create")
        else {"scheduled_task_id": _TASK_ID, "reasoning_effort": "medium"}
    )
    result = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            tool_name=tool,
            content={"name": tool, "arguments": args},
            guarded_task_change=True,
        )
    )
    assert result.action == action
    assert result.deciding_policies == ["admin"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("patch", "expected"),
    [
        ({"permission_mode": "bypassPermissions"}, PolicyAction.ASK),
        ({"permission_mode": "full-access"}, PolicyAction.ASK),
        ({"session_id": "other", "session_mode": "continue"}, PolicyAction.ASK),
        ({"agent_id": "another"}, PolicyAction.ASK),
        ({"execution_target": "managed_sandbox"}, PolicyAction.ASK),
        ({"execution_target": "connected_host", "agent_id": "triage"}, PolicyAction.ALLOW),
        (
            {"max_retries": 1, "overlap_mode": "skip", "reasoning_effort": "medium"},
            PolicyAction.ALLOW,
        ),
        ({"model_override": "existing-model"}, PolicyAction.ALLOW),
        ({"max_cost_usd": 300}, PolicyAction.ASK),
        ({"prompt": "Read the report."}, PolicyAction.ALLOW),
        ({"rrule": "FREQ=DAILY;BYHOUR=9"}, PolicyAction.ALLOW),
    ],
)
async def test_guarded_change_validates_supplied_fields(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    patch: dict,
    expected: PolicyAction,
) -> None:
    spec, conv = _no_guardrails_spec(tmp_path, conversation_store)
    conversation_store.update_conversation(
        conv.id,
        harness_override="claude-native",
        terminal_launch_args=["--permission-mode", "auto"],
    )
    engine = build_policy_engine(
        spec=spec, conversation_id=conv.id, conversation_store=conversation_store
    )
    from omnigent.entities import ScheduledTask
    from omnigent.policies.builtins.safety import routine_task_update

    task = ScheduledTask(
        id=_TASK_ID,
        name="Triage",
        prompt="Review issues.",
        rrule="FREQ=DAILY",
        user_id=None,
        agent_id="triage",
        timezone="UTC",
        created_at=0,
    )
    args = {"scheduled_task_id": _TASK_ID, **patch}
    tool = "sys_scheduled_task_update"
    ctx = EvaluationContext(
        phase=Phase.TOOL_CALL,
        tool_name=tool,
        content={"name": tool, "arguments": args},
        guarded_task_change=routine_task_update(task, args, conv.id),
    )
    result = await engine.evaluate(ctx)
    assert result.action == expected, result.reason
    if expected == PolicyAction.ASK:
        assert result.deciding_policies == ["__check_scheduled_task_change"]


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
        (
            "sys_reminder_set",
            {"message": "Check CI on PR #12.", "delay_seconds": 2700},
            PolicyAction.ASK,
        ),
        (
            "sys_watch_set",
            {"command": "gh pr view 42 --json state", "interval_seconds": 60},
            PolicyAction.ASK,
        ),
    ],
    ids=["add_policy_control", "create", "update", "reminder", "watch"],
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
    if tool_name == "sys_watch_set":
        assert "> gh pr view 42 --json state" in (result.reason or "")
        bad = await engine.evaluate(
            EvaluationContext(
                phase=Phase.TOOL_CALL,
                content={"name": "sys_watch_set", "arguments": {}},
                tool_name="sys_watch_set",
            )
        )
        assert bad.action == PolicyAction.DENY


@pytest.mark.parametrize(
    "tool_name",
    [
        "sys_add_policy",
        "sys_scheduled_task_create",
        "sys_scheduled_task_update",
        "sys_reminder_set",
        "sys_watch_set",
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("skip_review", "benign_expected"),
    [
        (False, PolicyAction.ASK),
        (True, PolicyAction.ALLOW),
    ],
    ids=["normal_review", "skip_review"],
)
async def test_watch_registration_honors_shell_deny_policies(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    skip_review: bool,
    benign_expected: PolicyAction,
) -> None:
    """Configured shell DENY guardrails (e.g. ``blast_radius``) hard-deny ``sys_watch_set``."""
    from omnigent.policies.function import resolve_function_policy
    from omnigent.runtime.policies.engine import PolicyEngine
    from omnigent.spec.types import FunctionPolicySpec, FunctionRef

    _spec, conv = _no_guardrails_spec(tmp_path, conversation_store)
    guard_path = (
        "omnigent.policies.builtins.safety.check_scheduled_task_change"
        if skip_review
        else "omnigent.policies.builtins.safety.ask_on_scheduled_task_change"
    )
    blast_spec = FunctionPolicySpec(
        name="blast_radius",
        on=None,
        function=FunctionRef(
            path="omnigent.policies.builtins.orchestration.blast_radius", arguments={}
        ),
    )
    sched_spec = FunctionPolicySpec(
        name="sched_guard",
        on=None,
        function=FunctionRef(path=guard_path, arguments=None),
    )
    engine = PolicyEngine(
        policies=[resolve_function_policy(blast_spec), resolve_function_policy(sched_spec)],
        label_defs={},
        ask_timeout=30,
        conversation_id=conv.id,
        initial_labels={},
        initial_session_state={},
        conversation_store=conversation_store,
    )

    dangerous = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            tool_name="sys_watch_set",
            content={
                "name": "sys_watch_set",
                "arguments": {
                    "command": "git push --force origin main",
                    "interval_seconds": 60,
                },
            },
        )
    )
    assert dangerous.action == PolicyAction.DENY

    benign = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            tool_name="sys_watch_set",
            content={
                "name": "sys_watch_set",
                "arguments": {
                    "command": "gh pr view 42 --json state",
                    "interval_seconds": 60,
                },
            },
        )
    )
    assert benign.action == benign_expected
