"""
Integration tests for ``POST /v1/hosts/{id}/harnesses/{harness}/credential``.

Wires a real host tunnel + REST router pair, drives a fake host that
auto-replies to ``host.store_secret`` frames, and exercises the endpoint's
contract end-to-end. Mirrors ``test_hosts_install_harness.py`` — the credential
write shares the same owner-scoped, flag-gated, host-forwarded design.

The security-sensitive property (the daemon writes the secret; the server is an
authz'd pass-through that never persists it) is exercised here at the route
layer: the fake host records the frame it receives and replies with a refreshed
readiness map, exactly as the real daemon would after writing the credential.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Any

import pytest
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from omnigent.errors import OmnigentError
from omnigent.host.frames import (
    CAP_CODEX_SIDE_CHAT,
    HostDetectCredentialsFrame,
    HostDetectCredentialsResultFrame,
    HostHelloFrame,
    HostStoreSecretFrame,
    HostStoreSecretResultFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.server.feature_flags import FeatureFlags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes.host_tunnel import create_host_tunnel_router
from omnigent.server.routes.hosts import create_hosts_router
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.host_store import HostStore
from omnigent.version import VERSION
from tests.server.helpers import websocket_scope as _websocket_scope

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.flaky(reruns=2, reruns_delay=1),
]

_HOST_ID = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
_HOST_NAME = "credential-test-laptop"


@pytest.fixture(autouse=True)
def _enable_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable the feature flag for every test except the flag-off case."""
    monkeypatch.setenv("OMNIGENT_FEATURES", "harness_install")


def _hello_text(
    name: str = _HOST_NAME,
    version: str = VERSION,
    capabilities: list[str] | None = None,
) -> str:
    """Hello from a current daemon; ``version`` is this tree's, well above the floor."""
    return encode_host_frame(
        HostHelloFrame(
            version=version,
            frame_protocol_version=1,
            name=name,
            capabilities=list(capabilities or []),
        )
    )


# The hello fields a 0.6.0 host daemon sends; that release predates ``capabilities``.
_OLD_HOST_HELLO_FIELDS = (
    "kind",
    "version",
    "frame_protocol_version",
    "name",
    "runners",
    "configured_harnesses",
    "telemetry_opt_out",
    "installation_id",
)


def _old_host_hello_text(version: str, name: str = _HOST_NAME) -> str:
    """Hello as sent by a daemon that predates capability advertisement."""
    full = json.loads(
        encode_host_frame(HostHelloFrame(version=version, frame_protocol_version=1, name=name))
    )
    return json.dumps({k: full[k] for k in _OLD_HOST_HELLO_FIELDS if k in full})


async def _connect_mock_host(
    app: FastAPI,
    registry: HostRegistry,
    hello: str | None = None,
) -> ApplicationCommunicator:
    comm = ApplicationCommunicator(app, _websocket_scope(f"/v1/hosts/{_HOST_ID}/tunnel"))
    await comm.send_input({"type": "websocket.connect"})
    accepted = await comm.receive_output(timeout=1.0)
    assert accepted["type"] == "websocket.accept"
    await comm.send_input({"type": "websocket.receive", "text": hello or _hello_text()})
    while registry.get(_HOST_ID) is None:
        await asyncio.sleep(0.01)
    return comm


async def _disconnect_mock_host(comm: ApplicationCommunicator) -> None:
    await comm.send_input({"type": "websocket.disconnect", "code": 1000})
    await comm.wait(timeout=5.0)


@pytest.fixture()
def cred_app(
    db_uri: str,
) -> tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore]:
    registry = HostRegistry()
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    app = FastAPI()
    app.include_router(create_host_tunnel_router(registry, host_store), prefix="/v1")
    app.include_router(create_hosts_router(registry, host_store, conv_store), prefix="/v1")

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(
        request: Request,
        exc: OmnigentError,
    ) -> JSONResponse:
        """Convert application errors to structured JSON responses."""
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    return app, registry, host_store, conv_store


@pytest.fixture()
async def cred_setup(
    cred_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> AsyncIterator[
    tuple[FastAPI, HostRegistry, list[HostStoreSecretFrame], dict[str, dict[str, Any]]]
]:
    """Connect a mock host that records store_secret frames and auto-replies.

    ``received`` collects every ``host.store_secret`` frame the route forwards
    (so tests can assert the server passed the credential through faithfully),
    and ``replies`` lets a test override the reply per harness (default: ok +
    the harness flipped ready).
    """
    app, registry, _hs, _cs = cred_app
    comm = await _connect_mock_host(app, registry)
    received: list[HostStoreSecretFrame] = []
    replies: dict[str, dict[str, Any]] = {}

    async def _drain() -> None:
        while True:
            # An idle receive timeout cancels the ASGI app; teardown owns cancellation.
            output = await comm.receive_output(timeout=None)
            if output.get("type") != "websocket.send":
                continue
            text = output.get("text")
            if not isinstance(text, str):
                continue
            frame = decode_host_frame(text)
            if isinstance(frame, HostDetectCredentialsFrame):
                # Fixed non-secret descriptor set for the adopt-detect test.
                await comm.send_input(
                    {
                        "type": "websocket.receive",
                        "text": encode_host_frame(
                            HostDetectCredentialsResultFrame(
                                request_id=frame.request_id,
                                credentials=[
                                    {
                                        "family": "anthropic",
                                        "source": "$ANTHROPIC_API_KEY",
                                        "env_var": "ANTHROPIC_API_KEY",
                                    }
                                ],
                            )
                        ),
                    }
                )
                continue
            if not isinstance(frame, HostStoreSecretFrame):
                continue
            received.append(frame)
            reply = replies.get(frame.harness, {})
            reply_frame = HostStoreSecretResultFrame(
                request_id=frame.request_id,
                status=reply.get("status", "ok"),
                configured_harnesses=reply.get("configured_harnesses", {frame.harness: True}),
                gateway_inference=reply.get("gateway_inference"),
                nexus_auto=reply.get("nexus_auto"),
                error=reply.get("error"),
            )
            await comm.send_input(
                {"type": "websocket.receive", "text": encode_host_frame(reply_frame)}
            )

    drain_task = asyncio.create_task(_drain())
    try:
        yield app, registry, received, replies
    finally:
        drain_task.cancel()
        try:
            with suppress(asyncio.CancelledError):
                await drain_task
        finally:
            await comm.send_input({"type": "websocket.disconnect", "code": 1000})
            await comm.wait(timeout=5.0)


# ── Happy path ──────────────────────────────────────────


async def test_store_key_forwards_frame_and_returns_readiness(
    cred_setup: tuple[
        FastAPI, HostRegistry, list[HostStoreSecretFrame], dict[str, dict[str, Any]]
    ],
) -> None:
    """A key write forwards the credential to the host and returns readiness."""
    app, _reg, received, _replies = cred_setup
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/harnesses/claude/credential",
            json={"kind": "key", "secret": "sk-ant-SECRET", "default_model": "claude-sonnet-4-6"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["object"] == "harness_credential"
    assert body["harness"] == "claude"
    assert body["configured_harnesses"]["claude"] is True
    # The server forwarded the credential faithfully (pass-through).
    assert len(received) == 1
    assert received[0].harness == "claude"
    assert received[0].kind == "key"
    assert received[0].secret_value == "sk-ant-SECRET"


async def test_store_secret_replaces_and_preserves_nexus_capability(
    cred_setup: tuple[
        FastAPI, HostRegistry, list[HostStoreSecretFrame], dict[str, dict[str, Any]]
    ],
) -> None:
    """Secret replies replace Nexus capability without erasing legacy reports."""
    app, registry, _received, replies = cred_setup
    initial = {"codex-native": False, "pi-native": False}
    updated = {"codex-native": True, "pi-native": False}
    registry.record_nexus_auto(_HOST_ID, initial)
    replies["claude"] = {
        "status": "ok",
        "configured_harnesses": {"claude": True},
        "nexus_auto": updated,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/v1/hosts/{_HOST_ID}/harnesses/claude/credential",
            json={"kind": "key", "secret": "sk-ant-SECRET"},
        )
    assert response.status_code == 200, response.text
    assert registry.nexus_auto(_HOST_ID) == updated

    registry.record_nexus_auto(_HOST_ID, initial)
    replies["claude"].pop("nexus_auto")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/v1/hosts/{_HOST_ID}/harnesses/claude/credential",
            json={"kind": "key", "secret": "sk-ant-SECRET"},
        )
    assert response.status_code == 200, response.text
    assert registry.nexus_auto(_HOST_ID) == initial


async def test_store_credential_tolerates_a_garbled_gateway_inference(
    cred_setup: tuple[
        FastAPI, HostRegistry, list[HostStoreSecretFrame], dict[str, dict[str, Any]]
    ],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A host that answers with a non-mapping ``gateway_inference`` must not 500.

    Same property the install route pins: the reply is host-supplied, so it goes
    through the tolerant decode the tunnel path uses and anything that is not a
    string→bool object reads as "unknown". Recording it straight would have
    blown up in ``dict(...)``, turning a successful credential write into a 500
    with the credential already on disk.

    The garbled value is injected at the proxy's return, not through the mock
    host: the frame decoder normalises it on the way in, so a fixture reply
    could never reach the route with it still garbled.
    """
    app, registry, _received, _replies = cred_setup

    async def _garbled_reply(**_kwargs: Any) -> dict[str, Any]:
        """A host reply whose gateway_inference is a list, not a map."""
        return {
            "status": "ok",
            "configured_harnesses": {"claude": True},
            "gateway_inference": ["claude-native"],
        }

    monkeypatch.setattr(
        "omnigent.server.routes.hosts._proxy_store_secret",
        _garbled_reply,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/harnesses/claude/credential",
            json={"kind": "key", "secret": "sk-ant-SECRET"},
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["gateway_inference"] is None
    assert registry.gateway_inference(_HOST_ID) is None


async def test_store_gateway_forwards_base_url(
    cred_setup: tuple[
        FastAPI, HostRegistry, list[HostStoreSecretFrame], dict[str, dict[str, Any]]
    ],
) -> None:
    """A gateway write forwards base_url + wire_api to the host."""
    app, _reg, received, _replies = cred_setup
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/harnesses/codex/credential",
            json={
                "kind": "gateway",
                "secret": "gw-TOKEN",
                "base_url": "https://openrouter.ai/api/v1",
                "wire_api": "chat",
            },
        )
    assert resp.status_code == 200
    assert received[0].kind == "gateway"
    assert received[0].base_url == "https://openrouter.ai/api/v1"
    assert received[0].wire_api == "chat"


@pytest.mark.parametrize(
    "idle_seconds", [pytest.param(0.0, id="immediate"), pytest.param(0.75, id="idle")]
)
async def test_adopt_forwards_env_var_without_secret(
    cred_setup: tuple[
        FastAPI, HostRegistry, list[HostStoreSecretFrame], dict[str, dict[str, Any]]
    ],
    idle_seconds: float,
) -> None:
    """An adopt request forwards the env var name and no secret value."""
    app, _reg, received, _replies = cred_setup
    await asyncio.sleep(idle_seconds)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/harnesses/codex/credential",
            json={"kind": "adopt", "env_var": "OPENAI_API_KEY"},
        )
    assert resp.status_code == 200
    assert received[0].kind == "adopt"
    assert received[0].env_var == "OPENAI_API_KEY"
    assert received[0].secret_value is None


async def test_concurrent_writes_to_one_host_are_serialized(
    cred_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two overlapping credential writes to one host don't interleave.

    The daemon's write is a non-atomic read-modify-write of config.yaml, so the
    route serializes writes per host (credential_write_lock). This drives a host
    that HOLDS its first reply until both requests are in flight, then asserts
    the second frame only reaches the host after the first completes — i.e. the
    lock kept them from overlapping.
    """
    app, registry, _hs, _cs = cred_app
    comm = await _connect_mock_host(app, registry)
    conn = registry.get(_HOST_ID)
    assert conn is not None

    arrivals: asyncio.Queue[HostStoreSecretFrame] = asyncio.Queue()
    second_write_waiting = asyncio.Event()
    original_acquire = conn.credential_write_lock.acquire

    async def observe_acquire() -> bool:
        if conn.credential_write_lock.locked():
            second_write_waiting.set()
        return await original_acquire()

    monkeypatch.setattr(conn.credential_write_lock, "acquire", observe_acquire)

    async def _drain() -> None:
        while True:
            output = await comm.receive_output(timeout=None)
            if output.get("type") != "websocket.send":
                continue
            text = output.get("text")
            if not isinstance(text, str):
                continue
            frame = decode_host_frame(text)
            if not isinstance(frame, HostStoreSecretFrame):
                continue
            arrivals.put_nowait(frame)

    async def reply(frame: HostStoreSecretFrame) -> None:
        await comm.send_input(
            {
                "type": "websocket.receive",
                "text": encode_host_frame(
                    HostStoreSecretResultFrame(
                        request_id=frame.request_id,
                        status="ok",
                        configured_harnesses={frame.harness: True},
                    )
                ),
            }
        )

    try:
        async with (
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
            asyncio.TaskGroup() as tasks,
        ):
            drain_task = tasks.create_task(_drain())
            first = tasks.create_task(
                client.post(
                    f"/v1/hosts/{_HOST_ID}/harnesses/codex/credential",
                    json={"kind": "key", "secret": "sk-1"},
                )
            )
            first_frame = await asyncio.wait_for(arrivals.get(), timeout=5.0)
            assert first_frame.kind == "key"
            second = tasks.create_task(
                client.post(
                    f"/v1/hosts/{_HOST_ID}/harnesses/codex/credential",
                    json={"kind": "gateway", "secret": "sk-2", "base_url": "https://gw/v1"},
                )
            )
            await asyncio.wait_for(second_write_waiting.wait(), timeout=5.0)
            assert not first.done()
            assert not second.done()
            assert set(conn.pending_secret_writes) == {first_frame.request_id}
            assert arrivals.empty()
            await reply(first_frame)
            second_frame = await asyncio.wait_for(arrivals.get(), timeout=5.0)
            assert second_frame.kind == "gateway"
            await reply(second_frame)
            first_response, second_response = await asyncio.wait_for(
                asyncio.gather(first, second), timeout=5.0
            )
            assert first_response.status_code == 200
            assert second_response.status_code == 200
            assert arrivals.empty()
            drain_task.cancel()
    finally:
        await comm.send_input({"type": "websocket.disconnect", "code": 1000})
        await comm.wait(timeout=5.0)


# ── Validation / gating ─────────────────────────────────


async def test_route_hidden_when_flag_off(
    cred_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """With the flag off the route is 404 — the feature is invisible."""
    _app, registry, host_store, conv_store = cred_app
    off_app = FastAPI()
    off_app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            feature_flags=FeatureFlags(),
        ),
        prefix="/v1",
    )
    async with AsyncClient(transport=ASGITransport(app=off_app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/harnesses/claude/credential",
            json={"kind": "key", "secret": "x"},
        )
    assert resp.status_code == 404


# cursor/goose/kimi/hermes are never installable; opencode/qwen ARE installable
# but env-auth (not credential-configurable) — all must get a clean 400 (not a
# 502 from the host bouncing a forwarded frame).
@pytest.mark.parametrize("harness", ["cursor", "goose", "kimi", "hermes", "opencode", "qwen"])
async def test_rejects_non_ui_configurable_harness(
    cred_setup: tuple[
        FastAPI, HostRegistry, list[HostStoreSecretFrame], dict[str, dict[str, Any]]
    ],
    harness: str,
) -> None:
    """A harness outside the UI-auth allowlist is rejected with 400, no frame."""
    app, _reg, received, _replies = cred_setup
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/harnesses/{harness}/credential",
            json={"kind": "key", "secret": "x"},
        )
    assert resp.status_code == 400
    assert received == []


async def test_rejects_unknown_kind(
    cred_setup: tuple[
        FastAPI, HostRegistry, list[HostStoreSecretFrame], dict[str, dict[str, Any]]
    ],
) -> None:
    """An unknown credential kind is rejected with 400 before any frame."""
    app, _reg, received, _replies = cred_setup
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/harnesses/claude/credential",
            json={"kind": "bogus", "secret": "x"},
        )
    assert resp.status_code == 400
    assert received == []


async def test_host_side_failure_maps_to_502(
    cred_setup: tuple[
        FastAPI, HostRegistry, list[HostStoreSecretFrame], dict[str, dict[str, Any]]
    ],
) -> None:
    """A host-side write failure surfaces as 502 with the non-secret reason."""
    app, _reg, _received, replies = cred_setup
    replies["codex"] = {"status": "failed", "error": "a gateway requires a base_url"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/harnesses/codex/credential",
            json={"kind": "gateway", "secret": "x"},
        )
    assert resp.status_code == 502
    assert "a gateway requires a base_url" in resp.json()["detail"]


async def test_unknown_host_returns_404(
    cred_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """Configuring an unknown host returns 404."""
    app, _reg, _hs, _cs = cred_app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/v1/hosts/7139b7e896ef9478abca6480107d1677/harnesses/claude/credential",
            json={"kind": "key", "secret": "x"},
        )
    assert resp.status_code == 404


async def test_offline_host_returns_409(
    cred_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """An offline host returns 409 (no live tunnel to forward on)."""
    app, _reg, host_store, _cs = cred_app
    host_store.upsert_on_connect(host_id=_HOST_ID, name=_HOST_NAME, user_id="local")
    host_store.set_offline(_HOST_ID)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/harnesses/claude/credential",
            json={"kind": "key", "secret": "x"},
        )
    assert resp.status_code == 409


def _auto_reply_store_secret(
    comm: ApplicationCommunicator,
    received: list[HostStoreSecretFrame],
) -> asyncio.Task[None]:
    """Record + auto-ack every forwarded ``host.store_secret`` frame.

    Keeps the old-host gate tests honest AND terminating: a gate regression
    forwards the frame, which lands in ``received`` (failing the assertion)
    instead of dead-waiting the route's 30s timeout. Cancel the task to stop.
    """

    async def _drain() -> None:
        while True:
            output = await comm.receive_output(timeout=None)
            text = output.get("text")
            if output.get("type") != "websocket.send" or not isinstance(text, str):
                continue
            try:
                frame = decode_host_frame(text)
            except ValueError:
                # Non-host frames (e.g. keepalive pings) are not the drain's concern.
                continue
            if not isinstance(frame, HostStoreSecretFrame):
                continue
            received.append(frame)
            await comm.send_input(
                {
                    "type": "websocket.receive",
                    "text": encode_host_frame(
                        HostStoreSecretResultFrame(
                            request_id=frame.request_id,
                            status="ok",
                            configured_harnesses={frame.harness: True},
                        )
                    ),
                }
            )

    return asyncio.create_task(_drain())


def _record_forwarded_kinds(comm: ApplicationCommunicator, kinds: list[str]) -> asyncio.Task[None]:
    """Record the ``kind`` of every frame the server forwards to the mock host."""

    async def _drain() -> None:
        while True:
            output = await comm.receive_output(timeout=None)
            text = output.get("text")
            if output.get("type") == "websocket.send" and isinstance(text, str):
                kinds.append(json.loads(text)["kind"])

    return asyncio.create_task(_drain())


# The rc shape matters: omnigent ships prerelease daemons (v0.6.0rc1, …), and a
# naive major.minor.patch split fails on "0rc1" and would fall through to the
# permissive unparseable path — re-opening the 30s-timeout bug for rc hosts.
@pytest.mark.parametrize("version", ["0.6.0", "0.6.0rc1", "0.6.0.dev0"])
async def test_rejects_host_predating_store_secret_fast_and_clearly(
    cred_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    version: str,
) -> None:
    """A pre-0.7.0 host gets a fast 409 with an update hint — no forwarded frame.

    A 0.6.x daemon has no ``host.store_secret`` handler and silently drops the
    frame, so forwarding it could only end in the 30s timeout blamed on
    responsiveness ("did not respond") — misleading for a host that is online
    and healthy but simply too old. The route must reject before forwarding,
    promptly, naming the version and the remedy.
    """
    app, registry, _hs, _cs = cred_app
    comm = await _connect_mock_host(app, registry, hello=_old_host_hello_text(version))
    received: list[HostStoreSecretFrame] = []
    drain_task = _auto_reply_store_secret(comm, received)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            start = time.monotonic()
            resp = await client.post(
                f"/v1/hosts/{_HOST_ID}/harnesses/claude/credential",
                json={"kind": "key", "secret": "sk-ant-SECRET"},
            )
            elapsed = time.monotonic() - start
    finally:
        drain_task.cancel()
        await asyncio.gather(drain_task, return_exceptions=True)
        await _disconnect_mock_host(comm)

    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    # Actionable: names the too-old version and the remedy …
    assert version in detail
    assert "update omnigent on the host" in detail
    # … and never blames responsiveness — the host answered everything it knows.
    assert "did not respond" not in detail.lower()
    # Rejected before forwarding: the daemon never saw a frame it would drop.
    assert received == []
    # Prompt — nowhere near the 30s store-secret dead wait.
    assert elapsed < 5.0


@pytest.mark.parametrize(
    "hello",
    [
        # Released 0.15.x/0.16.x daemons advertise capability tokens but no
        # harness-setup entry; they serve the frames and must keep writing.
        pytest.param(
            _hello_text(version="0.16.0", capabilities=[CAP_CODEX_SIDE_CHAT]),
            id="0.16.0-tokens-without-harness-setup",
        ),
        # A prerelease of the floor version already ships the frames.
        pytest.param(_old_host_hello_text("0.7.0rc1"), id="0.7.0rc1"),
        # No advertisement + unparseable version stays permissive: never block
        # a host we can't prove is too old.
        pytest.param(_old_host_hello_text("custom-build"), id="unparseable-version"),
    ],
)
async def test_hosts_at_or_above_the_floor_still_write(
    cred_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    hello: str,
) -> None:
    """Every daemon that ships the frames (or can't be proven old) still writes."""
    app, registry, _hs, _cs = cred_app
    comm = await _connect_mock_host(app, registry, hello=hello)
    received: list[HostStoreSecretFrame] = []
    drain_task = _auto_reply_store_secret(comm, received)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/v1/hosts/{_HOST_ID}/harnesses/claude/credential",
                json={"kind": "key", "secret": "sk-ant-SECRET"},
            )
    finally:
        drain_task.cancel()
        await asyncio.gather(drain_task, return_exceptions=True)
        await _disconnect_mock_host(comm)

    assert resp.status_code == 200, resp.text
    assert len(received) == 1


async def test_old_host_gates_detect_install_and_model_options(
    cred_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sibling harness-setup proxies share the same fast old-host gate.

    detect_credentials / install_harness / model_options are the same
    post-0.6.0 frame family — each would otherwise dead-wait its own timeout
    against a daemon that silently drops the frame.
    """
    app, registry, _hs, _cs = cred_app
    # A gate regression forwards frames this host never answers; fail fast on
    # the shortened timeouts instead of waiting out the routes' real ones.
    for name in (
        "_STORE_SECRET_TIMEOUT_S",
        "_INSTALL_HARNESS_TIMEOUT_S",
        "_MODEL_OPTIONS_TIMEOUT_S",
    ):
        monkeypatch.setattr(f"omnigent.server.routes.hosts.{name}", 2.0)
    comm = await _connect_mock_host(app, registry, hello=_old_host_hello_text("0.6.0"))
    forwarded: list[str] = []
    drain_task = _record_forwarded_kinds(comm, forwarded)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            detect = await client.get(f"/v1/hosts/{_HOST_ID}/credentials/detected")
            install = await client.post(f"/v1/hosts/{_HOST_ID}/harnesses/claude/install")
            models = await client.get(f"/v1/hosts/{_HOST_ID}/harnesses/claude/model-options")
    finally:
        drain_task.cancel()
        await asyncio.gather(drain_task, return_exceptions=True)
        await _disconnect_mock_host(comm)
    assert forwarded == []
    for resp in (detect, install, models):
        assert resp.status_code == 409, resp.text
        assert "update omnigent on the host" in resp.json()["detail"]
        assert "did not respond" not in resp.json()["detail"].lower()


async def test_non_owner_returns_403(
    cred_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """A host owned by another user returns 403 — not configurable by non-owners."""
    from typing import Any as _Any

    from omnigent.server.auth import AuthProvider

    _app, _reg, host_store, conv_store = cred_app

    class _Stub(AuthProvider):
        def get_user_id(self, request: _Any) -> str | None:
            return request.headers.get("X-Test-User")

    auth = _Stub()
    auth_app = FastAPI()
    registry = HostRegistry()
    auth_app.include_router(
        create_host_tunnel_router(registry, host_store, auth_provider=auth), prefix="/v1"
    )
    auth_app.include_router(
        create_hosts_router(registry, host_store, conv_store, auth_provider=auth), prefix="/v1"
    )
    host_store.upsert_on_connect(host_id=_HOST_ID, name=_HOST_NAME, user_id="alice@example.com")

    async with AsyncClient(
        transport=ASGITransport(app=auth_app), base_url="http://test"
    ) as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/harnesses/claude/credential",
            json={"kind": "key", "secret": "x"},
            headers={"X-Test-User": "bob@example.com"},
        )
    assert resp.status_code == 403


# ── Adopt-detect ────────────────────────────────────────


async def test_detect_credentials_returns_non_secret_descriptors(
    cred_setup: tuple[
        FastAPI, HostRegistry, list[HostStoreSecretFrame], dict[str, dict[str, Any]]
    ],
) -> None:
    """The detect route returns the host's adoptable creds (non-secret)."""
    app, _reg, _received, _replies = cred_setup
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/credentials/detected")
    assert resp.status_code == 200
    body = resp.json()
    assert body["object"] == "detected_credentials"
    assert body["credentials"] == [
        {"family": "anthropic", "source": "$ANTHROPIC_API_KEY", "env_var": "ANTHROPIC_API_KEY"}
    ]


async def test_detect_credentials_hidden_when_flag_off(
    cred_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """With the flag off the detect route is 404."""
    _app, registry, host_store, conv_store = cred_app
    off_app = FastAPI()
    off_app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            feature_flags=FeatureFlags(),
        ),
        prefix="/v1",
    )
    async with AsyncClient(transport=ASGITransport(app=off_app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/credentials/detected")
    assert resp.status_code == 404
