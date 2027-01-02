"""Exact-session stop evidence and conservative refusal cases."""

import asyncio

import pytest

from omnigent.host.frames import (
    CAP_SESSION_STOP_STATUS,
    HostHelloFrame,
    HostSessionStopStatusFrame,
    HostSessionStopStatusResultFrame,
    decode_host_frame,
)
from omnigent.server.host_registry import HostRegistry
from omnigent.server.session_stop_status import (
    SessionStopVerificationError,
    verify_session_stopped,
)
from omnigent.stores.host_store import HostStore
from tests.budgets import budget
from tests.server.helpers import FakeRunnerWebSocket

_HOST_ID = "1234567890abcdef1234567890abcdef"


@pytest.fixture
def stop_status_host(db_uri):
    store = HostStore(db_uri)
    store.upsert_on_connect(_HOST_ID, "test-host", "owner")
    registry = HostRegistry()
    hello = HostHelloFrame(
        version="0.1.0",
        frame_protocol_version=1,
        name="test-host",
        capabilities=[CAP_SESSION_STOP_STATUS],
    )
    connection = registry.register(_HOST_ID, FakeRunnerWebSocket(), hello, owner=None)
    try:
        yield store, registry, connection
    finally:
        registry.deregister(_HOST_ID)


# Guard every host answer and identity mismatch independently of connection lifecycle.
@pytest.mark.parametrize(
    "case,code",
    [
        ("stopped", None),
        ("running", "running"),
        ("unknown", "unknown"),
        ("teardown_in_progress", "teardown_in_progress"),
        ("wrong_session", "session_generation_mismatch"),
        ("wrong_generation", "session_generation_mismatch"),
        ("timeout", "timeout"),
    ],
)
async def test_verify_session_stopped_response(stop_status_host, case, code) -> None:
    store, registry, connection = stop_status_host
    task = asyncio.create_task(
        verify_session_stopped(
            registry,
            store,
            "session",
            "generation",
            _HOST_ID,
            timeout_s=0.05 if case == "timeout" else budget(2.0),
        )
    )
    try:
        outbound = await asyncio.wait_for(connection.outbound_queue.get(), budget(2.0))
        assert outbound is not None
        frame = decode_host_frame(outbound.data)
        assert isinstance(frame, HostSessionStopStatusFrame)
        if case != "timeout":
            connection.pending_session_stop_status[frame.request_id].set_result(
                HostSessionStopStatusResultFrame(
                    request_id=frame.request_id,
                    session_id="other" if case == "wrong_session" else frame.session_id,
                    runner_id="other" if case == "wrong_generation" else frame.runner_id,
                    status="stopped" if case.startswith("wrong_") else case,
                )
            )
        if code is not None:
            with pytest.raises(SessionStopVerificationError) as refused:
                await asyncio.wait_for(task, budget(3.0))
            assert refused.value.code == code
        else:
            assert await asyncio.wait_for(task, budget(3.0)) is None
        assert not connection.pending_session_stop_status
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# Guard refusals that must send no status request, including an owner-scoped host lookup.
@pytest.mark.parametrize(
    "case,code",
    [
        ("old", "host_upgrade_required"),
        ("offline", "host_not_connected"),
        ("no_registry", "host_not_connected"),
        ("empty", "empty_bindings"),
        ("no_runner", "missing_runner_binding"),
        ("no_host", "missing_host_binding"),
        ("deleted", "host_deleted"),
        ("other_owner", "host_deleted"),
    ],
)
async def test_verify_session_stopped_prerequisites(stop_status_host, case, code) -> None:
    store, registry, connection = stop_status_host
    if case == "old":
        connection.hello.capabilities.clear()
    if case == "offline":
        registry.deregister(_HOST_ID)
    if case == "deleted":
        store.delete_host(_HOST_ID)
    with pytest.raises(SessionStopVerificationError) as refused:
        await verify_session_stopped(
            None if case == "no_registry" else registry,
            store,
            "session",
            None if case in {"empty", "no_runner"} else "generation",
            None if case in {"empty", "no_host"} else _HOST_ID,
            user_id="other" if case == "other_owner" else "owner",
        )
    assert refused.value.code == code
    assert not connection.pending_session_stop_status
    if case != "offline":
        assert connection.outbound_queue.empty()


# Guard disconnect, replacement and cancellation while an exact-generation query is pending.
@pytest.mark.parametrize("case", ["disconnect", "replace", "replace_after_reply", "cancel"])
async def test_verify_session_stopped_lifecycle(stop_status_host, case) -> None:
    store, registry, connection = stop_status_host
    task = asyncio.create_task(
        verify_session_stopped(
            registry,
            store,
            "session",
            "generation",
            _HOST_ID,
        )
    )
    try:
        outbound = await asyncio.wait_for(connection.outbound_queue.get(), budget(2.0))
        assert outbound is not None
        frame = decode_host_frame(outbound.data)
        assert isinstance(frame, HostSessionStopStatusFrame)
        if case == "disconnect":
            registry.deregister(_HOST_ID)
        elif case == "cancel":
            task.cancel()
        else:
            if case == "replace_after_reply":
                connection.pending_session_stop_status[frame.request_id].set_result(
                    HostSessionStopStatusResultFrame(
                        request_id=frame.request_id,
                        session_id=frame.session_id,
                        runner_id=frame.runner_id,
                        status="stopped",
                    )
                )
            registry.register(_HOST_ID, FakeRunnerWebSocket(), connection.hello, owner=None)
        if case == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(SessionStopVerificationError) as refused:
                await asyncio.wait_for(task, budget(3.0))
            assert refused.value.code == "host_not_connected"
        assert not connection.pending_session_stop_status
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
