"""Host-requested continuation uses durable claims and yields to user intent."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.db.utils import generate_agent_id
from omnigent.entities import FunctionCallData, MessageData, NewConversationItem
from omnigent.host.frames import HostHelloFrame
from omnigent.runner.routing import RoutedRunner
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.host_session_recovery import HostSessionRecoverer, record_turn
from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
from omnigent.server.routes._sessions.helpers import _launch_runner_on_host_impl
from omnigent.server.startup_inputs import ManagedStartupInputs
from omnigent.session_recovery import (
    RECOVERY_ATTEMPT_S,
    RECOVERY_MAX_AGE_S,
    RECOVERY_NOTICE,
    RECOVERY_PROMPT,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE
from tests._helpers.polling import poll_until_async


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
        host_id=host_id,
        owner="owner",
        hello=SimpleNamespace(recover_interrupted_sessions=True),
        registered_with_managed_token=False,
    )
    hosts = Mock(get=lambda *_args: connection)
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


def queued_input(store: SqlAlchemyConversationStore, session_id: str) -> str:
    """Save one queued input, as the send path does."""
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
    return item.id


def restart_server(recovery: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A new recoverer and saved-input service on the same store, as after a server restart.

    The runner's host launch is stubbed to bring the runner online; delivery to the runner
    is stubbed to echo the input back as its transcript item, which the real store then keeps.
    """
    service = recovery.service
    inputs = ManagedStartupInputs(recovery.store, service.hosts)
    app = SimpleNamespace(
        state=SimpleNamespace(
            feature_flags=resolve_feature_flags({}), tunnel_registry={"new": True}
        )
    )
    restarted = HostSessionRecoverer(
        recovery.store,
        service.hosts,
        service.host_store,
        service.runners,
        service.initializer,
        sandbox_config=recovery.sandbox_config,
        deployment_gate=True,
        startup_inputs=inputs,
        app=app,
    )
    delivered: list[str] = []

    async def host_launch(conv: Any, store: Any, _hosts: Any, _connection: Any, **_: Any) -> Any:
        store.replace_runner_id(conv.id, "new")
        recovery.online.add("new")
        return SimpleNamespace(runner_id="new", error=None, error_code=None)

    recovery.launch.side_effect = host_launch
    monkeypatch.setattr(inputs, "_deliver", echo_delivery(recovery.store, delivered))
    return SimpleNamespace(service=restarted, inputs=inputs, delivered=delivered)


def echo_delivery(store: SqlAlchemyConversationStore, delivered: list[str]) -> Any:
    """Deliver a saved input by echoing it as the transcript item the runner would write."""

    async def deliver(_app: Any, session_id: str, item: Any, **_: Any) -> None:
        delivered.append(item.id)
        store.append(
            session_id,
            [
                NewConversationItem(
                    type="message",
                    response_id="turn-2",
                    stable_id=uuid4().hex,
                    replaces_pending_id=item.id,
                    data=MessageData(
                        role="user", content=[{"type": "input_text", "text": QUEUED_TEXT}]
                    ),
                )
            ],
        )

    return deliver


async def assert_queued_input_restarted_once_and_drained(recovery: Any, restarted: Any) -> None:
    session_id = recovery.conv.id
    try:
        # The first pass launches without waiting; the host's next pass drains once it is online.
        await restarted.service.recover(recovery.connection, [])
        recovery.launch.assert_awaited_once()
        assert restarted.delivered == []
        await restarted.service.recover(recovery.connection, [])
        await poll_until_async(lambda: not recovery.store.list_pending_inputs(session_id))
        assert len(restarted.delivered) == 1
        recovery.initializer.initialize.assert_not_awaited()
        await restarted.service.recover(recovery.connection, [])
        recovery.launch.assert_awaited_once()
        assert len(restarted.delivered) == 1
        recovery.initializer.initialize.assert_not_awaited()
    finally:
        await restarted.inputs.shutdown()


@pytest.mark.asyncio
async def test_queued_input_restarts_runner_once_after_host_returns(
    recovery: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The owner's message is queued mid-turn; the host drops and the server restarts.
    queued_input(recovery.store, recovery.conv.id)
    restarted = restart_server(recovery, monkeypatch)
    await assert_queued_input_restarted_once_and_drained(recovery, restarted)


@pytest.mark.asyncio
async def test_message_sent_after_stop_restarts_runner_once(
    recovery: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The Stop route fences the session and cancels its queue; a later message is new work.
    recovery.service.stop_recovery(recovery.conv)
    await ManagedStartupInputs(recovery.store, recovery.service.hosts).cancel(recovery.conv.id)
    queued_input(recovery.store, recovery.conv.id)
    restarted = restart_server(recovery, monkeypatch)
    await assert_queued_input_restarted_once_and_drained(recovery, restarted)


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", ["stop", "close"])
async def test_session_ended_before_outage_is_not_restarted(
    recovery: Any, monkeypatch: pytest.MonkeyPatch, ended: str
) -> None:
    session_id = recovery.conv.id
    queued_input(recovery.store, session_id)
    if ended == "stop":
        recovery.service.stop_recovery(recovery.conv)
        await ManagedStartupInputs(recovery.store, recovery.service.hosts).cancel(session_id)
        assert recovery.store.list_pending_inputs(session_id) == []
    else:
        recovery.store.set_labels(session_id, {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE})
    restarted = restart_server(recovery, monkeypatch)
    await restarted.service.recover(recovery.connection, [])
    recovery.launch.assert_not_awaited()
    assert restarted.delivered == []
    recovery.initializer.initialize.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("opted_in", [True, False])
async def test_queued_input_restart_requires_host_opt_in(
    recovery: Any, monkeypatch: pytest.MonkeyPatch, opted_in: bool
) -> None:
    queued_input(recovery.store, recovery.conv.id)
    recovery.connection.hello.recover_interrupted_sessions = opted_in
    restarted = restart_server(recovery, monkeypatch)
    if not opted_in:
        await restarted.service.recover(recovery.connection, [])
        recovery.launch.assert_not_awaited()
        assert restarted.delivered == []
        assert recovery.store.list_pending_inputs(recovery.conv.id)
        recovery.initializer.initialize.assert_not_awaited()
        return
    await assert_queued_input_restarted_once_and_drained(recovery, restarted)


@pytest.mark.asyncio
async def test_runner_that_never_comes_online_is_reported_once_after_its_window(
    recovery: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    queued_input(recovery.store, recovery.conv.id)
    restarted = restart_server(recovery, monkeypatch)

    async def launch_without_runner(conv: Any, store: Any, *_: Any, **__: Any) -> Any:
        store.replace_runner_id(conv.id, "new")
        return SimpleNamespace(runner_id="new", error=None, error_code=None)

    recovery.launch.side_effect = launch_without_runner
    try:
        await restarted.service.recover(recovery.connection, [])
        recovery.clock[0] += RECOVERY_ATTEMPT_S
        await restarted.service.recover(recovery.connection, [])
        assert recovery.publish_status.call_count == 0
        recovery.clock[0] += 1
        await restarted.service.recover(recovery.connection, [])
        await restarted.service.recover(recovery.connection, [])
        recovery.launch.assert_awaited_once()
        assert recovery.publish_status.call_count == 1
        assert recovery.publish_status.call_args.args[1] == "failed"
        assert restarted.delivered == []
    finally:
        await restarted.inputs.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["raises", "error_code"])
async def test_failed_queued_restart_is_reported_once_and_not_retried(
    recovery: Any, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    queued_input(recovery.store, recovery.conv.id)
    restarted = restart_server(recovery, monkeypatch)
    if failure == "raises":
        recovery.launch.side_effect = RuntimeError("host refused the launch")
    else:
        recovery.launch.side_effect = None
        recovery.launch.return_value = SimpleNamespace(
            runner_id="new", error=None, error_code="host_refused"
        )
    try:
        await restarted.service.recover(recovery.connection, [])
        await restarted.service.recover(recovery.connection, [])
        recovery.launch.assert_awaited_once()
        assert recovery.publish_status.call_count == 1
        assert recovery.publish_status.call_args.args[1] == "failed"
        assert restarted.delivered == []
        recovery.initializer.initialize.assert_not_awaited()
    finally:
        await restarted.inputs.shutdown()


@pytest.mark.asyncio
async def test_failed_restart_report_is_retried_without_relaunching(
    recovery: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    queued_input(recovery.store, recovery.conv.id)
    restarted = restart_server(recovery, monkeypatch)
    recovery.launch.side_effect = RuntimeError("host refused the launch")
    append = recovery.store.append
    report_writes: list[str] = []

    def append_failing_once_for_report(
        session_id: str, items: Any, *args: Any, **kwargs: Any
    ) -> Any:
        if any(item.type == "error" for item in items) and not report_writes:
            report_writes.append(session_id)
            raise RuntimeError("store unavailable")
        return append(session_id, items, *args, **kwargs)

    recovery.store.append = append_failing_once_for_report
    try:
        await restarted.service.recover(recovery.connection, [])
        assert recovery.publish_status.call_count == 0
        await restarted.service.recover(recovery.connection, [])
        await restarted.service.recover(recovery.connection, [])
        recovery.launch.assert_awaited_once()
        assert len(report_writes) == 1
        assert recovery.publish_status.call_count == 1
        assert recovery.publish_status.call_args.args[1] == "failed"
    finally:
        await restarted.inputs.shutdown()


def _workspace_hosts(connections: dict[int, Any]) -> Mock:
    """A host registry with one connection per workspace, all under the same host id."""
    return Mock(
        get=lambda _host_id, workspace_id=None: connections[
            current_workspace_id() if workspace_id is None else workspace_id
        ]
    )


@pytest.mark.asyncio
async def test_same_host_id_in_two_workspaces_relaunches_each_queued_session_once(
    recovery: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two workspaces share one host id, and each queued session's launch is refused.
    store = recovery.store
    connections = {0: recovery.connection, 2: SimpleNamespace(**vars(recovery.connection))}
    recovery.service.hosts = _workspace_hosts(connections)
    with workspace_scope(2):
        other = store.create_conversation(
            agent_id=recovery.conv.agent_id,
            host_id=recovery.conv.host_id,
            workspace="/workspace",
            runner_id="old-2",
        )
        store.set_session_live_status(other.id, "running")
        record_turn(store, other.id, "old-2", "turn-2", finished=False)
        queued_input(store, other.id)
    queued_input(store, recovery.conv.id)
    restarted = restart_server(recovery, monkeypatch)
    recovery.launch.side_effect = RuntimeError("host refused the launch")
    try:
        for workspace_id in (0, 2, 0, 2):
            with workspace_scope(workspace_id):
                await restarted.service.recover(connections[workspace_id], [])
        launched = sorted(call.args[0].id for call in recovery.launch.await_args_list)
        assert launched == sorted([recovery.conv.id, other.id])
    finally:
        await restarted.inputs.shutdown()


@pytest.mark.asyncio
async def test_stop_during_launch_admission_cancels_the_queued_relaunch(
    recovery: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Admission pauses the relaunch; Stop clears the queue; the resumed launch must not start.
    session_id = recovery.conv.id
    queued_input(recovery.store, session_id)
    entered, release = asyncio.Event(), asyncio.Event()
    frames: list[str] = []

    async def pause_admission(*_args: Any) -> None:
        entered.set()
        await release.wait()

    def record_frame(_connection: Any, frame: str) -> None:
        # A sent launch would wait for a result; refusing the send keeps the failure prompt.
        frames.append(frame)
        raise ConnectionError("frame not delivered in this test")

    connection = recovery.connection
    connection.pending_launches = {}
    connection.pending_stops = {}
    registry = Mock(
        get=lambda *_args: connection,
        admit_launch=AsyncMock(side_effect=pause_admission),
        send_text=record_frame,
        mcp_disabled_servers_active_harnesses=lambda: None,
    )
    recovery.service.hosts = registry
    restarted = restart_server(recovery, monkeypatch)
    # The real launch path runs; only its admission and outbound frames are faked.
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._launch_runner_on_host", _launch_runner_on_host_impl
    )
    task = asyncio.create_task(restarted.service.recover(connection, []))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        recovery.service.stop_recovery(recovery.conv)
        await ManagedStartupInputs(recovery.store, registry).cancel(session_id)
        assert recovery.store.list_pending_inputs(session_id) == []
        release.set()
        await asyncio.wait_for(task, timeout=5)
        assert frames == []
        assert recovery.store.get_conversation(session_id).runner_id == "old"
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await restarted.inputs.shutdown()


@pytest.mark.asyncio
async def test_runner_connect_after_queued_relaunch_skips_history_resume(
    recovery: Any, monkeypatch: pytest.MonkeyPatch, db_uri: str, tmp_path: Path
) -> None:
    # The relaunched runner reconnects with its interrupted history still unfinished.
    # Runner-connect init must suppress history recovery so the queued input goes first.
    import omnigent.server.app as app_module
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.app import create_app
    from omnigent.server.routes import sessions as sessions_routes
    from omnigent.server.routes.runner_tunnel import (
        create_runner_tunnel_router as real_runner_tunnel_router,
    )
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.host_store import HostStore

    store = recovery.store
    session_id = recovery.conv.id
    store.append(
        session_id,
        [
            NewConversationItem(
                type="function_call",
                response_id="turn-1",
                data=FunctionCallData(
                    agent="recovery", name="Bash", arguments="{}", call_id="call-1"
                ),
            )
        ],
    )
    captured: dict[str, Any] = {}

    def capture_runner_tunnel(*args: Any, **kwargs: Any) -> Any:
        captured["on_runner_connect"] = kwargs.get("on_runner_connect")
        return real_runner_tunnel_router(*args, **kwargs)

    monkeypatch.setattr(app_module, "create_runner_tunnel_router", capture_runner_tunnel)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        host_store=HostStore(db_uri),
        host_session_recovery=True,
    )
    recoverer = app.state.host_session_recoverer
    registry = app.state.host_registry
    host = SimpleNamespace(
        host_id=recovery.conv.host_id,
        sandbox_provider=None,
        deleted_at=None,
        user_id="owner",
    )
    monkeypatch.setattr(recoverer.host_store, "get_host", lambda _host_id: host)
    registry.register(
        recovery.conv.host_id,
        Mock(),
        HostHelloFrame(
            version="0.1.0-test",
            frame_protocol_version=1,
            name="laptop",
            recover_interrupted_sessions=True,
        ),
        "owner",
        workspace_id=0,
    )
    connection = registry.get(recovery.conv.host_id)
    online: set[str] = set()
    recoverer.runners = Mock(runner_is_online=lambda runner_id: runner_id in online)
    recoverer.startup_inputs = ManagedStartupInputs(store, registry)
    recoverer.app = app
    delivered: list[str] = []
    monkeypatch.setattr(recoverer.startup_inputs, "_deliver", echo_delivery(store, delivered))

    async def host_launch(conv: Any, _store: Any, _hosts: Any, _connection: Any, **_: Any) -> Any:
        store.replace_runner_id(conv.id, "new")
        online.add("new")
        return SimpleNamespace(runner_id="new", error=None, error_code=None)

    recovery.launch.side_effect = host_launch
    queued_id = queued_input(store, session_id)
    try:
        await recoverer.recover(connection, [])
        recovery.launch.assert_awaited_once()

        # Runner-connect initialization for the relaunched runner, with the real callback.
        runner_connection = SimpleNamespace(generation=1)
        monkeypatch.setattr(
            app.state.tunnel_registry,
            "get",
            lambda runner_id: runner_connection if runner_id == "new" else None,
        )
        monkeypatch.setattr(sessions_routes, "_ensure_runner_relay", lambda *a, **k: None)
        monkeypatch.setattr(sessions_routes, "_ensure_runner_relay_ready", AsyncMock())
        monkeypatch.setattr(
            sessions_routes, "prefetch_session_routing_catalogs", lambda *a, **k: None
        )
        monkeypatch.setattr(sessions_routes, "_publish_runner_recovered_status", AsyncMock())
        monkeypatch.setattr(
            app.state.runner_session_initializer, "require_generation", lambda *a, **k: None
        )
        routed = RoutedRunner(runner_id="new", client=object())  # type: ignore[arg-type]
        monkeypatch.setattr(
            app.state.runner_router, "client_for_session_resources", lambda *a, **k: routed
        )
        initialize = AsyncMock(
            return_value=httpx.Response(
                201,
                json={"session_init_protocol_version": 2, "terminal_ready": True},
                request=httpx.Request("POST", "http://runner/v1/sessions"),
            )
        )
        monkeypatch.setattr(app.state.runner_session_initializer, "initialize", initialize)
        await captured["on_runner_connect"]("new", runner_connection)
        initialize.assert_awaited_once()
        assert initialize.await_args.kwargs["suppress_recovery_turn"] is True

        # The next host pass starts the saved-input drain once the runner is online.
        await recoverer.recover(connection, [])
        await poll_until_async(lambda: delivered)
        assert delivered == [queued_id]
        assert initialize.await_count == 1
    finally:
        await recoverer.startup_inputs.shutdown()
        await recoverer.shutdown()
