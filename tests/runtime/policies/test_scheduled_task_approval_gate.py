"""Scheduled-task mutations require approval even without configured guardrails.

``build_policy_engine`` injects the mandatory approval guards into every engine;
ordinary deletes retain harness consent without requiring a full engine.
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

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
_STORED_SKIP_REVIEW_EDITS = {
    "host_id": "other-host",
    "workspace": "/other-workspace",
    "execution_target": "managed_sandbox",
    "base_branch": "release",
    "max_cost_usd": 10.0,
    "permission_mode": "default",
    "project_name": "Other project",
    "mcp_services": ["service"],
    "model_override": "other-model",
}


@pytest.mark.parametrize("permission_mode,expected", [(None, None), ("default", "default")])
def test_unknown_native_continuation_uses_an_explicit_task_mode(permission_mode, expected):
    from omnigent.automation_permissions import effective_automation_mode

    session = Conversation(
        id="source",
        created_at=0,
        updated_at=0,
        root_conversation_id="source",
        harness_override="claude-native",
    )
    assert (
        effective_automation_mode(
            {"session_mode": "continue", "permission_mode": permission_mode},
            session=session,
            default_mode=None,
        )
        == expected
    )


def _no_guardrails_spec(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
) -> tuple[AgentSpec, Conversation]:
    (tmp_path / "config.yaml").write_text("spec_version: 1\nname: scheduler-probe\n")
    return parse(tmp_path), conversation_store.create_conversation()


def test_bundle_cannot_seed_a_project_role(tmp_path, conversation_store):
    from omnigent.errors import OmnigentError
    from omnigent.spec.types import GuardrailsSpec, LabelDef
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    spec, source = _no_guardrails_spec(tmp_path, conversation_store)
    spec.guardrails = GuardrailsSpec(labels={PROJECT_IDENTITY_LABEL_KEY: LabelDef(initial="role")})
    with pytest.raises(OmnigentError, match="server-internal"):
        build_policy_engine(
            spec=spec, conversation_id=source.id, conversation_store=conversation_store
        )
    assert PROJECT_IDENTITY_LABEL_KEY not in conversation_store.get_conversation(source.id).labels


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
        ("sys_scheduled_task_delete", {"scheduled_task_id": _TASK_ID}, PolicyAction.ALLOW),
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


@pytest.mark.parametrize("harness", ["claude-sdk", "claude-native", "codex-native"])
@pytest.mark.parametrize(
    "case,expected,reads",
    [
        ("own", "ALLOW", 2),
        ("update", "ALLOW", 2),
        ("delete_unsafe", "ALLOW", 2),
        ("delete_broken", "ALLOW", 2),
        ("delete_peer", "ASK", 2),
        ("delete_non_role", "ALLOW", 0),
        ("delete_flag_off", "ALLOW", 0),
        ("delete_project_off", "ALLOW", 1),
        ("delete_header_flag_off", "ASK", 0),
        ("delete_header_project_off", "ASK", 1),
        ("delete_header_no_factory", "ASK", 0),
        ("delete_read_failure", "ASK", 0),
        ("cap_create", "ASK", 2),
        ("cap_update", "ASK", 2),
        ("cap_delete", "ASK", 2),
        ("actor_update", "ASK", 2),
        ("clone", "ALLOW", 3),
        ("unsafe", "DENY", 2),
        ("inherited", "DENY", 2),
        ("other", "ASK", 2),
        ("flag_off", "ASK", 0),
        ("project_off", "ASK", 1),
        ("non_role", "ASK", 0),
        ("other_tool", "ALLOW", 0),
        ("input", "ALLOW", 0),
        ("agent_default", "DENY", 2),
        ("unconfigured_default", "ALLOW", 2),
        ("fresh_default", "ALLOW", 2),
        ("reported_unknown", "DENY", 2),
        ("reported_unknown_override", "ALLOW", 2),
        ("stale_clone", "ASK", 3),
        ("read_failure", "ASK", 0),
        ("unsafe_patch", "DENY", 2),
        ("lead_peer_create", "ALLOW", 2),
        ("lead_peer_update", "ALLOW", 2),
        ("lead_peer_unsafe_create", "DENY", 2),
        ("lead_peer_unsafe_update", "DENY", 2),
        ("lead_peer_foreign_create", "ASK", 2),
        ("pause", "ALLOW", 2),
        ("pause_peer", "ASK", 2),
        ("pause_resend", "ALLOW", 2),
        ("resume", "DENY", 2),
        ("prompt_edit", "DENY", 2),
        ("retarget", "DENY", 2),
        *[
            (f"retarget_{field}", "ASK" if field == "permission_mode" else "DENY", 2)
            for field in _STORED_SKIP_REVIEW_EDITS
        ],
        ("resend_unsafe", "DENY", 2),
        ("mode_change", "DENY", 2),
        ("project_name_update", "ASK", 2),
    ],
)
async def test_role_automation_policy_uses_only_gated_primary_key_reads(
    tmp_path, conversation_store, db_uri, harness, case, expected, reads
):
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.factory.share_provider import SqlProjectShareProvider
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
    from tests._helpers.statements import recorded_statements

    spec, _ = _no_guardrails_spec(tmp_path, conversation_store)
    if case == "fresh_default":
        spec.executor.config["harness"] = harness
        expected = "DENY" if harness == "codex-native" else "ALLOW"
    flag = {"enabled": case not in {"flag_off", "delete_flag_off", "delete_header_flag_off"}}
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _: flag["enabled"],
        access_provider=SqlProjectShareProvider(db_uri),
        register_session_delete_hook=False,
    )
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    factory.scheduled_task_store = tasks
    owner = "owner@example.com"
    project = SqlAlchemyProjectStore(db_uri).create(uuid4().hex, "Automation project", owner)
    if case not in {"project_off", "delete_project_off", "delete_header_project_off"}:
        factory.settings.update(project.id, actor_user_id=owner, changes={"enabled": True})
    role = factory.identities.create_identity(
        project.id, actor_user_id=owner, name="Worker", agent_id=_TASK_ID
    )
    safe_mode = "ask-for-approval" if harness == "codex-native" else "default"
    safe_launch_args = PERMISSION_LAUNCH_ARGS[
        "codex-native" if harness == "codex-native" else "claude-native"
    ][safe_mode]
    source = conversation_store.create_conversation(
        agent_id=_TASK_ID,
        project_id=project.id,
        harness_override=harness,
        labels={}
        if case in {"non_role", "delete_non_role"}
        else {
            PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID
            if case.startswith(("lead_peer", "delete_")) or case == "fresh_default"
            else role.id
        },
        terminal_launch_args=(
            ["--dangerously-skip-permissions"]
            if case == "inherited"
            else None
            if case in {"agent_default", "unconfigured_default"}
            else safe_launch_args
        ),
    )
    if case == "own" and harness == "codex-native":
        conversation_store.set_labels(
            source.id, {"omnigent.codex_native.approval_mode": safe_mode}
        )
    assert factory.identities.set_active_session(project.id, role.id, source.id)
    args = {
        **_CREATE_ARGS,
        "agent_id": _TASK_ID,
        "project_id": project.id,
        "permission_mode": safe_mode,
        "session_mode": "continue",
        "session_id": source.id,
    }
    if case in {"clone", "stale_clone"}:
        args.update(session_mode="new", session_id=None, source_session_id=source.id)
        if case == "stale_clone":
            assert factory.identities.set_active_session(project.id, role.id, None)
    if case == "fresh_default":
        args.update(
            session_mode="new", session_id=None, source_session_id=None, permission_mode="default"
        )
    if case in {"unsafe", "unsafe_patch"}:
        args["permission_mode"] = "bypassPermissions"
    if case == "inherited":
        args["permission_mode"] = None
    if case == "agent_default":
        args["permission_mode"] = None
        spec.executor.config["permission_mode"] = "bypassPermissions"
        expected = "DENY"
    if case == "unconfigured_default":
        args["permission_mode"] = None
        expected = "ALLOW" if harness == "claude-sdk" else "DENY"
    if case.startswith("reported_unknown"):
        conversation_store.set_labels(
            source.id, {"omnigent.claude_native.permission_mode": "unknown"}
        )
        if case == "reported_unknown":
            args["permission_mode"] = None
    if case == "other":
        args["session_id"] = conversation_store.create_conversation(
            agent_id=_TASK_ID,
            project_id=project.id,
            harness_override=harness,
            terminal_launch_args=safe_launch_args,
        ).id
    if case == "pause_peer":
        args["session_id"] = conversation_store.create_conversation(
            agent_id=_TASK_ID, project_id=project.id, harness_override=harness
        ).id
    if case.startswith("lead_peer"):
        peer = conversation_store.create_conversation(
            agent_id=_TASK_ID,
            project_id=(
                SqlAlchemyProjectStore(db_uri).create(uuid4().hex, "Other project", owner).id
                if case == "lead_peer_foreign_create"
                else project.id
            ),
            harness_override=harness,
            terminal_launch_args=["--dangerously-skip-permissions"]
            if "unsafe" in case
            else safe_launch_args,
        )
        args["session_id"] = peer.id
    stored_skip_updates = {
        "pause": {"state": "paused"},
        "pause_peer": {"state": "paused"},
        "pause_resend": {
            "state": "paused",
            "prompt": "Triage new issues.",
            "permission_mode": "bypassPermissions",
        },
        "resume": {
            "state": "active",
            "prompt": "Review the latest CI results.",
            "name": "Updated automation",
            "rrule": "FREQ=HOURLY",
            "timezone": "Etc/UTC",
        },
        "prompt_edit": {"prompt": "Review the latest CI results."},
        "resend_unsafe": {
            "prompt": "Review the latest CI results.",
            "permission_mode": "bypassPermissions",
            "state": "active",
        },
        "retarget": {
            "session_mode": "new",
            "session_id": None,
            "source_session_id": source.id,
        },
        "mode_change": {"permission_mode": "full-access"},
    }
    stored_skip_updates.update(
        {f"retarget_{name}": {name: value} for name, value in _STORED_SKIP_REVIEW_EDITS.items()}
    )
    stored_skip_updates["retarget_permission_mode"]["permission_mode"] = safe_mode
    if case.startswith("cap_"):
        from starlette.datastructures import Headers

        from omnigent.entities.conversation import MessageData
        from omnigent.server.host_registry import HostRegistry
        from omnigent.server.schemas import SessionEventInput
        from omnigent.server.startup_inputs import ManagedStartupInputs

        inputs = ManagedStartupInputs(conversation_store, HostRegistry())
        pending = await inputs.enqueue(
            source.id,
            SessionEventInput(
                type="message",
                data={
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Review this request"}],
                },
            ),
            user_id="member@example.com",
            headers=Headers(),
            first=False,
            factory_level_cap=2,
        )
        assert isinstance(pending.data, MessageData)
        assert pending.data.startup_options is not None
        assert pending.data.startup_options.factory_level_cap == 2
    tool = (
        "sys_scheduled_task_update"
        if case in {"update", "unsafe_patch", "actor_update", "cap_update", "cap_delete"}
        or case.startswith("delete_")
        or case in stored_skip_updates
        or case.endswith("_update")
        else "sys_scheduled_task_create"
    )
    if tool == "sys_scheduled_task_update":
        args["scheduled_task_id"] = _TASK_ID
        tasks.create(
            _TASK_ID,
            "Saved automation",
            "Triage new issues.",
            _CREATE_ARGS["rrule"],
            owner,
            _TASK_ID,
            "UTC",
            project_id=project.id,
            session_mode="continue",
            session_id=args["session_id"],
            permission_mode="bypassPermissions" if case in stored_skip_updates else safe_mode,
            state="paused" if case == "resume" else "active",
        )
    if case in stored_skip_updates:
        args = {"scheduled_task_id": _TASK_ID, **stored_skip_updates[case]}
    if case == "project_name_update":
        args = {"scheduled_task_id": _TASK_ID, "project_name": "Other project"}
    if case == "unsafe_patch":
        args.pop("session_mode")
    if case.startswith("delete_") or case == "cap_delete":
        tool = "sys_scheduled_task_delete"
        args = {"scheduled_task_id": _TASK_ID}
        if case == "delete_unsafe":
            tasks.update(_TASK_ID, permission_mode="bypassPermissions", state="paused")
        if case == "delete_broken":
            tasks.update(
                _TASK_ID,
                agent_id=uuid4().hex,
                session_mode="new",
                session_id=None,
                permission_mode=None,
            )
        if case == "delete_peer":
            conversation_store.delete_label(source.id, PROJECT_IDENTITY_LABEL_KEY)
            conversation_store.set_labels(source.id, {PROJECT_IDENTITY_LABEL_KEY: role.id})
            tasks.update(_TASK_ID, session_id=uuid4().hex)
    if case == "other_tool":
        tool = "sys_scheduled_task_list"
    engine = build_policy_engine(
        spec=spec,
        conversation_id=source.id,
        conversation_store=conversation_store,
        automation_factory=None if case == "delete_header_no_factory" else factory,
        automation_owner=owner,
        automation_delete_review=case.startswith("delete_header_"),
    )
    from sqlalchemy import event

    from omnigent.db.utils import get_or_create_engine

    database = get_or_create_engine(db_uri)
    failures = []

    def fail_project_read(_connection, _cursor, statement, *_args):
        if "FROM projects" in statement:
            failures.append(statement)
            raise OSError("Authority unavailable")

    if case in {"read_failure", "delete_read_failure"}:
        event.listen(database, "before_cursor_execute", fail_project_read)
    try:
        with recorded_statements(db_uri) as statements:
            result = await engine.evaluate(
                EvaluationContext(
                    phase=Phase.REQUEST if case == "input" else Phase.TOOL_CALL,
                    tool_name=tool,
                    actor={"level_cap": "2"} if case == "actor_update" else None,
                    content={"name": tool, "arguments": args},
                )
            )
        assert result.action == PolicyAction[expected], result.reason
        authority_reads = [
            s for s in statements if "FROM projects" in s or "FROM project_identities" in s
        ]
        assert len(authority_reads) == reads, authority_reads
        if case.startswith("delete_"):
            assert sum("FROM scheduled_tasks" in sql for sql in statements) == (
                0
                if reads == 0 or case in {"delete_project_off", "delete_header_project_off"}
                else 1
            )

        label_reads = [s for s in statements if "FROM conversation_labels" in s]
        assert all("key IN" in s.replace('"', "") for s in label_reads), label_reads
        assert bool(failures) == (case in {"read_failure", "delete_read_failure"})
        if case in {"delete_unsafe", "delete_peer", "delete_flag_off"}:
            from omnigent.runtime.policies.builder import build_guard_policy_engine

            with recorded_statements(db_uri) as guard_statements:
                guards = build_guard_policy_engine(
                    spec=spec,
                    conversation_id=source.id,
                    conversation_store=conversation_store,
                    automation_factory=factory,
                    automation_owner=owner,
                )
                guarded = await guards.evaluate(
                    EvaluationContext(
                        phase=Phase.TOOL_CALL,
                        tool_name=tool,
                        content={"name": tool, "arguments": args},
                    )
                )
            assert guarded.action == PolicyAction[expected], guarded.reason
            assert sum("FROM projects" in sql for sql in guard_statements) == (reads > 0)
            assert not any("ORDER BY conversations.id" in sql for sql in guard_statements)
        if case == "own":
            factory.settings.update(project.id, actor_user_id=owner, changes={"enabled": False})
            context = EvaluationContext(
                phase=Phase.TOOL_CALL, tool_name=tool, content={"name": tool, "arguments": args}
            )
            assert (await engine.evaluate(context)).action == PolicyAction.ASK
            flag["enabled"] = False
            with recorded_statements(db_uri) as off_statements:
                assert (await engine.evaluate(context)).action == PolicyAction.ASK
            assert off_statements == []
    finally:
        if case in {"read_failure", "delete_read_failure"}:
            event.remove(database, "before_cursor_execute", fail_project_read)
        factory.close()
