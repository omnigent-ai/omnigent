"""A client request must not wake a managed host on a replica its tunnel will not dial.

Each case drives a real HTTP route through the two-replica stack against a dormant,
resumable managed host. The wake's collaborators are faked and append to one ordered
list, so a test can assert both that a wake was kicked and where it ended.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest

from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from omnigent.host.frames import HostHelloFrame
from omnigent.server import managed_hosts
from omnigent.server.managed_hosts import REQUESTED_HOST_ID_LABEL_KEY
from omnigent.server.routes import _host_launch
from omnigent.server.routes import sessions as sessions_module
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes._sessions.common import (
    _CLAUDE_NATIVE_WRAPPER_LABEL_KEY,
    _CLAUDE_NATIVE_WRAPPER_LABEL_VALUE,
    _COMPACT_TYPE,
)
from omnigent.stores.host_store import HostStore
from tests._helpers.polling import poll_until
from tests.server.helpers import build_agent_bundle
from tests.server.integration.test_sessions_subagent_context import (
    two_replica_stack as two_replica_stack,
)

HOST_ID = "9e4b1c7a2d3f4e5a8b6c0d1e2f3a4b5c"
FOREIGN_KEY = "0a1b2c3d4e5f60718293a4b5c6d7e8f9"
OWNER = "alice"
MESSAGE = {
    "type": "message",
    "data": {"role": "user", "content": [{"type": "input_text", "text": "wake up"}]},
}
TERMINAL = {"terminal": "zsh", "session_key": "shell-1"}
TERMINALS = {"zsh": {"command": "zsh", "os_env": {"type": "caller_process", "cwd": "."}}}


async def _create_session(client: Any) -> str:
    """Create a session on an agent that declares a terminal, so terminal routes accept it."""
    bundle = build_agent_bundle(name="wake-agent", terminals=TERMINALS)
    response = await client.post(
        "/v1/sessions",
        data={"metadata": "{}"},
        files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
        headers={"X-Forwarded-Email": OWNER},
    )
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


def _headers(slice_key: str | None) -> dict[str, str]:
    headers = {"X-Forwarded-Email": OWNER}
    if slice_key is not None:
        headers[OMNIGENT_SLICE_KEY_HEADER] = slice_key
    return headers


def _route(entry_point: str, session_id: str) -> tuple[str, str, dict[str, Any] | None]:
    """The method, path, and body that reach the wake through *entry_point*."""
    if entry_point == "message":
        return "POST", f"/v1/sessions/{session_id}/events", MESSAGE
    if entry_point == "compact":
        return "POST", f"/v1/sessions/{session_id}/events", {"type": _COMPACT_TYPE}
    if entry_point == "retry":
        return "POST", f"/v1/sessions/{session_id}/events", {"type": "retry_session", "data": {}}
    return "POST", f"/v1/sessions/{session_id}/resources/terminals", TERMINAL


@pytest.fixture
def managed_wake(
    monkeypatch: pytest.MonkeyPatch,
    db_uri: str,
    two_replica_stack: Any,
) -> Callable[..., Any]:
    """Build a dormant managed host and session; return an arranging helper.

    The woken host dials ``dial_replica`` (the owner for a keyed host, the
    default route for an unkeyed one) and records ``resume`` then ``launch``
    then ``ready`` in ``events``.
    """
    stack = two_replica_stack
    events: list[str] = []
    dial: dict[str, Any] = {"replica": stack.tunnel_replica}

    async def fake_resume(host_id: str, *_args: object, **kwargs: object) -> None:
        events.append("resume")
        events.append(f"slice_key_enabled={kwargs.get('slice_key_enabled')}")
        dial["replica"].state.host_registry.register(
            host_id,
            AsyncMock(),
            HostHelloFrame(version="test", frame_protocol_version=1, name="wake", runners=[]),
            owner=None,
            registered_with_managed_token=True,
        )

    async def fake_launch(*_args: object, **_kwargs: object) -> object:
        events.append("launch")
        return sessions_module._HostLaunchAttempt(runner_id="runner_woken")

    async def fake_wait(*_args: object, **_kwargs: object) -> object:
        return object()

    def fake_publish(_session_id: str, stage: str, *_args: object, **_kwargs: object) -> None:
        events.append(stage)

    monkeypatch.setattr(managed_hosts, "resume_managed_host", fake_resume)
    monkeypatch.setattr(orchestration, "host_resume_supported", lambda _host, _config: True)
    monkeypatch.setattr(orchestration, "host_sandbox_is_running", lambda _host, _config: None)
    monkeypatch.setattr(sessions_module, "_launch_runner_on_host", fake_launch)
    monkeypatch.setattr(sessions_module, "_publish_sandbox_status", fake_publish)
    for replica in (stack.tunnel_replica, stack.keyless_replica):
        monkeypatch.setattr(replica.state.tunnel_registry, "wait_for_runner", fake_wait)
    monkeypatch.setattr(_host_launch, "_host_sharded", True)

    async def arrange(
        *,
        keyed: bool,
        wrapper: bool = False,
        dial_replica: str = "tunnel",
        sharded: bool = True,
        local_tunnel_on_keyless: bool = False,
    ) -> str:
        monkeypatch.setattr(_host_launch, "_host_sharded", sharded)
        dial["replica"] = (
            stack.tunnel_replica if dial_replica == "tunnel" else stack.keyless_replica
        )
        events.clear()
        HostStore(db_uri).register_managed_host(
            host_id=HOST_ID,
            name="managed-wake-host",
            user_id=OWNER,
            token="tok-managed-wake",
            provider="modal",
            sandbox_id="sb-managed-wake",
            token_expires_at=2**31 - 1,
        )
        session_id = await _create_session(stack.keyless_client)
        stack.conv_store.set_host_id(session_id, HOST_ID, workspace="/worker")
        labels: dict[str, str] = {}
        if keyed:
            labels[REQUESTED_HOST_ID_LABEL_KEY] = HOST_ID
        if wrapper:
            labels[_CLAUDE_NATIVE_WRAPPER_LABEL_KEY] = _CLAUDE_NATIVE_WRAPPER_LABEL_VALUE
        stack.conv_store.set_labels(session_id, labels)
        if local_tunnel_on_keyless:
            # A fresh frame keeps the tunnel from reading as stale and being torn down.
            connection = stack.keyless_replica.state.host_registry.register(
                HOST_ID,
                AsyncMock(),
                HostHelloFrame(version="test", frame_protocol_version=1, name="local", runners=[]),
                owner=None,
                registered_with_managed_token=True,
            )
            connection.last_frame_at = time.time()
        return session_id

    return arrange, events  # type: ignore[return-value]


def _wrong_replica(response: Any) -> bool:
    return response.status_code == 400 and response.json()["error"]["code"] == "wrong_replica"


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
@pytest.mark.parametrize("entry_point", ["message", "compact", "terminal", "retry"])
async def test_keyed_host_mismatched_key_is_rerouted_before_any_wake(
    two_replica_stack: Any, managed_wake: Any, entry_point: str
) -> None:
    arrange, events = managed_wake
    session_id = await arrange(keyed=True, wrapper=entry_point == "compact")
    method, path, body = _route(entry_point, session_id)

    response = await two_replica_stack.keyless_client.request(
        method, path, headers=_headers(FOREIGN_KEY), json=body
    )

    assert _wrong_replica(response), response.text
    # Keyed: the body names the host's key so the client resends with it.
    assert response.json()["error"]["slice_key"] == HOST_ID
    assert events == []


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
@pytest.mark.parametrize("entry_point", ["message", "terminal", "retry"])
async def test_unkeyed_host_keyed_request_gets_plain_wrong_replica(
    two_replica_stack: Any, managed_wake: Any, entry_point: str
) -> None:
    arrange, events = managed_wake
    session_id = await arrange(keyed=False)
    method, path, body = _route(entry_point, session_id)

    response = await two_replica_stack.keyless_client.request(
        method, path, headers=_headers(FOREIGN_KEY), json=body
    )

    assert _wrong_replica(response), response.text
    # Unkeyed: there is no key to name, so the body must not point at the host.
    assert "slice_key" not in response.json()["error"]
    assert events == []


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
@pytest.mark.parametrize("entry_point", ["message", "compact", "terminal"])
async def test_matching_key_wakes_and_launches_runner_before_ready(
    two_replica_stack: Any, managed_wake: Any, entry_point: str
) -> None:
    arrange, events = managed_wake
    session_id = await arrange(keyed=True, wrapper=entry_point == "compact")
    method, path, body = _route(entry_point, session_id)

    response = await two_replica_stack.tunnel_client.request(
        method, path, headers=_headers(HOST_ID), json=body
    )

    assert not _wrong_replica(response), response.text
    assert "resume" in events and "launch" in events and "ready" in events, events
    assert events.index("resume") < events.index("launch") < events.index("ready"), events
    assert "slice_key_enabled=True" in events, events


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
@pytest.mark.parametrize("entry_point", ["message", "compact", "terminal", "retry"])
async def test_joined_session_routed_by_its_host_wakes_the_host_keyed(
    two_replica_stack: Any, managed_wake: Any, entry_point: str
) -> None:
    """A session that joined the host carries no label; the request's key still keys the wake."""
    arrange, events = managed_wake
    session_id = await arrange(keyed=False, wrapper=entry_point == "compact")
    method, path, body = _route(entry_point, session_id)

    response = await two_replica_stack.tunnel_client.request(
        method, path, headers=_headers(HOST_ID), json=body
    )

    assert not _wrong_replica(response), response.text
    assert events.index("resume") < events.index("launch") < events.index("ready"), events
    assert "slice_key_enabled=True" in events, events


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
async def test_unkeyed_host_wakes_from_the_default_route(
    two_replica_stack: Any, managed_wake: Any
) -> None:
    arrange, events = managed_wake
    session_id = await arrange(keyed=False, dial_replica="keyless")

    response = await two_replica_stack.keyless_client.post(
        f"/v1/sessions/{session_id}/events", headers=_headers(None), json=MESSAGE
    )

    assert not _wrong_replica(response), response.text
    assert events.index("resume") < events.index("launch") < events.index("ready"), events
    assert "slice_key_enabled=False" in events, events


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
@pytest.mark.parametrize("labelled", [True, False], ids=["create", "joined"])
@pytest.mark.parametrize("sharded", [True, False], ids=["sharded", "unsharded"])
async def test_keyless_request_never_restarts_a_host_live_elsewhere(
    two_replica_stack: Any, managed_wake: Any, db_uri: str, labelled: bool, sharded: bool
) -> None:
    """A keyless request is re-addressed by the host's id while the host is live elsewhere."""
    arrange, events = managed_wake
    session_id = await arrange(keyed=labelled, sharded=sharded)
    HostStore(db_uri).upsert_on_connect(HOST_ID, "managed-wake-host", OWNER)

    response = await two_replica_stack.keyless_client.post(
        f"/v1/sessions/{session_id}/events", headers=_headers(None), json=MESSAGE
    )

    assert _wrong_replica(response), response.text
    assert response.json()["error"]["slice_key"] == HOST_ID
    assert "resume" not in events, events


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
@pytest.mark.parametrize("labelled", [True, False], ids=["create", "joined"])
async def test_unsharded_foreign_key_request_never_restarts_a_host_live_elsewhere(
    two_replica_stack: Any, managed_wake: Any, db_uri: str, labelled: bool
) -> None:
    """Without host sharding, a request keyed for another host still re-addresses, not restarts."""
    arrange, events = managed_wake
    session_id = await arrange(keyed=labelled, sharded=False)
    HostStore(db_uri).upsert_on_connect(HOST_ID, "managed-wake-host", OWNER)

    response = await two_replica_stack.keyless_client.post(
        f"/v1/sessions/{session_id}/events", headers=_headers(FOREIGN_KEY), json=MESSAGE
    )

    assert "resume" not in events, events
    assert _wrong_replica(response), response.text
    # A labelled host dials by its id; an unlabelled one dials the default route.
    assert response.json()["error"].get("slice_key") == (HOST_ID if labelled else None)


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
@pytest.mark.parametrize("labelled", [True, False], ids=["create", "joined"])
async def test_host_keyed_request_to_a_host_live_on_the_default_route_is_sent_back_keyless(
    two_replica_stack: Any, managed_wake: Any, db_uri: str, labelled: bool
) -> None:
    """A host-keyed request is refused at once, well inside a client's request timeout."""
    arrange, events = managed_wake
    session_id = await arrange(keyed=labelled, local_tunnel_on_keyless=True)
    HostStore(db_uri).upsert_on_connect(HOST_ID, "managed-wake-host", OWNER)

    started = time.monotonic()
    response = await two_replica_stack.tunnel_client.post(
        f"/v1/sessions/{session_id}/events", headers=_headers(HOST_ID), json=MESSAGE
    )

    assert time.monotonic() - started < 5
    assert _wrong_replica(response), response.text
    assert "slice_key" not in response.json()["error"]
    assert "resume" not in events, events


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
@pytest.mark.parametrize("labelled", [True, False], ids=["create", "joined"])
async def test_host_keyed_request_wakes_a_paused_host_whose_row_still_reads_live(
    two_replica_stack: Any,
    managed_wake: Any,
    db_uri: str,
    labelled: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replica died with the host's tunnel: no replica holds it, but the row is still fresh."""
    arrange, events = managed_wake
    session_id = await arrange(keyed=labelled)
    HostStore(db_uri).upsert_on_connect(HOST_ID, "managed-wake-host", OWNER)
    monkeypatch.setattr(orchestration, "host_sandbox_is_running", lambda _host, _config: False)

    response = await two_replica_stack.tunnel_client.post(
        f"/v1/sessions/{session_id}/events", headers=_headers(HOST_ID), json=MESSAGE
    )

    assert not _wrong_replica(response), response.text
    assert events.index("resume") < events.index("launch") < events.index("ready"), events
    assert "slice_key_enabled=True" in events, events


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
@pytest.mark.parametrize("sharded", [True, False], ids=["sharded", "unsharded"])
async def test_waking_a_paused_host_whose_row_still_reads_live_asks_the_provider_once(
    two_replica_stack: Any,
    managed_wake: Any,
    db_uri: str,
    sharded: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard's stopped answer also decides the wake, so a message asks the provider once."""
    arrange, events = managed_wake
    session_id = await arrange(keyed=True, sharded=sharded)
    HostStore(db_uri).upsert_on_connect(HOST_ID, "managed-wake-host", OWNER)
    asked: list[object] = []

    def stopped(host: object, _config: object) -> bool:
        asked.append(host)
        return False

    monkeypatch.setattr(orchestration, "host_sandbox_is_running", stopped)

    response = await two_replica_stack.tunnel_client.post(
        f"/v1/sessions/{session_id}/events",
        headers=_headers(HOST_ID if sharded else None),
        json=MESSAGE,
    )

    assert not _wrong_replica(response), response.text
    assert events.index("resume") < events.index("launch") < events.index("ready"), events
    assert len(asked) == 1, asked


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
@pytest.mark.parametrize("last_answer", ["during-wake", "after-wake"])
async def test_concurrent_requests_waiting_on_the_provider_share_one_wake(
    two_replica_stack: Any,
    managed_wake: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    last_answer: str,
) -> None:
    """Two requests that both wait on a slow provider status start one wake and both settle.

    The provider's second answer arrives while the first request's wake runs, or only
    once that wake has finished.
    """
    from starlette.requests import Request

    arrange, events = managed_wake
    session_id = await arrange(keyed=True)
    HostStore(db_uri).upsert_on_connect(HOST_ID, "managed-wake-host", OWNER)
    conv = two_replica_stack.conv_store.get_conversation(session_id)
    assert conv is not None
    both_asked = threading.Barrier(2)

    def slow_stopped(_host: object, _config: object) -> bool:
        if last_answer == "during-wake":
            time.sleep(0.3)
        elif both_asked.wait(timeout=10) == 1:
            # Hold this answer back until the other request's wake has finished.
            poll_until(lambda: "ready" in events, timeout_s=10, interval_s=0.01)
        return False

    monkeypatch.setattr(orchestration, "host_sandbox_is_running", slow_stopped)

    def host_keyed_request() -> Request:
        header = (OMNIGENT_SLICE_KEY_HEADER.lower().encode(), HOST_ID.encode())
        return Request({"type": "http", "method": "POST", "path": "/", "headers": [header]})

    settled = await asyncio.gather(
        *(
            orchestration._maybe_relaunch_managed_sandbox(
                session_id=session_id,
                conv=conv,
                app_state=two_replica_stack.tunnel_replica.state,
                conversation_store=two_replica_stack.conv_store,
                request=host_keyed_request(),
            )
            for _ in range(2)
        )
    )

    assert settled == [True, True], (settled, events)
    assert events.count("resume") == 1, events


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
async def test_host_keyed_retry_after_a_failed_wake_of_a_stale_local_tunnel_wakes_again(
    two_replica_stack: Any, managed_wake: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a failed wake, the provider's paused sandbox outranks the row's fresh heartbeat."""
    from fastapi import HTTPException

    arrange, events = managed_wake
    session_id = await arrange(keyed=True)
    monkeypatch.setattr(orchestration, "host_sandbox_is_running", lambda _host, _config: False)
    HostStore(db_uri).upsert_on_connect(HOST_ID, "managed-wake-host", OWNER)
    connection = two_replica_stack.tunnel_replica.state.host_registry.register(
        HOST_ID,
        AsyncMock(),
        HostHelloFrame(version="test", frame_protocol_version=1, name="stale", runners=[]),
        owner=None,
        registered_with_managed_token=True,
    )
    connection.last_frame_at = 0.0

    async def failing_resume(*_args: object, **_kwargs: object) -> None:
        events.append("failed-resume")
        raise HTTPException(status_code=502, detail="resume failed")

    real_resume = managed_hosts.resume_managed_host
    monkeypatch.setattr(managed_hosts, "resume_managed_host", failing_resume)
    failed = await two_replica_stack.tunnel_client.post(
        f"/v1/sessions/{session_id}/events", headers=_headers(HOST_ID), json=MESSAGE
    )
    assert not _wrong_replica(failed), failed.text
    assert "failed-resume" in events, events

    monkeypatch.setattr(managed_hosts, "resume_managed_host", real_resume)
    retried = await two_replica_stack.tunnel_client.post(
        f"/v1/sessions/{session_id}/events", headers=_headers(HOST_ID), json=MESSAGE
    )

    assert not _wrong_replica(retried), retried.text
    assert events.index("resume") < events.index("launch") < events.index("ready"), events


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
@pytest.mark.parametrize("slice_key", [None, FOREIGN_KEY], ids=["keyless", "foreign-key"])
async def test_mismatched_key_is_rerouted_without_asking_the_provider(
    two_replica_stack: Any,
    managed_wake: Any,
    db_uri: str,
    slice_key: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal the key already decides never waits on, or fails with, the provider."""
    arrange, events = managed_wake
    session_id = await arrange(keyed=True)
    HostStore(db_uri).upsert_on_connect(HOST_ID, "managed-wake-host", OWNER)

    asked: list[object] = []

    def provider_down(host: object, _config: object) -> bool:
        asked.append(host)
        raise RuntimeError("provider status API down")

    monkeypatch.setattr(orchestration, "host_sandbox_is_running", provider_down)

    response = await two_replica_stack.keyless_client.post(
        f"/v1/sessions/{session_id}/events", headers=_headers(slice_key), json=MESSAGE
    )

    assert _wrong_replica(response), response.text
    assert response.json()["error"]["slice_key"] == HOST_ID
    assert "resume" not in events, events
    assert asked == []


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
async def test_host_keyed_request_to_a_live_host_is_refused_when_the_provider_errors(
    two_replica_stack: Any, managed_wake: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable provider status leaves the live row in charge: refuse, don't restart."""
    arrange, events = managed_wake
    session_id = await arrange(keyed=True)
    HostStore(db_uri).upsert_on_connect(HOST_ID, "managed-wake-host", OWNER)

    def provider_down(_host: object, _config: object) -> bool:
        raise RuntimeError("provider status API down")

    monkeypatch.setattr(orchestration, "host_sandbox_is_running", provider_down)

    response = await two_replica_stack.tunnel_client.post(
        f"/v1/sessions/{session_id}/events", headers=_headers(HOST_ID), json=MESSAGE
    )

    assert _wrong_replica(response), response.text
    assert "slice_key" not in response.json()["error"]
    assert "resume" not in events, events


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
async def test_single_replica_is_unaffected_by_a_foreign_key(
    two_replica_stack: Any, managed_wake: Any
) -> None:
    arrange, events = managed_wake
    session_id = await arrange(keyed=True, dial_replica="keyless", sharded=False)

    response = await two_replica_stack.keyless_client.post(
        f"/v1/sessions/{session_id}/events", headers=_headers(FOREIGN_KEY), json=MESSAGE
    )

    assert not _wrong_replica(response), response.text
    assert events.index("resume") < events.index("launch") < events.index("ready"), events
    assert "slice_key_enabled=True" in events, events


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
async def test_live_local_tunnel_bypasses_the_guard(
    two_replica_stack: Any, managed_wake: Any
) -> None:
    arrange, events = managed_wake
    # An unkeyed host dials the default route, so its live tunnel can sit on this replica.
    session_id = await arrange(keyed=False, dial_replica="keyless", local_tunnel_on_keyless=True)

    response = await two_replica_stack.keyless_client.post(
        f"/v1/sessions/{session_id}/events", headers=_headers(FOREIGN_KEY), json=MESSAGE
    )

    assert not _wrong_replica(response), response.text
    # The local tunnel passes the guard, so the wake continues here as it did before.
    assert events.index("resume") < events.index("launch") < events.index("ready"), events


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
async def test_non_resumable_relaunch_is_rerouted_before_the_kick(
    two_replica_stack: Any, managed_wake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-resumable host reaches the guard inside the relaunch helper."""
    from omnigent.server.routes import sessions as sessions_module

    arrange, events = managed_wake
    # Non-resumable hosts skip the stale-wake check, so only the relaunch guard runs.
    monkeypatch.setattr(orchestration, "host_resume_supported", lambda _host, _config: False)

    def record_relaunch(**_kwargs: object) -> None:
        events.append("relaunch")

    monkeypatch.setattr(orchestration, "_kick_managed_relaunch", record_relaunch)
    monkeypatch.setattr(sessions_module, "_kick_managed_relaunch", record_relaunch)
    session_id = await arrange(keyed=True)

    response = await two_replica_stack.keyless_client.post(
        f"/v1/sessions/{session_id}/events", headers=_headers(FOREIGN_KEY), json=MESSAGE
    )

    assert _wrong_replica(response), response.text
    assert response.json()["error"]["slice_key"] == HOST_ID
    assert events == [], events


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
async def test_server_internal_wake_is_not_guarded(
    two_replica_stack: Any, managed_wake: Any
) -> None:
    arrange, events = managed_wake
    session_id = await arrange(keyed=True, dial_replica="keyless")
    conv = two_replica_stack.conv_store.get_conversation(session_id)
    assert conv is not None

    await orchestration.ensure_runner_connected(
        session_id=session_id,
        conv=conv,
        app_state=two_replica_stack.keyless_replica.state,
        conversation_store=two_replica_stack.conv_store,
        runner_router=None,
    )

    # No request means no routing key to check, so the wake runs here as before.
    assert "resume" in events, events
    assert "slice_key_enabled=True" in events, events


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
@pytest.mark.parametrize("fails_during_hint", [False, True])
async def test_message_that_outwaits_a_wake_is_refused_without_being_recorded(
    two_replica_stack: Any,
    managed_wake: Any,
    monkeypatch: pytest.MonkeyPatch,
    fails_during_hint: bool,
) -> None:
    """The routed wake preserves a failure that arrives while provider advice is being read."""
    arrange, _events = managed_wake
    session_id = await arrange(keyed=True)
    monkeypatch.setattr(managed_hosts, "MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S", 0.2)
    resume_finishes = asyncio.Event()
    tracker = two_replica_stack.tunnel_replica.state.managed_launches
    loop = asyncio.get_running_loop()

    async def fail_launch() -> None:
        tracker.fail(session_id, "resume failed")

    def provider_hint() -> str:
        if fails_during_hint:
            asyncio.run_coroutine_threadsafe(fail_launch(), loop).result(timeout=5)
        return "Check the sandbox's network."

    async def resume(*_args: object, **_kwargs: object) -> None:
        tracker.get(session_id).host_online_failure_hint = provider_hint
        await resume_finishes.wait()

    monkeypatch.setattr(managed_hosts, "resume_managed_host", resume)
    headers = {**_headers(HOST_ID), "x-omnigent-hold-when-host-offline": "on"}
    try:
        response = await two_replica_stack.tunnel_client.post(
            f"/v1/sessions/{session_id}/events", headers=headers, json=MESSAGE
        )
    finally:
        await sessions_module.cancel_managed_launch_tasks()

    assert response.status_code == 503, response.text
    error = response.json()["error"]
    assert error["code"] == ("runner_unavailable" if fails_during_hint else "sandbox_starting")
    assert ("resume failed" if fails_during_hint else "Check the sandbox's network.") in error[
        "message"
    ]
    assert two_replica_stack.conv_store.list_items(session_id, type="message").data == []
    assert two_replica_stack.conv_store.list_pending_inputs(session_id) == []
