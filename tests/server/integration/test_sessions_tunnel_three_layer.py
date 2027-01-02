"""
Tunnel three-layer integration test: Omnigent → WS tunnel → runner → harness.

Production-shaped variant of ``test_sessions_three_layer.py``. The
prior test wired the AP's ``_runner_client`` directly to the runner
app via ``httpx.ASGITransport``, which short-circuits the WebSocket
tunnel that ships in production. This test instead drives the real
``/v1/runners/{runner_id}/tunnel`` route with an
``asgiref.testing.ApplicationCommunicator`` and pumps
``RequestFrame`` traffic through ``dispatch_via_asgi`` into a real
``create_runner_app``. The AP's ``RunnerRouter`` ends up serving a
``WSTunnelTransport``-backed client (the same code path the real
server uses), so every native-sessions HTTP hop crosses the live
tunnel registry.

Catches bugs that the ASGI-only three-layer test misses: frame
encode/decode regressions, tunnel registry leak/registration races,
``WSTunnelTransport`` error mapping, and any AP-side code that
reaches for ``app.state.tunnel_registry`` / ``get_runner_router()``.

Layers:
    Omnigent server ──HTTP──> RunnerRouter ──WSTunnelTransport──>
        TunnelRegistry ──tunnel WS route──> ApplicationCommunicator ──>
        forwarder task ──> create_runner_app ──> FakeProcessManager ──>
        EchoHarness ASGI app

The TODO at the end of the module flags ``FakeProcessManager`` and
``_build_harness_agent_bundle`` as candidates to factor out of
``test_sessions_three_layer.py`` once a second consumer (this file)
lands.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import tarfile
import threading
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
import yaml
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI
from omnigent_client._events import ResponseCompleted, ResponseFailed
from omnigent_client._files import FilesNamespace
from omnigent_client._sessions import SessionsNamespace

from omnigent.repl._repl import _SessionsChatReplAdapter
from omnigent.runner.app import create_runner_app
from omnigent.runner.transports.ws_tunnel.frames import (
    HelloFrame,
    RequestFrame,
    decode_frame,
    encode_frame,
)
from omnigent.runner.transports.ws_tunnel.serve import dispatch_via_asgi
from omnigent.runner.transports.ws_tunnel.transport import WSTunnelTransport
from omnigent.runtime import (
    init as init_runtime,
)
from omnigent.runtime import (
    set_harness_process_manager,
    set_runner_id,
    set_runner_router,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.harnesses import _HARNESS_MODULES
from omnigent.server.app import create_app
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from tests.budgets import budget
from tests.runner.helpers import NullServerClient
from tests.runtime.harnesses._test_scaffold_harnesses import _EchoHarness
from tests.server.helpers import wait_for_tunnel_registration

# ``claude-sdk`` is one of the harness names the agent spec validator
# accepts. The fixture rewrites its registry entry to point at the
# echo-harness scaffold module for the duration of the test (then
# restores) so ``_create_executor`` picks the runner client path
# without trying to import the real claude-sdk module.
_TEST_HARNESS_NAME = "claude-sdk"
_RUNNER_ID = "runner-tunnel-three-layer-test"


class FakeProcessManager:
    """In-process replacement for :class:`HarnessProcessManager`.

    Returns a per-conversation ``httpx.AsyncClient`` whose transport
    is an ``ASGITransport`` to a freshly-built :class:`_EchoHarness`
    FastAPI app with ``app.state.conversation_id`` pinned to that
    conversation. Mirrors the parts of the production process
    manager that the runner and ``the harness HTTP client`` actually
    call.

    Duplicates :class:`tests.server.integration.test_sessions_three_layer.FakeProcessManager`;
    factor into a shared helper module once a third consumer needs it.
    """

    handles_tool_dispatch = False

    def __init__(self) -> None:
        self._apps: dict[str, FastAPI] = {}
        self._clients: dict[str, httpx.AsyncClient] = {}
        self._in_flight: dict[str, str] = {}

    async def start(self) -> None:  # pragma: no cover — protocol shim
        pass

    async def shutdown(self) -> None:
        for client in self._clients.values():
            await client.aclose()
        self._apps.clear()
        self._clients.clear()

    async def get_client(
        self,
        conversation_id: str,
        harness: str,
        env: dict[str, str] | None = None,
    ) -> httpx.AsyncClient:
        if conversation_id not in self._clients:
            app = _EchoHarness().build()
            app.state.conversation_id = conversation_id
            self._apps[conversation_id] = app
            self._clients[conversation_id] = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://harness",
                timeout=httpx.Timeout(5.0, read=None),
            )
        return self._clients[conversation_id]

    def has_session(self, conversation_id: str) -> bool:
        return conversation_id in self._clients

    def has_active_turn(self, conversation_id: str) -> bool:
        return conversation_id in self._in_flight

    def mark_in_flight(self, conversation_id: str, response_id: str) -> None:
        # Mirror the real manager: the runner registers the live turn on
        # response.created so the idle reaper spares it.
        self._in_flight[conversation_id] = response_id

    def clear_in_flight(self, conversation_id: str) -> None:
        self._in_flight.pop(conversation_id, None)

    async def release(self, conversation_id: str) -> None:
        client = self._clients.pop(conversation_id, None)
        if client is not None:
            await client.aclose()
        self._apps.pop(conversation_id, None)
        self._in_flight.pop(conversation_id, None)

    async def forward_cancel(self, conversation_id: str) -> None:
        # EchoHarness completes synchronously; cancellation is not
        # exercised by the happy-path test. A future tunneled
        # cancellation test would extend EchoHarness to block on
        # an event the test can release after the cancel frame.
        del conversation_id


def _build_harness_agent_bundle() -> bytes:
    """Build an agent bundle that routes through the harness path.

    Uses ``executor.type='omnigent'`` with
    ``executor.harness=<TEST_HARNESS>`` so ``_create_executor`` in
    ``runtime/workflow.py`` routes to ``the harness HTTP client`` and
    thus through the runner → harness HTTP chain.

    :returns: tar.gz bytes with a single ``config.yaml``.
    """
    config: dict[str, Any] = {
        "spec_version": 1,
        "name": "echo-tunnel-test",
        "executor": {
            "type": "omnigent",
            "config": {"harness": _TEST_HARNESS_NAME},
            "model": "test-model",
        },
    }
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = yaml.dump(config).encode()
        info = tarfile.TarInfo(name="config.yaml")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


# ── Tunnel handshake / forwarder helpers ──────────────────


def _websocket_scope(
    path: str,
    *,
    client_host: str = "127.0.0.1",
) -> dict[str, object]:
    """Build a minimal ASGI WebSocket scope for the tunnel route."""
    return {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "scheme": "ws",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [],
        "client": (client_host, 50000),
        "server": ("testserver", 80),
        "subprotocols": [],
    }


async def _connect_runner_tunnel(
    app: FastAPI,
    runner_id: str,
) -> ApplicationCommunicator:
    """Open an ASGI WebSocket against the runner tunnel route.

    :returns: A communicator already past ``websocket.accept``.
    """
    communicator = ApplicationCommunicator(
        app,
        _websocket_scope(f"/v1/runners/{runner_id}/tunnel"),
    )
    await communicator.send_input({"type": "websocket.connect"})
    accepted = await communicator.receive_output(timeout=budget(2.0))
    assert accepted["type"] == "websocket.accept", (
        f"Tunnel route did not accept the WS handshake; got {accepted!r}"
    )
    return communicator


async def _send_hello_and_wait(
    communicator: ApplicationCommunicator,
    app: FastAPI,
    runner_id: str,
    *,
    harnesses: list[str],
) -> None:
    """Send a HelloFrame and wait until the registry lists the runner."""
    hello = HelloFrame(
        runner_version="0.1.0-test",
        frame_protocol_version=1,
        harnesses=list(harnesses),
        envs=["os_sandbox"],
    )
    await communicator.send_input(
        {"type": "websocket.receive", "text": encode_frame(hello)},
    )
    await wait_for_tunnel_registration(communicator, app.state.tunnel_registry, runner_id)


async def _forward_requests_to_runner(
    communicator: ApplicationCommunicator,
    runner_app: FastAPI,
) -> None:
    """Pump frames from the tunnel into the runner ASGI app.

    Reads ``websocket.send`` outputs from the server side and decodes
    each ``RequestFrame``. Each request is dispatched in its own
    asyncio task so streaming responses (SSE relays) don't block
    concurrent requests — the production runner WS loop has the same
    shape. Frame writes back to the communicator are serialised
    behind ``_write_lock`` because ``ApplicationCommunicator.send_input``
    is not safe to call from multiple concurrent tasks.
    """
    pending: set[asyncio.Task[None]] = set()
    write_lock = asyncio.Lock()

    async def _send_text(payload: str) -> None:
        async with write_lock:
            await communicator.send_input(
                {"type": "websocket.receive", "text": payload},
            )

    try:
        while True:
            # ApplicationCommunicator.receive_output() defaults to a
            # 1-second timeout. Under xdist scheduling pressure in CI
            # the >=1s gap between WS frames is common (one xdist
            # worker holds the event loop while EchoHarness runs), so
            # the default triggers asyncio.TimeoutError which kills
            # the forwarder and tears down the tunnel mid-turn. That
            # severs the AP-side SSE relay before it has persisted the
            # assistant message, and the test fails with "no assistant
            # text in session snapshot". 60s is well above any
            # plausible per-frame interval but still bounded so a
            # genuinely stuck test fails rather than hangs. Deliberately
            # unscaled: 60s already carries the headroom scaling would add, and
            # this sits in an unbounded relay loop where a scaled wait would
            # outlast the lane's own suite timeout.
            output = await communicator.receive_output(timeout=60.0)
            if output["type"] == "websocket.close":
                return
            if output["type"] != "websocket.send":
                continue

            text = output.get("text")
            if not isinstance(text, str):
                continue

            frame = decode_frame(text)
            if not isinstance(frame, RequestFrame):
                continue

            task = asyncio.create_task(
                dispatch_via_asgi(runner_app, frame, _send_text),
                name=f"tunnel-dispatch-{frame.id}",
            )
            pending.add(task)
            task.add_done_callback(pending.discard)
    finally:
        for task in list(pending):
            task.cancel()
        for task in list(pending):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


# ── Fixture: Omnigent app + tunnel WS + runner app + EchoHarness ────


@dataclass
class _TunnelStack:
    ap_client: httpx.AsyncClient
    ap_app: FastAPI
    fake_pm: FakeProcessManager
    runner_app: FastAPI


@pytest_asyncio.fixture()
async def tunnel_three_layer_stack(
    tmp_path: Path, request: pytest.FixtureRequest
) -> AsyncIterator[_TunnelStack]:
    """Wire Omnigent server + WS-tunneled runner + EchoHarness in-process.

    Lifecycle: build stores, init runtime, override the test harness
    module entry, build Omnigent app + runner app, open the WS tunnel via
    ``ApplicationCommunicator``, send hello, start the forwarder
    task, register the runner in the AP-side ``set_runner_router``
    so resource paths can resolve it, then yield an
    ``httpx.AsyncClient`` to the AP.

    Teardown shuts down in reverse order (httpx → forwarder →
    communicator → fake PM → runtime globals → DBOS) so DBOS
    background threads observe a clean exit before pytest-asyncio
    closes the loop.
    """
    db_uri = f"sqlite:///{tmp_path / 'test.db'}"

    agent_store = SqlAlchemyAgentStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(
        artifact_store=artifact_store,
        cache_dir=tmp_path / "cache",
    )

    init_runtime(
        conversation_store=conv_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
        artifact_store=artifact_store,
    )

    # Override the harness module entry so ``_create_executor`` routes
    # ``claude-sdk`` to the EchoHarness scaffold for this test only.
    _saved_harness_module = _HARNESS_MODULES.get(_TEST_HARNESS_NAME)
    _HARNESS_MODULES[_TEST_HARNESS_NAME] = "tests.runtime.harnesses._test_scaffold_harnesses"

    fake_pm = FakeProcessManager()
    set_harness_process_manager(fake_pm)
    set_runner_id(_RUNNER_ID)

    async def _resolve_spec(agent_id: str, session_id: str | None = None) -> Any:
        record = agent_store.get(agent_id)
        if record is None:
            return None
        return agent_cache.load(agent_id, record.bundle_location).spec

    runner_app = create_runner_app(
        process_manager=fake_pm,
        spec_resolver=_resolve_spec,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    # Build the Omnigent server. ``create_app`` constructs the
    # ``TunnelRegistry`` + ``RunnerRouter`` synchronously (before
    # lifespan) and threads ``runner_router`` into every router as a
    # closure, so the WS route + the sessions route share the same
    # registry without us needing to drive the lifespan context
    # manager. We still publish the router into the runtime globals
    # so paths like ``_get_runner_client_for_resource_access`` (which
    # reads ``get_runner_router()``) see the same instance.
    ap_app = create_app(
        agent_store=agent_store,
        file_store=file_store,
        conversation_store=conv_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        host_store=HostStore(db_uri) if getattr(request, "param", False) else None,
        host_session_recovery=getattr(request, "param", False) == "recovery",
    )
    set_runner_router(ap_app.state.runner_router)

    communicator = await _connect_runner_tunnel(ap_app, _RUNNER_ID)
    await _send_hello_and_wait(
        communicator,
        ap_app,
        _RUNNER_ID,
        harnesses=[_TEST_HARNESS_NAME],
    )

    forwarder_task = asyncio.create_task(
        _forward_requests_to_runner(communicator, runner_app),
        name="tunnel-three-layer-forwarder",
    )

    ap_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=ap_app),
        base_url="http://ap",
        timeout=httpx.Timeout(10.0, read=None),
    )

    try:
        yield _TunnelStack(
            ap_client=ap_client, ap_app=ap_app, fake_pm=fake_pm, runner_app=runner_app
        )
    finally:
        # Cancel any AP-side background tasks (SSE relays, etc.) the
        # production lifespan would have owned. ``create_app`` does not
        # track them itself, so we sweep the loop for tasks whose
        # ``get_name()`` advertises a runner-relay coroutine and cancel
        # them before tearing down the tunnel. Without this, an
        # in-flight ``runner-relay-*`` task races the WS disconnect and
        # surfaces ``ConnectionError: tunnel closed`` as an uncaught
        # task exception during teardown.
        loop_tasks = []
        for task in asyncio.all_tasks():
            if task is asyncio.current_task():
                continue
            coro_qualname = getattr(task.get_coro(), "__qualname__", "")
            if (
                task.get_name().startswith("runner-relay-")
                or task.get_name().startswith("runner-disconnect-grace-")
                or "_relay_runner_stream" in coro_qualname
            ):
                loop_tasks.append(task)
        for t in loop_tasks:
            t.cancel()
        for t in loop_tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t

        await ap_client.aclose()

        forwarder_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await forwarder_task

        with contextlib.suppress(asyncio.CancelledError, Exception):
            await communicator.send_input(
                {"type": "websocket.disconnect", "code": 1000},
            )
        with contextlib.suppress(asyncio.TimeoutError, Exception):
            await communicator.wait(timeout=budget(2.0))

        # Close any cached WSTunnelTransport-backed clients before
        # we tear the registry down so they can flush in-flight
        # response futures cleanly.
        with contextlib.suppress(Exception):
            await ap_app.state.runner_router.aclose()

        await fake_pm.shutdown()
        set_runner_router(None)
        set_runner_id(None)
        set_harness_process_manager(None)
        if _saved_harness_module is None:
            _HARNESS_MODULES.pop(_TEST_HARNESS_NAME, None)
        else:
            _HARNESS_MODULES[_TEST_HARNESS_NAME] = _saved_harness_module


def _fake_client(ap_client: httpx.AsyncClient) -> object:
    """Build the SDK namespace shim expected by the REPL adapter.

    The sessions adapter only uses these namespace attributes; using
    the real namespace classes keeps request/response parsing on the
    production client path while avoiding an actual network client.

    :param ap_client: ASGI-backed client pointed at the Omnigent app.
    :returns: Duck-typed client with the namespaces the adapter uses.
    """
    base = str(ap_client.base_url).rstrip("/")

    class _FakeClient:
        """Duck-typed Omnigent client backed by the tunnel-stack httpx client."""

        def __init__(self) -> None:
            self.sessions = SessionsNamespace(ap_client, base)
            self.files = FilesNamespace(ap_client, base)

    return _FakeClient()


def _new_repl_adapter(
    ap_client: httpx.AsyncClient,
    *,
    agent_name: str,
    session_id: str | None = None,
    runner_id: str = _RUNNER_ID,
    runner_recover: Any | None = None,
) -> _SessionsChatReplAdapter:
    """Create a sessions REPL adapter over the tunneled Omnigent stack.

    :param ap_client: ASGI-backed client pointed at the Omnigent app.
    :param agent_name: Human-readable agent display name.
    :param session_id: Optional existing session to resume.
    :param runner_id: Runner id the adapter should bind before send.
    :param runner_recover: Optional callback returning replacement runner id.
    :returns: Configured :class:`_SessionsChatReplAdapter`.
    """
    return _SessionsChatReplAdapter(
        client=_fake_client(ap_client),  # type: ignore[arg-type]
        agent_name=agent_name,
        session_id=session_id,
        session_bundle=None if session_id is not None else _build_harness_agent_bundle(),
        runner_id=runner_id,
        runner_recover=runner_recover,
    )


async def _collect_adapter_turn(
    adapter: _SessionsChatReplAdapter,
    text: str,
) -> list[object]:
    """Send one adapter turn and collect terminal events.

    ``_SessionsChatReplAdapter.send`` intentionally yields only the
    terminal SDK-shaped event; streaming deltas render through the
    background callback path and are covered by the smoke test in this
    file plus the legacy adapter file.

    :param adapter: Adapter under test.
    :param text: User input for :meth:`_SessionsChatReplAdapter.send`.
    :returns: Events yielded by the ``send()`` generator.
    """
    send_events: list[object] = []
    async for ev in adapter.send(text):
        send_events.append(ev)
        if isinstance(ev, (ResponseCompleted, ResponseFailed)):
            break
    return send_events


# ── Tests ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_native_session_happy_path_via_ws_tunnel(
    tunnel_three_layer_stack: _TunnelStack,
) -> None:
    """End-to-end native sessions flow through the live WS tunnel.

    Mirrors ``test_session_happy_path_through_three_layers`` but
    forces traffic across the production tunnel route. Failure here
    points at either the AP↔tunnel wire (frame encoding, registry
    handshake) or the runner ASGI dispatcher — both invisible to the
    pure-ASGI three-layer test.
    """
    ap_client = tunnel_three_layer_stack.ap_client
    bundle = _build_harness_agent_bundle()

    create_resp = await ap_client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
    )
    assert create_resp.status_code == 201, (
        f"session create failed: {create_resp.status_code} {create_resp.text}"
    )
    session_id = create_resp.json()["session_id"]

    bind_resp = await ap_client.patch(
        f"/v1/sessions/{session_id}",
        json={"runner_id": _RUNNER_ID},
    )
    assert bind_resp.status_code == 200, (
        f"runner bind failed: {bind_resp.status_code} {bind_resp.text}"
    )

    event_resp = await ap_client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "ping"}],
            },
        },
    )
    assert event_resp.status_code == 202, (
        f"message event failed: {event_resp.status_code} {event_resp.text}"
    )

    # Poll until the relay has persisted the assistant message and
    # the cache reflects a terminal status. Checking status alone is
    # not enough: ``_get_session_snapshot`` defaults to ``"idle"`` on
    # a cache miss when the legacy ``get_runner_client()`` singleton
    # is unset (which is the case in any router-only deployment,
    # including this fixture). On a cold-cache run the relay can
    # still be in its initial transport handshake when the test
    # polls, so the first GET returns the default ``"idle"`` and the
    # old loop exited before the harness had emitted a single
    # delta, turning into a flaky "no assistant text" failure.
    # Waiting for the persisted assistant item makes us cancel-race
    # resistant too: the fixture's ``failed`` to ``idle`` rewrite
    # can no longer let us bail on a turn the runner never finished.
    # 600 × 100 ms = 60 s budget, well above the WS-frame round-trip
    # overhead but generous enough to absorb CI scheduler jitter.
    def _assistant_texts(snapshot: dict[str, Any]) -> list[str]:
        return [
            chunk.get("text", "")
            for item in snapshot["items"]
            if item["type"] == "message" and item["data"]["role"] == "assistant"
            for chunk in item["data"]["content"]
            if chunk.get("type") == "output_text"
        ]

    snap: dict[str, Any] | None = None
    final_status: str | None = None
    for _ in range(600):
        snap_resp = await ap_client.get(f"/v1/sessions/{session_id}")
        snap = snap_resp.json()
        final_status = snap["status"]
        if final_status == "failed":
            break
        if final_status == "idle" and _assistant_texts(snap):
            break
        await asyncio.sleep(0.1)

    assert snap is not None
    assert final_status == "idle", (
        f"session did not reach idle (got {final_status!r}); snapshot={json.dumps(snap, indent=2)}"
    )

    assistant_texts = _assistant_texts(snap)
    assert assistant_texts, (
        f"no assistant text in session snapshot; items={json.dumps(snap['items'], indent=2)}"
    )
    joined = " ".join(assistant_texts)
    assert "ping" in joined, f"echoed input missing from assistant text: {joined!r}"


@pytest.mark.asyncio
async def test_runner_router_uses_ws_tunnel_for_session_resources(
    tunnel_three_layer_stack: _TunnelStack,
) -> None:
    """Resource-access lookups go through the same WS-tunneled client.

    Lightweight REPL-adapter-shaped smoke: after binding, the AP's
    runner router must hand out a ``WSTunnelTransport``-backed client
    (not a fallback ASGI one) for the session. This catches the
    regression class where ``_get_runner_client_for_resource_access``
    falls back to ``get_runner_client()`` because the router lookup
    silently returned ``None``.
    """
    ap_client = tunnel_three_layer_stack.ap_client
    ap_app = tunnel_three_layer_stack.ap_app

    create_resp = await ap_client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={
            "bundle": (
                "agent.tar.gz",
                _build_harness_agent_bundle(),
                "application/gzip",
            ),
        },
    )
    assert create_resp.status_code == 201
    session_id = create_resp.json()["session_id"]

    bind_resp = await ap_client.patch(
        f"/v1/sessions/{session_id}",
        json={"runner_id": _RUNNER_ID},
    )
    assert bind_resp.status_code == 200

    routed = ap_app.state.runner_router.client_for_session_resources(session_id)
    assert routed.runner_id == _RUNNER_ID, (
        f"router did not pin to {_RUNNER_ID!r}; got {routed.runner_id!r}"
    )

    transport = routed.client._transport
    assert isinstance(transport, WSTunnelTransport), (
        "router handed out a non-tunnel transport; tunnel wiring "
        f"regressed. Got {type(transport).__name__}."
    )


@pytest.mark.asyncio
async def test_repl_adapter_smoke_via_ws_tunnel(
    tunnel_three_layer_stack: _TunnelStack,
) -> None:
    """REPL adapter ``send()`` rides the same tunnel and yields terminal.

    Lightweight smoke that the legacy adapter still completes its
    end-to-end loop when the AP↔runner hop is the production WS
    tunnel rather than ASGITransport. Builds the same client-namespace
    shim ``test_sessions_repl_adapter.py`` uses (typed-duck, not the
    real SDK ``Client``) so we don't pull a network dependency and
    don't import a private helper across test files.

    Asserts a terminal completion arrives — the EchoHarness emits a
    ``response.output_text.delta`` then completes. A failed terminal is
    not accepted here because this test is intended to catch tunnel
    regressions, not merely prove that the adapter can surface them.
    """
    adapter = _new_repl_adapter(
        tunnel_three_layer_stack.ap_client,
        agent_name="tunnel-smoke-agent",
    )

    try:
        send_events = await _collect_adapter_turn(adapter, "ping")

        assert not any(isinstance(e, ResponseFailed) for e in send_events), (
            "adapter.send failed over the tunnel; "
            f"events={[type(e).__name__ for e in send_events]}"
        )
        assert any(isinstance(e, ResponseCompleted) for e in send_events), (
            "adapter.send did not yield ResponseCompleted over the tunnel; "
            f"events={[type(e).__name__ for e in send_events]}"
        )
    finally:
        with contextlib.suppress(Exception):
            await adapter.aclose()


@pytest.mark.asyncio
async def test_repl_adapter_resume_rebinds_via_ws_tunnel(
    tunnel_three_layer_stack: _TunnelStack,
) -> None:
    """Resumed REPL adapter rebinding works on the native tunnel path.

    Starts from an existing session bound to the live runner, then
    resumes through an adapter whose local ``_bound_runner_id`` cache
    is stale. The send must PATCH the session before dispatching over
    the tunnel; otherwise the user message would not reach the runner
    or the adapter would skip the resume binding path entirely.
    """
    ap_client = tunnel_three_layer_stack.ap_client

    create_resp = await ap_client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={
            "bundle": (
                "agent.tar.gz",
                _build_harness_agent_bundle(),
                "application/gzip",
            ),
        },
    )
    assert create_resp.status_code == 201
    session_id = create_resp.json()["session_id"]

    bind_resp = await ap_client.patch(
        f"/v1/sessions/{session_id}",
        json={"runner_id": _RUNNER_ID},
    )
    assert bind_resp.status_code == 200

    adapter = _new_repl_adapter(
        ap_client,
        agent_name="tunnel-resume-agent",
        session_id=session_id,
        runner_id=_RUNNER_ID,
    )
    adapter._bound_runner_id = "stale-runner-cache"

    try:
        send_events = await _collect_adapter_turn(adapter, "resumed turn")
        assert not any(isinstance(e, ResponseFailed) for e in send_events), (
            f"resumed turn failed; events={[type(e).__name__ for e in send_events]}"
        )
        assert any(isinstance(e, ResponseCompleted) for e in send_events), (
            f"resumed turn did not complete; events={[type(e).__name__ for e in send_events]}"
        )
        assert adapter.session_id == session_id
        assert adapter._bound_runner_id == _RUNNER_ID

        snap_resp = await ap_client.get(f"/v1/sessions/{session_id}")
        assert snap_resp.status_code == 200
        snap = snap_resp.json()
        assert snap["runner_id"] == _RUNNER_ID
        user_texts = [
            block["text"]
            for item in snap["items"]
            if item.get("type") == "message"
            and isinstance(item.get("data"), dict)
            and item["data"].get("role") == "user"
            for block in item["data"].get("content", [])
            if isinstance(block, dict) and block.get("type") == "input_text"
        ]
        assert "resumed turn" in user_texts, (
            f"resumed input missing from snapshot: {json.dumps(snap['items'], indent=2)}"
        )
    finally:
        with contextlib.suppress(Exception):
            await adapter.aclose()


@pytest.mark.asyncio
async def test_on_runner_connect_restarts_relay_via_router(
    tunnel_three_layer_stack: _TunnelStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconnect hook restarts relays via the router.

    Pre-fix, ``_on_runner_connect`` short-circuited on
    ``get_runner_client() is None`` — always true in multi-runner
    deployments where only ``set_runner_router`` is wired — so every
    reconnect was a silent no-op.

    Drives a real WS tunnel disconnect/reconnect and asserts the hook
    (a) routes through ``client_for_session_resources`` for the bound
    session, (b) reaches ``_ensure_runner_relay`` with the exact
    routed client, and (c) leaves a sibling session bound to a
    different runner alone (per-conv ``runner_id`` filter).
    """
    from omnigent.runner.routing import RoutedRunner
    from omnigent.server.routes import sessions as sessions_routes
    from omnigent.server.routes.sessions import _runner_relay_tasks

    # Zero the reconnect grace: this test needs the deregistered relay to
    # die promptly so the reconnect hook's restart path is what revives it.
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S",
        0.0,
    )
    ap_client = tunnel_three_layer_stack.ap_client
    ap_app = tunnel_three_layer_stack.ap_app
    fake_pm = tunnel_three_layer_stack.fake_pm

    create_resp = await ap_client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={
            "bundle": (
                "agent.tar.gz",
                _build_harness_agent_bundle(),
                "application/gzip",
            ),
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    session_id = create_resp.json()["session_id"]

    bind_resp = await ap_client.patch(
        f"/v1/sessions/{session_id}",
        json={"runner_id": _RUNNER_ID},
    )
    assert bind_resp.status_code == 200, bind_resp.text

    # Sibling session bound to a different runner so the per-conv
    # ``runner_id`` filter has something to skip. Written via the
    # store directly because PATCH-bind would spawn a relay against
    # a runner that has no WS pump, hanging teardown.
    from omnigent.runtime import get_conversation_store

    other_runner_id = "runner-other-irrelevant"
    other_create_resp = await ap_client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={
            "bundle": (
                "agent.tar.gz",
                _build_harness_agent_bundle(),
                "application/gzip",
            ),
        },
    )
    assert other_create_resp.status_code == 201, other_create_resp.text
    other_session_id = other_create_resp.json()["session_id"]
    get_conversation_store().replace_runner_id(other_session_id, other_runner_id)

    initial_handle = _runner_relay_tasks.get(session_id)
    assert initial_handle is not None, (
        "PATCH-bind did not spawn a relay; the reconnect assertion "
        "below would be vacuous without a baseline relay to replace."
    )
    initial_task = initial_handle.task

    # Spies on the router resolver and ``_ensure_runner_relay``.
    # The stub ``.post`` short-circuits because ``WSTunnelTransport``
    # ignores httpx ``timeout=`` and would hang. The
    # ensure spy does not chain through — the real helper would spawn
    # an SSE task that errors immediately against the stub client.
    router = ap_app.state.runner_router
    real_resolver = router.client_for_session_resources
    routed_calls: list[str] = []
    routed_clients: dict[str, Any] = {}

    class _StubResponse:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

    class _StubClient:
        async def post(self, *args: Any, **kwargs: Any) -> _StubResponse:
            return _StubResponse()

    def _spy_resolver(conv_id: str, **kwargs: Any):  # type: ignore[no-untyped-def]
        routed_calls.append(conv_id)
        real_routed = real_resolver(conv_id, **kwargs)
        fake = RoutedRunner(runner_id=real_routed.runner_id, client=_StubClient())  # type: ignore[arg-type]
        routed_clients[conv_id] = fake.client
        return fake

    router.client_for_session_resources = _spy_resolver  # type: ignore[method-assign]

    real_ensure = sessions_routes._ensure_runner_relay
    ensure_calls: list[tuple[str, str | None, Any]] = []

    def _spy_ensure(sid, rid, client, store=None, **kwargs):  # type: ignore[no-untyped-def]
        ensure_calls.append((sid, rid, client))

    sessions_routes._ensure_runner_relay = _spy_ensure  # type: ignore[assignment]

    new_communicator: ApplicationCommunicator | None = None
    new_forwarder_task: asyncio.Task[None] | None = None
    try:
        # Deregister aborts the in-flight relay with ConnectionError;
        # the relay's done-callback then clears its slot.
        ap_app.state.tunnel_registry.deregister(_RUNNER_ID)

        async def _relay_slot_cleared() -> None:
            while True:
                handle = _runner_relay_tasks.get(session_id)
                if handle is None or handle.task.done():
                    return
                await asyncio.sleep(0.01)

        await asyncio.wait_for(_relay_slot_cleared(), timeout=budget(2.0))

        # Fresh WS + hello re-registers and fires _on_runner_connect.
        new_communicator = await _connect_runner_tunnel(ap_app, _RUNNER_ID)
        await _send_hello_and_wait(
            new_communicator,
            ap_app,
            _RUNNER_ID,
            harnesses=[_TEST_HARNESS_NAME],
        )

        async def _resolve_spec(agent_id: str) -> Any:
            return None

        new_runner_app = create_runner_app(
            process_manager=fake_pm,
            spec_resolver=_resolve_spec,
            server_client=NullServerClient(),  # type: ignore[arg-type]
        )
        new_forwarder_task = asyncio.create_task(
            _forward_requests_to_runner(new_communicator, new_runner_app),
            name="tunnel-reconnect-forwarder",
        )

        async def _hook_did_its_job() -> None:
            while True:
                if session_id in routed_calls and any(
                    sid == session_id for sid, _, _ in ensure_calls
                ):
                    return
                await asyncio.sleep(0.02)

        try:
            await asyncio.wait_for(_hook_did_its_job(), timeout=budget(5.0))
        except TimeoutError:
            registry_entry = ap_app.state.tunnel_registry.get(_RUNNER_ID)
            raise AssertionError(
                "Reconnect did not drive the connect hook to completion within 5s.\n"
                f"  routed_calls = {routed_calls}\n"
                f"  ensure_calls = {ensure_calls}\n"
                f"  registry has runner = {registry_entry is not None}\n"
                f"  initial_task.done = {initial_task.done()}"
            ) from None

        assert session_id in routed_calls, (
            "_on_runner_connect did not call "
            "runner_router.client_for_session_resources for the bound "
            "session — legacy get_runner_client() path is still in use "
            "(B2 regression)."
        )
        ensure_for_session = [
            (sid, rid, client) for sid, rid, client in ensure_calls if sid == session_id
        ]
        assert ensure_for_session, (
            "_on_runner_connect resolved the router but never reached "
            "_ensure_runner_relay for the bound session."
        )
        _last_sid, last_rid, last_client = ensure_for_session[-1]
        assert last_rid == _RUNNER_ID, (
            f"_ensure_runner_relay was called with runner_id "
            f"{last_rid!r}, expected {_RUNNER_ID!r}."
        )
        assert last_client is routed_clients[session_id], (
            "_ensure_runner_relay was called with a client that is not the "
            "one returned by runner_router.client_for_session_resources — "
            "the routed client is not threading through the hook."
        )

        # Sibling session bound to a different runner must not be touched
        # — the per-conv runner_id filter is the only cross-runner guard.
        assert other_session_id not in routed_calls, (
            f"Connect hook resolved router for sibling session "
            f"{other_session_id!r} bound to {other_runner_id!r} — "
            f"per-conv runner_id filter regressed."
        )
        assert all(sid != other_session_id for sid, _, _ in ensure_calls), (
            f"Connect hook called _ensure_runner_relay for sibling session "
            f"{other_session_id!r} bound to {other_runner_id!r}."
        )
    finally:
        router.client_for_session_resources = real_resolver  # type: ignore[method-assign]
        sessions_routes._ensure_runner_relay = real_ensure  # type: ignore[assignment]
        if new_forwarder_task is not None:
            new_forwarder_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await new_forwarder_task
        if new_communicator is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await new_communicator.send_input(
                    {"type": "websocket.disconnect", "code": 1000},
                )
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
                await new_communicator.wait(timeout=budget(2.0))


@contextlib.asynccontextmanager
async def _reconnect_fires_connect_hook(
    ap_app: FastAPI,
    fake_pm: Any,
    *,
    wait_for_recover: str,
    runner_client: httpx.AsyncClient | None = None,
    expect_recovered: bool = True,
) -> AsyncIterator[list[str]]:
    """Drive a real tunnel disconnect/reconnect so ``_on_runner_connect`` fires.

    Deregisters ``_RUNNER_ID`` then opens a fresh WS + hello, which is
    the production trigger for the connect hook. Stubs the router
    resolver + ``_ensure_runner_relay`` so the hook does not spawn a real
    SSE relay against a stub client, and wraps the REAL
    ``_publish_runner_recovered_status`` with a spy that records
    completion (the closure re-imports it from the module on each call,
    so the patch is picked up). Waits until the recovery helper has run
    to completion for the whole connection before yielding, so callers
    can assert on the post-recovery state.

    With ``runner_client``, keep the real relay and replace only its transport.

    :yields: The list of session ids the recovery helper ran for.
    """
    from omnigent.runner.routing import RoutedRunner
    from omnigent.server.routes import sessions as sessions_routes

    router = ap_app.state.runner_router
    real_resolver = router.client_for_session_resources

    class _StubResponse:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {}

    class _StubClient:
        async def post(self, *args: Any, **kwargs: Any) -> _StubResponse:
            return _StubResponse()

    def _spy_resolver(conv_id: str, **kwargs: Any):  # type: ignore[no-untyped-def]
        real_routed = real_resolver(conv_id, **kwargs)
        return RoutedRunner(
            runner_id=real_routed.runner_id,
            client=runner_client if runner_client is not None else _StubClient(),  # type: ignore[arg-type]
        )

    router.client_for_session_resources = _spy_resolver  # type: ignore[method-assign]

    real_ensure = sessions_routes._ensure_runner_relay
    real_ensure_ready = sessions_routes._ensure_runner_relay_ready

    def _stub_ensure(sid, rid, client, store=None, **kwargs):  # type: ignore[no-untyped-def]
        return None

    async def _stub_ensure_ready(*args: Any, **kwargs: Any) -> None:
        return None

    if runner_client is None:
        sessions_routes._ensure_runner_relay = _stub_ensure  # type: ignore[assignment]
        sessions_routes._ensure_runner_relay_ready = _stub_ensure_ready  # type: ignore[assignment]

    # Wrap (not replace) the real recovery helper so the narrowed
    # disconnect-vs-failure guard is exercised, and record completion so
    # the test can wait for a deterministic signal rather than sleeping.
    real_recover = sessions_routes._publish_runner_recovered_status
    recovered_calls: list[str] = []

    async def _spy_recover(sid, store, **kwargs):  # type: ignore[no-untyped-def]
        await real_recover(sid, store, **kwargs)
        recovered_calls.append(sid)

    sessions_routes._publish_runner_recovered_status = _spy_recover  # type: ignore[assignment]

    from omnigent.server.routes import runner_tunnel

    recovery_finished = asyncio.Event()
    real_hook = runner_tunnel._run_connect_hook

    async def _spy_hook(hook: Any, connection: Any) -> None:
        await real_hook(hook, connection)
        if ap_app.state.tunnel_registry.get(_RUNNER_ID) is connection:
            recovery_finished.set()

    runner_tunnel._run_connect_hook = _spy_hook
    communicator: ApplicationCommunicator | None = None
    forwarder_task: asyncio.Task[None] | None = None
    try:
        ap_app.state.tunnel_registry.deregister(_RUNNER_ID)

        communicator = await _connect_runner_tunnel(ap_app, _RUNNER_ID)
        await _send_hello_and_wait(
            communicator,
            ap_app,
            _RUNNER_ID,
            harnesses=[_TEST_HARNESS_NAME],
        )

        async def _resolve_spec(agent_id: str) -> Any:
            return None

        new_runner_app = create_runner_app(
            process_manager=fake_pm,
            spec_resolver=_resolve_spec,
            server_client=NullServerClient(),  # type: ignore[arg-type]
        )
        forwarder_task = asyncio.create_task(
            _forward_requests_to_runner(communicator, new_runner_app),
            name="tunnel-recover-reconnect-forwarder",
        )

        try:
            await asyncio.wait_for(recovery_finished.wait(), timeout=budget(5.0))
        except TimeoutError:
            raise AssertionError(
                "Reconnect did not finish recovery of the connection containing "
                f"{wait_for_recover!r} "
                f"within 5s. recovered_calls={recovered_calls}"
            ) from None

        assert (wait_for_recover in recovered_calls) is expect_recovered, recovered_calls
        yield recovered_calls
    finally:
        runner_tunnel._run_connect_hook = real_hook
        router.client_for_session_resources = real_resolver  # type: ignore[method-assign]
        sessions_routes._ensure_runner_relay = real_ensure  # type: ignore[assignment]
        sessions_routes._ensure_runner_relay_ready = real_ensure_ready  # type: ignore[assignment]
        sessions_routes._publish_runner_recovered_status = real_recover  # type: ignore[assignment]
        if forwarder_task is not None:
            forwarder_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await forwarder_task
        if communicator is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await communicator.send_input(
                    {"type": "websocket.disconnect", "code": 1000},
                )
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
                await communicator.wait(timeout=budget(2.0))


async def _bind_failed_session(
    ap_client: httpx.AsyncClient,
    *,
    error_code: str,
    error_message: str,
) -> str:
    """Create a session, bind it to ``_RUNNER_ID`` (no relay), mark it failed.

    Binds via the store directly (like the sibling session in
    ``test_on_runner_connect_restarts_relay_via_router``) because a
    PATCH-bind would spawn a relay whose teardown races the reconnect.
    Then stamps the ``failed`` cache status + persisted
    ``last_task_error`` labels a real disconnect / task failure leaves
    behind, so the reconnect hook sees an authentic pre-recovery state.
    """
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.schemas import ErrorDetail

    create_resp = await ap_client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={
            "bundle": (
                "agent.tar.gz",
                _build_harness_agent_bundle(),
                "application/gzip",
            ),
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    session_id = create_resp.json()["session_id"]

    store = get_conversation_store()
    store.replace_runner_id(session_id, _RUNNER_ID)
    sessions_module._session_status_cache[session_id] = "failed"
    await sessions_module._persist_session_status_error_labels(
        session_id,
        ErrorDetail(code=error_code, message=error_message),
        store,
    )
    return session_id


@pytest.fixture()
def _isolated_session_status_cache() -> Iterator[None]:
    """Snapshot + clear + restore the module-global session-status cache.

    ``_session_status_cache`` lives at module scope in the sessions
    route, so it survives across tests while each test rebuilds its own
    conversation store on a fresh ``tmp_path`` DB. A prior test can leave
    entries behind (and per-test session ids can collide), which makes
    the reconnect-recovery assertions non-deterministic when the whole
    suite runs. Start each guarded test from an empty cache and restore
    the pre-test contents afterward so nothing leaks in either direction.
    """
    from omnigent.server.routes import sessions as sessions_module

    saved = dict(sessions_module._session_status_cache)
    sessions_module._session_status_cache.clear()
    try:
        yield
    finally:
        sessions_module._session_status_cache.clear()
        sessions_module._session_status_cache.update(saved)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
@pytest.mark.parametrize("lookup_result", ["missing", "error"])
async def test_on_runner_connect_retains_idle_child_status_for_disconnect(
    tunnel_three_layer_stack: _TunnelStack,
    monkeypatch: pytest.MonkeyPatch,
    lookup_result: str,
) -> None:
    """A heartbeat-only relay keeps the idle state read by the reconnect hook."""
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as sessions_module
    from tests.debug_log_helpers import capture_debug_rows

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S", 0.0
    )
    store = get_conversation_store()
    parent = store.create_conversation(runner_id=_RUNNER_ID)
    child = store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, runner_id=_RUNNER_ID
    )
    store.set_session_live_status(parent.id, "idle")
    store.set_session_live_status(child.id, "idle")
    gate = asyncio.Event()

    class QuietRunnerStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'data: {"type": "session.heartbeat"}\n\n'
            await gate.wait()
            raise ConnectionError("runner disconnected")

    get_conversation = store.get_conversation
    lookup_failed = False

    def fail_disconnect_lookup(conversation_id: str):  # type: ignore[no-untyped-def]
        nonlocal lookup_failed
        if conversation_id == child.id and not lookup_failed:
            lookup_failed = True
            if lookup_result == "error":
                raise RuntimeError("status lookup unavailable")
            return None
        return get_conversation(conversation_id)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=QuietRunnerStream())),
        base_url="http://runner",
    ) as client:
        async with _reconnect_fires_connect_hook(
            tunnel_three_layer_stack.ap_app,
            tunnel_three_layer_stack.fake_pm,
            wait_for_recover=parent.id,
            runner_client=client,
        ):
            handle = sessions_module._runner_relay_tasks[child.id]
            await asyncio.wait_for(handle.ready.wait(), timeout=budget(10.0))
            assert sessions_module._session_status_cache.get(child.id) is None
            monkeypatch.setattr(store, "get_conversation", fail_disconnect_lookup)
            with capture_debug_rows("server") as rows:
                gate.set()
                await asyncio.wait_for(handle.task, timeout=budget(10.0))

            assert lookup_failed
            assert sessions_module._session_status_cache.get(child.id) != "failed"
            refreshed = get_conversation(child.id)
            assert refreshed is not None and refreshed.live_status == "idle"
            assert sessions_module._last_task_error_from_labels(refreshed.labels) is None
            assert store.list_items(parent.id).data == []
            child_rows = [row for row in rows if row["session_id"] == child.id]
            assert not any(row["event_name"] == "session_turn_failed" for row in child_rows)
            decision = next(
                row for row in child_rows if row["event_name"] == "runner_disconnect_decision"
            )
            assert decision["level"] == "WARNING"
            assert decision["attributes"]["decision"] == "idle_no_failure"
            assert decision["attributes"]["status_source"] == "relay_snapshot"
            assert decision["attributes"]["status_lookup"] == lookup_result


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
async def test_on_runner_connect_clears_disconnect_failure_on_idle_reconnect(
    tunnel_three_layer_stack: _TunnelStack,
) -> None:
    """Reconnect-to-idle clears a persisted ``runner_disconnected`` failure.

    A transient WS blip drops and reconnects a runner whose process
    survived, with no new turn. The disconnect left the session marked
    ``failed`` with persisted ``runner_disconnected`` labels; before this
    wiring nothing cleared them until the next user message, so the
    Subagents panel kept the grey "Disconnected" dot forever. Drives a
    real tunnel reconnect (which fires ``_on_runner_connect``) and asserts
    the session leaves ``failed`` and the disconnect labels are cleared —
    WITHOUT sending any message.
    """
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as sessions_module

    ap_client = tunnel_three_layer_stack.ap_client
    ap_app = tunnel_three_layer_stack.ap_app
    fake_pm = tunnel_three_layer_stack.fake_pm

    session_id = await _bind_failed_session(
        ap_client,
        error_code="runner_disconnected",
        error_message="Runner disconnected unexpectedly.",
    )
    store = get_conversation_store()

    # Sanity: this is the exact state a real tunnel drop leaves behind.
    conv = store.get_conversation(session_id)
    assert conv is not None
    assert sessions_module._last_task_error_from_labels(conv.labels) == {
        "code": "runner_disconnected",
        "message": "Runner disconnected unexpectedly.",
    }
    assert sessions_module._session_status_cache.get(session_id) == "failed"

    try:
        # Assert INSIDE the block: the context manager's teardown closes
        # the tunnel, which re-fires ``_on_runner_disconnect`` and would
        # re-mark the session failed. We want the reconnect-recovery state.
        async with _reconnect_fires_connect_hook(ap_app, fake_pm, wait_for_recover=session_id):
            # No message was sent — the reconnect alone cleared the stale
            # disconnect failure.
            assert sessions_module._session_status_cache.get(session_id) != "failed"
            cleared = store.get_conversation(session_id)
            assert cleared is not None
            assert sessions_module._last_task_error_from_labels(cleared.labels) is None
    finally:
        sessions_module._session_status_cache.pop(session_id, None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
async def test_on_runner_connect_clears_stale_sandbox_failure(
    tunnel_three_layer_stack: _TunnelStack,
) -> None:
    """Reconnect clears a stale sandbox-launch-failed banner.

    When a managed runner takes longer than the connect timeout, the
    launch pipeline publishes ``sandbox_status = "failed"`` and caches
    it. If the runner connects afterward (slow but alive), the red
    banner must clear -- the sandbox is operational.
    """
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions.common import _session_sandbox_status_cache
    from omnigent.server.schemas import SandboxStatus

    ap_client = tunnel_three_layer_stack.ap_client
    ap_app = tunnel_three_layer_stack.ap_app
    fake_pm = tunnel_three_layer_stack.fake_pm

    session_id = await _bind_failed_session(
        ap_client,
        error_code="runner_disconnected",
        error_message="Runner disconnected unexpectedly.",
    )

    # Seed a stale sandbox failure -- the state _wait_for_managed_runner_tunnel
    # leaves behind when the runner misses its connect timeout.
    _session_sandbox_status_cache[session_id] = SandboxStatus(
        stage="failed",
        error="managed runner did not connect after launch",
    )

    try:
        async with _reconnect_fires_connect_hook(ap_app, fake_pm, wait_for_recover=session_id):
            # The reconnect must have evicted the stale sandbox failure.
            assert session_id not in _session_sandbox_status_cache
    finally:
        _session_sandbox_status_cache.pop(session_id, None)
        sessions_module._session_status_cache.pop(session_id, None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
async def test_on_runner_connect_keeps_in_flight_sandbox_launch(
    tunnel_three_layer_stack: _TunnelStack,
) -> None:
    """Reconnect must NOT short-circuit a launch that is still in flight.

    Only a cached ``failed`` stage is stale evidence. A ``provisioning`` /
    ``connecting`` entry belongs to a launch still running; an older
    runner's reconnect says nothing about it and must leave it alone.
    """
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions.common import _session_sandbox_status_cache
    from omnigent.server.schemas import SandboxStatus

    ap_client = tunnel_three_layer_stack.ap_client
    ap_app = tunnel_three_layer_stack.ap_app
    fake_pm = tunnel_three_layer_stack.fake_pm

    session_id = await _bind_failed_session(
        ap_client,
        error_code="runner_disconnected",
        error_message="Runner disconnected unexpectedly.",
    )
    _session_sandbox_status_cache[session_id] = SandboxStatus(stage="provisioning")

    try:
        async with _reconnect_fires_connect_hook(ap_app, fake_pm, wait_for_recover=session_id):
            cached = _session_sandbox_status_cache.get(session_id)
            assert cached is not None and cached.stage == "provisioning"
    finally:
        _session_sandbox_status_cache.pop(session_id, None)
        sessions_module._session_status_cache.pop(session_id, None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
async def test_on_runner_connect_no_op_when_no_sandbox_failure(
    tunnel_three_layer_stack: _TunnelStack,
) -> None:
    """Reconnect does not inject a sandbox-ready event for non-sandbox sessions."""
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions.common import _session_sandbox_status_cache

    ap_client = tunnel_three_layer_stack.ap_client
    ap_app = tunnel_three_layer_stack.ap_app
    fake_pm = tunnel_three_layer_stack.fake_pm

    session_id = await _bind_failed_session(
        ap_client,
        error_code="runner_disconnected",
        error_message="Runner disconnected unexpectedly.",
    )

    # No sandbox status seeded -- this is a laptop-host session.
    assert session_id not in _session_sandbox_status_cache

    try:
        async with _reconnect_fires_connect_hook(ap_app, fake_pm, wait_for_recover=session_id):
            # Still absent -- no spurious "ready" event published.
            assert session_id not in _session_sandbox_status_cache
    finally:
        sessions_module._session_status_cache.pop(session_id, None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
async def test_on_runner_connect_preserves_genuine_failure_on_reconnect(
    tunnel_three_layer_stack: _TunnelStack,
) -> None:
    """Reconnect must NOT erase a genuine (non-disconnect) task failure.

    A runner reconnect proves the tunnel is healthy again, which
    invalidates a benign disconnect failure — but says nothing about a
    real task error. A session that genuinely failed (a
    ``last_task_error`` code other than ``runner_disconnected``) must keep
    its ``failed`` state and error labels across the reconnect. Drives the
    real ``_on_runner_connect`` and asserts the failure survives.
    """
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as sessions_module

    ap_client = tunnel_three_layer_stack.ap_client
    ap_app = tunnel_three_layer_stack.ap_app
    fake_pm = tunnel_three_layer_stack.fake_pm

    session_id = await _bind_failed_session(
        ap_client,
        error_code="runner_error",
        error_message="Turn failed: agent raised.",
    )
    store = get_conversation_store()

    try:
        async with _reconnect_fires_connect_hook(ap_app, fake_pm, wait_for_recover=session_id):
            # The recovery helper ran (the hook called it) but self-guarded:
            # a genuine failure is not a stale disconnect, so status + labels
            # are untouched.
            assert sessions_module._session_status_cache.get(session_id) == "failed"
            survived = store.get_conversation(session_id)
            assert survived is not None
            assert sessions_module._last_task_error_from_labels(survived.labels) == {
                "code": "runner_error",
                "message": "Turn failed: agent raised.",
            }
    finally:
        sessions_module._session_status_cache.pop(session_id, None)


def _stub_connect_hook_for_pumpless_ws(ap_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ``_on_runner_connect`` from hanging on a test-owned, pump-less WS.

    The connect hook fires on every hello for a bound session: it POSTs the
    session init through the tunnel and spawns an SSE relay. Stub the router
    resolver with a client that answers 200 and the relay spawn with a no-op.
    """
    from omnigent.runner.routing import RoutedRunner
    from omnigent.server.routes import sessions as sessions_module

    class _StubResponse:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

    class _StubClient:
        async def post(self, *args: Any, **kwargs: Any) -> _StubResponse:
            return _StubResponse()

    router = ap_app.state.runner_router
    real_resolver = router.client_for_session_resources

    def _stub_resolver(conv_id: str, **kwargs: Any):  # type: ignore[no-untyped-def]
        real_routed = real_resolver(conv_id, **kwargs)
        return RoutedRunner(runner_id=real_routed.runner_id, client=_StubClient())  # type: ignore[arg-type]

    monkeypatch.setattr(router, "client_for_session_resources", _stub_resolver)

    def _stub_ensure(sid, rid, client, store=None, **kwargs):  # type: ignore[no-untyped-def]
        return None

    monkeypatch.setattr(sessions_module, "_ensure_runner_relay", _stub_ensure)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
async def test_runner_disconnect_grace_defers_failed_marking(
    tunnel_three_layer_stack: _TunnelStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tunnel drop marks sessions failed only after the reconnect grace.

    Drives a real WS disconnect for a dedicated runner whose session is
    seeded mid-turn (``running`` — offline reconciliation only fails
    interrupted turns) and asserts (a) the session is NOT failed inside
    the grace, (b) it IS failed once the grace expires with the runner
    still gone, and (c) a reconnect inside the grace suppresses the
    marking entirely.
    """
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as sessions_module

    ap_client = tunnel_three_layer_stack.ap_client
    ap_app = tunnel_three_layer_stack.ap_app

    grace = 0.4
    monkeypatch.setattr("omnigent.server.routes.sessions.RUNNER_DISCONNECT_GRACE_S", grace)
    _stub_connect_hook_for_pumpless_ws(ap_app, monkeypatch)

    create_resp = await ap_client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={
            "bundle": (
                "agent.tar.gz",
                _build_harness_agent_bundle(),
                "application/gzip",
            ),
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    session_id = create_resp.json()["session_id"]
    # Bind via the store (no relay) to a runner whose WS this test owns.
    runner_id = "runner-grace-timer"
    get_conversation_store().replace_runner_id(session_id, runner_id)
    cleared_runners: list[str] = []
    monkeypatch.setattr(
        "omnigent.server.session_live_state.clear_runner_liveness", cleared_runners.append
    )

    communicator = await _connect_runner_tunnel(ap_app, runner_id)
    await _send_hello_and_wait(communicator, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME])
    sessions_module._session_status_cache[session_id] = "running"

    reconnect_communicator: ApplicationCommunicator | None = None
    try:
        # (a) Drop the tunnel. The disconnect hook has completed by the
        # time the ASGI app exits, so the grace timer is armed — but the
        # failed flip must not have happened yet.
        await communicator.send_input({"type": "websocket.disconnect", "code": 1000})
        await communicator.wait(timeout=budget(2.0))
        assert runner_id in cleared_runners
        assert sessions_module._session_status_cache.get(session_id) != "failed", (
            "session failed immediately on disconnect — the grace window "
            "is not deferring the failed-marking"
        )

        # (b) Past the grace with the runner still gone, the marking lands.
        async def _marked_failed() -> None:
            while sessions_module._session_status_cache.get(session_id) != "failed":
                await asyncio.sleep(0.02)

        await asyncio.wait_for(_marked_failed(), timeout=grace * 10)

        # (c) Drop again, but reconnect inside the grace: no failed flip.
        communicator2 = await _connect_runner_tunnel(ap_app, runner_id)
        await _send_hello_and_wait(
            communicator2, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME]
        )
        sessions_module._session_status_cache[session_id] = "running"
        await communicator2.send_input({"type": "websocket.disconnect", "code": 1000})
        await communicator2.wait(timeout=budget(2.0))
        reconnect_communicator = await _connect_runner_tunnel(ap_app, runner_id)
        await _send_hello_and_wait(
            reconnect_communicator, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME]
        )
        await asyncio.sleep(grace * 2)
        assert sessions_module._session_status_cache.get(session_id) != "failed", (
            "reconnect inside the grace did not suppress the failed-marking"
        )
    finally:
        if reconnect_communicator is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reconnect_communicator.send_input(
                    {"type": "websocket.disconnect", "code": 1000},
                )
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await reconnect_communicator.wait(timeout=budget(2.0))
        sessions_module._session_status_cache.pop(session_id, None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
@pytest.mark.parametrize("reconnect_during_lookup", [True, False])
async def test_runner_disconnect_rechecks_tunnel_after_session_lookup(
    tunnel_three_layer_stack: _TunnelStack,
    monkeypatch: pytest.MonkeyPatch,
    reconnect_during_lookup: bool,
) -> None:
    """A slow offline lookup must not fail a runner that reconnected meanwhile."""
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as sessions_module

    ap_app = tunnel_three_layer_stack.ap_app
    monkeypatch.setattr(sessions_module, "RUNNER_DISCONNECT_GRACE_S", 0.01)
    _stub_connect_hook_for_pumpless_ws(ap_app, monkeypatch)
    response = await tunnel_three_layer_stack.ap_client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={"bundle": ("agent.tar.gz", _build_harness_agent_bundle(), "application/gzip")},
    )
    assert response.status_code == 201, response.text
    session_id = response.json()["session_id"]
    runner_id = "runner-reconnect-during-offline-lookup"
    store = get_conversation_store()
    store.replace_runner_id(session_id, runner_id)
    communicator = await _connect_runner_tunnel(ap_app, runner_id)
    await _send_hello_and_wait(communicator, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME])
    sessions_module._session_status_cache[session_id] = "running"

    lookup_started = threading.Event()
    release_lookup = threading.Event()
    real_lookup = store.list_conversations_by_runner_id

    def delayed_lookup(lookup_runner_id: str):  # type: ignore[no-untyped-def]
        rows = real_lookup(lookup_runner_id)
        # Hold only the disconnect read; the real reconnect hook may read too.
        if lookup_runner_id == runner_id and not lookup_started.is_set():
            lookup_started.set()
            if not release_lookup.wait(timeout=budget(10.0)):
                raise TimeoutError("offline lookup was never released")
        return rows

    monkeypatch.setattr(store, "list_conversations_by_runner_id", delayed_lookup)
    reconnect: ApplicationCommunicator | None = None
    try:
        await communicator.send_input({"type": "websocket.disconnect", "code": 1006})
        await communicator.wait(timeout=budget(2.0))
        assert await asyncio.to_thread(lookup_started.wait, budget(5.0))
        grace_task = next(
            task
            for task in asyncio.all_tasks()
            if task.get_name() == f"runner-disconnect-grace-{runner_id}"
        )
        if reconnect_during_lookup:
            reconnect = await _connect_runner_tunnel(ap_app, runner_id)
            await _send_hello_and_wait(
                reconnect, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME]
            )
            assert ap_app.state.tunnel_registry.get(runner_id) is not None
        release_lookup.set()
        await asyncio.wait_for(asyncio.shield(grace_task), timeout=budget(5.0))
        expected = "running" if reconnect_during_lookup else "failed"
        assert sessions_module._session_status_cache[session_id] == expected
        conv = store.get_conversation(session_id)
        assert conv is not None
        error = sessions_module._last_task_error_from_labels(conv.labels)
        if reconnect_during_lookup:
            assert error is None
        else:
            assert error is not None and error["code"] == "runner_disconnected"
    finally:
        release_lookup.set()
        if reconnect is not None:
            await reconnect.send_input({"type": "websocket.disconnect", "code": 1000})
            await reconnect.wait(timeout=budget(2.0))
        sessions_module._session_status_cache.pop(session_id, None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
@pytest.mark.parametrize("idle_shutdown", [True, False])
async def test_runner_idle_shutdown_settles_stale_running_session(
    tunnel_three_layer_stack: _TunnelStack,
    monkeypatch: pytest.MonkeyPatch,
    idle_shutdown: bool,
) -> None:
    """A runner that closes for its idle watchdog settles a stale turn to idle.

    The idle watchdog exits only after the runner found no active work, so a
    session still cached ``running`` was not interrupted. A plain clean close
    carries no such attestation and still fails the turn.
    """
    from omnigent.runner.transports.ws_tunnel.frames import RUNNER_IDLE_SHUTDOWN_CLOSE_REASON
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as sessions_module

    ap_app = tunnel_three_layer_stack.ap_app
    monkeypatch.setattr(sessions_module, "RUNNER_DISCONNECT_GRACE_S", 0.01)
    _stub_connect_hook_for_pumpless_ws(ap_app, monkeypatch)
    response = await tunnel_three_layer_stack.ap_client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={"bundle": ("agent.tar.gz", _build_harness_agent_bundle(), "application/gzip")},
    )
    assert response.status_code == 201, response.text
    session_id = response.json()["session_id"]
    runner_id = "runner-idle-shutdown"
    store = get_conversation_store()
    store.replace_runner_id(session_id, runner_id)
    communicator = await _connect_runner_tunnel(ap_app, runner_id)
    await _send_hello_and_wait(communicator, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME])
    sessions_module._session_status_cache[session_id] = "running"
    store.set_session_live_status(session_id, "running")
    try:
        await communicator.send_input(
            {
                "type": "websocket.disconnect",
                "code": 1000,
                "reason": RUNNER_IDLE_SHUTDOWN_CLOSE_REASON if idle_shutdown else "",
            }
        )
        await communicator.wait(timeout=budget(2.0))
        grace_task = next(
            task
            for task in asyncio.all_tasks()
            if task.get_name() == f"runner-disconnect-grace-{runner_id}"
        )
        await asyncio.wait_for(asyncio.shield(grace_task), timeout=budget(5.0))
        conv = store.get_conversation(session_id)
        assert conv is not None
        error = sessions_module._last_task_error_from_labels(conv.labels)
        if idle_shutdown:
            assert sessions_module._session_status_cache[session_id] == "idle"
            assert conv.live_status == "idle"
            assert error is None
            assert session_id not in sessions_module._intentional_stop_sessions
        else:
            assert sessions_module._session_status_cache[session_id] == "failed"
            assert error is not None and error["code"] == "runner_disconnected"
    finally:
        sessions_module._session_status_cache.pop(session_id, None)
        sessions_module._intentional_stop_sessions.pop(session_id, None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
@pytest.mark.parametrize("idle_shutdown", [True, False])
async def test_runner_idle_shutdown_marks_relay_bound_sessions_before_the_grace(
    tunnel_three_layer_stack: _TunnelStack,
    monkeypatch: pytest.MonkeyPatch,
    idle_shutdown: bool,
) -> None:
    """A relay decides at the same deadline as the grace timer, so it is marked at disconnect."""
    from types import SimpleNamespace

    from omnigent.runner.transports.ws_tunnel.frames import RUNNER_IDLE_SHUTDOWN_CLOSE_REASON
    from omnigent.server.routes import sessions as sessions_module

    ap_app = tunnel_three_layer_stack.ap_app
    # Long enough that only the disconnect hook, not the grace sweep, can mark.
    monkeypatch.setattr(sessions_module, "RUNNER_DISCONNECT_GRACE_S", 60.0)
    _stub_connect_hook_for_pumpless_ws(ap_app, monkeypatch)
    runner_id = "runner-idle-shutdown-relay"
    session_id = "relay-bound-idle-shutdown"
    communicator = await _connect_runner_tunnel(ap_app, runner_id)
    await _send_hello_and_wait(communicator, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME])
    sessions_module._runner_relay_tasks[session_id] = SimpleNamespace(  # type: ignore[assignment]
        runner_id=runner_id
    )
    sessions_module._session_status_cache[session_id] = "running"
    try:
        await communicator.send_input(
            {
                "type": "websocket.disconnect",
                "code": 1000,
                "reason": RUNNER_IDLE_SHUTDOWN_CLOSE_REASON if idle_shutdown else "",
            }
        )
        await communicator.wait(timeout=budget(2.0))

        marked = sessions_module._intentional_stop_sessions.get(session_id)
        assert marked == (runner_id if idle_shutdown else None)
    finally:
        for task in asyncio.all_tasks():
            if task.get_name() == f"runner-disconnect-grace-{runner_id}":
                task.cancel()
        sessions_module._runner_relay_tasks.pop(session_id, None)
        sessions_module._session_status_cache.pop(session_id, None)
        sessions_module._intentional_stop_sessions.pop(session_id, None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
@pytest.mark.parametrize("foreign_write", [True, False])
async def test_runner_disconnect_grace_spares_runner_live_on_another_replica(
    tunnel_three_layer_stack: _TunnelStack,
    monkeypatch: pytest.MonkeyPatch,
    foreign_write: bool,
) -> None:
    """A dropped runner that re-tunnelled to another replica is not failed.

    This replica's registry only knows its own tunnels. When the runner's
    row carries a fresh ``runner_last_seen`` newer than this replica's own
    last stamp, another replica wrote it — the runner is live there, so the
    grace timer must leave the mid-turn session alone.
    """

    from omnigent.runtime import get_conversation_store
    from omnigent.server import disconnect_evidence, session_live_state
    from omnigent.server.routes import sessions as sessions_module

    ap_client = tunnel_three_layer_stack.ap_client
    ap_app = tunnel_three_layer_stack.ap_app

    grace = 0.4
    monkeypatch.setattr("omnigent.server.routes.sessions.RUNNER_DISCONNECT_GRACE_S", grace)
    _stub_connect_hook_for_pumpless_ws(ap_app, monkeypatch)

    create_resp = await ap_client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={
            "bundle": (
                "agent.tar.gz",
                _build_harness_agent_bundle(),
                "application/gzip",
            ),
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    session_id = create_resp.json()["session_id"]
    runner_id = "runner-live-elsewhere"
    store = get_conversation_store()
    store.replace_runner_id(session_id, runner_id)
    # No pinning: the real recorder tracks this replica's own last stamp, so
    # only a strictly newer row stamp reads as another replica's write. A
    # reference pinned in the past would let the hello's own stamp qualify
    # and prove nothing.

    communicator = await _connect_runner_tunnel(ap_app, runner_id)
    await _send_hello_and_wait(communicator, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME])
    sessions_module._session_status_cache[session_id] = "running"
    sessions_module._session_active_response_cache[session_id] = "response-live-elsewhere"
    lookup_started = threading.Event()
    release_lookup = threading.Event()
    real_lookup = store.list_conversations_by_runner_id

    def lookup_after_liveness_write(lookup_runner_id: str):  # type: ignore[no-untyped-def]
        if lookup_runner_id == runner_id:
            lookup_started.set()
            if not release_lookup.wait(timeout=budget(10.0)):
                raise TimeoutError("disconnect lookup was never released")
        return real_lookup(lookup_runner_id)

    monkeypatch.setattr(store, "list_conversations_by_runner_id", lookup_after_liveness_write)
    try:
        await communicator.send_input({"type": "websocket.disconnect", "code": 1000})
        await communicator.wait(timeout=budget(2.0))
        assert await asyncio.to_thread(lookup_started.wait, budget(5.0))
        grace_task = next(
            task
            for task in asyncio.all_tasks()
            if task.get_name() == f"runner-disconnect-grace-{runner_id}"
        )
        # Let this replica's own disconnect-time liveness write land first,
        # then stamp the row the way the replica now holding the tunnel does.
        await asyncio.wait_for(
            asyncio.wrap_future(session_live_state.submit("drain_runner_liveness", lambda: None)),
            timeout=budget(5.0),
        )
        if foreign_write:
            own = session_live_state.last_liveness_stamp(runner_id)
            assert own is not None, "the hello did not record this replica's own stamp"
            store.touch_runner_liveness([runner_id], own + 1)
        release_lookup.set()
        await asyncio.wait_for(asyncio.shield(grace_task), timeout=budget(5.0))
        cached = sessions_module._session_status_cache.get(session_id)
        # A later return here must not blame a lost turn on the drop the runner recovered from.
        reconnect_drop = disconnect_evidence.recent_runner_drop(
            runner_id, since=0.0, include_handoffs=False
        )
        if foreign_write:
            assert cached is None, (
                f"a runner live on another replica left stale local state {cached!r}"
            )
            assert sessions_module._session_active_response_cache.get(session_id) is None
            assert reconnect_drop is None
        else:
            # Control: with no foreign stamp the same setup must fail the turn,
            # proving the foreign write, not the setup, spares the session.
            assert cached == "failed", f"expected the grace timer to fail the turn, got {cached!r}"
            assert reconnect_drop is not None
    finally:
        release_lookup.set()
        sessions_module._session_status_cache.pop(session_id, None)
        sessions_module._session_active_response_cache.pop(session_id, None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
async def test_server_initiated_close_never_fails_the_turn(
    tunnel_three_layer_stack: _TunnelStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tunnel THIS server closed (code 1012) leaves the mid-turn session alone.

    A deploy shuts the server down: uvicorn closes every runner tunnel with
    close code 1012 and stops listening, so no runner can re-register inside
    the grace even though all of them are alive. The grace timer must read
    that close as the server's own shutdown and skip the offline-marking —
    no ``failed`` status, no ``runner_disconnected`` labels. The heartbeat
    remains fresh so a replacement server cannot settle the turn as orphaned
    while its surviving runner reconnects.
    """
    from omnigent.runtime import get_conversation_store
    from omnigent.server import session_live_state, shutdown_state
    from omnigent.server.routes import sessions as sessions_module

    ap_client = tunnel_three_layer_stack.ap_client
    ap_app = tunnel_three_layer_stack.ap_app

    grace = 0.4
    monkeypatch.setattr("omnigent.server.routes.sessions.RUNNER_DISCONNECT_GRACE_S", grace)
    _stub_connect_hook_for_pumpless_ws(ap_app, monkeypatch)

    create_resp = await ap_client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={
            "bundle": (
                "agent.tar.gz",
                _build_harness_agent_bundle(),
                "application/gzip",
            ),
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    session_id = create_resp.json()["session_id"]
    runner_id = "runner-server-close"
    store = get_conversation_store()
    store.replace_runner_id(session_id, runner_id)
    cleared_runners: list[str] = []
    monkeypatch.setattr(session_live_state, "clear_runner_liveness", cleared_runners.append)
    touched_runners: list[str] = []
    monkeypatch.setattr(session_live_state, "touch_runner_liveness", touched_runners.extend)

    communicator = await _connect_runner_tunnel(ap_app, runner_id)
    await _send_hello_and_wait(communicator, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME])
    sessions_module._session_status_cache[session_id] = "running"
    touched_runners.clear()
    try:
        await communicator.send_input({"type": "websocket.disconnect", "code": 1012})
        await communicator.wait(timeout=budget(2.0))
        assert shutdown_state.server_shutting_down(), "a 1012 close did not mark server shutdown"
        assert runner_id not in cleared_runners
        assert runner_id in touched_runners

        # Well past the grace: the timer has fired and must have skipped the marking.
        await asyncio.sleep(grace * 3)
        assert sessions_module._session_status_cache.get(session_id) == "running"
        conv = store.get_conversation(session_id)
        assert conv is not None
        assert sessions_module._last_task_error_from_labels(conv.labels) is None
    finally:
        shutdown_state.reset_for_tests()
        sessions_module._session_status_cache.pop(session_id, None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
async def test_server_retired_tunnel_never_fails_the_turn(
    tunnel_three_layer_stack: _TunnelStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tunnel THIS server retired for the runner to reconnect leaves the turn alone.

    Retiring through the registry closes the socket with 1001 while the server
    stays up, so no shutdown mark is set. The runner usually re-tunnels to
    another replica, which then owns the turn: this replica must record the
    handoff, keep the liveness stamp, and skip the offline-marking once the
    grace runs out. The mark clears when the runner tunnels back here.
    """
    from omnigent.runtime import get_conversation_store
    from omnigent.server import session_live_state, shutdown_state
    from omnigent.server.routes import sessions as sessions_module
    from tests._helpers.polling import poll_until_async

    ap_client = tunnel_three_layer_stack.ap_client
    ap_app = tunnel_three_layer_stack.ap_app

    grace = 0.4
    monkeypatch.setattr("omnigent.server.routes.sessions.RUNNER_DISCONNECT_GRACE_S", grace)
    _stub_connect_hook_for_pumpless_ws(ap_app, monkeypatch)

    create_resp = await ap_client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={
            "bundle": (
                "agent.tar.gz",
                _build_harness_agent_bundle(),
                "application/gzip",
            ),
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    session_id = create_resp.json()["session_id"]
    runner_id = "runner-server-retired"
    store = get_conversation_store()
    store.replace_runner_id(session_id, runner_id)
    cleared_runners: list[str] = []
    monkeypatch.setattr(session_live_state, "clear_runner_liveness", cleared_runners.append)
    touched_runners: list[str] = []
    monkeypatch.setattr(session_live_state, "touch_runner_liveness", touched_runners.extend)

    communicator = await _connect_runner_tunnel(ap_app, runner_id)
    await _send_hello_and_wait(communicator, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME])
    sessions_module._session_status_cache[session_id] = "running"
    touched_runners.clear()
    reconnect_communicator: ApplicationCommunicator | None = None
    try:
        assert ap_app.state.tunnel_registry.deregister(runner_id) is not None

        async def _disconnect_hook_ran() -> None:
            while runner_id not in touched_runners and runner_id not in cleared_runners:
                await asyncio.sleep(0.02)

        await asyncio.wait_for(_disconnect_hook_ran(), timeout=budget(2.0))
        assert shutdown_state.runner_handoff_reason(runner_id) == "tunnel_retired"
        assert not shutdown_state.server_shutting_down()
        assert runner_id not in cleared_runners
        assert runner_id in touched_runners

        # Well past the grace: the timer has fired and must have skipped the marking.
        await asyncio.sleep(grace * 3)
        assert sessions_module._session_status_cache.get(session_id) == "running"
        conv = store.get_conversation(session_id)
        assert conv is not None
        assert sessions_module._last_task_error_from_labels(conv.labels) is None

        reconnect_communicator = await _connect_runner_tunnel(ap_app, runner_id)
        await _send_hello_and_wait(
            reconnect_communicator, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME]
        )
        # Registration precedes the reconnect callback that clears the handoff.
        await poll_until_async(
            lambda: shutdown_state.runner_handoff_reason(runner_id) is None,
            timeout_s=budget(2.0),
        )
        assert shutdown_state.runner_handoff_reason(runner_id) is None
    finally:
        shutdown_state.reset_for_tests()
        with contextlib.suppress(asyncio.TimeoutError, Exception):
            await communicator.wait(timeout=budget(2.0))
        if reconnect_communicator is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reconnect_communicator.send_input(
                    {"type": "websocket.disconnect", "code": 1000},
                )
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await reconnect_communicator.wait(timeout=budget(2.0))
        sessions_module._session_status_cache.pop(session_id, None)


# TODO: factor ``FakeProcessManager`` and ``_build_harness_agent_bundle``
# out of ``test_sessions_three_layer.py`` + this file into a shared
# ``_three_layer_helpers.py`` module once a third caller arrives. Kept
# duplicated for now to keep this PR scoped to fixture + tests only.


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
async def test_on_runner_disconnect_spares_idle_sessions_and_labels_interrupted_ones(
    tunnel_three_layer_stack: _TunnelStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real tunnel drop fails only the mid-turn session, with its cause.

    Sub-agents ride their parent's runner, so ``_on_runner_disconnect``
    sees every session bound to it. It used to mark them all ``failed``
    with no ``ErrorDetail``, which painted finished sub-agents red and
    left a failure the UI could not tell from a real one (and that
    ``_publish_runner_recovered_status`` could not clear, since it
    matches on the disconnect code). Drives a genuine WS close on a
    dedicated runner and asserts the idle session is untouched while the
    running one carries ``runner_disconnected``.
    """
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as sessions_module

    ap_client = tunnel_three_layer_stack.ap_client
    ap_app = tunnel_three_layer_stack.ap_app
    runner_id = "runner-offline-reconcile-test"

    # Shrink the reconnect grace so the deferred reconciliation lands
    # within the test's wait window.
    monkeypatch.setattr("omnigent.server.routes.sessions.RUNNER_DISCONNECT_GRACE_S", 0.05)

    communicator = await _connect_runner_tunnel(ap_app, runner_id)
    await _send_hello_and_wait(
        communicator,
        ap_app,
        runner_id,
        harnesses=[_TEST_HARNESS_NAME],
    )

    store = get_conversation_store()
    session_ids: list[str] = []
    for _ in range(2):
        create_resp = await ap_client.post(
            "/v1/sessions",
            data={"metadata": json.dumps({})},
            files={
                "bundle": (
                    "agent.tar.gz",
                    _build_harness_agent_bundle(),
                    "application/gzip",
                ),
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        session_id = create_resp.json()["session_id"]
        # Bind through the store (not a PATCH) so no relay spawns: this test
        # is about the app-level fan-out, and a relay would also react to the
        # close, making the assertion ambiguous about which path ran.
        store.replace_runner_id(session_id, runner_id)
        session_ids.append(session_id)

    running_id, idle_id = session_ids
    sessions_module._session_status_cache[running_id] = "running"
    sessions_module._session_status_cache[idle_id] = "idle"

    try:
        await communicator.send_input({"type": "websocket.disconnect", "code": 1006})

        async def _hook_ran() -> None:
            # The hook publishes the status first and persists the labels on
            # a later await, so wait for the labels — the end state asserted
            # below — instead of the status flip that precedes them.
            while True:
                conv = store.get_conversation(running_id)
                if conv is not None and sessions_module._last_task_error_from_labels(conv.labels):
                    return
                await asyncio.sleep(0.01)

        await asyncio.wait_for(_hook_ran(), timeout=budget(5.0))
        assert sessions_module._session_status_cache.get(running_id) == "failed"

        # The interrupted turn is failed AND carries the cause, so the client
        # renders a recoverable "Disconnected" and recovery can clear it.
        running_conv = store.get_conversation(running_id)
        assert running_conv is not None
        assert sessions_module._last_task_error_from_labels(running_conv.labels) == {
            "code": "runner_disconnected",
            "message": "Runner disconnected unexpectedly.",
        }

        # The idle session had no turn to fail: status and labels untouched.
        assert sessions_module._session_status_cache.get(idle_id) == "idle"
        idle_conv = store.get_conversation(idle_id)
        assert idle_conv is not None
        assert sessions_module._last_task_error_from_labels(idle_conv.labels) is None
    finally:
        with contextlib.suppress(asyncio.TimeoutError, Exception):
            await communicator.wait(timeout=budget(2.0))
        for session_id in session_ids:
            sessions_module._session_status_cache.pop(session_id, None)


def _drain_session_live_state() -> None:
    """Block until every live-state write queued so far has run."""
    from omnigent.server import session_live_state

    drained = threading.Event()
    session_live_state.submit("test-drain", drained.set)
    assert drained.wait(5.0), "session live-state worker did not drain"


def _runner_last_seen(session_id: str) -> int | None:
    """Read the session's persisted ``runner_last_seen`` stamp."""
    from omnigent.runtime import get_conversation_store

    connectivity = get_conversation_store().get_session_connectivity([session_id])
    return connectivity[session_id].runner_last_seen


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
async def test_server_initiated_close_keeps_runner_liveness_stamp(
    tunnel_three_layer_stack: _TunnelStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tunnel THIS server closed (code 1012) leaves ``runner_last_seen`` intact.

    A genuine drop clears the stamp so other replicas flip the runner offline
    at once. A server closing tunnels on its own way down must not: the runner
    is alive and re-tunnels to the replacement replica, whose orphan backstop
    would read a cleared stamp as a dead runner and settle the runner's
    mid-turn sessions to ``idle`` before it reconnects.
    """
    from omnigent.runtime import get_conversation_store
    from omnigent.server import shutdown_state

    ap_client = tunnel_three_layer_stack.ap_client
    ap_app = tunnel_three_layer_stack.ap_app

    shutdown_state.reset_for_tests()
    monkeypatch.setattr("omnigent.server.routes.sessions.RUNNER_DISCONNECT_GRACE_S", 0.4)
    _stub_connect_hook_for_pumpless_ws(ap_app, monkeypatch)

    create_resp = await ap_client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={
            "bundle": (
                "agent.tar.gz",
                _build_harness_agent_bundle(),
                "application/gzip",
            ),
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    session_id = create_resp.json()["session_id"]
    runner_id = "runner-server-close-stamp"
    get_conversation_store().replace_runner_id(session_id, runner_id)

    try:
        # Baseline: a genuine drop clears the stamp the connect hook wrote.
        communicator = await _connect_runner_tunnel(ap_app, runner_id)
        await _send_hello_and_wait(communicator, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME])
        _drain_session_live_state()
        assert _runner_last_seen(session_id) is not None
        await communicator.send_input({"type": "websocket.disconnect", "code": 1006})
        await communicator.wait(timeout=budget(2.0))
        _drain_session_live_state()
        assert _runner_last_seen(session_id) is None

        # Server-initiated close: the reconnect re-stamps and the close keeps it.
        communicator = await _connect_runner_tunnel(ap_app, runner_id)
        await _send_hello_and_wait(communicator, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME])
        _drain_session_live_state()
        assert _runner_last_seen(session_id) is not None
        await communicator.send_input({"type": "websocket.disconnect", "code": 1012})
        await communicator.wait(timeout=budget(2.0))
        assert shutdown_state.server_shutting_down(), "a 1012 close did not mark server shutdown"
        _drain_session_live_state()
        assert _runner_last_seen(session_id) is not None
    finally:
        shutdown_state.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
async def test_patch_rebind_stamps_runner_liveness(
    tunnel_three_layer_stack: _TunnelStack,
) -> None:
    """Binding a session to an already-connected runner stamps ``runner_last_seen``.

    The connect hook stamps only the sessions bound when the tunnel opened,
    and the ping loop refreshes them every 30s. A session bound in between
    would carry no stamp until that next ping, so a server recycle inside the
    window would let the replacement replica's orphan backstop settle its
    turn to ``idle``. The runner acknowledging the session's relay stream is
    the moment it provably rides a live tunnel, so that stamps too.
    """
    ap_client = tunnel_three_layer_stack.ap_client

    create_resp = await ap_client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={
            "bundle": (
                "agent.tar.gz",
                _build_harness_agent_bundle(),
                "application/gzip",
            ),
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    session_id = create_resp.json()["session_id"]
    assert _runner_last_seen(session_id) is None

    patch_resp = await ap_client.patch(
        f"/v1/sessions/{session_id}",
        json={"runner_id": _RUNNER_ID},
    )
    assert patch_resp.status_code == 200, patch_resp.text

    _drain_session_live_state()
    assert _runner_last_seen(session_id) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_code", ["runner_disconnected", "runner_failed_to_start", "runner_process_crash"]
)
@pytest.mark.parametrize("child_runner", ["previous-runner", _RUNNER_ID])
@pytest.mark.parametrize("fail_first", [None, "parent", "child"])
async def test_parent_reconnect_restores_interrupted_child_on_old_runner(
    tunnel_three_layer_stack: Any,
    _isolated_session_status_cache: None,
    error_code: str,
    child_runner: str,
    fail_first: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Parent recovery resumes children regardless of binding or database row order."""
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as sessions_routes
    from omnigent.server.schemas import ErrorDetail

    ap_client = tunnel_three_layer_stack.ap_client
    ap_app = tunnel_three_layer_stack.ap_app
    fake_pm = tunnel_three_layer_stack.fake_pm
    parent_id = await _bind_failed_session(
        ap_client, error_code="runner_disconnected", error_message="Disconnected"
    )
    store = get_conversation_store()
    parent = store.get_conversation(parent_id)
    assert parent is not None
    child = store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent_id,
        agent_id=parent.agent_id,
        runner_id=child_runner,
        sub_agent_name="worker",
    )
    finished = store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent_id,
        agent_id=parent.agent_id,
        runner_id=child_runner,
        sub_agent_name="worker",
    )
    store.set_session_live_status(child.id, "failed")
    store.set_session_live_status(finished.id, "idle")
    sessions_routes._session_status_cache[child.id] = "failed"
    await sessions_routes._persist_session_status_error_labels(
        child.id, ErrorDetail(code=error_code, message="Disconnected"), store
    )
    list_bound = store.list_conversations_by_runner_id
    monkeypatch.setattr(
        store,
        "list_conversations_by_runner_id",
        lambda runner: sorted(list_bound(runner), key=lambda row: row.id == parent_id),
    )
    initializer = ap_app.state.runner_session_initializer
    initialize = initializer.initialize
    resumed = []
    calls = []
    failed_once = False
    retry_client = None

    async def record_init(conv: Any, client: Any, **kwargs: Any) -> Any:
        nonlocal failed_once, retry_client
        retry_client = client
        calls.append((conv.id, bool(kwargs.get("resume_interrupted_turn"))))
        if not failed_once and conv.id == {"parent": parent_id, "child": child.id}.get(fail_first):
            failed_once = True
            return httpx.Response(500, request=httpx.Request("POST", "http://runner/v1/sessions"))
        if kwargs.get("resume_interrupted_turn"):
            resumed.append(conv.id)
        return await initialize(conv, client, **kwargs)

    monkeypatch.setattr(initializer, "initialize", record_init)
    async with _reconnect_fires_connect_hook(
        ap_app,
        fake_pm,
        wait_for_recover=parent_id,
        expect_recovered=fail_first != "parent",
    ) as recovered:
        if fail_first:
            assert failed_once
            assert child.id not in resumed
            assert (child.id, False) not in calls
            assert sessions_routes._session_status_cache[child.id] == "failed"
            # Retry while the parent runner is already connected must restore children.
            from omnigent.server.routes.sessions import routes_events

            monkeypatch.setattr(
                routes_events, "_get_runner_client", AsyncMock(return_value=retry_client)
            )
            response = await ap_client.post(
                f"/v1/sessions/{parent_id}/events",
                json={"type": "retry_session", "data": {}},
            )
            assert response.status_code == 202, response.text
        assert child.id in resumed
        assert child.id not in recovered
        assert sessions_routes._session_status_cache[child.id] == "failed"
        assert (
            store.get_conversation(child.id).labels.get("omnigent.last_task_error_code")
            == error_code
        )
        assert store.get_conversation(child.id).runner_id == _RUNNER_ID
        assert store.get_conversation(finished.id).runner_id == child_runner


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
@pytest.mark.parametrize(
    "scenario",
    [
        "reconnect",
        "expired",
        "host_back_without_runner",
        "host_back_relaunched",
        "host_back_launch_refused",
        "host_back_stopped_before_relaunch",
        "host_back_rebound_before_relaunch",
        "remote_idle_during_hold",
        "remote_failed_during_hold",
        "new_turn_during_hold",
        "stale_idle_during_hold",
        "queued_status_during_hold",
        "relay_cleanup_expired",
        "relay_cleanup_host_back_relaunched",
        "relay_replaced_during_hold",
        "relay_advanced_during_hold",
        "snapshot_unreadable",
        "batched_snapshot",
        "unreadable",
        "host_online",
        "host_flaps_reconnect",
        "host_flaps_back_without_runner",
        "host_flaps_expired",
        "host_back_unreadable",
        "cancelled",
        "shutdown",
    ],
)
async def test_runner_disconnect_holds_turn_while_host_offline(
    tunnel_three_layer_stack: _TunnelStack,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    """A mid-turn session whose host went offline waits for it instead of failing.

    A sleeping laptop takes its runner along and resumes the turn on wake, so
    the turn fails only when the hold expires or the host returns without its
    runner. An unreadable host row mid-hold keeps holding. A host that stayed
    online fails the turn at the grace, as before.
    """
    from omnigent.entities import MessageData, NewConversationItem
    from omnigent.host.frames import (
        HostHelloFrame,
        HostLaunchRunnerFrame,
        HostStopRunnerFrame,
        decode_host_frame,
    )
    from omnigent.runner.identity import token_bound_runner_id
    from omnigent.runtime import get_conversation_store
    from omnigent.server import app as server_app
    from omnigent.server import session_live_state
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions.common import _RelayHandle
    from tests._helpers.polling import poll_until_async

    remove_relay = scenario.startswith("relay_cleanup_")
    unreadable_snapshot = scenario == "snapshot_unreadable"
    batched_snapshot = scenario == "batched_snapshot"
    if remove_relay:
        scenario = scenario.removeprefix("relay_cleanup_")
    elif unreadable_snapshot:
        scenario = "expired"
    elif batched_snapshot:
        scenario = "reconnect"
    newer_owner_scenarios = {
        "new_turn_during_hold",
        "relay_replaced_during_hold",
        "relay_advanced_during_hold",
    }
    relay_tasks: list[asyncio.Task[None]] = []
    ap_app = tunnel_three_layer_stack.ap_app
    real_resolver = ap_app.state.runner_router.client_for_session_resources
    real_ensure_relay = sessions_module._ensure_runner_relay
    local_host_return = scenario in {
        "host_back_relaunched",
        "host_back_launch_refused",
        "host_back_stopped_before_relaunch",
        "host_back_rebound_before_relaunch",
    }
    grace = 0.2
    hold = {"expired": 1.0, "host_flaps_expired": 1.5}.get(scenario, 30.0)
    finite_hold = scenario in {"expired", "host_flaps_expired"}
    monkeypatch.setattr(sessions_module, "RUNNER_DISCONNECT_GRACE_S", grace)
    monkeypatch.setattr(sessions_module, "HOST_OFFLINE_HOLD_S", hold)
    monkeypatch.setattr(sessions_module, "HOST_OFFLINE_RECHECK_S", 0.05)
    _stub_connect_hook_for_pumpless_ws(ap_app, monkeypatch)
    host_checks: list[str] = []
    # What the host row reads: offline, back online, or unreadable.
    host_row: list[bool | None] = [scenario != "host_online"]

    async def scripted_host_row_offline(host_store: object, host_id: str) -> bool | None:
        host_checks.append(host_id)
        return host_row[0]

    async def _host_checked(times: int) -> None:
        # The hold re-checks the host every HOST_OFFLINE_RECHECK_S.
        target = len(host_checks) + times
        while len(host_checks) < target:
            await asyncio.sleep(0.01)

    monkeypatch.setattr(sessions_module, "_host_row_offline", scripted_host_row_offline)
    relaunched_session_ids: list[str] = []
    relaunch_finished = asyncio.Event()
    recovery_finished = asyncio.Event()
    executed_turns: list[str] = []
    host_task: asyncio.Task[None] | None = None
    forwarder_task: asyncio.Task[None] | None = None
    host_conn = None
    status_write_started = threading.Event()
    release_status_write = threading.Event()

    response = await tunnel_three_layer_stack.ap_client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={"bundle": ("agent.tar.gz", _build_harness_agent_bundle(), "application/gzip")},
    )
    assert response.status_code == 201, response.text
    session_id = response.json()["session_id"]
    runner_id = f"runner-host-offline-{scenario}"
    host_id = "0123456789abcdef0123456789abcdef"
    hold_now = 0.0
    within_grace_recheck = asyncio.Event()
    # Hold deadlines follow the scripted clock, so a slow event loop cannot expire them.
    scripted_clock = local_host_return or finite_hold
    if scripted_clock:
        hold_loop = SimpleNamespace(time=lambda: hold_now)
        monkeypatch.setattr(
            server_app,
            "asyncio",
            SimpleNamespace(**(vars(asyncio) | {"get_running_loop": lambda: hold_loop})),
        )
    if local_host_return:
        registry = ap_app.state.tunnel_registry
        wait_for_runner = registry.wait_for_runner

        async def observe_hold_recheck(waiting_runner_id: str, *, timeout_s: float) -> Any:
            if waiting_runner_id == runner_id and hold_now == grace / 2:
                within_grace_recheck.set()
            return await wait_for_runner(waiting_runner_id, timeout_s=timeout_s)

        monkeypatch.setattr(registry, "wait_for_runner", observe_hold_recheck)
    store = get_conversation_store()
    store.replace_runner_id(session_id, runner_id)
    store.set_host_id(session_id, host_id, workspace="/tmp/host-offline")
    snapshot_ids = {session_id}
    if batched_snapshot:
        monkeypatch.setattr(server_app, "_HOST_HOLD_SNAPSHOT_BATCH_SIZE", 2)
        for _ in range(4):
            extra = store.create_conversation(runner_id=runner_id)
            store.set_host_id(extra.id, host_id, workspace="/tmp/host-offline")
            store.set_session_live_status(extra.id, "running")
            sessions_module._session_status_cache[extra.id] = "running"
            snapshot_ids.add(extra.id)
    if scenario.endswith("_during_hold"):
        store.set_session_live_status(
            session_id,
            "idle"
            if scenario in {"stale_idle_during_hold", "queued_status_during_hold"}
            else "running",
        )
        store.set_background_work_running(session_id, True, runner_id=runner_id)
    if scenario == "host_back_relaunched":
        original_input = store.append(
            session_id,
            [
                NewConversationItem(
                    type="message",
                    response_id="held-turn",
                    stable_id="a" * 32,
                    data=MessageData(
                        role="user", content=[{"type": "input_text", "text": "old work"}]
                    ),
                )
            ],
        )[0]
        real_run_turn = _EchoHarness.run_turn

        async def record_turn(self: Any, request: Any, ctx: Any) -> None:
            executed_turns.append(ctx.response_id)
            await real_run_turn(self, request, ctx)

        monkeypatch.setattr(_EchoHarness, "run_turn", record_turn)

    if scenario.endswith("_before_relaunch"):
        real_mark_offline = sessions_module._mark_runner_sessions_offline

        async def settle_then_change_owner(*args: Any, **kwargs: Any) -> None:
            await real_mark_offline(*args, **kwargs)
            if scenario == "host_back_stopped_before_relaunch":
                sessions_module._intentional_stop_sessions[session_id] = runner_id
                sessions_module._session_status_cache[session_id] = "idle"
                store.set_session_live_status(session_id, "idle")
            else:
                store.replace_runner_id(session_id, "runner-newer-work")
                sessions_module._session_status_cache[session_id] = "running"

        monkeypatch.setattr(
            sessions_module, "_mark_runner_sessions_offline", settle_then_change_owner
        )

    communicator = await _connect_runner_tunnel(ap_app, runner_id)
    await _send_hello_and_wait(communicator, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME])
    sessions_module._session_status_cache[session_id] = "running"
    snapshot_calls: list[tuple[Any, tuple[Any, ...]]] = []
    submit_live_state = session_live_state.submit

    def record_snapshot(description: str, fn: Any, *args: Any, **kwargs: Any) -> Any:
        if description == "runner_host_hold_snapshot":
            snapshot_calls.append((fn, args))
            if unreadable_snapshot:

                def fail_snapshot(*_args: Any) -> None:
                    raise RuntimeError("snapshot read unavailable")

                fn = fail_snapshot
        return submit_live_state(description, fn, *args, **kwargs)

    monkeypatch.setattr(session_live_state, "submit", record_snapshot)

    def install_relay() -> _RelayHandle:
        task = asyncio.create_task(asyncio.Event().wait())
        relay_tasks.append(task)
        relay = _RelayHandle(runner_id, task, asyncio.Event(), running_event_count=7)
        sessions_module._runner_relay_tasks[session_id] = relay
        return relay

    if remove_relay or scenario in {"relay_replaced_during_hold", "relay_advanced_during_hold"}:
        install_relay()
        sessions_module._session_active_response_cache[session_id] = "held-turn"
    if scenario == "queued_status_during_hold":
        write_status = store.set_session_live_status

        def delayed_status_write(sid: str, status: str) -> None:
            if sid == session_id and status == "running":
                status_write_started.set()
                assert release_status_write.wait(timeout=budget(10.0))
            write_status(sid, status)

        monkeypatch.setattr(store, "set_session_live_status", delayed_status_write)
        session_live_state.forget_live_status(session_id)
        session_live_state.persist_live_status(session_id, "running")
        assert await asyncio.to_thread(status_write_started.wait, budget(5.0))
    reconnect: ApplicationCommunicator | None = None

    async def _failed() -> dict[str, str]:
        # The status publishes first; the cause labels persist on a later await.
        while True:
            conv = store.get_conversation(session_id)
            error = sessions_module._last_task_error_from_labels(conv.labels) if conv else None
            if sessions_module._session_status_cache.get(session_id) == "failed" and error:
                return error
            await asyncio.sleep(0.02)

    try:
        await communicator.send_input({"type": "websocket.disconnect", "code": 1000})
        await communicator.wait(timeout=budget(2.0))
        if scenario == "host_online":
            await asyncio.wait_for(_failed(), timeout=budget(5.0))
            return
        if scenario == "queued_status_during_hold":
            await poll_until_async(lambda: bool(host_checks), timeout_s=budget(5.0))
            release_status_write.set()
        # Past the grace and re-checking the host, the turn is held rather than failed.
        await asyncio.wait_for(_host_checked(3), timeout=budget(5.0))
        assert sessions_module._session_status_cache.get(session_id) == "running"
        assert host_checks[0] == host_id
        if unreadable_snapshot:
            assert len(snapshot_calls) == 1
            assert snapshot_calls[0] == (store.get_session_activity, ([session_id],))
        if batched_snapshot:
            assert snapshot_calls
            assert all(fn == store.get_session_activity for fn, _ in snapshot_calls)
            batches = [args[0] for _, args in snapshot_calls]
            assert all(0 < len(batch) <= 2 for batch in batches)
            assert sum(len(batch) for batch in batches) == len(snapshot_ids)
            assert {sid for batch in batches for sid in batch} == snapshot_ids
        if remove_relay:
            sessions_module._runner_relay_tasks.pop(session_id).task.cancel()

        if scenario.endswith("_during_hold"):
            launch = AsyncMock()
            monkeypatch.setattr(sessions_module, "_launch_runner_on_host", launch)
            if scenario != "stale_idle_during_hold":
                host_conn = ap_app.state.host_registry.register(
                    host_id,
                    AsyncMock(),
                    HostHelloFrame(
                        version="0.1.0-test", frame_protocol_version=1, name="returned-host"
                    ),
                    owner=None,
                )
            if scenario.startswith("remote_") or scenario == "queued_status_during_hold":
                terminal_status = "failed" if scenario == "remote_failed_during_hold" else "idle"
                store.set_session_live_status(session_id, terminal_status)
                if terminal_status == "failed":
                    store.set_labels(
                        session_id,
                        {
                            "omnigent.last_task_error_code": "native_turn_error",
                            "omnigent.last_task_error_message": "Recorded on another replica",
                        },
                    )
            elif scenario == "new_turn_during_hold":
                sessions_module._publish_status(session_id, "running", response_id="newer-turn")
            elif scenario == "relay_replaced_during_hold":
                install_relay()
            elif scenario == "relay_advanced_during_hold":
                sessions_module._runner_relay_tasks[session_id].running_event_count += 1
            host_row[0] = False
            hold_task = next(
                task
                for task in asyncio.all_tasks()
                if task.get_name() == f"runner-disconnect-grace-{runner_id}"
            )
            await asyncio.wait_for(hold_task, timeout=budget(5.0))
            await asyncio.wrap_future(
                session_live_state.submit("drain_hold_cleanup", lambda: None)
            )
            refreshed = store.get_conversation(session_id)
            assert refreshed is not None
            assert refreshed.background_work_running == (scenario in newer_owner_scenarios)
            error = sessions_module._last_task_error_from_labels(refreshed.labels)
            if scenario == "stale_idle_during_hold":
                assert error is not None and error["code"] == "runner_disconnected"
            elif scenario in newer_owner_scenarios:
                assert sessions_module._session_status_cache[session_id] == "running"
                assert sessions_module._session_active_response_cache[session_id] == (
                    "newer-turn" if scenario == "new_turn_during_hold" else "held-turn"
                )
                assert error is None
            else:
                assert refreshed.live_status == terminal_status
                assert session_id not in sessions_module._session_status_cache
                assert (error or {}).get("code") == (
                    "native_turn_error" if terminal_status == "failed" else None
                )
            launch.assert_not_awaited()
            return

        if scenario in ("cancelled", "shutdown"):
            hold_task = next(
                task
                for task in asyncio.all_tasks()
                if task.get_name() == f"runner-disconnect-grace-{runner_id}"
            )
            if scenario == "cancelled":
                hold_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await hold_task
            else:
                from omnigent.server import shutdown_state

                monkeypatch.setattr(shutdown_state, "server_shutting_down", lambda: True)
                await asyncio.wait_for(hold_task, timeout=budget(5.0))
            assert sessions_module._session_status_cache.get(session_id) == "running"
            assert (
                sessions_module._last_task_error_from_labels(
                    store.get_conversation(session_id).labels
                )
                is None
            )
            return
        if scenario.startswith("host_flaps_") or scenario == "host_back_unreadable":
            # Each brief host return must earn a fresh, uninterrupted runner grace.
            for index in range(1 if scenario == "host_back_unreadable" else 2):
                if scripted_clock:
                    hold_now = grace * (index + 1)
                host_row[0] = False
                await asyncio.wait_for(_host_checked(1), timeout=budget(5.0))
                host_row[0] = None if scenario == "host_back_unreadable" else True
                await asyncio.sleep(grace * 2)
                assert sessions_module._session_status_cache.get(session_id) == "running"
        if scenario == "unreadable":
            # Re-checks that can't read the host row outlast the grace twice over.
            host_row[0] = None
            await asyncio.wait_for(_host_checked(10), timeout=budget(5.0))
            assert sessions_module._session_status_cache.get(session_id) == "running"
        if local_host_return or scenario in (
            "host_back_without_runner",
            "host_flaps_back_without_runner",
        ):
            host_row[0] = False
            await asyncio.wait_for(_host_checked(1), timeout=budget(5.0))
            if local_host_return:
                monkeypatch.setattr(
                    ap_app.state.runner_router, "client_for_session_resources", real_resolver
                )
                monkeypatch.setattr(sessions_module, "_ensure_runner_relay", real_ensure_relay)
                real_recover = sessions_module._publish_runner_recovered_status

                async def record_recovery(sid: str, *args: Any, **kwargs: Any) -> None:
                    await real_recover(sid, *args, **kwargs)
                    if sid == session_id:
                        recovery_finished.set()

                monkeypatch.setattr(
                    sessions_module, "_publish_runner_recovered_status", record_recovery
                )
                host_conn = ap_app.state.host_registry.register(
                    host_id,
                    AsyncMock(),
                    HostHelloFrame(
                        version="0.1.0-test", frame_protocol_version=1, name="returned-host"
                    ),
                    owner=None,
                )

                async def serve_host() -> None:
                    nonlocal reconnect, forwarder_task
                    while (payload := await host_conn.outbound_queue.get()) is not None:
                        frame = decode_host_frame(payload.data)
                        if isinstance(frame, HostStopRunnerFrame):
                            host_conn.pending_stops.pop(frame.request_id).set_result(
                                {"status": "stopped"}
                            )
                        elif isinstance(frame, HostLaunchRunnerFrame):
                            relaunched_session_ids.append(frame.session_id)
                            replacement_id = token_bound_runner_id(frame.binding_token)
                            if scenario == "host_back_launch_refused":
                                host_conn.pending_launches.pop(frame.request_id).set_result(
                                    {"status": "failed", "error": "test launch refused"}
                                )
                                relaunch_finished.set()
                                continue
                            host_conn.pending_launches.pop(frame.request_id).set_result(
                                {"status": "launched", "runner_id": replacement_id}
                            )
                            reconnect = await _connect_runner_tunnel(ap_app, replacement_id)
                            await _send_hello_and_wait(
                                reconnect, ap_app, replacement_id, harnesses=[_TEST_HARNESS_NAME]
                            )
                            forwarder_task = asyncio.create_task(
                                _forward_requests_to_runner(
                                    reconnect, tunnel_three_layer_stack.runner_app
                                )
                            )
                            relaunch_finished.set()

                host_task = asyncio.create_task(serve_host())
            if local_host_return:
                hold_now = grace / 2
                await asyncio.wait_for(within_grace_recheck.wait(), timeout=budget(5.0))
            else:
                await asyncio.sleep(grace / 2)
            assert sessions_module._session_status_cache.get(session_id) == "running"
            if local_host_return:
                hold_now = grace
        if scenario in ("reconnect", "unreadable", "host_flaps_reconnect", "host_back_unreadable"):
            reconnect = await _connect_runner_tunnel(ap_app, runner_id)
            await _send_hello_and_wait(
                reconnect, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME]
            )
            await asyncio.sleep(grace * 2)
            assert sessions_module._session_status_cache.get(session_id) == "running"
            return
        if scenario.endswith("_before_relaunch"):
            hold_task = next(
                task
                for task in asyncio.all_tasks()
                if task.get_name() == f"runner-disconnect-grace-{runner_id}"
            )
            await asyncio.wait_for(hold_task, timeout=budget(5.0))
            assert relaunched_session_ids == []
            expected_runner = runner_id if "stopped" in scenario else "runner-newer-work"
            expected_status = "idle" if "stopped" in scenario else "running"
            assert store.get_conversation(session_id).runner_id == expected_runner
            assert sessions_module._session_status_cache[session_id] == expected_status
            return
        # Expiry, or one more grace after the host returned: the turn fails.
        if finite_hold:
            if scenario == "host_flaps_expired":
                # Returning hosts cannot restart or extend the original absolute hold.
                hold_now = hold - grace
                await asyncio.wait_for(_host_checked(2), timeout=budget(5.0))
                assert sessions_module._session_status_cache.get(session_id) == "running"
            hold_now = hold
        error = await asyncio.wait_for(_failed(), timeout=budget(5.0))
        if local_host_return:
            # Settle the old turn before launch rotates its binding, keeping the cause
            # across a replacement runner's passive reconnect.
            assert error["code"] == "runner_interrupted"
            assert "restarted during this turn" in error["message"]
            assert "running again" not in error["message"]
            await asyncio.wait_for(relaunch_finished.wait(), timeout=budget(5.0))
            assert relaunched_session_ids == [session_id]
            assert store.get_conversation(session_id).runner_id != runner_id
            if scenario == "host_back_launch_refused":
                assert sessions_module._session_status_cache[session_id] == "failed"
                return
            await asyncio.wait_for(recovery_finished.wait(), timeout=budget(5.0))
            assert executed_turns == []
            assert store.get_item(session_id, original_input.id) == original_input

            # A queued follow-up keeps its identity and runs once on the replacement.
            event = {
                "type": "message",
                "data": {
                    "role": "user",
                    "stable_id": "b" * 32,
                    "content": [{"type": "input_text", "text": "new work"}],
                },
            }
            sent = await tunnel_three_layer_stack.ap_client.post(
                f"/v1/sessions/{session_id}/events",
                json=event,
                headers={"x-omnigent-background-session-titles": "off"},
            )
            assert sent.status_code == 202, sent.text
            assert sent.json()["item_id"] == "b" * 32

            def completed_followup() -> bool:
                return sessions_module._session_status_cache.get(session_id) == "idle" and any(
                    item.type == "message"
                    and isinstance(item.data, MessageData)
                    and item.data.role == "assistant"
                    for item in store.list_items(session_id).data
                )

            await poll_until_async(completed_followup, timeout_s=budget(5.0))
            assert store.get_item(session_id, "b" * 32) is not None
            assert len(executed_turns) == 1
            assert store.get_item(session_id, original_input.id) == original_input
            return
        assert error["code"] == "runner_disconnected"
        assert ("did not come back within" in error["message"]) == (
            scenario in ("expired", "host_flaps_expired")
        )
        assert ("came back without the runner" in error["message"]) == (
            scenario in ("host_back_without_runner", "host_flaps_back_without_runner")
        )
    finally:
        release_status_write.set()
        sessions_module._runner_relay_tasks.pop(session_id, None)
        sessions_module._session_active_response_cache.pop(session_id, None)
        for task in relay_tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        sessions_module._intentional_stop_sessions.pop(session_id, None)
        if host_task is not None:
            host_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await host_task
        if host_conn is not None:
            ap_app.state.host_registry.deregister(host_id, conn=host_conn)
        if forwarder_task is not None:
            forwarder_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await forwarder_task
        if reconnect is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reconnect.send_input({"type": "websocket.disconnect", "code": 1000})
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await reconnect.wait(timeout=budget(2.0))


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
@pytest.mark.parametrize("tunnel_three_layer_stack", ["recovery"], indirect=True)
@pytest.mark.parametrize("new_input", [None, "before-snapshot", "after-snapshot"])
async def test_accepted_input_supersedes_recovery_before_runner_delivery(
    tunnel_three_layer_stack: _TunnelStack,
    monkeypatch: pytest.MonkeyPatch,
    new_input: str | None,
) -> None:
    from omnigent.db.utils import now_epoch
    from omnigent.host.frames import HostHelloFrame
    from omnigent.runtime import get_conversation_store
    from omnigent.session_recovery import RECOVERY_ATTEMPT_S, RECOVERY_NOTICE, SessionRecovery
    from tests._helpers.polling import poll_until_async

    stack = tunnel_three_layer_stack
    session_id = await _bind_failed_session(
        stack.ap_client, error_code="runner_disconnected", error_message="Disconnected"
    )
    store = get_conversation_store()
    host_id = "a" * 32
    store.set_host_id(session_id, host_id, workspace="/restored")
    service = stack.ap_app.state.host_session_recoverer
    service.host_store.upsert_on_connect(host_id, "recovery-host", "local")
    connection = service.hosts.register(
        host_id,
        AsyncMock(),
        HostHelloFrame(
            version="test",
            frame_protocol_version=1,
            name="recovery-host",
            recover_interrupted_sessions=True,
        ),
        owner="local",
    )
    intent = SessionRecovery(
        host_id,
        _RUNNER_ID,
        now_epoch(),
        phase="launching",
        attempts=1,
        attempt_id="interrupted-task",
        retry_at=now_epoch() + RECOVERY_ATTEMPT_S,
        launch_runner_id=_RUNNER_ID,
        response_id="interrupted-response",
    )
    assert store.replace_session_recovery(session_id, None, intent)
    history_entered, release_history = asyncio.Event(), asyncio.Event()
    delivery_entered, release_delivery = asyncio.Event(), asyncio.Event()
    get, post, dispatch, run_turn = (
        NullServerClient.get,
        NullServerClient.post,
        dispatch_via_asgi,
        _EchoHarness.run_turn,
    )
    executed: list[Any] = []

    async def read_history(self: Any, url: str, **kwargs: Any) -> Any:
        if url.rstrip("/").endswith(f"/{session_id}/items"):
            snapshot = (
                await stack.ap_client.get(url, **kwargs) if new_input == "after-snapshot" else None
            )
            history_entered.set()
            await release_history.wait()
            return snapshot if snapshot is not None else await stack.ap_client.get(url, **kwargs)
        return await get(self, url, **kwargs)

    async def admit(self: Any, url: str, **kwargs: Any) -> Any:
        if url.endswith("/recovery/admit"):
            return await stack.ap_client.post(url, **kwargs)
        return await post(self, url, **kwargs)

    async def delay_delivery(app: FastAPI, frame: RequestFrame, send: Any) -> None:
        if frame.path == f"/v1/sessions/{session_id}/events" and frame.method == "POST":
            body = json.loads(frame.body or "{}")
            if body.get("type") == "message":
                delivery_entered.set()
                await release_delivery.wait()
        await dispatch(app, frame, send)

    async def record_execution(self: Any, request: Any, ctx: Any) -> None:
        executed.append(request.input)
        await run_turn(self, request, ctx)

    monkeypatch.setattr(NullServerClient, "get", read_history)
    monkeypatch.setattr(NullServerClient, "post", admit)
    monkeypatch.setattr(
        "tests.server.integration.test_sessions_tunnel_three_layer.dispatch_via_asgi",
        delay_delivery,
    )
    monkeypatch.setattr(_EchoHarness, "run_turn", record_execution)
    recovery = asyncio.create_task(
        service._continue(connection, store.get_conversation(session_id), intent)
    )
    message = None
    try:
        await asyncio.wait_for(history_entered.wait(), timeout=budget(5.0))
        if new_input is not None:
            message = asyncio.create_task(
                stack.ap_client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={
                        "type": "message",
                        "data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": "New instruction"}],
                        },
                    },
                )
            )
            await asyncio.wait_for(delivery_entered.wait(), timeout=budget(5.0))
            assert store.get_session_recovery(session_id) is None
        release_history.set()
        await asyncio.wait_for(recovery, timeout=budget(5.0))
        if new_input is not None:
            assert not executed, "recovery ran ahead of already accepted input"
            release_delivery.set()
            assert (await message).status_code == 202
        await poll_until_async(lambda: len(executed) == 1, timeout_s=budget(5.0))
        turn = stack.runner_app.state.active_turns.get(session_id)
        if turn is not None:
            await asyncio.wait_for(turn, timeout=budget(5.0))
        assert len(executed) == 1
        assert (RECOVERY_NOTICE in str(executed)) is (new_input is None)
    finally:
        release_history.set()
        release_delivery.set()
        for task in (recovery, message):
            if task is not None:
                task.cancel()
        await asyncio.gather(
            *(task for task in (recovery, message) if task is not None), return_exceptions=True
        )
        service.hosts.deregister(host_id, conn=connection)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
@pytest.mark.parametrize("tunnel_three_layer_stack", ["recovery"], indirect=True)
@pytest.mark.parametrize(
    "host_enabled",
    [pytest.param(False, id="legacy-fallback"), pytest.param(True, id="automatic-recovery")],
)
async def test_root_reconnect_requires_host_opt_in_before_suppressing_legacy_recovery(
    tunnel_three_layer_stack: _TunnelStack,
    monkeypatch: pytest.MonkeyPatch,
    host_enabled: bool,
) -> None:
    from omnigent.host.frames import HostHelloFrame
    from omnigent.runtime import get_conversation_store
    from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
    from omnigent.session_recovery import SessionRecovery

    stack = tunnel_three_layer_stack
    session_id = await _bind_failed_session(
        stack.ap_client, error_code="runner_disconnected", error_message="Disconnected"
    )
    store = get_conversation_store()
    host_id = "a" * 32
    store.set_host_id(session_id, host_id, workspace="/restored")
    service = stack.ap_app.state.host_session_recoverer
    service.deployment_gate = True
    service.sandbox_config = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://server.example.test",
            launcher_factory=lambda: None,
            token_ttl_s=3600,
            provider="test",
            host_config={"host": {"recover_interrupted_sessions": host_enabled}},
        )
    )
    monkeypatch.setattr(
        service.host_store,
        "get_host",
        lambda _: SimpleNamespace(sandbox_provider=None, deleted_at=None, user_id=None),
    )
    stack.ap_app.state.host_registry.register(
        host_id,
        AsyncMock(),
        HostHelloFrame(
            version="test",
            frame_protocol_version=1,
            name="recovery-host",
            recover_interrupted_sessions=host_enabled,
        ),
        owner=None,
        registered_with_managed_token=False,
    )
    assert store.replace_session_recovery(
        session_id, None, SessionRecovery(host_id, _RUNNER_ID, 100, phase="launching")
    )
    initializer = stack.ap_app.state.runner_session_initializer
    spy = AsyncMock(wraps=initializer.initialize)
    monkeypatch.setattr(initializer, "initialize", spy)
    async with _reconnect_fires_connect_hook(
        stack.ap_app, stack.fake_pm, wait_for_recover=session_id
    ):
        assert spy.call_args.kwargs["suppress_recovery_turn"] is host_enabled
        assert store.get_session_recovery(session_id) is not None
        from omnigent.server.routes._sessions import orchestration

        probe = orchestration._relay_turn_held_for_host
        assert probe is not None
        assert await probe(_RUNNER_ID, session_id) is host_enabled
        for phase in ("stopped", "failed"):
            recovery = store.get_session_recovery(session_id)
            assert recovery is not None
            assert store.replace_session_recovery(
                session_id, recovery, replace(recovery, phase=phase)
            )
            assert not await probe(_RUNNER_ID, session_id)


class _GatedInitTransport(httpx.AsyncBaseTransport):
    """The runner's tunnel, except that session init gets a reply this test controls."""

    def __init__(self, tunnel: WSTunnelTransport) -> None:
        self._tunnel = tunnel
        # ``None`` answers as a runner too old to report it; a status code fails the init.
        self.turn_running: bool | None = True
        self.fail_with: int | None = None
        self.release_init: asyncio.Event | None = None
        self.inits = 0

    def connection_generation(self) -> int | None:
        return self._tunnel.connection_generation()

    async def wait_for_runner(self, timeout_s: float) -> bool:
        return await self._tunnel.wait_for_runner(timeout_s)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method != "POST" or request.url.path != "/v1/sessions":
            return await self._tunnel.handle_async_request(request)
        self.inits += 1
        if self.release_init is not None:
            await self.release_init.wait()
        if self.fail_with is not None:
            return httpx.Response(self.fail_with, json={"error": "internal_error"})
        body = json.loads(request.content)
        reply = {"id": body["session_id"], "agent_id": body["agent_id"], "status": "idle"}
        if self.turn_running is not None:
            reply["turn_running"] = self.turn_running
            reply["runtime_restarted"] = True
        return httpx.Response(201, json=reply)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
@pytest.mark.parametrize(
    "case",
    [
        "failure_then_clear",
        "clear_then_failure",
        "newer_activity",
        "older_runner",
        "init_fails",
        "no_reconnect",
    ],
)
async def test_an_outage_late_relay_failure_is_ordered_before_the_reconnect(
    tunnel_three_layer_stack: _TunnelStack,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """The old relay's late failure loses to a reconnect's clear, yet still settles a lost turn.

    The relay's outage check is held while the same runner reconnects. Its failure is ordered
    as of the outage's start, so a reconnect that settles the turn wins whichever comes first,
    and a reconnect that can't settle it (an older runner, a failed init) leaves it failed.
    New activity on a still-running session supersedes the late failure, trigger event too.
    """
    import sqlalchemy as sa

    from omnigent.db.query_context import current_query_name
    from omnigent.db.utils import get_or_create_engine
    from omnigent.runner.routing import RoutedRunner
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import runner_tunnel
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.scheduled import session_triggers
    from tests._helpers.polling import poll_until_async

    ap_app = tunnel_three_layer_stack.ap_app
    failure_events: list[str] = []
    real_notify = session_triggers.notify

    def count_failures(event: str, *args: Any, **kwargs: Any) -> None:
        if event == "turn.failed":
            failure_events.append(event)
        real_notify(event, *args, **kwargs)

    monkeypatch.setattr(session_triggers, "notify", count_failures)
    monkeypatch.setattr(sessions_module, "RUNNER_DISCONNECT_GRACE_S", 0.05)
    monkeypatch.setattr(orchestration, "RUNNER_DISCONNECT_GRACE_S", 0.05)
    response = await tunnel_three_layer_stack.ap_client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={"bundle": ("agent.tar.gz", _build_harness_agent_bundle(), "application/gzip")},
    )
    assert response.status_code == 201, response.text
    session_id = response.json()["session_id"]
    runner_id = "runner-relay-late-failure"
    store = get_conversation_store()
    store.replace_runner_id(session_id, runner_id)
    store.set_session_live_status(session_id, "running")
    sessions_module._session_status_cache[session_id] = "running"
    transport = _GatedInitTransport(WSTunnelTransport(ap_app.state.tunnel_registry, runner_id))
    client = httpx.AsyncClient(transport=transport, base_url="http://runner")
    monkeypatch.setattr(
        ap_app.state.runner_router,
        "client_for_session_resources",
        lambda conv_id, **_: RoutedRunner(runner_id=runner_id, client=client),
    )
    connected: list[Any] = []
    real_hook = runner_tunnel._run_connect_hook

    async def record_hook(hook: Any, connection: Any) -> None:
        await real_hook(hook, connection)
        connected.append(connection)

    monkeypatch.setattr(runner_tunnel, "_run_connect_hook", record_hook)

    # The relay's outage check reads the runner's liveness; hold that read at the driver.
    check_started, release_check = threading.Event(), threading.Event()

    def hold_liveness_read(*_args: Any) -> None:
        if current_query_name() == "omnigent.conversation_store.get_runner_liveness":
            check_started.set()
            release_check.wait(timeout=budget(10.0))

    engine = get_or_create_engine(store._engine.url.render_as_string(hide_password=False))
    first = await _connect_runner_tunnel(ap_app, runner_id)
    reconnect: ApplicationCommunicator | None = None
    sa.event.listen(engine, "before_cursor_execute", hold_liveness_read)
    try:
        await _send_hello_and_wait(first, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME])
        await poll_until_async(lambda: bool(connected), timeout_s=budget(5.0))
        handle = sessions_module._runner_relay_tasks.get(session_id)
        assert handle is not None
        assert sessions_module._session_status_cache.get(session_id) == "running"

        await first.send_input({"type": "websocket.disconnect", "code": 1006})
        await first.wait(timeout=budget(2.0))
        # Only the relay decides this outage; the runner-level grace timer is out of scope.
        for task in asyncio.all_tasks():
            if task.get_name() == f"runner-disconnect-grace-{runner_id}":
                task.cancel()
        assert await asyncio.to_thread(check_started.wait, budget(5.0))
        if case != "no_reconnect":
            older_runner = case in ("older_runner", "newer_activity")
            transport.turn_running = None if older_runner else False
            transport.fail_with = 500 if case == "init_fails" else None
            transport.release_init = asyncio.Event()
            if case != "failure_then_clear":
                transport.release_init.set()
            reconnect = await _connect_runner_tunnel(ap_app, runner_id)
            await _send_hello_and_wait(
                reconnect, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME]
            )
            await poll_until_async(lambda: transport.inits == 2, timeout_s=budget(5.0))
            if case != "failure_then_clear":
                # The reconnect's recovery finishes before the old relay's late failure.
                await poll_until_async(lambda: len(connected) == 2, timeout_s=budget(5.0))
        if case == "newer_activity":
            sessions_module._publish_status(session_id, "running")
        release_check.set()
        await asyncio.wait_for(asyncio.shield(handle.task), timeout=budget(5.0))
        if case == "failure_then_clear":
            transport.release_init.set()
            await poll_until_async(lambda: len(connected) == 2, timeout_s=budget(5.0))

        settled = {
            "failure_then_clear": "idle",
            "clear_then_failure": "idle",
            "newer_activity": "running",
        }.get(case, "failed")
        assert sessions_module._session_status_cache.get(session_id) == settled
        # A lost turn fails once, from whichever of the relay and the reconnect saw it.
        assert len(failure_events) == (0 if case == "newer_activity" else 1)
        await poll_until_async(
            lambda: (
                (conv := store.get_conversation(session_id)) is not None
                and conv.live_status == settled
            ),
            timeout_s=budget(5.0),
        )
        conv = store.get_conversation(session_id)
        assert conv is not None
        error = sessions_module._last_task_error_from_labels(conv.labels)
        if settled != "failed":
            assert error is None
        else:
            assert error is not None and error["code"] == "runner_disconnected"
    finally:
        release_check.set()
        if transport.release_init is not None:
            transport.release_init.set()
        sa.event.remove(engine, "before_cursor_execute", hold_liveness_read)
        if reconnect is not None:
            with contextlib.suppress(Exception):
                await reconnect.send_input({"type": "websocket.disconnect", "code": 1000})
                await reconnect.wait(timeout=budget(2.0))
        handle = sessions_module._runner_relay_tasks.pop(session_id, None)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            await asyncio.gather(handle.task, return_exceptions=True)
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolated_session_status_cache")
@pytest.mark.parametrize("tunnel_three_layer_stack", ["hosts", "recovery"], indirect=True)
async def test_an_outage_s_relays_share_the_host_offline_probe_reads(
    tunnel_three_layer_stack: _TunnelStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Relays of one dropped runner share the probe's reads and decide as before.

    At grace expiry each relay asks whether the runner's disconnect task holds its
    turn for an offline host. The probe must answer from the session's current
    binding as each full row read did: a sub-agent routes through its parent, a
    session moved to another host follows it, an archived session still counts,
    a deleted one never does, a side chat routes through its source, and a runner's
    sessions can sit on two hosts. They
    share one batched binding read, one row read per sub-agent parent and one host
    lookup per host, instead of each reading its own full row and host. A host
    that recovers interrupted sessions keeps the per-session row and recovery
    reads its decision needs.
    """
    from omnigent.host.frames import HostHelloFrame
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes._sessions.common import _RelayHandle, _RelayStatusSnapshot
    from omnigent.session_recovery import SessionRecovery
    from omnigent.stores.conversation_store import (
        SIDE_CHAT_LABEL_KEY,
        SIDE_CHAT_SOURCE_LABEL_KEY,
    )

    stack = tunnel_three_layer_stack
    ap_app = stack.ap_app
    recovery_host = ap_app.state.host_session_recoverer is not None
    # The disconnect task stays in its grace while the probe runs.
    monkeypatch.setattr(sessions_module, "RUNNER_DISCONNECT_GRACE_S", 60.0)
    runner_id = f"runner-probe-share-{recovery_host}"
    offline_host, online_host, moved_to = "a" * 32, "b" * 32, "c" * 32
    host_rows: list[str] = []

    async def offline_row(host_store: object, host_id: str) -> bool | None:
        host_rows.append(host_id)
        await asyncio.sleep(0.05)  # an in-flight read later relays join
        return host_id == offline_host

    monkeypatch.setattr(sessions_module, "_host_row_offline", offline_row)
    hello = HostHelloFrame(
        version="test",
        frame_protocol_version=1,
        name="online-host",
        recover_interrupted_sessions=recovery_host,
    )
    ap_app.state.host_registry.register(
        online_host, AsyncMock(), hello, owner=None, registered_with_managed_token=False
    )
    if recovery_host:
        service = ap_app.state.host_session_recoverer
        service.deployment_gate = True
        monkeypatch.setattr(
            service.host_store,
            "get_host",
            lambda _: SimpleNamespace(sandbox_provider=None, deleted_at=None, user_id=None),
        )

    store = get_conversation_store()
    full_reads: list[str] = []
    binding_reads: list[list[str]] = []
    recovery_reads: list[str] = []
    real_get_conversation = store.get_conversation
    real_bindings = store.get_session_connectivity
    real_recovery = store.get_session_recovery

    def counted_get_conversation(conversation_id: str, **kwargs: Any) -> Any:
        full_reads.append(conversation_id)
        return real_get_conversation(conversation_id, **kwargs)

    def counted_bindings(conversation_ids: list[str]) -> Any:
        binding_reads.append(list(conversation_ids))
        return real_bindings(conversation_ids)

    def counted_recovery(conversation_id: str) -> Any:
        recovery_reads.append(conversation_id)
        return real_recovery(conversation_id)

    def session(**fields: Any) -> str:
        conv = store.create_conversation(runner_id=runner_id, **fields)
        if fields.get("host_id") is not None:
            store.set_host_id(conv.id, fields["host_id"], workspace="/w")
        return conv.id

    offline_root = session(host_id=offline_host, workspace="/w")
    online_root = session(host_id=online_host, workspace="/w")
    offline_children = [
        session(kind="sub_agent", parent_conversation_id=offline_root) for _ in range(12)
    ]
    online_children = [
        session(kind="sub_agent", parent_conversation_id=online_root) for _ in range(6)
    ]
    archived = session(kind="sub_agent", parent_conversation_id=offline_root)
    store.update_conversation(archived, archived=True)
    deleted = session(kind="sub_agent", parent_conversation_id=offline_root)
    moved = session()
    rehosted = session(host_id=offline_host, workspace="/w")
    hostless = session()
    side_chat = session(
        labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: offline_root}
    )
    # Sixteen nested sub-agents under a hostless side chat of the offline root: the
    # walk's 16-read budget runs out at the side chat, before its source's host.
    deep_root = session(
        labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: offline_root}
    )
    chain = [deep_root]
    for _ in range(16):
        chain.append(session(kind="sub_agent", parent_conversation_id=chain[-1]))
    deepest = chain[-1]
    from omnigent.runner.routing import routing_host_id

    assert routing_host_id(store.get_conversation(deepest), store) is None
    expected = {
        offline_root: True,
        online_root: False,
        **dict.fromkeys(offline_children, True),
        **dict.fromkeys(online_children, False),
        archived: True,
        deleted: False,
        moved: True,
        rehosted: False,
        hostless: False,
        side_chat: True,
        deepest: False,
    }
    if recovery_host:
        # The online host now owns its root's turn through recovery. Its sub-agents
        # have no host of their own, so recovery never decides theirs.
        for session_id in (online_root, *online_children[:3]):
            store.replace_session_recovery(
                session_id,
                None,
                SessionRecovery(online_host, runner_id, 100, phase="launching"),
            )
        expected[online_root] = True
    relays: list[asyncio.Task[None]] = []
    for session_id in expected:
        conv = real_get_conversation(session_id)
        assert conv is not None
        task = asyncio.create_task(asyncio.Event().wait())
        relays.append(task)
        sessions_module._runner_relay_tasks[session_id] = _RelayHandle(
            runner_id,
            task,
            asyncio.Event(),
            status_snapshot=_RelayStatusSnapshot(
                live_status="idle",
                kind=conv.kind,
                parent_conversation_id=conv.parent_conversation_id,
                runner_id=runner_id,
                host_id=conv.host_id,
                updated_at=conv.updated_at,
                root_conversation_id=conv.root_conversation_id,
            ),
        )
    # After the relays bound: a hostless session moves onto the offline host, another
    # session onto a third host, and one is deleted.
    store.set_host_id(moved, offline_host, workspace="/w", expected_runner_id=runner_id)
    store.set_host_id(rehosted, moved_to, workspace="/w")
    assert await store.delete_conversation(deleted)

    communicator = await _connect_runner_tunnel(ap_app, runner_id)
    await _send_hello_and_wait(communicator, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME])
    reconnect: ApplicationCommunicator | None = None
    try:
        await communicator.send_input({"type": "websocket.disconnect", "code": 1000})
        await communicator.wait(timeout=budget(2.0))
        probe = orchestration._relay_turn_held_for_host
        assert probe is not None
        monkeypatch.setattr(store, "get_conversation", counted_get_conversation)
        monkeypatch.setattr(store, "get_session_connectivity", counted_bindings)
        monkeypatch.setattr(store, "get_session_recovery", counted_recovery)
        held = await asyncio.gather(*(probe(runner_id, sid) for sid in expected))
        assert dict(zip(expected, held, strict=True)) == expected
        # Every session's binding came from shared batches, each id read once.
        assert sorted(sid for batch in binding_reads for sid in batch) == sorted(expected)
        assert len(binding_reads) <= 3
        # One host lookup per host left the registry; the online host needs none.
        assert sorted(host_rows) == sorted({offline_host, moved_to})
        recovery_sessions = [online_root] if recovery_host else []
        # Full rows: each sub-agent parent once for its children, the deepest
        # sub-agent's 16 ancestors once, the deleted session (no binding), the side
        # chat and its source (it routes through them) and each session whose host
        # recovers interrupted sessions. The hostless session is neither a sub-agent
        # nor a side chat, so it routes nowhere without a read.
        assert sorted(full_reads) == sorted(
            [
                offline_root,
                online_root,
                *chain[:-1],
                deleted,
                side_chat,
                offline_root,
                *recovery_sessions,
            ]
        )
        assert sorted(recovery_reads) == sorted(recovery_sessions)
        reconnect = await _connect_runner_tunnel(ap_app, runner_id)
        await _send_hello_and_wait(reconnect, ap_app, runner_id, harnesses=[_TEST_HARNESS_NAME])
    finally:
        for task in relays:
            task.cancel()
        for session_id in expected:
            sessions_module._runner_relay_tasks.pop(session_id, None)
        if reconnect is not None:
            with contextlib.suppress(Exception):
                await reconnect.send_input({"type": "websocket.disconnect", "code": 1000})
                await reconnect.wait(timeout=budget(2.0))
