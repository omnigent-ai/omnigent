"""Integration tests for the host REST API endpoints."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path

import pytest
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.host.frames import (
    CAP_CHROME_COPY_SIGN_INS,
    CAP_CHROME_PROFILE_SETUP,
    CAP_CHROME_PROFILE_SETUP_CONFIG,
    CAP_HARNESS_ACCOUNTS,
    CAP_HARNESS_LOGIN,
    CAP_LONG_SESSION_MESSAGES,
    HARNESS_NOT_CONFIGURED_ERROR_CODE,
    WORKSPACE_MISSING_ERROR_CODE,
    HostChromeProfileSetupSettingsFrame,
    HostDiskStatusFrame,
    HostDiskVolume,
    HostHelloFrame,
    HostLaunchRunnerResultFrame,
    HostProbeAccountsFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.runner.chrome_browser_profile import ChromeBrowserProfileSetup
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL
from omnigent.server.feature_flags import DeploymentGate
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes._host_launch import HostLaunchTarget, resolve_host_launch
from omnigent.server.routes.host_tunnel import create_host_tunnel_router
from omnigent.server.routes.hosts import create_hosts_router
from omnigent.server.routes.skills import create_skills_router
from omnigent.server.sharing_settings import SiblingSessionDestinations
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.sandbox_profile_store import SandboxProfileStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
    SqlAlchemyScheduledTaskStore,
)
from tests.budgets import budget
from tests.server.helpers import websocket_scope as _websocket_scope

pytestmark = pytest.mark.asyncio

_HOST_ID = "33296f9b15e02671c34e013dd711407e"
# Binding persistence can exceed two seconds under parallel CI load.
# A receive timeout cancels the ASGI app and disconnects the fake host.
_LAUNCH_FRAME_TIMEOUT_S = 10.0


def _blocking_gate(
    workspace: ContextVar[str],
) -> tuple[Callable[[], bool], threading.Event, threading.Event]:
    entered, release = threading.Event(), threading.Event()

    def enabled() -> bool:
        current = workspace.get()
        if current == "slow":
            entered.set()
            if not release.wait(timeout=budget(5)):
                raise TimeoutError("gate wasn't released while another host connected")
        return current in {"slow", "fast"}

    return enabled, entered, release


def _add_workspace_middleware(
    app: FastAPI, workspace: ContextVar[str], workspaces: dict[str, str]
) -> None:
    class WorkspaceContext:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            token = workspace.set(workspaces[scope["path"]])
            try:
                await self.app(scope, receive, send)
            finally:
                workspace.reset(token)

    app.add_middleware(WorkspaceContext)


def _make_hello(
    name: str = "test-laptop",
    configured_harnesses: dict[str, bool | str] | None = None,
    gateway_inference: dict[str, bool] | None = None,
    harness_accounts: dict[str, dict[str, object]] | None = None,
    capabilities: list[str] | None = None,
    workspace_file_mentions: dict[str, bool] | None = None,
) -> str:
    """Encode a HostHelloFrame for tests.

    :param name: Human-readable host name.
    :param configured_harnesses: Per-harness readiness map to report,
        e.g. ``{"claude-sdk": True}``; ``None`` mimics an older host
        that doesn't report it.
    :param gateway_inference: Per-harness AI-Gateway-backed inference map to
        report, e.g. ``{"claude-native": True}``; ``None`` mimics a host that
        doesn't report it.
    :returns: JSON-encoded hello frame.
    """
    return encode_host_frame(
        HostHelloFrame(
            version="0.1.0-test",
            frame_protocol_version=1,
            name=name,
            configured_harnesses=configured_harnesses,
            gateway_inference=gateway_inference,
            harness_accounts=harness_accounts,
            capabilities=capabilities or [],
            workspace_file_mentions=workspace_file_mentions,
        )
    )


@pytest.fixture()
def host_api_app(
    db_uri: str,
) -> tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore]:
    """FastAPI app with host tunnel + REST routes and stores.

    :param db_uri: SQLite URI from the shared fixture.
    :returns: Tuple of (app, registry, host_store, conv_store).
    """
    return _build_host_api_app(db_uri)


def _build_host_api_app(
    db_uri: str,
    *,
    harness_install: bool | Callable[[], bool] | None = None,
    chrome_profile_setup: ChromeBrowserProfileSetup | None = None,
    chrome_browser_profile_setup_enabled: DeploymentGate = True,
) -> tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore]:
    """Build one replica's app over *db_uri*.

    Separate from the fixture so a test can stand up a SECOND replica on the
    same database — a server restart, which keeps every host row but starts with
    an empty registry.

    :param db_uri: SQLite URI from the shared fixture.
    :param harness_install: Optional harness-repair feature override.
    :param chrome_profile_setup: Chrome browser profile setup sent to capable hosts.
    :returns: Tuple of (app, registry, host_store, conv_store).
    """
    registry = HostRegistry()
    host_store = HostStore(db_uri)
    registry.launch_authorizer = host_store.admit_launch
    conv_store = SqlAlchemyConversationStore(db_uri)
    app = FastAPI()
    app.include_router(
        create_host_tunnel_router(
            registry,
            host_store,
            harness_install=False if harness_install is None else harness_install,
            chrome_profile_setup=chrome_profile_setup,
            chrome_browser_profile_setup_enabled=chrome_browser_profile_setup_enabled,
        ),
        prefix="/v1",
    )
    app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            harness_install=harness_install,
        ),
        prefix="/v1",
    )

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
def host_api_app_with_tasks(
    db_uri: str,
) -> tuple[FastAPI, HostStore, SqlAlchemyScheduledTaskStore]:
    """Host REST app wired to a scheduled-task store.

    Separate from :func:`host_api_app` because only the deregistration
    tests need the scheduler wiring.

    :param db_uri: SQLite URI from the shared fixture.
    :returns: Tuple of (app, host_store, scheduled_task_store).
    """
    registry = HostRegistry()
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    task_store = SqlAlchemyScheduledTaskStore(db_uri)
    app = FastAPI()
    app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            scheduled_task_store=task_store,
        ),
        prefix="/v1",
    )
    return app, host_store, task_store


async def _connect_host(
    app: FastAPI,
    registry: HostRegistry,
    host_id: str = _HOST_ID,
    name: str = "test-laptop",
    configured_harnesses: dict[str, bool | str] | None = None,
    gateway_inference: dict[str, bool] | None = None,
    harness_accounts: dict[str, dict[str, object]] | None = None,
    capabilities: list[str] | None = None,
    workspace_file_mentions: dict[str, bool] | None = None,
) -> ApplicationCommunicator:
    """Connect a mock host via WebSocket tunnel.

    :param app: FastAPI app with host tunnel route.
    :param registry: Host registry to poll for registration.
    :param host_id: Host identifier.
    :param name: Host name for the hello frame.
    :param configured_harnesses: Readiness map for the hello frame,
        e.g. ``{"codex": False}``; ``None`` mimics an older host.
    :param gateway_inference: Gateway-inference map for the hello frame,
        e.g. ``{"codex": True}``; ``None`` mimics a host that doesn't report it.
    :returns: Connected ASGI communicator.
    """
    path = f"/v1/hosts/{host_id}/tunnel"
    comm = ApplicationCommunicator(app, _websocket_scope(path))
    await comm.send_input({"type": "websocket.connect"})
    accepted = await comm.receive_output(timeout=budget(1.0))
    assert accepted["type"] == "websocket.accept"

    await comm.send_input(
        {
            "type": "websocket.receive",
            "text": _make_hello(
                name,
                configured_harnesses,
                gateway_inference,
                harness_accounts,
                capabilities,
                workspace_file_mentions,
            ),
        },
    )
    while registry.get(host_id) is None:
        await asyncio.sleep(0.01)

    return comm


async def test_list_hosts_empty(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify list_hosts returns empty when no hosts are connected.

    If a non-empty list is returned, the owner filter is broken
    or stale data leaked.
    """
    app, _reg, _hs, _cs = host_api_app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/hosts")
    assert resp.status_code == 200
    assert resp.json()["hosts"] == []


async def test_list_hosts_returns_connected_host(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify a connected host appears in the list with status 'online'.

    If status is 'offline' or the host is missing, the DB upsert
    or registry enrichment is broken.
    """
    app, registry, _hs, _cs = host_api_app
    _comm = await _connect_host(app, registry)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/hosts")

    assert resp.status_code == 200
    hosts = resp.json()["hosts"]
    # Exactly one host should be listed.
    assert len(hosts) == 1, (
        f"Expected 1 host, got {len(hosts)}. "
        "Either the upsert didn't write or the owner filter excluded it."
    )
    assert hosts[0]["host_id"] == _HOST_ID
    assert hosts[0]["name"] == "test-laptop"
    assert hosts[0]["status"] == "online"
    # A tunnel-connected (user-owned) host is not sandbox-backed; the
    # field must be present and None so clients can tell it apart from
    # server-managed hosts without a schema sniff.
    assert hosts[0]["sandbox_provider"] is None


async def test_list_hosts_reports_sandbox_provider_for_managed_host(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify a server-managed sandbox host carries its provider in the list.

    Clients (the web UI host pickers) hide sandbox-backed hosts based
    on this field. If it comes back None or missing for a managed
    host, sandbox hosts reappear in the pickers as if they were
    user-connectable machines.
    """
    app, _reg, host_store, _cs = host_api_app
    host_store.register_managed_host(
        host_id="b8a8862c405a01143b4373e2b155b02a",
        name="sandbox-host",
        # Auth is disabled in this fixture, so list_hosts resolves the
        # caller to the reserved "local" owner — the managed host must
        # belong to it to be visible.
        user_id="local",
        token="launch-token-secret",
        provider="modal",
        sandbox_id="sb-12345",
        token_expires_at=int(time.time()) + 3600,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/hosts")

    assert resp.status_code == 200
    hosts = resp.json()["hosts"]
    assert len(hosts) == 1, (
        f"Expected exactly the managed host, got {len(hosts)} hosts. "
        "Either register_managed_host didn't persist or the owner "
        "filter excluded it."
    )
    assert hosts[0]["host_id"] == "b8a8862c405a01143b4373e2b155b02a"
    # Pre-registered managed hosts start offline until the in-sandbox
    # host process dials the tunnel.
    assert hosts[0]["status"] == "offline"
    assert hosts[0]["sandbox_provider"] == "modal"


async def test_get_host_returns_details(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify get_host returns the correct details for a connected host.
    """
    app, registry, _hs, _cs = host_api_app
    _comm = await _connect_host(app, registry)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}")

    assert resp.status_code == 200
    data = resp.json()
    assert data["host_id"] == _HOST_ID
    assert data["name"] == "test-laptop"
    assert data["status"] == "online"
    # Detail endpoint mirrors list_hosts: a tunnel-connected host is
    # not sandbox-backed, so the field is present and None.
    assert data["sandbox_provider"] is None


async def test_hosts_api_surfaces_configured_harnesses(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify the readiness map a host reports in its hello is persisted
    and surfaced by both GET /v1/hosts and GET /v1/hosts/{id}.

    This is the data path the web agent picker's "not configured"
    warning reads. If the map is dropped anywhere along
    hello → upsert_on_connect → hosts route, the picker silently
    stops warning (None reads as unknown).
    """
    app, registry, _hs, _cs = host_api_app
    _comm = await _connect_host(
        app,
        registry,
        configured_harnesses={"claude-sdk": True, "codex": "needs-auth"},
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listing = await client.get("/v1/hosts")
        single = await client.get(f"/v1/hosts/{_HOST_ID}")

    assert listing.status_code == 200
    # Exact map equality end-to-end: the False bit is what drives the
    # picker warning; a lossy encode/persist would drop it.
    assert listing.json()["hosts"][0]["configured_harnesses"] == {
        "claude-sdk": True,
        "codex": "needs-auth",
    }
    assert single.status_code == 200
    assert single.json()["configured_harnesses"] == {"claude-sdk": True, "codex": "needs-auth"}


async def test_hosts_api_configured_harnesses_null_for_older_host(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify a host that doesn't report readiness (older build) lists
    with configured_harnesses null — unknown, not {}.

    An empty dict would read as "explicitly reported, nothing
    configured" only if a key were looked up — but null is the
    contract the web helper keys on to suppress warnings entirely.
    """
    app, registry, _hs, _cs = host_api_app
    _comm = await _connect_host(app, registry)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/hosts")

    assert resp.status_code == 200
    assert resp.json()["hosts"][0]["configured_harnesses"] is None


async def test_harness_accounts_are_live_only_and_login_support_is_explicit(
    db_uri: str,
) -> None:
    """Account PII follows the local tunnel and is never read from the host row."""
    app, registry, _hs, _cs = _build_host_api_app(db_uri, harness_install=True)
    _comm = await _connect_host(
        app,
        registry,
        configured_harnesses={"codex": True},
        harness_accounts={"codex": {"kind": "chatgpt", "email": "person@example.test"}},
        capabilities=[CAP_HARNESS_ACCOUNTS, CAP_HARNESS_LOGIN],
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        connected = (await client.get("/v1/hosts")).json()["hosts"][0]
    assert connected["harness_accounts"] == {
        "codex": {"kind": "chatgpt", "email": "person@example.test"}
    }
    assert connected["harness_accounts_supported"] is True
    assert connected["harness_login_supported"] is True

    other_app, _other_registry, _other_store, _other_conversations = _build_host_api_app(
        db_uri, harness_install=True
    )
    async with AsyncClient(
        transport=ASGITransport(app=other_app), base_url="http://test"
    ) as client:
        disconnected = (await client.get("/v1/hosts")).json()["hosts"][0]
        detail = (await client.get(f"/v1/hosts/{_HOST_ID}")).json()
    assert "harness_accounts" not in disconnected
    assert "harness_accounts" not in detail
    assert disconnected["harness_accounts_supported"] is False
    assert detail["harness_accounts_supported"] is False
    assert disconnected["harness_login_supported"] is False
    assert detail["harness_login_supported"] is False


@pytest.mark.parametrize(
    ("capabilities", "supported"),
    [([CAP_LONG_SESSION_MESSAGES], True), ([], False)],
    ids=["current-host", "older-host"],
)
async def test_long_session_message_support_follows_the_live_host(
    db_uri: str, capabilities: list[str], supported: bool
) -> None:
    """Automation forms size instructions by what the polling host's runners accept."""
    app, registry, _hs, _cs = _build_host_api_app(db_uri)
    _comm = await _connect_host(app, registry, capabilities=capabilities)
    other_app, _other_registry, _other_store, _other_conversations = _build_host_api_app(db_uri)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listed = (await client.get("/v1/hosts")).json()["hosts"][0]
        detail = (await client.get(f"/v1/hosts/{_HOST_ID}")).json()
    async with AsyncClient(
        transport=ASGITransport(app=other_app), base_url="http://test"
    ) as client:
        unverified = (await client.get("/v1/hosts")).json()["hosts"][0]

    assert listed["long_session_messages_supported"] is supported
    assert detail["long_session_messages_supported"] is supported
    # A replica without the tunnel can't confirm support.
    assert unverified["long_session_messages_supported"] is False


@pytest.mark.parametrize(
    ("harness_install", "capabilities", "expects_probe"),
    [
        (True, [CAP_HARNESS_ACCOUNTS], True),
        (lambda: True, [CAP_HARNESS_ACCOUNTS], True),
        (False, [CAP_HARNESS_ACCOUNTS], False),
        (lambda: False, [CAP_HARNESS_ACCOUNTS], False),
        (True, [], False),
    ],
    ids=["on", "callable-on", "off", "callable-off", "old-host"],
)
async def test_connect_requests_accounts_only_when_enabled_and_supported(
    db_uri: str,
    harness_install: bool | Callable[[], bool],
    capabilities: list[str],
    expects_probe: bool,
) -> None:
    """Registration stays non-blocking and only enabled capable hosts are probed."""
    app, registry, _host_store, _conversations = _build_host_api_app(
        db_uri,
        harness_install=harness_install,
    )
    comm = await _connect_host(app, registry, capabilities=capabilities)
    conn = registry.get(_HOST_ID)
    assert conn is not None
    for _ in range(20):
        if conn.pending_harness_account_probes:
            break
        await asyncio.sleep(0.01)

    assert bool(conn.pending_harness_account_probes) is expects_probe
    if expects_probe:
        output = await comm.receive_output(timeout=1)
        assert output["type"] == "websocket.send"
        assert isinstance(decode_host_frame(output["text"]), HostProbeAccountsFrame)


_DOMAINS_ONLY_SETTING = ChromeBrowserProfileSetup(copy_sign_in_domains=["example.com"])


@pytest.mark.parametrize(
    ("capabilities", "has_setting", "expects_settings"),
    [
        ([CAP_CHROME_PROFILE_SETUP], True, True),
        ([], True, False),
        ([CAP_CHROME_PROFILE_SETUP], False, False),
        ([CAP_CHROME_PROFILE_SETUP, CAP_CHROME_COPY_SIGN_INS], "domains_only", True),
        # A host that predates copy_sign_in_domains would read it as invalid.
        ([CAP_CHROME_PROFILE_SETUP], "domains_only", False),
    ],
    ids=[
        "current-host",
        "older-host",
        "no-server-setting",
        "domains-only-copy-host",
        "domains-only-older-host",
    ],
)
async def test_connect_sends_chrome_profile_setup_only_to_capable_hosts(
    db_uri: str, capabilities: list[str], has_setting: bool | str, expects_settings: bool
) -> None:
    """An older host, or a server without a setting, sends no frame; hosts keep their own."""
    setting = (
        _DOMAINS_ONLY_SETTING
        if has_setting == "domains_only"
        else ChromeBrowserProfileSetup(
            setup_start_url="https://sso.example.com/start",
            needs_setup_patterns=[r"https://sso\.example\.com/signin.*"],
        )
        if has_setting
        else None
    )
    gate_calls: list[bool] = []

    def profile_setup_enabled() -> bool:
        gate_calls.append(True)
        return True

    app, registry, _host_store, _conversations = _build_host_api_app(
        db_uri,
        chrome_profile_setup=setting,
        chrome_browser_profile_setup_enabled=profile_setup_enabled,
    )
    comm = await _connect_host(app, registry, capabilities=capabilities)

    if expects_settings:
        output = await comm.receive_output(timeout=1)
        frame = decode_host_frame(output["text"])
        assert isinstance(frame, HostChromeProfileSetupSettingsFrame)
        assert ChromeBrowserProfileSetup.model_validate(frame.profile_setup) == setting
    else:
        assert await comm.receive_nothing(timeout=0.2)
    assert gate_calls == ([True] if expects_settings else [])


@pytest.mark.parametrize(
    ("capabilities", "expects_prefix"),
    [
        ([CAP_CHROME_PROFILE_SETUP, CAP_CHROME_PROFILE_SETUP_CONFIG], True),
        ([CAP_CHROME_PROFILE_SETUP], False),
    ],
    ids=["current-host", "host-without-match-modes"],
)
async def test_a_prefix_setting_reaches_older_hosts_as_equivalent_regexes(
    db_uri: str, capabilities: list[str], expects_prefix: bool
) -> None:
    setting = ChromeBrowserProfileSetup(
        setup_start_url="https://sso.example.com/start",
        needs_setup_patterns=["https://sso.example.com/signin"],
        needs_setup_match="prefix",
    )
    app, registry, _host_store, _conversations = _build_host_api_app(
        db_uri, chrome_profile_setup=setting
    )
    comm = await _connect_host(app, registry, capabilities=capabilities)

    frame = decode_host_frame((await comm.receive_output(timeout=1))["text"])
    assert isinstance(frame, HostChromeProfileSetupSettingsFrame)
    if expects_prefix:
        assert frame.profile_setup == setting.to_json_object()
    else:
        assert "needs_setup_match" not in frame.profile_setup
        assert frame.profile_setup["needs_setup_patterns"] == [
            r"https://sso\.example\.com/signin.*"
        ]


async def test_slow_profile_setup_gate_keeps_hosts_responsive_and_unregistered_until_ready(
    db_uri: str,
) -> None:
    workspace = ContextVar("workspace", default="outside-request")
    profile_setup_enabled, entered, release = _blocking_gate(workspace)
    setting = ChromeBrowserProfileSetup(setup_start_url="https://sso.example.com/start")
    app, registry, _hosts, _conversations = _build_host_api_app(
        db_uri,
        chrome_profile_setup=setting,
        chrome_browser_profile_setup_enabled=profile_setup_enabled,
    )
    slow_host_id, fast_host_id = str(uuid.uuid4()), str(uuid.uuid4())
    slow_path, fast_path = (
        f"/v1/hosts/{host_id}/tunnel" for host_id in (slow_host_id, fast_host_id)
    )
    _add_workspace_middleware(app, workspace, {slow_path: "slow", fast_path: "fast"})
    slow = ApplicationCommunicator(app, _websocket_scope(slow_path))
    fast = ApplicationCommunicator(app, _websocket_scope(fast_path))
    started: list[ApplicationCommunicator] = []
    try:
        for connection in (slow, fast):
            started.append(connection)
            await connection.send_input({"type": "websocket.connect"})
            assert (await connection.receive_output(timeout=budget(2)))[
                "type"
            ] == "websocket.accept"
            await connection.send_input(
                {
                    "type": "websocket.receive",
                    "text": _make_hello(capabilities=[CAP_CHROME_PROFILE_SETUP]),
                }
            )
            if connection is slow:
                assert await asyncio.to_thread(entered.wait, budget(2))
                # Launch/recovery cannot discover this connection before setup is decided.
                assert registry.get(slow_host_id) is None
        frame = decode_host_frame((await fast.receive_output(timeout=budget(2)))["text"])
        assert isinstance(frame, HostChromeProfileSetupSettingsFrame)
        assert frame.profile_setup == setting.to_json_object()
        assert await slow.receive_nothing(timeout=budget(0.01))
        assert registry.get(slow_host_id) is None
        release.set()
        frame = decode_host_frame((await slow.receive_output(timeout=budget(2)))["text"])
        assert isinstance(frame, HostChromeProfileSetupSettingsFrame)
        assert frame.profile_setup == setting.to_json_object()
        assert registry.get(slow_host_id) is not None
    finally:
        release.set()
        for connection in started:
            await connection.send_input({"type": "websocket.disconnect", "code": 1000})
            await connection.wait(timeout=budget(5))


async def test_profile_setup_is_gated_in_each_host_connections_workspace(db_uri: str) -> None:
    workspace = ContextVar("workspace", default="outside-request")
    setting = ChromeBrowserProfileSetup(setup_start_url="https://sso.example.com/start")
    settings = {"enabled": True, "disabled": False}
    calls: list[str] = []

    def profile_setup_enabled() -> bool:
        current = workspace.get()
        calls.append(current)
        if current == "error":
            raise RuntimeError("flag unavailable")
        return settings[current]

    app, registry, _hosts, _conversations = _build_host_api_app(
        db_uri,
        chrome_profile_setup=setting,
        chrome_browser_profile_setup_enabled=profile_setup_enabled,
    )
    assert calls == []
    workspaces: dict[str, str] = {}

    _add_workspace_middleware(app, workspace, workspaces)
    steps = (("enabled", setting), ("disabled", None), ("error", None), ("enabled", setting))
    for index, (current, expected) in enumerate(steps):
        host_id = str(uuid.uuid4())
        workspaces[f"/v1/hosts/{host_id}/tunnel"] = current
        comm = await _connect_host(
            app,
            registry,
            host_id=host_id,
            name=f"profile-host-{index}",
            capabilities=[CAP_CHROME_PROFILE_SETUP],
        )
        if expected is not None:
            frame = decode_host_frame((await comm.receive_output(timeout=1))["text"])
            assert isinstance(frame, HostChromeProfileSetupSettingsFrame)
            assert frame.profile_setup == expected.to_json_object()
        else:
            assert await comm.receive_nothing(timeout=0.2)
        assert calls == [step[0] for step in steps[: index + 1]]

    settings["enabled"] = False
    assert await comm.receive_nothing(timeout=0.2)
    assert calls == [step[0] for step in steps]

    await comm.send_input({"type": "websocket.disconnect", "code": 1000})
    await comm.wait(timeout=5)
    assert registry.get(host_id) is None
    reconnected = await _connect_host(
        app, registry, host_id=host_id, capabilities=[CAP_CHROME_PROFILE_SETUP]
    )
    assert await reconnected.receive_nothing(timeout=0.2)
    assert calls == [*[step[0] for step in steps], "enabled"]


async def test_hosts_api_surfaces_gateway_inference(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify the gateway-inference map a host reports in its hello is held in
    memory and surfaced by both GET /v1/hosts and GET /v1/hosts/{id}.

    This is the signal the web UI gates Smart Routing on. If it is dropped
    anywhere along hello → host registry → hosts route, the UI would offer
    Smart Routing on a host whose apply layer cannot work.
    """
    app, registry, _hs, _cs = host_api_app
    _comm = await _connect_host(
        app,
        registry,
        configured_harnesses={"claude-native": True, "codex": True},
        gateway_inference={"claude-native": True, "codex": False},
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listing = await client.get("/v1/hosts")
        single = await client.get(f"/v1/hosts/{_HOST_ID}")

    assert listing.status_code == 200
    assert listing.json()["hosts"][0]["gateway_inference"] == {
        "claude-native": True,
        "codex": False,
    }
    assert single.status_code == 200
    assert single.json()["gateway_inference"] == {"claude-native": True, "codex": False}


async def test_hosts_api_gateway_inference_null_for_older_host(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify a host that never reported gateway inference lists with
    ``gateway_inference`` null — unknown, never ``{}``.

    ``{}`` would gate Smart Routing away from every old host; ``null`` is the
    contract the web helper keys on to leave it enabled.
    """
    app, registry, _hs, _cs = host_api_app
    _comm = await _connect_host(app, registry)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listing = await client.get("/v1/hosts")
        single = await client.get(f"/v1/hosts/{_HOST_ID}")

    assert listing.status_code == 200
    assert listing.json()["hosts"][0]["gateway_inference"] is None
    assert single.status_code == 200
    assert single.json()["gateway_inference"] is None
    assert single.json()["workspace_file_mentions"] is None


async def test_gateway_inference_reconverges_after_a_server_restart(
    db_uri: str,
) -> None:
    """
    Verify a restarted server re-learns gateway backing from the reconnect, with
    no database state behind it, and that router selection follows.

    The restart→unknown window is the cost of holding the map in memory, so it
    has to be bounded by the handshake: while the fresh replica has no report,
    the unknown-is-backed rule keeps the external router in play; the moment the
    host reconnects and re-reports "claude is off-gateway", selection drops back
    to the built-in judge — permanently, with nothing to migrate or backfill.
    """
    from omnigent.server.routes._sessions.common import set_server_host_registry
    from omnigent.server.routing_backend import RoutingBackends, gateway_backs_all, select_router

    external = object()
    local = object()
    backends = RoutingBackends(external=external, local=local)  # type: ignore[arg-type]

    def _source(host: object) -> str | None:
        choice = select_router(
            backends, gateway_backed=gateway_backs_all(host, ("claude-native",))
        )
        return choice.source if choice is not None else None

    app, registry, host_store, _cs = _build_host_api_app(db_uri)
    set_server_host_registry(registry)
    try:
        comm = await _connect_host(app, registry, gateway_inference={"claude-native": False})
        host = host_store.get_host(_HOST_ID)
        assert host is not None
        assert _source(host) == "oss-llm"

        # Restart: the hosts row survives, every in-memory report is gone.
        with contextlib.suppress(Exception):
            await comm.send_input({"type": "websocket.disconnect", "code": 1000})
        restarted_app, restarted_registry, restarted_store, _cs2 = _build_host_api_app(db_uri)
        set_server_host_registry(restarted_registry)
        restarted_host = restarted_store.get_host(_HOST_ID)
        assert restarted_host is not None
        assert restarted_registry.gateway_inference(_HOST_ID) is None
        assert _source(restarted_host) == "databricks-aigw"

        # The host reconnects and re-reports; the replica converges.
        _recomm = await _connect_host(
            restarted_app,
            restarted_registry,
            gateway_inference={"claude-native": False},
        )
        assert restarted_registry.gateway_inference(_HOST_ID) == {"claude-native": False}
        assert _source(restarted_host) == "oss-llm"

        async with AsyncClient(
            transport=ASGITransport(app=restarted_app), base_url="http://test"
        ) as client:
            single = await client.get(f"/v1/hosts/{_HOST_ID}")
        assert single.json()["gateway_inference"] == {"claude-native": False}
    finally:
        set_server_host_registry(None)


async def test_get_host_404(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify get_host returns 404 for an unknown host_id.
    """
    app, _reg, _hs, _cs = host_api_app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/hosts/aababcc3941edb738172734a9ab7bb8c")
    assert resp.status_code == 404


async def test_delete_host_removes_offline_host(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    DELETE /v1/hosts/{id} removes a retired (offline) host so it stops
    polluting the pickers, and the row is gone from the store.

    Regression for #2038: there was no API to deregister a
    self-registered host, so a decommissioned machine lingered in every
    host picker forever.
    """
    app, _reg, host_store, _cs = host_api_app
    host_store.upsert_on_connect(_HOST_ID, "retired-vm", "local")
    host_store.set_offline(_HOST_ID)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/v1/hosts/{_HOST_ID}")
        listing = await client.get("/v1/hosts")

    assert resp.status_code == 204, f"expected 204, got {resp.status_code}: {resp.text}"
    # Row is actually gone: neither the store nor the picker sees it.
    assert host_store.get_host(_HOST_ID) is None
    assert listing.json()["hosts"] == []


async def test_delete_host_404_unknown(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """DELETE returns 404 for a host_id that does not exist."""
    app, _reg, _hs, _cs = host_api_app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete("/v1/hosts/aababcc3941edb738172734a9ab7bb8c")
    assert resp.status_code == 404


async def test_delete_host_409_when_online(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    DELETE refuses an online host with 409 and leaves it in place, so an
    active machine is not pulled out from under running work.
    """
    app, registry, host_store, _cs = host_api_app
    _comm = await _connect_host(app, registry)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/v1/hosts/{_HOST_ID}")

    assert resp.status_code == 409, f"expected 409 for an online host, got {resp.status_code}"
    # Untouched: the live host is still registered.
    assert host_store.get_host(_HOST_ID) is not None


async def test_delete_host_409_managed_sandbox(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    DELETE refuses a server-managed sandbox host with 409: its lifecycle
    belongs to the server that created it, and deleting only the row
    would orphan the live sandbox.
    """
    app, _reg, host_store, _cs = host_api_app
    managed_id = "b8a8862c405a01143b4373e2b155b02a"
    host_store.register_managed_host(
        host_id=managed_id,
        name="sandbox-host",
        user_id="local",
        token="launch-token-secret",
        provider="modal",
        sandbox_id="sb-12345",
        token_expires_at=int(time.time()) + 3600,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/v1/hosts/{managed_id}")

    assert resp.status_code == 409, f"expected 409 for a managed host, got {resp.status_code}"
    assert host_store.get_host(managed_id) is not None


async def test_delete_host_unbinds_bound_sessions(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Deleting a host unbinds any session still pointing at it: the
    session's ``host_id`` is nulled rather than left dangling at a row
    that no longer exists.
    """
    app, _reg, host_store, conv_store = host_api_app
    host_store.upsert_on_connect(_HOST_ID, "retired-vm", "local")
    host_store.set_offline(_HOST_ID)
    conv = conv_store.create_conversation(agent_id=None)
    # workspace is required alongside host_id by the row check constraint.
    conv_store.set_host_id(conv.id, _HOST_ID, workspace="/tmp/ws")
    assert conv_store.get_conversation(conv.id).host_id == _HOST_ID

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/v1/hosts/{_HOST_ID}")

    assert resp.status_code == 204
    unbound = conv_store.get_conversation(conv.id)
    assert unbound is not None
    assert unbound.host_id is None, "a deleted host must not leave sessions bound to a dead row"


async def test_delete_host_fully_unbinds_runner_bound_session(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Deleting a host clears the whole binding of a runner-bound session,
    not just ``host_id``.

    The realistic decommission case: the daemon is gone (so the host
    reads offline) but the session it launched still carries a
    ``runner_id``, ``workspace``, and ``git_branch``. Leaving any of
    those set wedges the session for good — it cannot relaunch (gated on
    ``host_id``), cannot rebind (the atomic bind matches only
    ``runner_id IS NULL``), and cannot be stopped (needs both ids).
    """
    app, _reg, host_store, conv_store = host_api_app
    host_store.upsert_on_connect(_HOST_ID, "retired-vm", "local")
    host_store.set_offline(_HOST_ID)
    conv = conv_store.create_conversation(agent_id=None)
    conv_store.set_host_id(conv.id, _HOST_ID, workspace="/tmp/ws", git_branch="feature/x")
    assert conv_store.set_runner_id(conv.id, "runner_token_deadbeef")
    bound = conv_store.get_conversation(conv.id)
    assert bound.runner_id == "runner_token_deadbeef"
    assert bound.workspace == "/tmp/ws"
    assert bound.git_branch == "feature/x"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/v1/hosts/{_HOST_ID}")

    assert resp.status_code == 204
    unbound = conv_store.get_conversation(conv.id)
    assert unbound.host_id is None
    assert unbound.runner_id is None, "a stale runner_id blocks every future rebind"
    assert unbound.workspace is None
    assert unbound.git_branch is None
    # The proof that the unbind is complete: the session can be re-pinned
    # to a fresh runner on another host.
    assert conv_store.set_runner_id(conv.id, "runner_token_feedface")


def _pin_task(
    task_store: SqlAlchemyScheduledTaskStore,
    task_id: str,
    host_id: str | None,
    *,
    state: str = "active",
) -> str:
    """Create a scheduled task pinned to *host_id*.

    :param task_store: Store to create the task in.
    :param task_id: Readable seed for the task's hex id.
    :param host_id: Host to pin to, or ``None`` for an unpinned task.
    :param state: Lifecycle state, e.g. ``"paused"``.
    :returns: The created task's id.
    """
    return task_store.create(
        scheduled_task_id=uuid.uuid5(uuid.NAMESPACE_DNS, task_id).hex,
        name=task_id,
        prompt="Triage the inbox",
        rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        user_id="local",
        agent_id=uuid.uuid5(uuid.NAMESPACE_DNS, "agent").hex,
        timezone="UTC",
        workspace="/tmp/ws",
        host_id=host_id,
        state=state,
    ).id


async def test_delete_host_409_when_scheduled_task_pinned(
    host_api_app_with_tasks: tuple[FastAPI, HostStore, SqlAlchemyScheduledTaskStore],
) -> None:
    """
    DELETE refuses a host that scheduled tasks pin, and names them.

    ``scheduled_tasks.host_id`` is a soft reference with no FK, so
    deleting the host would leave every fire failing with
    ``host_not_found`` — and the PATCH surface cannot null a pin, so the
    task could only be recovered by recreating it.
    """
    app, host_store, task_store = host_api_app_with_tasks
    host_store.upsert_on_connect(_HOST_ID, "retired-vm", "local")
    host_store.set_offline(_HOST_ID)
    pinned_id = _pin_task(task_store, "st_pinned", _HOST_ID)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/v1/hosts/{_HOST_ID}")

    assert resp.status_code == 409, f"expected 409 for a pinned host, got {resp.status_code}"
    assert pinned_id in resp.json()["detail"], "the 409 must name the tasks blocking the delete"
    # The host survives so the pinned task keeps working.
    assert host_store.get_host(_HOST_ID) is not None


async def test_delete_host_409_counts_paused_pinned_tasks(
    host_api_app_with_tasks: tuple[FastAPI, HostStore, SqlAlchemyScheduledTaskStore],
) -> None:
    """
    A paused task still blocks the delete: it breaks the same way the
    moment it is resumed, and resuming is a single PATCH away.
    """
    app, host_store, task_store = host_api_app_with_tasks
    host_store.upsert_on_connect(_HOST_ID, "retired-vm", "local")
    host_store.set_offline(_HOST_ID)
    _pin_task(task_store, "st_paused", _HOST_ID, state="paused")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/v1/hosts/{_HOST_ID}")

    assert resp.status_code == 409
    assert host_store.get_host(_HOST_ID) is not None


async def test_delete_host_ignores_tasks_pinned_elsewhere(
    host_api_app_with_tasks: tuple[FastAPI, HostStore, SqlAlchemyScheduledTaskStore],
) -> None:
    """
    Only tasks pinned to *this* host block it. An unpinned task resolves
    its host at fire time and a task pinned to another host is
    unaffected, so neither should stop the delete.
    """
    app, host_store, task_store = host_api_app_with_tasks
    host_store.upsert_on_connect(_HOST_ID, "retired-vm", "local")
    host_store.set_offline(_HOST_ID)
    other_host = uuid.uuid5(uuid.NAMESPACE_DNS, "other-host").hex
    _pin_task(task_store, "st_unpinned", None)
    _pin_task(task_store, "st_other", other_host)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/v1/hosts/{_HOST_ID}")

    assert resp.status_code == 204, f"expected 204, got {resp.status_code}: {resp.text}"
    assert host_store.get_host(_HOST_ID) is None


async def test_delete_host_succeeds_after_task_repointed(
    host_api_app_with_tasks: tuple[FastAPI, HostStore, SqlAlchemyScheduledTaskStore],
) -> None:
    """
    The 409 is recoverable with the existing PATCH surface: re-point the
    task at another host and the delete goes through. This is the whole
    reason refusing beats silently unpinning — the user chooses where the
    task runs next.
    """
    app, host_store, task_store = host_api_app_with_tasks
    host_store.upsert_on_connect(_HOST_ID, "retired-vm", "local")
    host_store.set_offline(_HOST_ID)
    replacement = uuid.uuid5(uuid.NAMESPACE_DNS, "replacement-host").hex
    host_store.upsert_on_connect(replacement, "new-vm", "local")
    task_id = _pin_task(task_store, "st_repoint", _HOST_ID)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        blocked = await client.delete(f"/v1/hosts/{_HOST_ID}")
        task_store.update(task_id, host_id=replacement)
        allowed = await client.delete(f"/v1/hosts/{_HOST_ID}")

    assert blocked.status_code == 409
    assert allowed.status_code == 204, f"expected 204, got {allowed.status_code}: {allowed.text}"
    assert host_store.get_host(_HOST_ID) is None
    assert task_store.get(task_id).host_id == replacement


async def test_list_and_get_host_report_online_from_other_replica(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    db_uri: str,
) -> None:
    """
    Verify a host connected to replica B is reported as ``online``
    when ``GET /v1/hosts`` and ``GET /v1/hosts/{host_id}`` are
    served by replica A.

    The hosts table is the cross-replica source of truth for
    ``status``; if either endpoint instead reads from its own
    in-memory :class:`HostRegistry`, the host will incorrectly
    appear as ``offline`` on every replica except the one that
    owns the WebSocket. This test simulates that topology with
    two routers backed by the same DB but distinct registries.
    """
    app, registry_b, _hs, _cs = host_api_app
    # Replica B owns the WebSocket connection.
    mentions = {"acp:demo": True}
    comm = await _connect_host(app, registry_b, workspace_file_mentions=mentions)

    # Replica A: fresh app, fresh registry, same DB. It never sees
    # the host's WebSocket — only the persisted row.
    registry_a = HostRegistry()
    host_store_a = HostStore(db_uri)
    conv_store_a = SqlAlchemyConversationStore(db_uri)
    app_a = FastAPI()
    app_a.include_router(
        create_hosts_router(registry_a, host_store_a, conv_store_a),
        prefix="/v1",
    )
    assert registry_a.get(_HOST_ID) is None, (
        "Test setup is broken: replica A's registry should be empty."
    )

    async with AsyncClient(
        transport=ASGITransport(app=app_a),
        base_url="http://test",
    ) as client:
        list_resp = await client.get("/v1/hosts")
        get_resp = await client.get(f"/v1/hosts/{_HOST_ID}")

    assert list_resp.status_code == 200
    hosts = list_resp.json()["hosts"]
    assert len(hosts) == 1, f"Replica A should see 1 host via the shared DB, got {len(hosts)}."
    assert hosts[0]["workspace_file_mentions"] is None
    assert get_resp.json()["workspace_file_mentions"] is None
    assert hosts[0]["status"] == "online", (
        "Replica A reported offline for a host connected to replica B — "
        "the read path is consulting the local registry instead of the DB."
    )

    assert get_resp.status_code == 200
    assert get_resp.json()["status"] == "online", (
        "GET /v1/hosts/{id} reported offline for a host connected to "
        "replica B — same bug as list_hosts."
    )

    # A list can land on A; the edge routes host-scoped detail reads to B.
    # This guards warnings disappearing when the list replica has no disk report.
    try:
        async with (
            AsyncClient(transport=ASGITransport(app=app_a), base_url="http://test") as any_replica,
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as host_routed,
        ):
            assert (await host_routed.get(f"/v1/hosts/{_HOST_ID}")).json()[
                "workspace_file_mentions"
            ] == mentions
            for free_gib, level in [(1, "critical"), (30, "normal")]:
                await comm.send_input(
                    {
                        "type": "websocket.receive",
                        "text": encode_host_frame(
                            HostDiskStatusFrame(
                                [HostDiskVolume("/work", free_gib * 1024**3, 100 * 1024**3)]
                            )
                        ),
                    }
                )
                async with asyncio.timeout(budget(5)):
                    while True:
                        detail = (await host_routed.get(f"/v1/hosts/{_HOST_ID}")).json()
                        if detail["disk_status"] and detail["disk_status"]["level"] == level:
                            break
                        await asyncio.sleep(0.01)
                assert detail["disk_status"]["volumes"][0]["level"] == level
                listed = (await any_replica.get("/v1/hosts")).json()["hosts"][0]
                assert listed["disk_status"] is None
    finally:
        await comm.send_input({"type": "websocket.disconnect", "code": 1000})
        await comm.wait(timeout=5)


async def test_list_hosts_reports_offline_after_disconnect(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify a host that has disconnected is reported as ``offline``.

    After the tunnel close callback runs ``set_offline``, the DB
    row's ``status`` flips to ``"offline"`` and the API must
    reflect that.
    """
    app, registry, host_store, _cs = host_api_app
    comm = await _connect_host(app, registry)

    # Close the tunnel; the disconnect callback writes
    # status="offline" to the DB.
    await comm.send_input({"type": "websocket.disconnect", "code": 1000})
    for _ in range(200):
        row = host_store.get_host(_HOST_ID)
        if row is not None and row.status == "offline":
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("host did not transition to offline within 2s")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        list_resp = await client.get("/v1/hosts")
        get_resp = await client.get(f"/v1/hosts/{_HOST_ID}")

    assert list_resp.status_code == 200
    assert list_resp.json()["hosts"][0]["status"] == "offline"
    assert get_resp.status_code == 200
    assert get_resp.json()["status"] == "offline"


@pytest.mark.parametrize(
    "nested,enabled,policy,previous_host,expected_status",
    [
        (False, True, "current_host", None, 200),
        (False, True, "current_host", "3" * 32, 200),
        (True, True, "current_host", _HOST_ID, 200),
        (True, True, "any_host", "3" * 32, 200),
        (True, True, "current_host", "3" * 32, 403),
        (True, True, "current_host_or_new_sandbox", "3" * 32, 403),
        (True, False, "current_host", "3" * 32, 200),
    ],
)
async def test_launch_runner_happy_path(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    nested: bool,
    enabled: bool,
    policy: str,
    previous_host: str | None,
    expected_status: int,
) -> None:
    """
    Verify the full launch flow: host receives launch frame, responds
    with 'launched', endpoint returns runner_id.

    If the host never receives the frame, the send_text path is broken.
    If the future doesn't resolve, the receive loop routing is broken.
    """
    monkeypatch.setenv("OMNIGENT_FEATURES", "sibling_sessions" if enabled else "-sibling_sessions")
    app, registry, _hs, conv_store = _build_host_api_app(db_uri)
    app.state.sibling_session_destinations = lambda: SiblingSessionDestinations(policy)
    comm = await _connect_host(app, registry)

    conv = conv_store.create_conversation(
        agent_id=None, host_id=previous_host, workspace="/tmp/source" if previous_host else None
    )
    if nested:
        source = conv_store.create_conversation(
            agent_id=None, host_id=previous_host, workspace="/tmp/source"
        )
        conv_store.add_new_sibling(source.id, conv.id, user_id=None)

    async def _respond_to_launch() -> None:
        """Read the launch frame from the host's outbound queue and respond."""
        conn = registry.get(_HOST_ID)
        assert conn is not None
        # Drain until we find the launch frame (skip pings).

        from omnigent.host.frames import HostLaunchRunnerFrame, decode_host_frame

        for _ in range(20):
            output = await comm.receive_output(timeout=budget(_LAUNCH_FRAME_TIMEOUT_S))
            if output["type"] != "websocket.send":
                continue
            frame = decode_host_frame(output["text"])
            if isinstance(frame, HostLaunchRunnerFrame):
                result = encode_host_frame(
                    HostLaunchRunnerResultFrame(
                        request_id=frame.request_id,
                        status="launched",
                        runner_id="runner_token_abc",
                    )
                )
                await comm.send_input(
                    {"type": "websocket.receive", "text": result},
                )
                return
        raise AssertionError("Host never received launch frame")

    responder = asyncio.create_task(_respond_to_launch()) if expected_status == 200 else None

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/runners",
            json={
                "session_id": conv.id,
                "workspace": "/tmp/test-workspace",
            },
        )

    if responder is not None:
        await responder

    assert resp.status_code == expected_status, resp.text
    if expected_status == 403:
        unchanged = conv_store.get_conversation(conv.id)
        assert unchanged is not None and unchanged.runner_id is None
        assert unchanged.host_id == previous_host
        assert unchanged.family_id == source.id
        assert "server policy" in resp.text
        assert registry.get(_HOST_ID).outbound_queue.empty()
        return

    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    data = resp.json()
    assert data["status"] == "launching"
    # runner_id should be a deterministic hash of the binding token.
    assert data["runner_id"].startswith("runner_token_")

    # Session row should have runner_id and host_id set.
    updated_conv = conv_store.get_conversation(conv.id)
    assert updated_conv is not None
    assert updated_conv.runner_id == data["runner_id"], (
        "runner_id should be written to the session row before sending the launch frame"
    )
    assert updated_conv.host_id == _HOST_ID, "host_id should be written to the session row"


@pytest.mark.parametrize(
    (
        "wire_error_code",
        "launch_error",
        "expected_status",
        "expected_error_code",
        "expected_fragment",
    ),
    [
        (
            HARNESS_NOT_CONFIGURED_ERROR_CODE,
            "harness 'codex' is not configured — run `omnigent setup`",
            412,
            HARNESS_NOT_CONFIGURED_ERROR_CODE,
            "omnigent setup",
        ),
        (
            WORKSPACE_MISSING_ERROR_CODE,
            "runner log tail: SECRET_TOKEN\nforged workspace failure",
            410,
            WORKSPACE_MISSING_ERROR_CODE,
            "workspace path does not exist: /tmp/test-workspace",
        ),
        (
            None,
            "workspace path does not exist: /tmp/test-workspace",
            410,
            WORKSPACE_MISSING_ERROR_CODE,
            "workspace path does not exist: /tmp/test-workspace",
        ),
    ],
)
@pytest.mark.parametrize("nested", [False, True])
async def test_launch_runner_categorical_failure_returns_specific_status(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    nested: bool,
    wire_error_code: str | None,
    launch_error: str,
    expected_status: int,
    expected_error_code: str,
    expected_fragment: str,
) -> None:
    """
    Verify the dedicated endpoint maps safe categorical host refusals
    to a specific status and code, after rolling back the runner bind.

    If this degrades to the generic 502, the client loses the
    machine-readable cause on the fork-resume relaunch path. For a
    missing workspace, the message must be rebuilt from the authorized
    request path rather than reflecting arbitrary host output.
    """
    from omnigent.errors import OmnigentError

    monkeypatch.setenv("OMNIGENT_FEATURES", "sibling_sessions")
    app, registry, _hs, conv_store = _build_host_api_app(db_uri)
    app.state.sibling_session_destinations = lambda: SiblingSessionDestinations.CURRENT_HOST

    # The bare test app has no exception handlers; register the same
    # OmnigentError → JSON handler create_app installs (app.py), so the
    # route's raise surfaces exactly as it would in production wiring.
    @app.exception_handler(OmnigentError)
    async def _handle(request: object, exc: OmnigentError) -> JSONResponse:
        """Convert OmnigentError to the production JSON error shape.

        :param request: The incoming request (unused).
        :param exc: The application error raised by the route.
        :returns: The same JSON body create_app's handler produces.
        """
        del request
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    comm = await _connect_host(app, registry)
    conv = conv_store.create_conversation(agent_id=None)
    if nested:
        conv_store.set_host_id(conv.id, _HOST_ID, workspace="/tmp/source")
        source = conv_store.create_conversation(agent_id=None)
        conv_store.add_new_sibling(source.id, conv.id, user_id=None)
        profiles = SandboxProfileStore(conv_store)
        snapshot = {
            "provider": "test",
            "id": "build",
            "revision": "v1",
            "name": "Build",
            "description": "",
            "user_id": RESERVED_USER_LOCAL,
            "workspace_id": 0,
        }
        profiles.bind_session(conv.id, snapshot)

    async def _refuse_launch() -> None:
        """Reply ``failed`` with the parameterized structured code."""
        from omnigent.host.frames import HostLaunchRunnerFrame, decode_host_frame

        for _ in range(20):
            output = await comm.receive_output(timeout=budget(_LAUNCH_FRAME_TIMEOUT_S))
            if output["type"] != "websocket.send":
                continue
            frame = decode_host_frame(output["text"])
            if isinstance(frame, HostLaunchRunnerFrame):
                await comm.send_input(
                    {
                        "type": "websocket.receive",
                        "text": encode_host_frame(
                            HostLaunchRunnerResultFrame(
                                request_id=frame.request_id,
                                status="failed",
                                error=launch_error,
                                error_code=wire_error_code,
                            )
                        ),
                    },
                )
                return
        raise AssertionError("Host never received launch frame")

    responder = asyncio.create_task(_refuse_launch())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/runners",
            json={"session_id": conv.id, "workspace": "/tmp/test-workspace"},
        )
    await responder

    # A specific client status with the machine-readable code, not the generic 502.
    assert resp.status_code == expected_status, (
        f"Expected {expected_status}, got {resp.status_code}: {resp.text}"
    )
    body = resp.json()
    assert body["error"]["code"] == expected_error_code
    assert expected_fragment in body["error"]["message"]
    if expected_error_code == WORKSPACE_MISSING_ERROR_CODE:
        assert body["error"]["message"] == (
            "host failed to launch runner: workspace path does not exist: /tmp/test-workspace"
        )
        assert "SECRET_TOKEN" not in body["error"]["message"]
        assert "forged workspace failure" not in body["error"]["message"]

    updated = conv_store.get_conversation(conv.id)
    assert updated is not None
    assert updated.runner_id is None, "failed launch must unbind runner_id"
    assert updated.host_id == (_HOST_ID if nested else None)
    if nested:
        assert updated.workspace == "/tmp/source"
        assert profiles.get_session_snapshot(conv.id) == snapshot
        responder = asyncio.create_task(_refuse_launch())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            retry = await client.post(
                f"/v1/hosts/{_HOST_ID}/runners",
                json={"session_id": conv.id, "workspace": "/tmp/test-workspace"},
            )
        await responder
        assert retry.status_code == expected_status, retry.text


async def test_launch_runner_409_host_offline(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify launch returns 409 when the host is in the DB but not
    connected.

    If it returns 200, the offline check is missing.
    """
    app, _reg, host_store, conv_store = host_api_app
    host_store.upsert_on_connect(_HOST_ID, "laptop", "local")
    host_store.set_offline(_HOST_ID)

    conv = conv_store.create_conversation(agent_id=None)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/runners",
            json={"session_id": conv.id, "workspace": "/tmp"},
        )
    assert resp.status_code == 409


@pytest.mark.parametrize("cross_host", [False, True])
async def test_launch_runner_400_already_bound(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    cross_host: bool,
) -> None:
    """
    Verify launch returns 400 when the session already has a runner.

    If it returns 200, a second runner would be spawned for the
    same session, causing routing confusion.
    """
    app, registry, _hs, conv_store = host_api_app
    _comm = await _connect_host(app, registry)

    conv = conv_store.create_conversation(
        agent_id=None,
        runner_id="runner_existing",
    )
    if cross_host:
        conv_store.set_host_id(conv.id, "3" * 32, workspace="/tmp/source")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/runners",
            json={"session_id": conv.id, "workspace": "/tmp"},
        )
    assert resp.status_code == 400
    unchanged = conv_store.get_conversation(conv.id)
    assert unchanged.runner_id == "runner_existing"
    assert unchanged.host_id == ("3" * 32 if cross_host else None)


async def test_launch_runner_404_unknown_host(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify launch returns 404 when the host doesn't exist.
    """
    app, _reg, _hs, conv_store = host_api_app
    conv = conv_store.create_conversation(agent_id=None)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/v1/hosts/aababcc3941edb738172734a9ab7bb8c/runners",
            json={"session_id": conv.id, "workspace": "/tmp"},
        )
    assert resp.status_code == 404


# ── Multi-user ownership tests ────────────────────────


class _StubAuthProvider:
    """Auth provider that returns a user ID from a request header.

    Lets tests simulate multiple users by setting ``X-Test-User``.

    :param header: Header name to read.
    """

    def __init__(self, header: str = "x-test-user") -> None:
        """Initialize with a header name.

        :param header: HTTP header carrying the user identity.
        """
        self._header = header

    def get_user_id(self, request: object) -> str | None:
        """Extract user ID from the request header.

        :param request: FastAPI Request or WebSocket.
        :returns: User ID string, or ``None`` if absent.
        """
        headers = getattr(request, "headers", {})
        return headers.get(self._header)


@pytest.fixture()
def multi_user_app(
    db_uri: str,
) -> tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore]:
    """App with auth provider for multi-user ownership tests.

    :param db_uri: SQLite URI.
    :returns: Tuple of (app, registry, host_store, conv_store).
    """
    registry = HostRegistry()
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    permission_store = SqlAlchemyPermissionStore(db_uri)
    auth = _StubAuthProvider()
    app = FastAPI()
    # Stash the permission store so tests can set up session grants.
    app.state.permission_store = permission_store
    app.include_router(
        # local_single_user=False: this fixture models a deployed
        # multi-user server, so host_id re-own must be refused (the
        # behavior under test). Override the suite-wide single-user
        # default from tests/conftest.py (OMNIGENT_LOCAL_SINGLE_USER=1),
        # which create_host_tunnel_router would otherwise read from env.
        create_host_tunnel_router(
            registry, host_store, auth_provider=auth, local_single_user=False
        ),
        prefix="/v1",
    )
    app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            auth_provider=auth,
            permission_store=permission_store,
            harness_install=True,
        ),
        prefix="/v1",
    )
    app.include_router(
        create_skills_router(
            registry,
            host_store,
            conv_store,
            auth_provider=auth,
            permission_store=permission_store,
        ),
        prefix="/v1",
    )
    return app, registry, host_store, conv_store


async def test_list_hosts_filters_by_owner(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify that GET /v1/hosts only returns hosts owned by the
    requesting user.

    If alice sees bob's host, the owner filter is broken and
    host enumeration is possible across users.
    """
    _app, _reg, host_store, _cs = multi_user_app
    host_store.upsert_on_connect(
        "f54bb9272002938a3a934bfcb6bb228a", "alice-laptop", "alice@test.com"
    )
    host_store.upsert_on_connect("774d8c150c0060ddb61a91b23b64a0d0", "bob-laptop", "bob@test.com")

    async with AsyncClient(transport=ASGITransport(app=_app), base_url="http://test") as client:
        # Alice sees only her host.
        resp = await client.get(
            "/v1/hosts",
            headers={"x-test-user": "alice@test.com"},
        )
        assert resp.status_code == 200
        host_ids = {h["host_id"] for h in resp.json()["hosts"]}
        assert host_ids == {"f54bb9272002938a3a934bfcb6bb228a"}, (
            f"Alice should only see f54bb9272002938a3a934bfcb6bb228a, got {host_ids}. "
            "Owner filtering on GET /v1/hosts is broken."
        )

        # Bob sees only his host.
        resp = await client.get(
            "/v1/hosts",
            headers={"x-test-user": "bob@test.com"},
        )
        host_ids = {h["host_id"] for h in resp.json()["hosts"]}
        assert host_ids == {"774d8c150c0060ddb61a91b23b64a0d0"}, (
            f"Bob should only see 774d8c150c0060ddb61a91b23b64a0d0, got {host_ids}."
        )


async def test_get_host_403_wrong_owner(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify that GET /v1/hosts/{id} returns 403 when the requesting
    user doesn't own the host.

    If it returns 200, a user can read another user's host details,
    which is an information leak.
    """
    _app, _reg, host_store, _cs = multi_user_app
    host_store.upsert_on_connect(
        "294391bc835cde1130ef2a02dcd2b7b3", "alice-laptop", "alice@test.com"
    )

    async with AsyncClient(transport=ASGITransport(app=_app), base_url="http://test") as client:
        resp = await client.get(
            "/v1/hosts/294391bc835cde1130ef2a02dcd2b7b3",
            headers={"x-test-user": "bob@test.com"},
        )
    assert resp.status_code == 403, (
        f"Expected 403 for wrong owner, got {resp.status_code}. "
        "Owner check on GET /v1/hosts/{{id}} is missing."
    )


async def test_refresh_harness_accounts_requires_owner(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """Account probing cannot be triggered on another user's machine."""
    app, registry, host_store, _conversations = multi_user_app
    host_id = "294391bc835cde1130ef2a02dcd2b7b3"
    host_store.upsert_on_connect(host_id, "alice-laptop", "alice@test.com")
    _register_fake_host(registry, host_id, "alice@test.com")
    conn = registry.get(host_id)
    assert conn is not None
    conn.hello.capabilities = [CAP_HARNESS_ACCOUNTS]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/v1/hosts/{host_id}/harnesses/accounts/refresh",
            headers={"x-test-user": "bob@test.com"},
        )

    assert response.status_code == 403


@pytest.mark.parametrize("user,status", [(None, 401), ("bob@test.com", 403)])
async def test_host_skills_requires_owner(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    user: str | None,
    status: int,
) -> None:
    from fastapi.responses import JSONResponse

    from omnigent.errors import OmnigentError

    app, registry, host_store, _cs = multi_user_app

    @app.exception_handler(OmnigentError)
    async def handle_error(request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    host_id = "294391bc835cde1130ef2a02dcd2b7b3"
    host_store.upsert_on_connect(host_id, "alice-laptop", "alice@test.com")
    _register_fake_host(registry, host_id, "alice@test.com")
    conn = registry.get(host_id)
    assert conn is not None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/v1/skills",
            params={"host_id": host_id, "harness": "claude-native", "path": "~"},
            headers={"x-test-user": user} if user else {},
        )
    assert response.status_code == status, response.text
    assert conn.outbound_queue.empty()
    assert conn.pending_skills == {}


async def test_delete_host_403_wrong_owner(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    DELETE /v1/hosts/{id} returns 403 when the caller doesn't own the
    host, and the host is left in place.

    If it returned 204, one user could deregister another user's host
    out of their picker (and revoke its launch token).
    """
    _app, _reg, host_store, _cs = multi_user_app
    host_store.upsert_on_connect(
        "294391bc835cde1130ef2a02dcd2b7b3", "alice-laptop", "alice@test.com"
    )
    host_store.set_offline("294391bc835cde1130ef2a02dcd2b7b3")

    async with AsyncClient(transport=ASGITransport(app=_app), base_url="http://test") as client:
        resp = await client.delete(
            "/v1/hosts/294391bc835cde1130ef2a02dcd2b7b3",
            headers={"x-test-user": "bob@test.com"},
        )
    assert resp.status_code == 403, (
        f"Expected 403 for wrong owner on delete, got {resp.status_code}. "
        "Owner check on DELETE /v1/hosts/{{id}} is missing."
    )
    # Alice's host survives Bob's attempt.
    assert host_store.get_host("294391bc835cde1130ef2a02dcd2b7b3") is not None


async def test_launch_runner_403_wrong_owner(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify that POST /v1/hosts/{id}/runners returns 403 when the
    requesting user doesn't own the host.

    If it returns 200, a user can launch runners on another user's
    machine — a critical security violation.
    """
    _app, registry, host_store, conv_store = multi_user_app
    host_store.upsert_on_connect(
        "a20f57f124c33161e2e17a8998af5b1f", "alice-laptop", "alice@test.com"
    )
    from omnigent.host.frames import HostHelloFrame

    registry.register(
        "a20f57f124c33161e2e17a8998af5b1f",
        type(
            "FakeWS",
            (),
            {
                "send_text": lambda self, d: None,
                "receive_text": lambda self: "",
            },
        )(),
        HostHelloFrame(version="0.1.0", frame_protocol_version=1, name="alice-laptop"),
        owner="alice@test.com",
    )
    conv = conv_store.create_conversation(agent_id=None)

    async with AsyncClient(transport=ASGITransport(app=_app), base_url="http://test") as client:
        resp = await client.post(
            "/v1/hosts/a20f57f124c33161e2e17a8998af5b1f/runners",
            json={"session_id": conv.id, "workspace": "/tmp"},
            headers={"x-test-user": "bob@test.com"},
        )
    assert resp.status_code == 403, (
        f"Expected 403 for wrong owner on launch, got {resp.status_code}. "
        "Owner check on POST /v1/hosts/{{id}}/runners is missing."
    )


async def test_launch_runner_validates_workspace_boundary(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    POST /v1/hosts/{id}/runners validates the requested workspace against
    the agent's ``os_env.cwd`` sandbox boundary (W6) and rejects an
    out-of-boundary path with 400, leaving the session unbound.

    Without this, an owner could bind an arbitrary workspace via this
    bind-existing-session-to-host shortcut and escape the agent's declared
    sandbox — the boundary check ``POST /v1/sessions`` enforces would be
    skipped. ``validate_workspace`` itself (with its host.stat round-trip)
    is covered by the session-create + e2e suites; here we assert the
    endpoint wires it in and maps failures to 400 before binding.
    """
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.routes import _workspace_validation
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore

    registry = HostRegistry()
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")

    # Single-user wiring (no auth_provider): resolve_host_launch authorizes
    # against the local owner so we reach the workspace validation directly.
    app = FastAPI()
    app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            agent_store=agent_store,
            agent_cache=agent_cache,
        ),
        prefix="/v1",
    )

    host_store.upsert_on_connect(_HOST_ID, "laptop", "local")
    registry.register(
        _HOST_ID,
        type(
            "FakeWS",
            (),
            {"send_text": lambda self, d: None, "receive_text": lambda self: ""},
        )(),
        HostHelloFrame(version="0.1.0", frame_protocol_version=1, name="laptop"),
        owner="local",
    )
    conv = conv_store.create_conversation(agent_id=None)

    seen: dict[str, object] = {}

    async def _fake_validate_workspace(
        *,
        host_registry: object,
        host_id: str,
        workspace: str,
        spec_cwd: str | None,
        host_name_for_errors: str | None = None,
    ) -> str:
        """Stand in for validate_workspace; record input and reject."""
        seen["workspace"] = workspace
        raise _workspace_validation.WorkspaceValidationError(
            f"workspace '{workspace}' is outside the agent's required path"
        )

    monkeypatch.setattr(_workspace_validation, "validate_workspace", _fake_validate_workspace)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/runners",
            json={"session_id": conv.id, "workspace": "/etc"},
        )

    assert resp.status_code == 400, (
        f"out-of-boundary workspace must be rejected with 400, got {resp.status_code}: {resp.text}"
    )
    assert "outside the agent's required path" in resp.json()["detail"]
    # The endpoint validated exactly the caller-supplied workspace.
    assert seen.get("workspace") == "/etc"
    # Rejected BEFORE binding: a failed validation must not leave a runner.
    refetched = conv_store.get_conversation(conv.id)
    assert refetched is not None
    assert refetched.runner_id is None, "a rejected launch must not bind a runner"


async def test_tunnel_rejects_unauthenticated_when_auth_enabled(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    With an auth provider configured, a tunnel connection carrying no
    identity is closed (4004), not silently granted RESERVED_USER_LOCAL.

    Regression for the fail-closed fix: if the tunnel fell back to
    ``local`` on missing identity, an unauthenticated peer would be
    treated as the admin-equivalent local user and could
    hijack or enumerate other users' hosts.
    """
    app, registry, host_store, _cs = multi_user_app
    host_id = "3eeb18892635b9ed8ba2d060c8f58dd4"
    path = f"/v1/hosts/{host_id}/tunnel"
    # No x-test-user header -> stub auth returns None -> unauthenticated.
    comm = ApplicationCommunicator(app, _websocket_scope(path))
    await comm.send_input({"type": "websocket.connect"})

    # Unauthenticated peers are refused BEFORE the WS upgrade, so the
    # first (and only) output is the close — no accept, no frame exchange.
    closed = await comm.receive_output(timeout=budget(1.0))
    assert closed["type"] == "websocket.close", (
        f"expected the tunnel to close on missing identity before accept, got {closed!r}"
    )
    # 4004 = our "unauthenticated" close code.
    assert closed.get("code") == 4004, f"expected close code 4004, got {closed.get('code')!r}"
    # Fail-closed: nothing registered in-memory and nothing persisted, so
    # RESERVED_USER_LOCAL was never written as the host owner.
    assert registry.get(host_id) is None
    assert host_store.get_host(host_id) is None


async def test_tunnel_accepts_authenticated_owner(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    With auth configured, a tunnel carrying a valid identity registers
    the host owned by that user — the fail-closed check must not break
    the authenticated happy path.
    """
    app, registry, host_store, _cs = multi_user_app
    host_id = "d66146fe4cc6b0dc1d342f6a89475046"
    path = f"/v1/hosts/{host_id}/tunnel"
    scope = _websocket_scope(path)
    # Authenticated as alice via the stub's x-test-user header.
    scope["headers"] = [(b"x-test-user", b"alice@test.com")]
    comm = ApplicationCommunicator(app, scope)
    await comm.send_input({"type": "websocket.connect"})
    accepted = await comm.receive_output(timeout=budget(1.0))
    assert accepted["type"] == "websocket.accept"
    await comm.send_input(
        {"type": "websocket.receive", "text": _make_hello()},
    )
    while registry.get(host_id) is None:
        await asyncio.sleep(0.01)

    conn = registry.get(host_id)
    assert conn is not None
    # Owner comes from the authenticated identity, not the local fallback.
    assert conn.owner == "alice@test.com"
    stored = host_store.get_host(host_id)
    assert stored is not None
    assert stored.user_id == "alice@test.com"


def _register_fake_host(registry: HostRegistry, host_id: str, owner: str) -> None:
    """Register an online host with a no-op WebSocket for ownership tests."""
    registry.register(
        host_id,
        type(
            "FakeWS",
            (),
            {
                "send_text": lambda self, d: None,
                "receive_text": lambda self: "",
            },
        )(),
        HostHelloFrame(version="0.1.0", frame_protocol_version=1, name=host_id),
        owner=owner,
    )


async def test_resolve_host_launch_enforces_host_and_session_ownership(
    db_uri: str,
) -> None:
    """
    The shared launch-authorization helper rejects every cross-user
    path and only succeeds when the caller owns BOTH the host and the
    session. This is the single chokepoint both launch routes use, so
    each branch here maps to a real exploit it blocks.
    """
    registry = HostRegistry()
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    perm = SqlAlchemyPermissionStore(db_uri)

    # Alice owns an online host and a session.
    host_store.upsert_on_connect(
        "f54bb9272002938a3a934bfcb6bb228a", "alice-laptop", "alice@test.com"
    )
    _register_fake_host(registry, "f54bb9272002938a3a934bfcb6bb228a", "alice@test.com")
    conv = conv_store.create_conversation(agent_id=None)
    perm.ensure_user("alice@test.com")
    perm.grant("alice@test.com", conv.id, LEVEL_OWNER)

    stores = {
        "host_store": host_store,
        "host_registry": registry,
        "conversation_store": conv_store,
        "permission_store": perm,
    }

    # Happy path: Alice owns both → returns the resolved target.
    target = resolve_host_launch(
        user_id="alice@test.com",
        host_id="f54bb9272002938a3a934bfcb6bb228a",
        session_id=conv.id,
        **stores,
    )
    assert isinstance(target, HostLaunchTarget)
    assert target.host.user_id == "alice@test.com"
    assert target.conv.id == conv.id

    # Bob targets Alice's HOST → 403. Blocks the inline-launch RCE
    # (running a runner on someone else's machine).
    with pytest.raises(HTTPException) as exc:
        resolve_host_launch(
            user_id="bob@test.com",
            host_id="f54bb9272002938a3a934bfcb6bb228a",
            session_id=conv.id,
            **stores,
        )
    assert exc.value.status_code == 403

    # Bob owns his own host but targets Alice's SESSION → 404. Blocks
    # the launch_runner session-hijack (binding her session to his runner).
    host_store.upsert_on_connect("774d8c150c0060ddb61a91b23b64a0d0", "bob-laptop", "bob@test.com")
    _register_fake_host(registry, "774d8c150c0060ddb61a91b23b64a0d0", "bob@test.com")
    with pytest.raises(HTTPException) as exc:
        resolve_host_launch(
            user_id="bob@test.com",
            host_id="774d8c150c0060ddb61a91b23b64a0d0",
            session_id=conv.id,
            **stores,
        )
    # 404 (not 403) so other users' sessions aren't enumerable.
    assert exc.value.status_code == 404

    # Unknown host → 404.
    with pytest.raises(HTTPException) as exc:
        resolve_host_launch(
            user_id="alice@test.com",
            host_id="b76b800b737d646b3ae8e06071d622c3",
            session_id=conv.id,
            **stores,
        )
    assert exc.value.status_code == 404

    # Host known but offline (in the store, no live connection) → 409.
    host_store.upsert_on_connect("3d9665477127e41f42de3f4109418173", "alice-old", "alice@test.com")
    host_store.set_offline("3d9665477127e41f42de3f4109418173")
    with pytest.raises(OmnigentError) as exc:
        resolve_host_launch(
            user_id="alice@test.com",
            host_id="3d9665477127e41f42de3f4109418173",
            session_id=conv.id,
            **stores,
        )
    assert exc.value.code == ErrorCode.CONFLICT


async def test_launch_runner_rejects_other_users_session(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Bob owns the host (host-owner check passes) but targets Alice's
    session → 404. Without the session-ownership check Bob could bind
    Alice's session to his runner and read her prompts / forge replies.
    """
    app, registry, host_store, conv_store = multi_user_app
    perm = app.state.permission_store

    # Bob's own, online host.
    host_store.upsert_on_connect("774d8c150c0060ddb61a91b23b64a0d0", "bob-laptop", "bob@test.com")
    _register_fake_host(registry, "774d8c150c0060ddb61a91b23b64a0d0", "bob@test.com")

    # Alice's session (owned by Alice).
    conv = conv_store.create_conversation(agent_id=None)
    perm.ensure_user("alice@test.com")
    perm.grant("alice@test.com", conv.id, LEVEL_OWNER)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/v1/hosts/774d8c150c0060ddb61a91b23b64a0d0/runners",
            json={"session_id": conv.id, "workspace": "/tmp"},
            headers={"x-test-user": "bob@test.com"},
        )
    assert resp.status_code == 404, (
        f"Expected 404 binding another user's session, got {resp.status_code}. "
        "Session-ownership check on POST /v1/hosts/{id}/runners is missing."
    )
    # And the session was not bound to Bob's runner.
    still = conv_store.get_conversation(conv.id)
    assert still is not None
    assert still.runner_id is None


async def test_failed_connect_does_not_offline_another_users_host(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    A peer connecting to another owner's host_id is refused, and that
    refusal must NOT flip the existing owner's host offline.

    The cross-owner conflict is now caught before accept() and answered
    with a 409 (close fallback when the denial-response extension is
    absent, as in this raw scope). The DoS guarantee is unchanged and
    arguably stronger: the peer's connection is never accepted, so the
    broad except that once called set_offline(host_id) on a never-
    registered connection cannot run.
    """
    app, _registry, host_store, _cs = multi_user_app

    # Alice's host is registered and online.
    host_store.upsert_on_connect(
        "be2a05c6f9530d33276f7c4b34bc39ad", "alice-laptop", "alice@test.com"
    )
    before = host_store.get_host("be2a05c6f9530d33276f7c4b34bc39ad")
    assert before is not None
    assert before.status == "online"

    # Bob (a different authenticated user) connects to Alice's host_id.
    scope = _websocket_scope("/v1/hosts/be2a05c6f9530d33276f7c4b34bc39ad/tunnel")
    scope["headers"] = [(b"x-test-user", b"bob@test.com")]
    comm = ApplicationCommunicator(app, scope)
    await comm.send_input({"type": "websocket.connect"})
    # Refused before accept(); no denial extension in this scope, so the
    # server falls back to a pre-accept close (code 4009).
    closed = await comm.receive_output(timeout=budget(1.0))
    assert closed["type"] == "websocket.close"
    assert closed["code"] == 4009
    with contextlib.suppress(Exception):
        await comm.wait(timeout=budget(2.0))

    after = host_store.get_host("be2a05c6f9530d33276f7c4b34bc39ad")
    assert after is not None
    # Bob never claimed the host_id...
    assert after.user_id == "alice@test.com"
    # ...and crucially, Alice's host is still online: the pre-accept
    # refusal never runs set_offline on Bob's never-registered connection.
    assert after.status == "online", (
        "Bob's failed connect to Alice's host_id flipped her host offline "
        "(set_offline ran on a connection that never registered) - DoS."
    )


async def test_runner_exited_report_surfaces_in_runner_status(
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A ``host.runner_exited`` frame from the daemon reaches the runner
    status endpoint as an ``error`` field.

    This is the end-to-end wire path of the fail-fast diagnostic: the
    daemon watches a spawned runner, reports its death over the host
    tunnel, and the client polling ``GET /v1/runners/{id}/status``
    must see the cause instead of plain ``online: false``. A failure
    here means crashed runners regress to the blind 60s timeout with
    "check the logs directory".
    """
    from omnigent.host.frames import HostRunnerExitedFrame
    from omnigent.server.host_registry import RunnerExitReports
    from omnigent.server.routes.runner_tunnel import create_runner_tunnel_router

    registry = HostRegistry()
    host_store = HostStore(db_uri)
    reports = RunnerExitReports()
    app = FastAPI()
    app.include_router(
        create_host_tunnel_router(registry, host_store, runner_exit_reports=reports),
        prefix="/v1",
    )
    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry

    app.include_router(
        create_runner_tunnel_router(TunnelRegistry(), runner_exit_reports=reports),
        prefix="/v1",
    )

    daemon_error = (
        "runner process exited with code 1 (log on host: ~/x.log)\n"
        "--- runner log tail ---\nModuleNotFoundError: No module named 'claude_agent_sdk'"
    )
    caplog.set_level("WARNING", logger="omnigent.server.routes.host_tunnel")
    _comm = await _connect_host(app, registry)
    await _comm.send_input(
        {
            "type": "websocket.receive",
            "text": encode_host_frame(
                HostRunnerExitedFrame(runner_id="runner_dead", error=daemon_error)
            ),
        }
    )
    # The receive loop processes the frame asynchronously — wait until
    # the report lands (bounded; a hang here means the frame was
    # dropped by the tunnel's receive loop).
    async with asyncio.timeout(2.0):
        while reports.get_visible("runner_dead", None) is None:
            await asyncio.sleep(0.01)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/runners/runner_dead/status")

    assert resp.status_code == 200
    body = resp.json()
    # The runner never connected a tunnel, so it reads offline...
    assert body["online"] is False
    # ...and the daemon's full cause — including the log tail naming
    # the actual failure — is surfaced verbatim for the waiting client.
    assert body["error"] == daemon_error

    # No callback wired, so the tunnel itself logs the session-less event.
    events = [r for r in caplog.records if getattr(r, "event_name", None) == "runner_exited"]
    assert len(events) == 1
    assert getattr(events[0], "session_id", None) is None
    assert events[0].attributes["host_id"] == _HOST_ID
    assert events[0].attributes["runner_id"] == "runner_dead"


async def test_runner_exited_invokes_callback_with_runner_and_error(
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A ``host.runner_exited`` frame fires the ``on_runner_exited``
    callback with ``(host_id, runner_id, error)``.

    This callback is how the server marks the crashed runner's
    session(s) failed and pushes the cause to the open view (the
    runner never connected a tunnel, so the runner-tunnel disconnect
    path never fires). If the wiring breaks, a crashed runner's
    sessions stay stuck "starting" with no error — the exact desktop
    bug this fixes.
    """
    from omnigent.host.frames import HostRunnerExitedFrame

    registry = HostRegistry()
    host_store = HostStore(db_uri)
    received: list[tuple[str, str, str]] = []

    async def _record(host_id: str, runner_id: str, error: str) -> None:
        received.append((host_id, runner_id, error))

    app = FastAPI()
    caplog.set_level("WARNING", logger="omnigent.server.routes.host_tunnel")
    app.include_router(
        create_host_tunnel_router(registry, host_store, on_runner_exited=_record),
        prefix="/v1",
    )

    _comm = await _connect_host(app, registry)
    await _comm.send_input(
        {
            "type": "websocket.receive",
            "text": encode_host_frame(
                HostRunnerExitedFrame(runner_id="runner_x", error="exited with code 1")
            ),
        }
    )
    async with asyncio.timeout(2.0):
        while not received:
            await asyncio.sleep(0.01)

    # The callback got the reporting host plus the exact runner id and error.
    assert received == [(_HOST_ID, "runner_x", "exited with code 1")]
    # The callback owns the event; the tunnel must not log a session-less duplicate.
    assert not [r for r in caplog.records if getattr(r, "event_name", None) == "runner_exited"]


async def test_disk_warning_clears_after_host_reports_recovery(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # A real tunnel-to-REST journey guards stale warnings and old-host compatibility.
    import shutil

    from omnigent.host.disk_status import read_disk_volumes
    from omnigent.host.frames import HostDiskStatusFrame

    app, registry, _hs, _cs = host_api_app
    comm = await _connect_host(app, registry)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get(f"/v1/hosts/{_HOST_ID}")).json()["disk_status"] is None
            assert (await client.get("/v1/hosts")).json()["hosts"][0]["disk_status"] is None
            before = time.time()
            for free_gib, level in [(5, "low"), (1, "critical"), (30, "normal")]:
                usage = shutil._ntuple_diskusage(
                    100 * 1024**3, (100 - free_gib) * 1024**3, free_gib * 1024**3
                )
                monkeypatch.setattr(shutil, "disk_usage", lambda _path, usage=usage: usage)
                await comm.send_input(
                    {
                        "type": "websocket.receive",
                        "text": encode_host_frame(
                            HostDiskStatusFrame(read_disk_volumes([tmp_path]))
                        ),
                    }
                )
                async with asyncio.timeout(5):
                    while True:
                        view = (await client.get(f"/v1/hosts/{_HOST_ID}")).json()
                        if (
                            view["disk_status"] is not None
                            and view["disk_status"]["level"] == level
                        ):
                            break
                        await asyncio.sleep(0.01)
                status = view["disk_status"]
                assert before <= status["checked_at"] <= time.time()
                assert len(status["volumes"]) == 1
                assert status["volumes"][0] == {
                    "path": read_disk_volumes([tmp_path])[0].path,
                    "free_bytes": free_gib * 1024**3,
                    "total_bytes": 100 * 1024**3,
                    "level": level,
                }
                assert (await client.get("/v1/hosts")).json()["hosts"][0]["disk_status"] == status
    finally:
        await comm.send_input({"type": "websocket.disconnect", "code": 1000})
        await comm.wait(timeout=5)
