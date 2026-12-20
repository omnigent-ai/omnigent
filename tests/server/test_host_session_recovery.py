"""Host-requested continuation uses durable claims and yields to user intent."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.db.utils import generate_agent_id
from omnigent.entities import ConversationItem, MessageData, NewConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.host.frames import (
    HARNESS_NOT_CONFIGURED_ERROR_CODE,
    HostLaunchRunnerFrame,
    decode_host_frame,
)
from omnigent.runner.identity import token_bound_runner_id
from omnigent.server import host_session_recovery
from omnigent.server.host_session_recovery import (
    HOST_RESUME_CONCURRENCY,
    HOST_RESUME_PENDING_LIMIT,
    HostSessionRecoverer,
    record_turn,
)
from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
from omnigent.server.routes._sessions.helpers import _launch_runner_on_host_impl
from omnigent.server.startup_inputs import ManagedStartupInputs
from omnigent.session_recovery import (
    RECOVERY_MAX_AGE_S,
    RECOVERY_NOTICE,
    RECOVERY_PROMPT,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE
from tests._helpers.polling import poll_until_async

OTHER_WORKSPACE = 7


@pytest.fixture
def recovery(db_uri: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    store = SqlAlchemyConversationStore(db_uri)
    agent = SqlAlchemyAgentStore(db_uri).create(generate_agent_id(), "recovery", "bundle")
    host_id = "a" * 32
    conv = store.create_conversation(
        agent_id=agent.id, host_id=host_id, workspace="/workspace", runner_id="old"
    )
    store.set_session_live_status(conv.id, "running")
    store.touch_runner_liveness(["old"], 1000)
    conv = store.get_conversation(conv.id)
    connection = SimpleNamespace(
        workspace_id=current_workspace_id(),
        host_id=host_id,
        owner="owner",
        hello=SimpleNamespace(recover_interrupted_sessions=True),
        registered_with_managed_token=False,
    )
    hosts = Mock(get=lambda _: connection)
    host = SimpleNamespace(
        host_id=host_id,
        sandbox_provider=None,
        deleted_at=None,
        user_id="owner",
    )
    host_store = Mock(get_host=Mock(return_value=host))
    host_config: dict[str, object] = {"host": {"recover_interrupted_sessions": True}}
    sandbox_config = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://server.example.test",
            launcher_factory=Mock(),
            token_ttl_s=3600,
            provider="test",
            host_config=host_config,
        )
    )
    online: set[str] = set()
    runners = Mock(
        runner_is_online=lambda runner_id: runner_id in online,
        client_for_existing_conversation=lambda _: SimpleNamespace(runner_id="new", client=Mock()),
    )
    initializer = Mock(
        initialize=AsyncMock(
            return_value=httpx.Response(
                201,
                json={"recovery_turn": "recovery_prompt", "status": "running"},
                request=httpx.Request("POST", "http://runner/v1/sessions"),
            )
        )
    )

    async def launch(*_args: Any, **_kwargs: Any) -> Any:
        intent = store.get_session_recovery(conv.id)
        launching = replace(intent, launch_runner_id="new")
        store.replace_session_recovery(conv.id, intent, launching)
        store.replace_runner_id(conv.id, "new")
        store.replace_session_recovery(conv.id, launching, replace(launching, runner_id="new"))
        online.add("new")
        return SimpleNamespace(runner_id="new", error=None, error_code=None)

    launch_mock = AsyncMock(side_effect=launch)
    monkeypatch.setattr("omnigent.server.routes.sessions._launch_runner_on_host", launch_mock)
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._query_host_runner_status", AsyncMock(return_value="dead")
    )
    publish_status = Mock()
    monkeypatch.setattr("omnigent.server.routes.sessions._publish_status", publish_status)
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._persist_session_status_error_labels", AsyncMock()
    )
    clock = [1000]
    monkeypatch.setattr("omnigent.server.host_session_recovery.now_epoch", lambda: clock[0])
    service = HostSessionRecoverer(
        store,
        hosts,
        host_store,
        runners,
        initializer,
        sandbox_config=sandbox_config,
        deployment_gate=True,
    )
    record_turn(store, conv.id, "old", "turn-1", finished=False)
    return SimpleNamespace(
        service=service,
        store=store,
        conv=conv,
        connection=connection,
        host=host,
        host_config=host_config,
        sandbox_config=sandbox_config,
        initializer=initializer,
        publish_status=publish_status,
        launch=launch_mock,
        online=online,
        clock=clock,
    )


def user_input(
    store: SqlAlchemyConversationStore, session_id: str, text: str = "New work"
) -> None:
    store.append(
        session_id,
        [
            NewConversationItem(
                response_id="user",
                type="message",
                data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
            )
        ],
    )


@pytest.mark.parametrize(
    "changed",
    [
        None,
        "remote_replica",
        "missing",
        "phase",
        "attempt",
        "deadline",
        "age",
        "deployment",
        "host",
    ],
)
def test_turn_admission_rechecks_durable_attempt_and_policy(
    recovery: Any, changed: str | None
) -> None:
    intent = replace(
        recovery.store.get_session_recovery(recovery.conv.id),
        phase="dispatching",
        attempt_id="attempt",
        launch_runner_id="old",
        retry_at=1100,
    )
    if changed == "phase":
        intent = replace(intent, phase="stopped")
    elif changed == "deadline":
        intent = replace(intent, retry_at=1000)
    elif changed == "age":
        recovery.clock[0] += RECOVERY_MAX_AGE_S + 1
        intent = replace(intent, retry_at=recovery.clock[0] + 100)
    previous = recovery.store.get_session_recovery(recovery.conv.id)
    assert recovery.store.replace_session_recovery(
        recovery.conv.id, previous, None if changed == "missing" else intent
    )
    if changed == "deployment":
        recovery.service.deployment_gate = False
    elif changed == "host":
        recovery.connection.hello.recover_interrupted_sessions = False
    elif changed == "remote_replica":
        recovery.service.hosts.get = Mock(return_value=None)
    assert recovery.service.admit_turn(
        recovery.conv.id, "other-attempt" if changed == "attempt" else "attempt"
    ) is (changed in {None, "remote_replica"})


@pytest.mark.asyncio
@pytest.mark.parametrize("custom_prompt", [None, "Check the task checkpoint before continuing."])
async def test_host_recovery_claim_is_shared_between_replicas(
    recovery: Any, custom_prompt: str | None
) -> None:
    if custom_prompt is not None:
        recovery.host.sandbox_provider = "test"
        recovery.host_config["host"]["recovery_prompt"] = custom_prompt
    service = recovery.service
    other = HostSessionRecoverer(
        recovery.store,
        service.hosts,
        service.host_store,
        service.runners,
        service.initializer,
        sandbox_config=recovery.sandbox_config,
        deployment_gate=True,
    )
    await asyncio.gather(
        service.recover(recovery.connection, []), other.recover(recovery.connection, [])
    )
    recovery.launch.assert_awaited_once()
    recovery.initializer.initialize.assert_awaited_once()
    state = recovery.store.get_session_recovery(recovery.conv.id)
    assert state.phase == "submitted"
    assert state.attempts == 1
    assert recovery.initializer.initialize.call_args.kwargs["recovery_id"] == state.attempt_id
    assert recovery.initializer.initialize.call_args.kwargs["recovery_prompt"] == (
        f"{RECOVERY_NOTICE}\n{custom_prompt}" if custom_prompt is not None else RECOVERY_PROMPT
    )
    await service.recover(recovery.connection, ["new"])
    recovery.initializer.initialize.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "idle",
        "approval",
        "stopped",
        "survived",
        "other_replica",
        "other_owner",
    ],
)
async def test_ineligible_session_is_not_restarted(recovery: Any, reason: str) -> None:
    if reason == "idle":
        record_turn(recovery.store, recovery.conv.id, "old", "turn-1", finished=True)
        recovery.store.set_session_live_status(recovery.conv.id, "idle")
    elif reason == "approval":
        recovery.store.set_pending_elicitation_count(recovery.conv.id, 1)
    elif reason == "stopped":
        recovery.service.stop_recovery(recovery.conv)
    elif reason == "survived":
        recovery.online.add("old")
    elif reason == "other_replica":
        from omnigent.db.utils import now_epoch

        recovery.store.touch_runner_liveness(["old"], now_epoch())
    elif reason == "other_owner":
        recovery.store.get_session_owner = Mock(return_value="someone-else")
    await recovery.service.recover(recovery.connection, [])
    recovery.launch.assert_not_awaited()
    recovery.initializer.initialize.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "deployment_off",
        "evaluator_failure",
        "host_opt_out",
        "deleted_host",
        "missing_host",
        "unsupported_store",
        "stale_connection",
    ],
)
async def test_host_and_deployment_gate_execution(recovery: Any, reason: str) -> None:
    service = recovery.service
    if reason == "deployment_off":
        service.deployment_gate = False
    elif reason == "evaluator_failure":
        service.deployment_gate = Mock(side_effect=RuntimeError("flag unavailable"))
    elif reason == "host_opt_out":
        recovery.connection.hello.recover_interrupted_sessions = False
    elif reason == "deleted_host":
        recovery.host.deleted_at = 1000
    elif reason == "missing_host":
        service.host_store.get_host.return_value = None
    elif reason == "stale_connection":
        service.hosts.get = Mock(return_value=None)
    else:
        recovery.store.supports_session_recovery = False
    assert not service.enabled(recovery.conv.host_id)
    await service.recover(recovery.connection, [])
    recovery.launch.assert_not_awaited()
    recovery.initializer.initialize.assert_not_awaited()


@pytest.mark.parametrize(
    "prompt",
    [
        pytest.param("", id="empty"),
        pytest.param(" \n ", id="blank"),
        pytest.param(123, id="number"),
        pytest.param(True, id="boolean"),
        pytest.param("x" * 8001, id="too-long"),
    ],
)
def test_invalid_custom_recovery_prompt_is_rejected(recovery: Any, prompt: object) -> None:
    recovery.host_config["host"]["recovery_prompt"] = prompt
    service = recovery.service
    with pytest.raises(ValueError, match="recovery_prompt must contain 1 to 8000 characters"):
        HostSessionRecoverer(
            service.store,
            service.hosts,
            service.host_store,
            service.runners,
            service.initializer,
            sandbox_config=recovery.sandbox_config,
            deployment_gate=True,
        )


def test_custom_recovery_prompt_accepts_the_maximum_length(recovery: Any) -> None:
    recovery.host.sandbox_provider = "test"
    prompt = "x" * 8000
    recovery.host_config["host"]["recovery_prompt"] = prompt
    service = recovery.service
    configured = HostSessionRecoverer(
        service.store,
        service.hosts,
        service.host_store,
        service.runners,
        service.initializer,
        sandbox_config=recovery.sandbox_config,
        deployment_gate=True,
    )
    assert configured.prompt(recovery.conv.host_id) == f"{RECOVERY_NOTICE}\n{prompt}"


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["pending", "stopped"])
async def test_offline_stop_and_opt_out_close_existing_intent(recovery: Any, phase: str) -> None:
    service = recovery.service
    if phase == "stopped":
        service.stop_recovery(recovery.conv)
    else:
        service.record_interruption(recovery.conv)
    previous = recovery.store.get_session_recovery(recovery.conv.id)
    assert previous.phase == phase
    recovery.connection.hello.recover_interrupted_sessions = False
    recovery.store.replace_session_recovery = Mock(wraps=recovery.store.replace_session_recovery)
    service.record_interruption(recovery.conv)
    service.stop_recovery(recovery.conv)
    service.stop_recovery(recovery.conv, only_pending=True)
    await service.recover(recovery.connection, [])
    assert recovery.store.get_session_recovery(recovery.conv.id).phase == "stopped"
    recovery.launch.assert_not_awaited()
    recovery.initializer.initialize.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["message", "stop", "opt_out", "rebind"])
@pytest.mark.parametrize("stage", ["launch", "routing"])
async def test_user_intent_during_launch_prevents_continuation(
    recovery: Any, action: str, stage: str
) -> None:

    def interrupt() -> None:
        if action == "message":
            user_input(recovery.store, recovery.conv.id)
        elif action == "stop":
            recovery.service.stop_recovery(recovery.conv)
        elif action == "rebind":
            recovery.store.replace_runner_id(recovery.conv.id, "explicit")
        else:
            recovery.connection.hello.recover_interrupted_sessions = False

    if stage == "launch":
        launch = recovery.launch.side_effect

        async def interrupted_launch(*args: Any, **kwargs: Any) -> Any:
            result = await launch(*args, **kwargs)
            interrupt()
            return result

        recovery.launch.side_effect = interrupted_launch
    else:
        route = recovery.service.runners.client_for_existing_conversation

        def interrupted_route(session_id: str) -> Any:
            result = route(session_id)
            interrupt()
            return result

        recovery.service.runners.client_for_existing_conversation = interrupted_route

    await recovery.service.recover(recovery.connection, [])
    recovery.initializer.initialize.assert_not_awaited()


@pytest.mark.asyncio
async def test_accepted_input_before_initial_claim_prevents_recovery(recovery: Any) -> None:
    claim = recovery.store.replace_session_recovery

    def accept_input_before_claim(*args: Any, **kwargs: Any) -> bool:
        user_input(recovery.store, recovery.conv.id)
        return claim(*args, **kwargs)

    recovery.store.replace_session_recovery = accept_input_before_claim
    await recovery.service.recover(recovery.connection, [])
    assert recovery.store.get_session_recovery(recovery.conv.id) is None
    recovery.launch.assert_not_awaited()
    recovery.initializer.initialize.assert_not_awaited()


@pytest.mark.asyncio
async def test_retries_stop_after_three_failures_across_service_restarts(recovery: Any) -> None:
    recovery.launch.side_effect = RuntimeError("runner spawn failed")
    service = recovery.service
    for expected in range(1, 4):
        service = HostSessionRecoverer(
            recovery.store,
            service.hosts,
            service.host_store,
            service.runners,
            service.initializer,
            sandbox_config=recovery.sandbox_config,
            deployment_gate=True,
        )
        await service.recover(recovery.connection, [])
        state = recovery.store.get_session_recovery(recovery.conv.id)
        assert state.attempts == expected
        recovery.clock[0] += 300
    assert state.phase == "failed"
    assert recovery.publish_status.call_args.args[2].message == (
        "Automatic resume failed. Please send a new message to continue."
    )
    assert recovery.publish_status.call_args.kwargs["failure_origin"] == "host_session_recovery"
    await service.recover(recovery.connection, [])
    assert recovery.launch.await_count == 3
    recovery.initializer.initialize.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_submission_outcome_is_never_blindly_replayed(recovery: Any) -> None:
    recovery.initializer.initialize.side_effect = httpx.ReadTimeout("ack lost")
    await recovery.service.recover(recovery.connection, [])
    state = recovery.store.get_session_recovery(recovery.conv.id)
    assert state.phase == "failed"
    recovery.online.clear()
    recovery.clock[0] += 300
    await recovery.service.recover(recovery.connection, [])
    recovery.initializer.initialize.assert_awaited_once()


@pytest.mark.parametrize("concurrent_output", [False, True])
def test_stop_survives_store_restart_and_fresh_user_input_reenables_recovery(
    recovery: Any, db_uri: str, concurrent_output: bool
) -> None:
    if concurrent_output:
        recovery.store.append(
            recovery.conv.id,
            [
                NewConversationItem(
                    response_id="turn-1",
                    type="message",
                    data=MessageData(
                        role="assistant",
                        agent="recovery",
                        content=[{"type": "output_text", "text": "Partial output"}],
                    ),
                )
            ],
        )
    recovery.service.stop_recovery(recovery.conv)
    restarted = SqlAlchemyConversationStore(db_uri)
    service = recovery.service
    restarted_service = HostSessionRecoverer(
        restarted,
        service.hosts,
        service.host_store,
        service.runners,
        service.initializer,
        sandbox_config=recovery.sandbox_config,
        deployment_gate=True,
    )
    restarted_service.record_interruption(recovery.conv)
    assert restarted.get_session_recovery(recovery.conv.id).phase == "stopped"
    user_input(restarted, recovery.conv.id)
    restarted_service.record_interruption(recovery.conv)
    assert restarted.get_session_recovery(recovery.conv.id) is None
    record_turn(restarted, recovery.conv.id, "old", "turn-2", finished=False)
    restarted_service.record_interruption(restarted.get_conversation(recovery.conv.id))
    assert restarted.get_session_recovery(recovery.conv.id).phase == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("claim_binding_committed", [False, True])
@pytest.mark.parametrize("runner_online", [False, True])
@pytest.mark.parametrize("explicit_rebind", [False, True])
async def test_server_restart_finishes_launch_after_runner_binding_rotation(
    recovery: Any, claim_binding_committed: bool, runner_online: bool, explicit_rebind: bool
) -> None:
    recovery.service.record_interruption(recovery.conv)
    intent = recovery.store.get_session_recovery(recovery.conv.id)
    launching = replace(
        intent, phase="launching", attempts=1, attempt_id="durable", launch_runner_id="new"
    )
    assert recovery.store.replace_session_recovery(recovery.conv.id, intent, launching)
    recovery.store.replace_runner_id(recovery.conv.id, "new")
    if claim_binding_committed:
        assert recovery.store.replace_session_recovery(
            recovery.conv.id, launching, replace(launching, runner_id="new")
        )
    if runner_online:
        recovery.online.add("new")
    if explicit_rebind:
        recovery.store.replace_runner_id(recovery.conv.id, "explicit")
        recovery.online.add("explicit")
    await recovery.service.recover(recovery.connection, ["new"] if runner_online else [])
    if explicit_rebind:
        recovery.launch.assert_not_awaited()
        recovery.initializer.initialize.assert_not_awaited()
        assert recovery.store.get_conversation(recovery.conv.id).runner_id == "explicit"
        return
    assert recovery.launch.await_count == (0 if runner_online else 1)
    recovery.initializer.initialize.assert_awaited_once()
    state = recovery.store.get_session_recovery(recovery.conv.id)
    assert state.phase == "submitted"
    assert state.runner_id == "new"
    assert state.attempts == (1 if runner_online else 2)
    if runner_online:
        assert recovery.initializer.initialize.call_args.kwargs["recovery_id"] == "durable"


@pytest.mark.asyncio
@pytest.mark.parametrize("error_code", ["runner_disconnected", "runner_interrupted"])
@pytest.mark.parametrize("age", [60, RECOVERY_MAX_AGE_S + 1])
async def test_failed_session_keeps_its_original_interruption_time(
    recovery: Any, error_code: str, age: int
) -> None:
    interrupted_at = recovery.clock[0] - age
    recovery.store.set_labels(
        recovery.conv.id, {"omnigent.last_task_error_code": error_code}, updated_at=interrupted_at
    )
    recovery.store.set_session_live_status(recovery.conv.id, "failed")
    await recovery.service.recover(recovery.connection, [])
    state = recovery.store.get_session_recovery(recovery.conv.id)
    assert state.interrupted_at == interrupted_at
    if age > RECOVERY_MAX_AGE_S:
        assert state.phase == "failed"
        recovery.launch.assert_not_awaited()
        recovery.initializer.initialize.assert_not_awaited()
    else:
        recovery.initializer.initialize.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("age", [60, RECOVERY_MAX_AGE_S + 1, None])
async def test_persisted_running_session_does_not_receive_a_fresh_deadline(
    recovery: Any, age: int | None
) -> None:
    if age is None:
        recovery.store.clear_runner_liveness("old")
    else:
        recovery.store.touch_runner_liveness(["old"], recovery.clock[0] - age)
    await recovery.service.recover(recovery.connection, [])
    state = recovery.store.get_session_recovery(recovery.conv.id)
    if age is None:
        assert state.interrupted_at == 1000
        assert state.phase == "submitted"
    else:
        assert state.interrupted_at == recovery.clock[0] - age
        assert state.phase == ("failed" if age > RECOVERY_MAX_AGE_S else "submitted")
    assert recovery.initializer.initialize.await_count == (age in {60, None})


@pytest.mark.asyncio
@pytest.mark.parametrize("in_inventory", [False, True])
async def test_unresponsive_recovered_process_cannot_hold_failure_forever(
    recovery: Any, monkeypatch: pytest.MonkeyPatch, in_inventory: bool
) -> None:
    from omnigent.server.routes._sessions.helpers import reconcile_orphaned_running_status

    await recovery.service.recover(recovery.connection, [])
    state = recovery.store.get_session_recovery(recovery.conv.id)
    assert state.phase == "submitted"
    recovery.online.clear()
    recovery.store.clear_runner_liveness("new")
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._query_host_runner_status",
        AsyncMock(return_value="alive"),
    )
    assert reconcile_orphaned_running_status(
        recovery.conv.id,
        recovery.store,
        recovery.clock[0],
        host_session_recoverer=recovery.service,
    )
    assert recovery.store.get_session_recovery(recovery.conv.id).phase == "pending"
    inventory = ["new"] if in_inventory else []
    await recovery.service.recover(recovery.connection, inventory)
    recovery.publish_status.assert_not_called()
    recovery.clock[0] += RECOVERY_MAX_AGE_S + 1
    await recovery.service.recover(recovery.connection, inventory)
    assert recovery.store.get_session_recovery(recovery.conv.id).phase == "failed"
    recovery.launch.assert_awaited_once()
    recovery.initializer.initialize.assert_awaited_once()
    assert recovery.publish_status.call_args.args[1] == "failed"
    assert recovery.publish_status.call_args.args[2].code == "session_recovery_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("already_online", [False, True])
@pytest.mark.parametrize("expired", [False, True])
async def test_continuation_deadline_also_applies_to_a_successful_final_launch(
    recovery: Any, already_online: bool, expired: bool
) -> None:
    recovery.service.record_interruption(recovery.conv)
    intent = recovery.store.get_session_recovery(recovery.conv.id)
    launching = replace(
        intent,
        phase="launching" if already_online else "pending",
        attempts=3 if already_online else 2,
        attempt_id="final-attempt",
        launch_runner_id="new" if already_online else None,
        runner_id="new" if already_online else "old",
    )
    assert recovery.store.replace_session_recovery(recovery.conv.id, intent, launching)
    recovery.clock[0] += RECOVERY_MAX_AGE_S
    if already_online:
        recovery.store.replace_runner_id(recovery.conv.id, "new")
        recovery.online.add("new")
        recovery.clock[0] += int(expired)
    else:
        launch = recovery.launch.side_effect

        async def delayed_launch(*args: Any, **kwargs: Any) -> Any:
            result = await launch(*args, **kwargs)
            recovery.clock[0] += int(expired)
            return result

        recovery.launch.side_effect = delayed_launch
    await recovery.service.recover(recovery.connection, [])
    state = recovery.store.get_session_recovery(recovery.conv.id)
    assert state.attempts == 3
    assert state.phase == ("failed" if expired else "submitted")
    assert recovery.initializer.initialize.await_count == (0 if expired else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("binding", ["current", "other_host", "other_runner"])
async def test_server_restart_bounds_unconfirmed_dispatch_to_an_online_runner(
    recovery: Any, binding: str
) -> None:
    recovery.service.record_interruption(recovery.conv)
    intent = recovery.store.get_session_recovery(recovery.conv.id)
    dispatching = replace(
        intent,
        phase="dispatching",
        host_id="b" * 32 if binding == "other_host" else intent.host_id,
        runner_id="new" if binding == "other_runner" else intent.runner_id,
        attempts=1,
        attempt_id="unconfirmed",
        retry_at=recovery.clock[0] + 1,
    )
    assert recovery.store.replace_session_recovery(recovery.conv.id, intent, dispatching)
    recovery.online.add("old")
    await recovery.service.recover(recovery.connection, ["old"])
    assert recovery.store.get_session_recovery(recovery.conv.id) == dispatching
    recovery.clock[0] += 1
    await recovery.service.recover(recovery.connection, ["old"])
    expected = replace(dispatching, phase="failed") if binding == "current" else dispatching
    assert recovery.store.get_session_recovery(recovery.conv.id) == expected
    assert recovery.publish_status.call_count == (1 if binding == "current" else 0)
    recovery.launch.assert_not_awaited()
    recovery.initializer.initialize.assert_not_awaited()


@pytest.mark.asyncio
async def test_archive_then_unarchive_does_not_resume_old_work(recovery: Any) -> None:
    recovery.service.record_interruption(recovery.conv)
    recovery.store.update_conversation(recovery.conv.id, archived=True)
    recovery.store.update_conversation(recovery.conv.id, archived=False)
    await recovery.service.recover(recovery.connection, [])
    recovery.launch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["active", "pending", "launching", "submitted"])
@pytest.mark.parametrize("terminal", ["completed", "stop", "closed", "archive", "unidentified"])
async def test_terminal_intent_prevents_resurrection_even_offline(
    recovery: Any, phase: str, terminal: str
) -> None:
    store, conv = recovery.store, recovery.conv
    state = store.get_session_recovery(conv.id)
    store.replace_session_recovery(conv.id, state, replace(state, phase=phase))
    recovery.service.hosts.get = Mock(return_value=None)
    if terminal in {"completed", "unidentified"}:
        record_turn(
            store, conv.id, "old", "turn-1" if terminal == "completed" else None, finished=True
        )
    elif terminal == "stop":
        recovery.service.stop_recovery(conv)
    elif terminal == "closed":
        store.set_labels(conv.id, {"omnigent.closed": "true"})
        store.set_labels(conv.id, {"omnigent.closed": "false"})
    else:
        store.update_conversation(conv.id, archived=True)
        store.update_conversation(conv.id, archived=False)
    store.set_labels(conv.id, {"omnigent.last_task_error_code": "runner_interrupted"})
    recovery.service.hosts.get = Mock(return_value=recovery.connection)
    await recovery.service.recover(recovery.connection, [])
    assert store.get_session_recovery(conv.id).phase == "stopped"
    recovery.launch.assert_not_awaited()
    recovery.initializer.initialize.assert_not_awaited()


@pytest.mark.asyncio
async def test_unwitnessed_running_status_and_old_error_are_not_turn_evidence(
    recovery: Any,
) -> None:
    store, conv = recovery.store, recovery.conv
    store.replace_session_recovery(conv.id, store.get_session_recovery(conv.id), None)
    store.set_labels(conv.id, {"omnigent.last_task_error_code": "runner_interrupted"})
    await recovery.service.recover(recovery.connection, [])
    recovery.launch.assert_not_awaited()


@pytest.mark.asyncio
async def test_opt_out_then_reenable_does_not_revive_old_episode(recovery: Any) -> None:
    recovery.service.record_interruption(recovery.conv)
    recovery.connection.hello.recover_interrupted_sessions = False
    await recovery.service.retire_disabled(recovery.connection)
    recovery.connection.hello.recover_interrupted_sessions = True
    await recovery.service.recover(recovery.connection, [])
    recovery.launch.assert_not_awaited()
    assert recovery.store.get_session_recovery(recovery.conv.id).phase == "stopped"


@pytest.mark.parametrize("stopped", [False, True])
@pytest.mark.parametrize("input_kind", ["echo", "new-turn", "authored"])
def test_native_input_echo_preserves_turn_evidence(
    recovery: Any, stopped: bool, input_kind: str
) -> None:
    store, conv = recovery.store, recovery.conv
    if stopped:
        recovery.service.stop_recovery(conv)
    before = store.get_session_recovery(conv.id)
    store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="turn-2" if input_kind == "new-turn" else "turn-1",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "Continue the task"}],
                    user_authored=input_kind == "authored",
                ),
            )
        ],
    )
    assert store.get_session_recovery(conv.id) == (before if input_kind == "echo" else None)


def test_delayed_terminal_cannot_close_a_new_turn(recovery: Any) -> None:
    store, conv = recovery.store, recovery.conv
    user_input(store, conv.id)
    record_turn(store, conv.id, "old", "turn-1", finished=True)
    assert store.get_session_recovery(conv.id) is None
    record_turn(store, conv.id, "old", "turn-2", finished=False)
    record_turn(store, conv.id, "old", "turn-1", finished=True)
    assert store.get_session_recovery(conv.id).response_id == "turn-2"
    assert store.get_session_recovery(conv.id).phase == "active"


@pytest.mark.parametrize("repeat", ["stopped", "submitted"])
def test_an_unchanged_turn_record_writes_nothing(recovery: Any, repeat: str) -> None:
    store, conv = recovery.store, recovery.conv
    if repeat == "stopped":
        # A blocked status (e.g. waiting on an approval) fences the turn first.
        record_turn(store, conv.id, "old", "turn-1", finished=True)
    else:
        active = store.get_session_recovery(conv.id)
        store.replace_session_recovery(conv.id, active, replace(active, phase="submitted"))
    before = store.get_session_recovery(conv.id)
    writes = Mock(wraps=store.replace_session_recovery)
    store.replace_session_recovery = writes
    if repeat == "stopped":
        # The turn's own completion, then an idle status without a response id.
        record_turn(store, conv.id, "old", "turn-1", finished=True)
        record_turn(store, conv.id, "old", None, finished=True)
    else:
        record_turn(store, conv.id, "old", "turn-1", finished=False)
    assert writes.call_count == 0
    assert store.get_session_recovery(conv.id) == before


def test_record_turn_reuses_the_callers_session_read(recovery: Any) -> None:
    store, conv = recovery.store, recovery.conv
    current = store.get_conversation(conv.id)
    reads = Mock(wraps=store.get_conversation)
    store.get_conversation = reads
    record_turn(store, conv.id, "old", "turn-1", finished=True, conversation=current)
    assert reads.call_count == 0
    assert store.get_session_recovery(conv.id).phase == "stopped"


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", [None, "stop", "completion", "old-completion"])
async def test_native_start_before_input_needs_matching_echo(
    recovery: Any, terminal: str | None
) -> None:
    store, conv, service = recovery.store, recovery.conv, recovery.service
    original_input = NewConversationItem(
        type="message",
        response_id="turn-1",
        stable_id="b" * 32,
        data=MessageData(
            role="user", content=[{"type": "input_text", "text": "Earlier terminal work"}]
        ),
    )
    store.append(conv.id, [original_input])
    record_turn(store, conv.id, "old", "turn-1", finished=True)
    stopped = store.get_session_recovery(conv.id)
    record_turn(store, conv.id, "old", "turn-1", finished=False)
    assert store.get_session_recovery(conv.id) == stopped
    recovery.clock[0] += 10
    record_turn(store, conv.id, "old", "turn-2", finished=False)
    assert store.get_session_recovery(conv.id).phase == "stopped"
    await service.recover(recovery.connection, [])
    recovery.launch.assert_not_awaited()
    if terminal == "stop":
        service.stop_recovery(store.get_conversation(conv.id))
    elif terminal is not None:
        record_turn(
            store,
            conv.id,
            "old",
            "turn-1" if terminal == "old-completion" else "turn-2",
            finished=True,
        )
    store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="turn-2",
                stable_id="c" * 32,
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": "New terminal work"}]
                ),
            )
        ],
    )
    recoverable = terminal in {None, "old-completion"}
    state = store.get_session_recovery(conv.id)
    assert state.phase == ("active" if recoverable else "stopped")
    assert state.response_id == "turn-2"
    assert state.next_response_id is None
    if recoverable:
        assert state.interrupted_at == recovery.clock[0]
    record_turn(store, conv.id, "old", "turn-1", finished=False)
    store.append(conv.id, [original_input])
    service.record_interruption(store.get_conversation(conv.id))
    assert store.get_session_recovery(conv.id).phase == ("pending" if recoverable else "stopped")
    await service.recover(recovery.connection, [])
    assert recovery.launch.await_count == int(recoverable)


def test_completion_cannot_stop_a_racing_native_start(recovery: Any) -> None:
    store, conv = recovery.store, recovery.conv
    record_turn(store, conv.id, "old", "turn-1", finished=True)
    record_turn(store, conv.id, "old", "turn-2", finished=False)
    replace_recovery = store.replace_session_recovery

    def start_before_completion(*args: Any, **kwargs: Any) -> bool:
        store.replace_session_recovery = replace_recovery
        record_turn(store, conv.id, "old", "turn-3", finished=False)
        return replace_recovery(*args, **kwargs)

    store.replace_session_recovery = start_before_completion
    record_turn(store, conv.id, "old", "turn-2", finished=True)
    assert store.get_session_recovery(conv.id).next_response_id == "turn-3"
    store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="turn-3",
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": "New terminal work"}]
                ),
            )
        ],
    )
    state = store.get_session_recovery(conv.id)
    assert state.phase == "active" and state.response_id == "turn-3"


@pytest.mark.parametrize("terminal", ["stop", "completion"])
@pytest.mark.parametrize("start_new_turn", [False, True])
def test_new_input_racing_terminal_fence_is_preserved(
    recovery: Any, terminal: str, start_new_turn: bool
) -> None:
    store, conv = recovery.store, recovery.conv
    replace_recovery = store.replace_session_recovery

    def accept_input_before_fence(*args: Any, **kwargs: Any) -> bool:
        store.replace_session_recovery = replace_recovery
        user_input(store, conv.id)
        if start_new_turn:
            record_turn(store, conv.id, "old", "turn-2", finished=False)
        return replace_recovery(*args, **kwargs)

    store.replace_session_recovery = accept_input_before_fence
    if terminal == "stop":
        recovery.service.stop_recovery(conv)
    else:
        record_turn(store, conv.id, "old", "turn-1", finished=True)
    current = store.get_session_recovery(conv.id)
    if start_new_turn:
        assert current.response_id == "turn-2"
        assert current.phase == "active"
    else:
        assert current is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["completion-write", "claim", "launch", "routing"])
async def test_completion_racing_recovery_prevents_continuation(recovery: Any, stage: str) -> None:
    store, conv = recovery.store, recovery.conv

    def finish() -> None:
        current = store.get_conversation(conv.id)
        record_turn(store, conv.id, current.runner_id, "turn-1", finished=True)

    if stage == "completion-write":
        replace_recovery = store.replace_session_recovery

        def interrupt_before_completion(*args: Any, **kwargs: Any) -> bool:
            store.replace_session_recovery = replace_recovery
            recovery.service.record_interruption(store.get_conversation(conv.id))
            assert store.get_session_recovery(conv.id).phase == "pending"
            return replace_recovery(*args, **kwargs)

        store.replace_session_recovery = interrupt_before_completion
        finish()
    elif stage == "claim":
        claim = store.replace_session_recovery

        def completed_claim(*args: Any, **kwargs: Any) -> bool:
            store.replace_session_recovery = claim
            finish()
            return claim(*args, **kwargs)

        store.replace_session_recovery = completed_claim
    elif stage == "launch":
        launch = recovery.launch.side_effect

        async def completed_launch(*args: Any, **kwargs: Any) -> Any:
            result = await launch(*args, **kwargs)
            finish()
            return result

        recovery.launch.side_effect = completed_launch
    else:
        route = recovery.service.runners.client_for_existing_conversation

        def completed_route(session_id: str) -> Any:
            result = route(session_id)
            finish()
            return result

        recovery.service.runners.client_for_existing_conversation = completed_route
    await recovery.service.recover(recovery.connection, [])
    recovery.initializer.initialize.assert_not_awaited()
    assert store.get_session_recovery(conv.id).phase == "stopped"


def test_embedded_default_is_off_and_server_prompt_is_generic(recovery: Any) -> None:
    service = recovery.service
    embedded = HostSessionRecoverer(
        service.store,
        service.hosts,
        service.host_store,
        service.runners,
        service.initializer,
        recovery_prompt="Check the checkpoint.",
    )
    assert not embedded.enabled(recovery.conv.host_id)
    assert embedded.prompt(recovery.conv.host_id) == f"{RECOVERY_NOTICE}\nCheck the checkpoint."
    embedded.deployment_gate = lambda: True
    assert embedded.enabled(recovery.conv.host_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled", ["deployment", "host", "connection", "stop", "input"])
async def test_policy_is_rechecked_after_dispatch_claim(recovery: Any, disabled: str) -> None:
    claim = recovery.store.replace_session_recovery

    def disable_after_claim(*args: Any, **kwargs: Any) -> bool:
        result = claim(*args, **kwargs)
        if result and args[2].phase == "dispatching":
            if disabled == "deployment":
                recovery.service.deployment_gate = False
            elif disabled == "host":
                recovery.connection.hello.recover_interrupted_sessions = False
            elif disabled == "stop":
                recovery.service.stop_recovery(recovery.store.get_conversation(recovery.conv.id))
            elif disabled == "input":
                user_input(recovery.store, recovery.conv.id)
            else:
                recovery.service.hosts.get = Mock(return_value=None)
        return result

    recovery.store.replace_session_recovery = disable_after_claim
    await recovery.service.recover(recovery.connection, [])
    recovery.initializer.initialize.assert_not_awaited()
    state = recovery.store.get_session_recovery(recovery.conv.id)
    if disabled == "input":
        assert state is None
    else:
        assert state.phase == "stopped"


QUEUED_TEXT = "Queued while the host was away."
HOST_REFUSAL = (HARNESS_NOT_CONFIGURED_ERROR_CODE, "Harness is not configured on this host.")


def queue_input(store: SqlAlchemyConversationStore, session_id: str) -> ConversationItem:
    """Save one queued input while the session has no runner, as the send path does."""
    [item] = store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="in_progress",
                stable_id=uuid4().hex,
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": QUEUED_TEXT}]
                ),
            )
        ],
    )
    return item


@dataclass
class Restart:
    """A restarted server's recoverer and saved-input service, with the host boundary's record."""

    service: HostSessionRecoverer
    inputs: ManagedStartupInputs
    launches: list[str]
    submitted: list[str]
    finished: list[str]


def delivery_tasks_alive() -> int:
    return sum(
        task.get_name().startswith("host-recovery-deliver") and not task.done()
        for task in asyncio.all_tasks()
    )


def add_session_with_queued_input(recovery: Any) -> str:
    """Another session on the recovered host, with one input saved while it has no runner."""
    conv = recovery.store.create_conversation(
        agent_id=recovery.conv.agent_id,
        host_id=recovery.conv.host_id,
        workspace="/workspace",
        runner_id="old",
    )
    recovery.store.set_session_live_status(conv.id, "running")
    queue_input(recovery.store, conv.id)
    return conv.id


async def wait_until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


async def recover_and_settle(restarted: Restart, connection: Any) -> None:
    """Run one pass, then wait for the deliveries it started, as the host's events would."""
    await restarted.service.recover(connection, [])
    await restarted.service.wait_for_deliveries()


class LaunchSteps:
    """Holds launch answers until step() releases one, so a test can order completions."""

    def __init__(self) -> None:
        self._permits = asyncio.Semaphore(0)

    async def wait(self) -> None:
        await self._permits.acquire()

    def step(self) -> None:
        self._permits.release()

    def set(self) -> None:
        for _ in range(100):
            self._permits.release()


def restart_after_outage(
    recovery: Any,
    refusal: tuple[str, str] | None = None,
    *,
    launch_gate: asyncio.Event | LaunchSteps | None = None,
    claim_gate: LaunchSteps | None = None,
) -> Restart:
    """Restart on the same store, faking only the host's launch frame and the runner's arrival.

    The host answers each launch frame in place: it brings the runner online, or refuses.
    With ``launch_gate``, it answers only once the gate is set, as a slow host does.
    The send route's dispatch is a stand-in: it launches through the real launch helper,
    then claims and submits the input as the send path does.
    """
    connection = recovery.connection
    hosts = recovery.service.hosts
    connection.pending_launches = {}
    launches: list[str] = []
    submitted: list[str] = []
    finished: list[str] = []

    async def answer_launch(
        host_connection: Any, runner_id: str, request_id: str, result: dict[str, Any]
    ) -> None:
        if launch_gate is not None:
            await launch_gate.wait()
        future = host_connection.pending_launches.get(request_id)
        if future is not None and not future.done():
            if refusal is None:
                recovery.online.add(runner_id)
            future.set_result(result)

    def answer_launch_frame(host_connection: Any, text: str) -> None:
        frame = decode_host_frame(text)
        if not isinstance(frame, HostLaunchRunnerFrame):
            return
        launches.append(frame.session_id)
        runner_id = token_bound_runner_id(frame.binding_token)
        if refusal is None:
            result = {"status": "launched", "runner_id": runner_id, "error": None}
        else:
            result = {
                "status": "failed",
                "runner_id": None,
                "error": refusal[1],
                "error_code": refusal[0],
            }
        asyncio.get_running_loop().create_task(
            answer_launch(host_connection, runner_id, frame.request_id, result)
        )

    async def send_path(context: Any, session_id: str, event: Any) -> dict[str, bool | str]:
        conv = await asyncio.to_thread(recovery.store.get_conversation, session_id)
        host_connection = hosts.get(conv.host_id)
        attempt = await _launch_runner_on_host_impl(conv, recovery.store, hosts, host_connection)
        if attempt.error_code or attempt.error:
            raise OmnigentError(
                attempt.error or "The host refused to launch the session",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            )
        text = event.data["content"][0]["text"]
        if await context.claim(recovery.store, session_id):
            submitted.append(text)
            if claim_gate is not None:
                await claim_gate.wait()
            finished.append(text)
        return {}

    hosts.send_text = answer_launch_frame
    hosts.admit_launch = AsyncMock()
    hosts.mcp_disabled_servers_active_harnesses = Mock(return_value=[])
    inputs = ManagedStartupInputs(recovery.store, hosts)
    inputs.dispatch = send_path
    app = SimpleNamespace(
        state=SimpleNamespace(
            tunnel_registry=Mock(get=lambda runner_id: runner_id in recovery.online)
        )
    )
    service = HostSessionRecoverer(
        recovery.store,
        hosts,
        recovery.service.host_store,
        recovery.service.runners,
        recovery.service.initializer,
        sandbox_config=recovery.sandbox_config,
        deployment_gate=True,
        startup_inputs=inputs,
        app=app,
    )
    return Restart(service, inputs, launches, submitted, finished)


@pytest.mark.asyncio
async def test_queued_input_is_sent_once_after_host_returns(recovery: Any) -> None:
    # Input sent mid-turn is saved; the server restarts; the host reconnects with no runners.
    session_id = recovery.conv.id
    queue_input(recovery.store, session_id)
    restarted = restart_after_outage(recovery)
    try:
        await recover_and_settle(restarted, recovery.connection)
        assert restarted.launches == [session_id]
        assert restarted.submitted == [QUEUED_TEXT]
        assert recovery.store.list_pending_inputs(session_id) == []
        await recover_and_settle(restarted, recovery.connection)
        assert restarted.launches == [session_id]
        assert restarted.submitted == [QUEUED_TEXT]
    finally:
        await restarted.inputs.shutdown()


@pytest.mark.asyncio
async def test_submitted_head_awaiting_its_receipt_is_not_resent(recovery: Any) -> None:
    session_id = recovery.conv.id
    item = queue_input(recovery.store, session_id)
    assert recovery.store.transition_pending_input(
        session_id,
        item.id,
        expected="in_progress",
        status="incomplete",
        created_at=item.created_at,
    )
    restarted = restart_after_outage(recovery)
    try:
        await recover_and_settle(restarted, recovery.connection)
        assert restarted.launches == []
        assert [saved.status for saved in recovery.store.list_pending_inputs(session_id)] == [
            "incomplete"
        ]
    finally:
        await restarted.inputs.shutdown()


@pytest.mark.asyncio
async def test_closed_session_is_not_sent(recovery: Any) -> None:
    session_id = recovery.conv.id
    queue_input(recovery.store, session_id)
    recovery.store.set_labels(session_id, {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE})
    restarted = restart_after_outage(recovery)
    try:
        await recover_and_settle(restarted, recovery.connection)
        assert restarted.launches == []
    finally:
        await restarted.inputs.shutdown()


@pytest.mark.asyncio
async def test_stopped_session_stays_stopped_until_a_new_message(recovery: Any) -> None:
    # Stop cancels the queue; a message saved after the Stop is new work.
    session_id = recovery.conv.id
    queue_input(recovery.store, session_id)
    recovery.service.stop_recovery(recovery.conv)
    await ManagedStartupInputs(recovery.store, recovery.service.hosts).cancel(session_id)
    restarted = restart_after_outage(recovery)
    try:
        await recover_and_settle(restarted, recovery.connection)
        assert restarted.launches == []
        queue_input(recovery.store, session_id)
        await recover_and_settle(restarted, recovery.connection)
        assert restarted.launches == [session_id]
        assert restarted.submitted == [QUEUED_TEXT]
    finally:
        await restarted.inputs.shutdown()


@pytest.mark.asyncio
async def test_refused_launch_fails_the_queued_input_and_is_not_retried(recovery: Any) -> None:
    session_id = recovery.conv.id
    queue_input(recovery.store, session_id)
    restarted = restart_after_outage(recovery, refusal=HOST_REFUSAL)
    try:
        await recover_and_settle(restarted, recovery.connection)
        assert restarted.launches == [session_id]
        assert restarted.submitted == []
        assert [saved.status for saved in recovery.store.list_pending_inputs(session_id)] == [
            "failed"
        ]
        errors = recovery.store.list_items(session_id, type="error").data
        assert [error.data.message for error in errors] == [
            "The message is saved but could not be delivered. "
            "Harness is not configured on this host."
        ]
        await recover_and_settle(restarted, recovery.connection)
        assert restarted.launches == [session_id]
        assert restarted.submitted == []
    finally:
        await restarted.inputs.shutdown()


@pytest.mark.asyncio
async def test_queued_sessions_resume_up_to_the_host_cap_and_are_each_sent_once(
    recovery: Any,
) -> None:
    # Launch answers are released one at a time over 40 queued sessions, more than a store page.
    # A session scanned after one finishes must still wait for a slot: the cap belongs to the
    # connection, not to a pass or to a finish, and no more than four delivery tasks are alive.
    # The pass holds at most the pending limit in memory and waits for room to read on.
    steps = LaunchSteps()
    queue_input(recovery.store, recovery.conv.id)
    session_ids = [recovery.conv.id, *(add_session_with_queued_input(recovery) for _ in range(39))]
    restarted = restart_after_outage(recovery, launch_gate=steps)
    service = restarted.service
    spawn = service._spawn_consumer
    most_pending = [0]

    def record_pending(state: Any, inputs: Any) -> None:
        most_pending[0] = max(most_pending[0], len(state.pending))
        spawn(state, inputs)

    service._spawn_consumer = record_pending
    try:
        recovering = asyncio.create_task(service.recover(recovery.connection, []))
        await wait_until(lambda: len(restarted.launches) >= 4)
        await wait_until(lambda: most_pending[0] == HOST_RESUME_PENDING_LIMIT)
        assert delivery_tasks_alive() <= 4
        await asyncio.sleep(0.2)
        # Every unanswered launch is in flight, so a launch past the fourth breaks the cap.
        assert restarted.launches[4:] == []
        assert not recovering.done()
        steps.step()
        await wait_until(lambda: len(restarted.launches) >= 5)
        assert delivery_tasks_alive() <= 4
        await asyncio.sleep(0.2)
        assert restarted.launches[5:] == []
        steps.set()
        await asyncio.wait_for(recovering, timeout=5)
        await service.wait_for_deliveries()
        assert most_pending[0] == HOST_RESUME_PENDING_LIMIT
        assert restarted.submitted == [QUEUED_TEXT] * len(session_ids)
        assert sorted(restarted.launches) == sorted(session_ids)
        assert all(recovery.store.list_pending_inputs(sid) == [] for sid in session_ids)
    finally:
        steps.set()
        await restarted.service.shutdown()
        await restarted.inputs.shutdown()


@pytest.mark.asyncio
async def test_hung_deliveries_filling_the_queue_do_not_stop_the_scan(
    recovery: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Four launches hang and eight sessions wait behind them. The pass still scans every
    # session without a reconnect, and a later pass delivers what it skipped.
    monkeypatch.setattr(host_session_recovery, "HOST_RESUME_ROOM_WAIT_S", 0.2, raising=False)
    steps = LaunchSteps()
    queue_input(recovery.store, recovery.conv.id)
    count = HOST_RESUME_CONCURRENCY + HOST_RESUME_PENDING_LIMIT + 2
    session_ids = [
        recovery.conv.id,
        *(add_session_with_queued_input(recovery) for _ in range(count - 1)),
    ]
    restarted = restart_after_outage(recovery, launch_gate=steps)
    service = restarted.service
    scanned: list[str] = []
    scan = service._recover_session

    async def record_scan(connection: Any, session_id: str, live_runners: list[str]) -> None:
        scanned.append(session_id)
        await scan(connection, session_id, live_runners)

    service._recover_session = record_scan
    try:
        await asyncio.wait_for(service.recover(recovery.connection, []), timeout=5)
        assert sorted(scanned) == sorted(session_ids)
        assert restarted.submitted == []
        steps.set()
        await service.wait_for_deliveries()
        await recover_and_settle(restarted, recovery.connection)
        assert restarted.submitted == [QUEUED_TEXT] * count
    finally:
        steps.set()
        await service.shutdown()
        await restarted.inputs.shutdown()


@pytest.mark.asyncio
async def test_dropping_pending_input_wakes_a_pass_waiting_for_room(recovery: Any) -> None:
    # The gate turns off while the pass waits on a full queue; the drop wakes it at once.
    steps = LaunchSteps()
    gate_on = [True]
    queue_input(recovery.store, recovery.conv.id)
    for _ in range(HOST_RESUME_CONCURRENCY + HOST_RESUME_PENDING_LIMIT):
        add_session_with_queued_input(recovery)
    restarted = restart_after_outage(recovery, launch_gate=steps)
    service = restarted.service
    service.deployment_gate = lambda: gate_on[0]
    try:
        recovering = asyncio.create_task(service.recover(recovery.connection, []))
        await wait_until(
            lambda: any(
                len(state.pending) == HOST_RESUME_PENDING_LIMIT
                for state in service._deliveries.values()
            )
        )
        await asyncio.sleep(0.05)
        assert not recovering.done()
        gate_on[0] = False
        await service.retire_disabled(recovery.connection)
        await asyncio.wait_for(recovering, timeout=1)
        assert restarted.submitted == []
    finally:
        steps.set()
        await service.shutdown()
        await restarted.inputs.shutdown()


@pytest.mark.asyncio
async def test_consumers_cancelled_before_their_first_step_free_their_slots(
    recovery: Any,
) -> None:
    # A gate-off cancel lands on the tick each consumer is spawned, so none runs its body.
    queue_input(recovery.store, recovery.conv.id)
    for _ in range(4):
        add_session_with_queued_input(recovery)
    restarted = restart_after_outage(recovery)
    service = restarted.service
    enqueue = service._deliver_queued_input
    cancelled: list[asyncio.Task[None]] = []

    async def enqueue_then_cancel(*args: Any) -> None:
        await enqueue(*args)
        cancelled.extend(service._cancel_deliveries())

    service._deliver_queued_input = enqueue_then_cancel
    try:
        await asyncio.wait_for(service.recover(recovery.connection, []), timeout=5)
        await asyncio.gather(*cancelled, return_exceptions=True)
        assert cancelled and all(task.cancelled() for task in cancelled)
        assert not service._deliveries
        service._deliver_queued_input = enqueue
        await recover_and_settle(restarted, recovery.connection)
        assert restarted.submitted == [QUEUED_TEXT] * 5
    finally:
        await service.shutdown()
        await restarted.inputs.shutdown()


@pytest.mark.asyncio
async def test_input_queued_while_cancelled_consumers_wind_down_is_still_delivered(
    recovery: Any,
) -> None:
    # A full cap of consumers is cancelled, and one more session is queued before they release.
    queue_input(recovery.store, recovery.conv.id)
    for _ in range(4):
        add_session_with_queued_input(recovery)
    restarted = restart_after_outage(recovery)
    service = restarted.service
    enqueue = service._deliver_queued_input
    held: list[tuple[Any, ...]] = []

    async def enqueue_all_then_cancel(*args: Any) -> None:
        held.append(args)
        if len(held) == 5:
            for earlier in held[:4]:
                await enqueue(*earlier)
            service._cancel_deliveries()
            await enqueue(*held[4])

    service._deliver_queued_input = enqueue_all_then_cancel
    try:
        await asyncio.wait_for(service.recover(recovery.connection, []), timeout=5)
        await wait_until(lambda: restarted.submitted == [QUEUED_TEXT])
        await service.wait_for_deliveries()
        assert not service._deliveries
    finally:
        await service.shutdown()
        await restarted.inputs.shutdown()


@pytest.mark.asyncio
async def test_stopping_sessions_mid_launch_leaves_the_queued_session_and_new_input(
    recovery: Any,
) -> None:
    # A Stop cancels one session's delivery, not the queue: the fifth session still goes out,
    # and a message saved later on a stopped session is delivered as new work.
    steps = LaunchSteps()
    queue_input(recovery.store, recovery.conv.id)
    session_ids = [recovery.conv.id, *(add_session_with_queued_input(recovery) for _ in range(4))]
    restarted = restart_after_outage(recovery, launch_gate=steps)
    try:
        await asyncio.wait_for(restarted.service.recover(recovery.connection, []), timeout=5)
        await wait_until(lambda: len(restarted.launches) >= 4)
        stopped = restarted.launches[:4]
        for session_id in stopped:
            restarted.service.stop_recovery(recovery.store.get_conversation(session_id))
            await asyncio.wait_for(restarted.inputs.cancel(session_id), timeout=5)
        steps.set()
        [waiting] = set(session_ids) - set(stopped)
        await wait_until(lambda: waiting in restarted.launches)
        await restarted.service.wait_for_deliveries()
        assert restarted.submitted == [QUEUED_TEXT]
        queue_input(recovery.store, stopped[0])
        await recover_and_settle(restarted, recovery.connection)
        assert restarted.launches.count(stopped[0]) == 2
        assert restarted.submitted == [QUEUED_TEXT] * 2
    finally:
        steps.set()
        await restarted.service.shutdown()
        await restarted.inputs.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stop",
    [
        "retire",
        "opted_out_successor",
        "teardown",
        "successor",
        "overlap",
        "flag_off",
        "claimed",
        "claimed_flag_off",
        "stale",
        "late",
    ],
)
async def test_input_waiting_for_a_slot_stays_queued_when_the_host_stops_taking_it(
    recovery: Any, stop: str
) -> None:
    # Four launches are held and two wait. Retiring or tearing down the connection, a successor
    # taking over, or the gate turning off leaves the waiting input queued. A send already
    # claimed runs to its own bound through a stop, and a replaced pass starts nothing.
    # An opted-out successor also stops the replaced connection's held launches.
    steps = LaunchSteps()
    claimed = stop in ("claimed", "claimed_flag_off")
    claim_steps = LaunchSteps() if claimed else None
    gate_on = [True]
    queue_input(recovery.store, recovery.conv.id)
    session_ids = [recovery.conv.id, *(add_session_with_queued_input(recovery) for _ in range(5))]
    restarted = restart_after_outage(
        recovery, launch_gate=None if claimed else steps, claim_gate=claim_steps
    )
    restarted.service.deployment_gate = lambda: gate_on[0]
    successor = copy.copy(recovery.connection)
    started: list[Any] = []
    start_consumer = restarted.service._consume

    async def record_consumer(state: Any, inputs: Any) -> None:
        started.append(state.connection)
        await start_consumer(state, inputs)

    restarted.service._consume = record_consumer
    try:
        if stop == "stale":
            restarted.service.hosts.get = lambda _host_id: successor
        if stop == "late":
            read_pending = recovery.store.list_pending_inputs

            def swap_after_read(session_id: str) -> Any:
                # The connection is replaced between a pass's read and its enqueue.
                rows = read_pending(session_id)
                restarted.service.hosts.get = lambda _host_id: successor
                return rows

            recovery.store.list_pending_inputs = swap_after_read
        first = successor if stop == "stale" else recovery.connection
        await asyncio.wait_for(restarted.service.recover(first, []), timeout=5)
        if stop == "late":
            await asyncio.wait_for(restarted.service.recover(successor, []), timeout=5)
        await wait_until(lambda: len(restarted.launches) >= 4)
        if stop == "retire":
            recovery.connection.hello.recover_interrupted_sessions = False
            await restarted.service.retire_disabled(recovery.connection)
            assert restarted.submitted == []
        elif stop == "opted_out_successor":
            # The replaced connection's held launch is still waiting when the opted-out successor
            # retires, so retirement must cancel it rather than let it send after the release.
            restarted.service.hosts.get = lambda _host_id: successor
            recovery.connection.hello.recover_interrupted_sessions = False
            await restarted.service.retire_disabled(successor)
            assert delivery_tasks_alive() == 0
            steps.set()
            await restarted.service.wait_for_deliveries()
            assert restarted.submitted == []
            assert all(recovery.store.list_pending_inputs(sid) for sid in session_ids)
        elif stop == "teardown":
            # The tunnel's disconnect cleanup stops only the closing connection's unsent work.
            await restarted.service.stop_connection_deliveries(
                recovery.connection, unclaimed_only=True
            )
            steps.set()
            await restarted.service.wait_for_deliveries()
            assert restarted.submitted == []
            assert not restarted.service._deliveries
            assert all(recovery.store.list_pending_inputs(sid) for sid in session_ids)
        elif stop == "successor":
            restarted.service.hosts.get = lambda _host_id: successor
            steps.set()
            await restarted.service.wait_for_deliveries()
            # Only the four launched before the swap were sent; the waiters saw a successor.
            assert len(restarted.submitted) == 4
        elif stop == "overlap":
            # Old launches are mid-dispatch when a successor's pass runs; then the old tears down.
            restarted.service.hosts.get = lambda _host_id: successor
            await asyncio.wait_for(restarted.service.recover(successor, []), timeout=5)
            await restarted.service.stop_connection_deliveries(
                recovery.connection, unclaimed_only=True
            )
            steps.set()
            await restarted.service.wait_for_deliveries()
            # Each input goes out once, from the successor; the old teardown finds nothing left.
            assert restarted.submitted == [QUEUED_TEXT] * len(session_ids)
        elif stop == "claimed":
            await wait_until(lambda: len(restarted.submitted) == 4)
            await restarted.service.stop_connection_deliveries(
                recovery.connection, unclaimed_only=True
            )
            # The four claimed sends keep running; the stop dropped only the two still waiting.
            claim_steps.set()
            await restarted.service.wait_for_deliveries()
            assert restarted.finished == [QUEUED_TEXT] * 4
        elif stop == "claimed_flag_off":
            # The runner has not yet accepted the four claimed sends when the gate turns off.
            await wait_until(lambda: len(restarted.submitted) == 4)
            gate_on[0] = False
            await restarted.service.retire_disabled(recovery.connection)
            claim_steps.set()
            await restarted.service.wait_for_deliveries()
            # Each claimed send finishes once, and the freed slots start nothing new.
            assert restarted.finished == [QUEUED_TEXT] * 4
            assert len(restarted.submitted) == len(restarted.launches) == 4
        elif stop == "stale":
            # A pass from the replaced connection returns before it stops the successor's sends.
            await asyncio.wait_for(restarted.service.recover(recovery.connection, []), timeout=5)
            steps.set()
            await restarted.service.wait_for_deliveries()
            assert restarted.submitted == [QUEUED_TEXT] * len(session_ids)
        elif stop == "flag_off":
            # Another connection retires with the gate off; it must not cancel this one's held
            # consumers. Their launches then release, and each claim finds the gate off.
            gate_on[0] = False
            await restarted.service.retire_disabled(successor)
            assert delivery_tasks_alive() == 4
            steps.set()
            await restarted.service.wait_for_deliveries()
            assert restarted.submitted == []
            assert restarted.launches[4:] == []
            assert all(recovery.store.list_pending_inputs(sid) for sid in session_ids)
        gate_on[0] = True
        recovery.connection.hello.recover_interrupted_sessions = True
        steps.set()
        current = (
            successor
            if stop in ("successor", "overlap", "stale", "late", "opted_out_successor")
            else None
        )
        await recover_and_settle(restarted, current or recovery.connection)
        # Sessions whose runner came online are drained off the wait set, so poll for the sends.
        await poll_until_async(lambda: len(restarted.submitted) == len(session_ids))
        assert restarted.submitted == [QUEUED_TEXT] * len(session_ids)
        await poll_until_async(
            lambda: all(recovery.store.list_pending_inputs(sid) == [] for sid in session_ids)
        )
        if stop == "late":
            assert all(connection is successor for connection in started)
    finally:
        steps.set()
        if claim_steps is not None:
            claim_steps.set()
        await restarted.service.shutdown()
        await restarted.inputs.shutdown()


def restart_with_second_workspace(recovery: Any, gate: asyncio.Event) -> tuple[Restart, Any, str]:
    """Restart with a second workspace sharing the host id, each holding one queued input."""
    other = SimpleNamespace(
        workspace_id=OTHER_WORKSPACE,
        host_id=recovery.connection.host_id,
        owner="owner",
        hello=SimpleNamespace(recover_interrupted_sessions=True),
        registered_with_managed_token=False,
        pending_launches={},
    )
    by_workspace = {recovery.connection.workspace_id: recovery.connection, OTHER_WORKSPACE: other}
    queue_input(recovery.store, recovery.conv.id)
    with workspace_scope(OTHER_WORKSPACE):
        other_session_id = add_session_with_queued_input(recovery)
    restarted = restart_after_outage(recovery, launch_gate=gate)
    restarted.service.hosts.get = lambda _host_id: by_workspace.get(current_workspace_id())
    return restarted, other, other_session_id


@pytest.mark.asyncio
async def test_opting_out_of_one_workspace_leaves_another_workspaces_delivery(
    recovery: Any,
) -> None:
    # Two workspaces share a host id. Opting out of the first cancels only its own delivery.
    gate = asyncio.Event()
    restarted, other, other_session_id = restart_with_second_workspace(recovery, gate)
    try:
        await asyncio.wait_for(restarted.service.recover(recovery.connection, []), timeout=5)
        with workspace_scope(OTHER_WORKSPACE):
            await asyncio.wait_for(restarted.service.recover(other, []), timeout=5)
        await wait_until(lambda: len(restarted.launches) == 2)
        recovery.connection.hello.recover_interrupted_sessions = False
        await restarted.service.retire_disabled(recovery.connection)
        gate.set()
        await restarted.service.wait_for_deliveries()
        assert restarted.submitted == [QUEUED_TEXT]
        assert len(recovery.store.list_pending_inputs(recovery.conv.id)) == 1
        with workspace_scope(OTHER_WORKSPACE):
            assert recovery.store.list_pending_inputs(other_session_id) == []
    finally:
        gate.set()
        await restarted.service.shutdown()
        await restarted.inputs.shutdown()


@pytest.mark.asyncio
async def test_gate_flipping_off_stops_every_workspaces_deliveries(recovery: Any) -> None:
    # The gate is read live: a pass that finds it off stops its own connection, and the other
    # workspace's held send is refused at its claim once released.
    gate = asyncio.Event()
    gate_on = [True]
    restarted, other, _ = restart_with_second_workspace(recovery, gate)
    restarted.service.deployment_gate = lambda: gate_on[0]
    try:
        await asyncio.wait_for(restarted.service.recover(recovery.connection, []), timeout=5)
        with workspace_scope(OTHER_WORKSPACE):
            await asyncio.wait_for(restarted.service.recover(other, []), timeout=5)
        await wait_until(lambda: len(restarted.launches) == 2)
        gate_on[0] = False
        await asyncio.wait_for(restarted.service.recover(recovery.connection, []), timeout=5)
        gate.set()
        await restarted.service.wait_for_deliveries()
        assert restarted.submitted == []
    finally:
        gate.set()
        await restarted.service.shutdown()
        await restarted.inputs.shutdown()
