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
        ("old", "host_upgrade_required"),
        ("offline", "host_not_connected"),
        ("no_registry", "host_not_connected"),
        ("disconnect", "host_not_connected"),
        ("replace", "host_not_connected"),
        ("replace_after_reply", "host_not_connected"),
        ("empty", "empty_bindings"),
        ("no_runner", "missing_runner_binding"),
        ("no_host", "missing_host_binding"),
        ("deleted", "host_deleted"),
        ("cancel", "cancelled"),
    ],
)
async def test_verify_session_stopped(db_uri, case, code) -> None:
    store = HostStore(db_uri)
    store.upsert_on_connect(_HOST_ID, "test-host", "owner")
    registry = HostRegistry()
    hello = HostHelloFrame(
        version="0.1.0",
        frame_protocol_version=1,
        name="test-host",
        capabilities=[] if case == "old" else [CAP_SESSION_STOP_STATUS],
    )
    connection = registry.register(_HOST_ID, FakeRunnerWebSocket(), hello, owner=None)
    if case == "offline":
        registry.deregister(_HOST_ID)
    if case == "deleted":
        store.delete_host(_HOST_ID)
    task = asyncio.create_task(
        verify_session_stopped(
            None if case == "no_registry" else registry,
            store,
            "session",
            None if case in {"empty", "no_runner"} else "generation",
            None if case in {"empty", "no_host"} else _HOST_ID,
            timeout_s=0.05 if case == "timeout" else budget(2.0),
        )
    )
    try:
        if case not in {
            "old",
            "offline",
            "no_registry",
            "empty",
            "no_runner",
            "no_host",
            "deleted",
        }:
            outbound = await asyncio.wait_for(connection.outbound_queue.get(), budget(2.0))
            assert outbound is not None
            frame = decode_host_frame(outbound.data)
            assert isinstance(frame, HostSessionStopStatusFrame)
            if case == "disconnect":
                registry.deregister(_HOST_ID)
            elif case == "replace":
                registry.register(_HOST_ID, FakeRunnerWebSocket(), hello, owner=None)
            elif case == "cancel":
                task.cancel()
            elif case != "timeout":
                connection.pending_session_stop_status[frame.request_id].set_result(
                    HostSessionStopStatusResultFrame(
                        request_id=frame.request_id,
                        session_id="other" if case == "wrong_session" else frame.session_id,
                        runner_id="other" if case == "wrong_generation" else frame.runner_id,
                        status=(
                            "stopped"
                            if case.startswith("wrong_") or case == "replace_after_reply"
                            else case
                        ),
                    )
                )
                if case == "replace_after_reply":
                    registry.register(_HOST_ID, FakeRunnerWebSocket(), hello, owner=None)
        if code == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await task
        elif code is not None:
            with pytest.raises(SessionStopVerificationError) as refused:
                await asyncio.wait_for(task, budget(3.0))
            assert refused.value.code == code
        else:
            assert await asyncio.wait_for(task, budget(3.0)) is None
        assert not connection.pending_session_stop_status
        if case in {"old", "no_registry", "empty", "no_runner", "no_host", "deleted"}:
            assert connection.outbound_queue.empty()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        registry.deregister(_HOST_ID)
