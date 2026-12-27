"""The Chrome browser setup routes forward the session owner's request to its host."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from contextvars import ContextVar
from typing import TypeVar

import pytest
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from omnigent.errors import OmnigentError
from omnigent.host.frames import (
    CAP_CHROME_BROWSER_CONFIG,
    CAP_CHROME_COPY_ALL_SIGN_INS,
    CAP_CHROME_COPY_SIGN_INS,
    CAP_CHROME_MANUAL_SIGN_IN,
    CAP_CHROME_PROFILE_SETUP,
    CAP_CHROME_PROFILE_SETUP_CONFIG,
    CAP_CHROME_PROFILE_SETUP_FLOW,
    HostChromeBrowserConfigFrame,
    HostChromeBrowserConfigResultFrame,
    HostChromeCopySignInsFrame,
    HostChromeCopySignInsResultFrame,
    HostChromeProfileResetFrame,
    HostChromeProfileResetResultFrame,
    HostChromeProfileSetupCancelFrame,
    HostChromeProfileSetupCancelResultFrame,
    HostChromeProfileSetupConfigFrame,
    HostChromeProfileSetupConfigResultFrame,
    HostChromeProfileSetupFrame,
    HostChromeProfileSetupResultFrame,
    HostChromeProfileSetupStatusFrame,
    HostChromeProfileSetupStatusResultFrame,
    HostFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.runner.chrome_browser_profile import ChromeBrowserProfileSetup
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ
from omnigent.server.feature_flags import DeploymentGate, Feature, FeatureFlags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes import _host_launch
from omnigent.server.routes.chrome_browser_setup import create_chrome_browser_setup_router
from omnigent.server.routes.host_tunnel import create_host_tunnel_router
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.statements import recorded_statements
from tests.budgets import budget
from tests.server.integration.test_hosts_api import _HOST_ID, _connect_host, _StubAuthProvider

_FrameT = TypeVar("_FrameT")
_OWNER = {"x-test-user": "owner@example.com"}
_VIEWER = {"x-test-user": "viewer@example.com"}
_ADMIN = {"x-test-user": "admin@example.com"}


def _blocking_gate(
    workspace: ContextVar[str],
) -> tuple[Callable[[], bool], threading.Event, threading.Event]:
    entered, release = threading.Event(), threading.Event()

    def enabled() -> bool:
        current = workspace.get()
        if current == "slow":
            entered.set()
            if not release.wait(timeout=budget(5)):
                raise TimeoutError("gate wasn't released while another request completed")
        return current in {"slow", "fast"}

    return enabled, entered, release


def _add_workspace_middleware(app: FastAPI, workspace: ContextVar[str]) -> None:
    @app.middleware("http")
    async def workspace_context(request: Request, call_next):
        token = workspace.set(request.headers["x-workspace"])
        try:
            return await call_next(request)
        finally:
            workspace.reset(token)


class _HostOwnerAuth:
    """Authenticates every host tunnel as *user_id*."""

    def __init__(self, user_id: str) -> None:
        self._user_id = user_id

    def get_user_id(self, _request: object) -> str:
        return self._user_id


def _app(
    db_uri: str,
    *,
    routes_registry: HostRegistry | None = None,
    host_owner: str = _OWNER["x-test-user"],
    deployment: ChromeBrowserProfileSetup | None = None,
    deployment_enabled: DeploymentGate = True,
) -> tuple[FastAPI, HostRegistry, str]:
    """The tunnel and setup routes; *routes_registry* puts the routes on another replica."""
    registry = HostRegistry()
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    hosts = HostStore(db_uri)
    app = FastAPI()
    app.state.feature_flags = FeatureFlags(frozenset({Feature.CHROME_BROWSER}))
    app.include_router(
        create_host_tunnel_router(registry, hosts, auth_provider=_HostOwnerAuth(host_owner)),
        prefix="/v1",
    )
    app.include_router(
        create_chrome_browser_setup_router(
            host_registry=routes_registry or registry,
            conversation_store=conversations,
            host_store=hosts,
            auth_provider=_StubAuthProvider(),
            permission_store=permissions,
            deployment_profile_setup=deployment,
            chrome_browser_profile_setup_enabled=deployment_enabled,
        ),
        prefix="/v1",
    )

    @app.exception_handler(OmnigentError)
    async def _omnigent_error(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"code": exc.code})

    session_id = conversations.create_conversation(host_id=_HOST_ID, workspace="/workspace").id
    for user, level in (("owner@example.com", LEVEL_OWNER), ("viewer@example.com", LEVEL_READ)):
        permissions.ensure_user(user)
        permissions.grant(user, session_id, level)
    permissions.ensure_user(_ADMIN["x-test-user"])
    permissions.set_admin(_ADMIN["x-test-user"], True)
    return app, registry, session_id


async def _next_frame(host: ApplicationCommunicator, kind: type[_FrameT]) -> _FrameT:
    """The next frame of *kind* the server sent the host, skipping connect-time frames."""
    while True:
        output = await host.receive_output(timeout=budget(2.0))
        frame: HostFrame = decode_host_frame(output["text"])
        if isinstance(frame, kind):
            return frame


async def _reply(host: ApplicationCommunicator, frame: HostFrame) -> None:
    await host.send_input({"type": "websocket.receive", "text": encode_host_frame(frame)})


async def _reconnect(
    app: FastAPI, registry: HostRegistry, host: ApplicationCommunicator
) -> ApplicationCommunicator:
    """Drop the host's tunnel and connect it again, as after a network blip."""
    old = registry.get(_HOST_ID)
    await host.send_input({"type": "websocket.disconnect", "code": 1006})
    for _ in range(200):
        if registry.get(_HOST_ID) is not old:
            break
        await asyncio.sleep(0.01)
    return await _connect_host(
        app, registry, capabilities=[CAP_CHROME_PROFILE_SETUP, CAP_CHROME_PROFILE_SETUP_FLOW]
    )


async def test_owner_starts_cancels_and_resets_setup_on_the_sessions_host(db_uri: str) -> None:
    app, registry, session_id = _app(db_uri)
    host = await _connect_host(
        app, registry, capabilities=[CAP_CHROME_PROFILE_SETUP, CAP_CHROME_PROFILE_SETUP_FLOW]
    )
    base = f"/v1/sessions/{session_id}/resources/chrome_browser"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        refused = await client.post(f"{base}/setup", headers=_VIEWER)
        assert refused.status_code == 403
        # An admin may open the session but doesn't own the host's profile.
        for path in ("setup", "setup/cancel", "reset"):
            assert (await client.post(f"{base}/{path}", headers=_ADMIN)).status_code == 403
        conn = registry.get(_HOST_ID)
        assert conn is not None
        assert not conn.pending_chrome_profile_setup_starts
        assert not conn.pending_chrome_profile_resets

        start = asyncio.create_task(client.post(f"{base}/setup", headers=_OWNER))
        sent = await _next_frame(host, HostChromeProfileSetupFrame)
        assert sent.session_id == session_id
        await _reply(
            host,
            HostChromeProfileSetupResultFrame(
                request_id=sent.request_id, status="started", setup_id=sent.setup_id
            ),
        )
        started = await start
        assert started.status_code == 200
        assert started.json() == {"status": "started", "setup_id": sent.setup_id}
        # The host's state is the record, so status and cancel work after a reconnect.
        host = await _reconnect(app, registry, host)
        status_request = asyncio.create_task(client.get(f"{base}/setup", headers=_OWNER))
        asked = await _next_frame(host, HostChromeProfileSetupStatusFrame)
        await _reply(
            host,
            HostChromeProfileSetupStatusResultFrame(
                request_id=asked.request_id,
                status="ok",
                setup_id=sent.setup_id,
                state="setting_up",
                started_by_session=session_id,
                message="Finish signing in in the Chrome window on laptop.",
            ),
        )
        assert (await status_request).json() == {
            "status": "running",
            "setup_id": sent.setup_id,
            "started_by_session": session_id,
            "message": "Finish signing in in the Chrome window on laptop.",
        }

        cancel = asyncio.create_task(client.post(f"{base}/setup/cancel", headers=_OWNER))
        cancel_sent = await _next_frame(host, HostChromeProfileSetupCancelFrame)
        assert cancel_sent.setup_id is None
        await _reply(
            host,
            HostChromeProfileSetupCancelResultFrame(
                request_id=cancel_sent.request_id, status="ok"
            ),
        )
        assert (await cancel).json() == {"status": "ok"}

        status_request = asyncio.create_task(client.get(f"{base}/setup", headers=_OWNER))
        asked = await _next_frame(host, HostChromeProfileSetupStatusFrame)
        await _reply(
            host,
            HostChromeProfileSetupStatusResultFrame(
                request_id=asked.request_id,
                status="ok",
                state="setup_failed",
                started_by_session=session_id,
                message="Browser setup stopped: Chrome quit before sign-in finished.",
            ),
        )
        assert (await status_request).json() == {
            "status": "failed",
            "started_by_session": session_id,
            "error": "Browser setup stopped: Chrome quit before sign-in finished.",
        }

        reset = asyncio.create_task(client.post(f"{base}/reset", headers=_OWNER))
        reset_sent = await _next_frame(host, HostChromeProfileResetFrame)
        await _reply(
            host,
            HostChromeProfileResetResultFrame(
                request_id=reset_sent.request_id,
                status="busy",
                error="Browser setup is running; finish or cancel it first.",
            ),
        )
        busy = await reset
        assert busy.status_code == 409
        assert busy.json()["status"] == "busy"


@pytest.mark.parametrize(
    "capabilities", [[], [CAP_CHROME_PROFILE_SETUP]], ids=["old-host", "settings-only-host"]
)
async def test_a_host_without_the_setup_flow_gets_not_supported(
    db_uri: str, capabilities: list[str]
) -> None:
    app, registry, session_id = _app(db_uri)
    _host = await _connect_host(app, registry, capabilities=capabilities)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/v1/sessions/{session_id}/resources/chrome_browser/setup", headers=_OWNER
        )
    assert response.status_code == 409
    assert response.json()["status"] == "not_supported"
    conn = registry.get(_HOST_ID)
    assert conn is not None and not conn.pending_chrome_profile_setup_starts


@pytest.mark.parametrize("sharded", [True, False], ids=["sharded", "single-replica"])
async def test_a_host_on_another_replica_is_re_addressed_only_when_sharded(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, sharded: bool
) -> None:
    monkeypatch.setattr(_host_launch, "_host_sharded", sharded)
    app, registry, session_id = _app(db_uri, routes_registry=HostRegistry())
    _host = await _connect_host(
        app, registry, capabilities=[CAP_CHROME_PROFILE_SETUP, CAP_CHROME_PROFILE_SETUP_FLOW]
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/v1/sessions/{session_id}/resources/chrome_browser/setup", headers=_OWNER
        )
    if sharded:
        assert (response.status_code, response.json()) == (400, {"code": "wrong_replica"})
    else:
        assert (response.status_code, response.json()["status"]) == (409, "offline")


async def test_an_admin_who_owns_the_host_still_needs_to_own_the_session(db_uri: str) -> None:
    app, registry, session_id = _app(db_uri, host_owner=_ADMIN["x-test-user"])
    _host = await _connect_host(
        app, registry, capabilities=[CAP_CHROME_PROFILE_SETUP, CAP_CHROME_PROFILE_SETUP_FLOW]
    )
    base = f"/v1/sessions/{session_id}/resources/chrome_browser"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(f"{base}/setup", headers=_ADMIN)).status_code == 403
        for path in ("setup", "setup/cancel", "reset"):
            assert (await client.post(f"{base}/{path}", headers=_ADMIN)).status_code == 403
    conn = registry.get(_HOST_ID)
    assert conn is not None
    assert not conn.pending_chrome_profile_setup_starts
    assert not conn.pending_chrome_profile_setup_statuses
    assert not conn.pending_chrome_profile_resets


_MANUAL_SIGN_IN_HOST = [
    CAP_CHROME_PROFILE_SETUP,
    CAP_CHROME_PROFILE_SETUP_FLOW,
    CAP_CHROME_MANUAL_SIGN_IN,
]


async def _status_reply(
    client: AsyncClient, host: ApplicationCommunicator, path: str, *, sign_in_available: bool
) -> dict[str, object]:
    """GET the setup state while the host answers idle with *sign_in_available*."""
    status_request = asyncio.create_task(client.get(path, headers=_OWNER))
    asked = await _next_frame(host, HostChromeProfileSetupStatusFrame)
    await _reply(
        host,
        HostChromeProfileSetupStatusResultFrame(
            request_id=asked.request_id,
            status="ok",
            state="idle",
            sign_in_available=sign_in_available,
        ),
    )
    return (await status_request).json()


async def test_owner_starts_sign_in_at_a_start_page_they_choose(db_uri: str) -> None:
    app, registry, session_id = _app(db_uri)
    host = await _connect_host(app, registry, capabilities=_MANUAL_SIGN_IN_HOST)
    path = f"/v1/sessions/{session_id}/resources/chrome_browser/setup"
    body = {"start_url": " https://sso.example.com/start?next=%2F "}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert await _status_reply(client, host, path, sign_in_available=True) == {
            "status": "idle",
            "sign_in_available": True,
        }
        assert await _status_reply(client, host, path, sign_in_available=False) == {
            "status": "idle"
        }

        for headers in (_VIEWER, _ADMIN):
            assert (await client.post(path, json=body, headers=headers)).status_code == 403
        for bad in ("javascript:alert(1)", "file:///etc/passwd", "sso.example.com", "https://"):
            refused = await client.post(path, json={"start_url": bad}, headers=_OWNER)
            assert (refused.status_code, refused.json()) == (400, {"code": "invalid_input"}), bad
        conn = registry.get(_HOST_ID)
        assert conn is not None and not conn.pending_chrome_profile_setup_starts

        start = asyncio.create_task(client.post(path, json=body, headers=_OWNER))
        sent = await _next_frame(host, HostChromeProfileSetupFrame)
        assert (sent.session_id, sent.start_url) == (
            session_id,
            "https://sso.example.com/start?next=%2F",
        )
        await _reply(
            host,
            HostChromeProfileSetupResultFrame(
                request_id=sent.request_id,
                status="started",
                setup_id=sent.setup_id,
                close_when_done=True,
            ),
        )
        assert (await start).json() == {
            "status": "started",
            "setup_id": sent.setup_id,
            "close_when_done": True,
        }

        # Without a body, setup runs on the host's setting.
        start = asyncio.create_task(client.post(path, headers=_OWNER))
        sent = await _next_frame(host, HostChromeProfileSetupFrame)
        assert sent.start_url is None
        await _reply(
            host,
            HostChromeProfileSetupResultFrame(
                request_id=sent.request_id, status="already_running", setup_id="earlier"
            ),
        )
        assert (await start).json() == {"status": "already_running", "setup_id": "earlier"}


async def test_a_host_without_manual_sign_in_offers_none_and_refuses_a_start_page(
    db_uri: str,
) -> None:
    app, registry, session_id = _app(db_uri)
    host = await _connect_host(
        app, registry, capabilities=[CAP_CHROME_PROFILE_SETUP, CAP_CHROME_PROFILE_SETUP_FLOW]
    )
    path = f"/v1/sessions/{session_id}/resources/chrome_browser/setup"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert await _status_reply(client, host, path, sign_in_available=True) == {
            "status": "idle"
        }
        response = await client.post(
            path, json={"start_url": "https://sso.example.com/"}, headers=_OWNER
        )
    assert response.status_code == 409
    assert response.json()["status"] == "not_supported"
    conn = registry.get(_HOST_ID)
    assert conn is not None and not conn.pending_chrome_profile_setup_starts


_CONFIG_HOST = [*_MANUAL_SIGN_IN_HOST, CAP_CHROME_PROFILE_SETUP_CONFIG]
_PROFILE_SETUP_PATH = f"/v1/hosts/{_HOST_ID}/chrome_browser/profile_setup"


async def test_the_hosts_owner_reads_and_saves_its_profile_setup(db_uri: str) -> None:
    app, registry, _session_id = _app(db_uri)
    host = await _connect_host(app, registry, capabilities=_CONFIG_HOST)
    saved = {
        "setup_start_url": "https://sso.example.com/start",
        "needs_setup_patterns": ["https://sso.example.com/signin"],
        "needs_setup_match": "prefix",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for headers in (_VIEWER, _ADMIN):
            assert (await client.get(_PROFILE_SETUP_PATH, headers=headers)).status_code == 403
            refused = await client.put(
                _PROFILE_SETUP_PATH, json={"profile_setup": saved}, headers=headers
            )
            assert refused.status_code == 403
        invalid = await client.put(
            _PROFILE_SETUP_PATH,
            json={
                "profile_setup": {
                    "setup_start_url": "https://a.example.com/",
                    "setup_done_pattern": "(",
                }
            },
            headers=_OWNER,
        )
        assert invalid.status_code == 422
        assert invalid.json()["status"] == "invalid"
        assert "setup_done_pattern" in invalid.json()["error"]
        conn = registry.get(_HOST_ID)
        assert conn is not None and not conn.pending_chrome_profile_setup_configs

        save = asyncio.create_task(
            client.put(_PROFILE_SETUP_PATH, json={"profile_setup": saved}, headers=_OWNER)
        )
        sent = await _next_frame(host, HostChromeProfileSetupConfigFrame)
        normalized = {**saved, "setup_done_pattern": None, "first_setup_patterns": []}
        assert (sent.save, sent.profile_setup) == (True, normalized)
        await _reply(
            host,
            HostChromeProfileSetupConfigResultFrame(
                request_id=sent.request_id, status="ok", profile_setup=normalized
            ),
        )
        assert (await save).json() == {
            "status": "ok",
            "deployment": None,
            "saved": normalized,
            "environment": None,
        }

        read = asyncio.create_task(client.get(_PROFILE_SETUP_PATH, headers=_OWNER))
        asked = await _next_frame(host, HostChromeProfileSetupConfigFrame)
        assert (asked.save, asked.profile_setup) == (False, None)
        await _reply(
            host,
            HostChromeProfileSetupConfigResultFrame(
                request_id=asked.request_id, status="failed", error="disk full"
            ),
        )
        failed = await read
        assert (failed.status_code, failed.json()["status"]) == (502, "failed")


async def test_a_deployment_setting_is_read_only_and_old_hosts_are_not_supported(
    db_uri: str,
) -> None:
    deployment = ChromeBrowserProfileSetup(
        setup_start_url="https://sso.example.com/start", copy_sign_in_domains=["example.com"]
    )
    app, registry, _session_id = _app(db_uri, deployment=deployment)
    host = await _connect_host(app, registry, capabilities=_CONFIG_HOST)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        read = asyncio.create_task(client.get(_PROFILE_SETUP_PATH, headers=_OWNER))
        asked = await _next_frame(host, HostChromeProfileSetupConfigFrame)
        environment = {"setup_start_url": "https://sso.example.com/host"}
        await _reply(
            host,
            HostChromeProfileSetupConfigResultFrame(
                request_id=asked.request_id, status="ok", environment=environment
            ),
        )
        assert (await read).json() == {
            "status": "ok",
            "deployment": deployment.to_json_object(),
            "saved": None,
            "environment": environment,
        }
        refused = await client.put(
            _PROFILE_SETUP_PATH, json={"profile_setup": None}, headers=_OWNER
        )
        assert (refused.status_code, refused.json()["status"]) == (409, "set_by_deployment")

    old_app, old_registry, _ = _app(db_uri)
    _old = await _connect_host(old_app, old_registry, capabilities=_MANUAL_SIGN_IN_HOST)
    async with AsyncClient(transport=ASGITransport(app=old_app), base_url="http://test") as client:
        response = await client.get(_PROFILE_SETUP_PATH, headers=_OWNER)
    assert (response.status_code, response.json()["status"]) == (409, "not_supported")


_DEPLOYMENT_PROFILE_SETUP_PATH = "/v1/chrome_browser/profile_setup"


@pytest.mark.parametrize(
    "deployment",
    [None, ChromeBrowserProfileSetup(copy_sign_in_domains=["example.com"])],
)
async def test_any_signed_in_user_reads_the_deployment_setting_without_a_host(
    db_uri: str, deployment: ChromeBrowserProfileSetup | None
) -> None:
    app, _registry, _session_id = _app(db_uri, deployment=deployment)
    expected = deployment.to_json_object() if deployment is not None else None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for user in (_OWNER, _VIEWER):
            read = await client.get(_DEPLOYMENT_PROFILE_SETUP_PATH, headers=user)
            assert (read.status_code, read.json()) == (200, {"deployment": expected})
        unauthenticated = await client.get(_DEPLOYMENT_PROFILE_SETUP_PATH)
        assert unauthenticated.status_code == 401
        app.state.feature_flags = FeatureFlags()
        turned_off = await client.get(_DEPLOYMENT_PROFILE_SETUP_PATH, headers=_OWNER)
        assert turned_off.status_code == 404


_HOST_CHROME_PATH = f"/v1/hosts/{_HOST_ID}/chrome_browser/host_chrome"


async def test_the_hosts_owner_turns_its_chrome_on_and_off(db_uri: str) -> None:
    app, registry, session_id = _app(db_uri)
    host = await _connect_host(
        app, registry, capabilities=[*_CONFIG_HOST, CAP_CHROME_BROWSER_CONFIG]
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for headers in (_VIEWER, _ADMIN):
            assert (await client.get(_HOST_CHROME_PATH, headers=headers)).status_code == 403
            refused = await client.put(_HOST_CHROME_PATH, json={"enabled": True}, headers=headers)
            assert refused.status_code == 403
        conn = registry.get(_HOST_ID)
        assert conn is not None and not conn.pending_chrome_browser_configs

        read = asyncio.create_task(client.get(_HOST_CHROME_PATH, headers=_OWNER))
        asked = await _next_frame(host, HostChromeBrowserConfigFrame)
        assert (asked.save, asked.enabled) == (False, False)
        await _reply(
            host,
            HostChromeBrowserConfigResultFrame(
                request_id=asked.request_id, status="ok", requested_by_flag=True
            ),
        )
        assert (await read).json() == {
            "status": "ok",
            "enabled": False,
            "saved": False,
            "requested_by_flag": True,
            "external": False,
        }

        turn_on = asyncio.create_task(
            client.put(_HOST_CHROME_PATH, json={"enabled": True}, headers=_OWNER)
        )
        sent = await _next_frame(host, HostChromeBrowserConfigFrame)
        assert (sent.save, sent.enabled) == (True, True)
        await _reply(
            host,
            HostChromeBrowserConfigResultFrame(
                request_id=sent.request_id, status="ok", enabled=True, saved=True
            ),
        )
        on = await turn_on
        assert (on.status_code, on.json()["enabled"], on.json()["saved"]) == (200, True, True)

        turn_off = asyncio.create_task(
            client.put(_HOST_CHROME_PATH, json={"enabled": False}, headers=_OWNER)
        )
        sent = await _next_frame(host, HostChromeBrowserConfigFrame)
        await _reply(
            host,
            HostChromeBrowserConfigResultFrame(
                request_id=sent.request_id,
                status="busy",
                enabled=True,
                saved=True,
                error="Browser setup is running.",
            ),
        )
        busy = await turn_off
        assert (busy.status_code, busy.json()["status"], busy.json()["error"]) == (
            409,
            "busy",
            "Browser setup is running.",
        )

        turn_off = asyncio.create_task(
            client.put(_HOST_CHROME_PATH, json={"enabled": False}, headers=_OWNER)
        )
        sent = await _next_frame(host, HostChromeBrowserConfigFrame)
        assert (sent.save, sent.enabled) == (True, False)
        await _reply(
            host,
            HostChromeBrowserConfigResultFrame(request_id=sent.request_id, status="ok"),
        )
        off = await turn_off
        assert (off.status_code, off.json()["enabled"], off.json()["saved"]) == (200, False, False)

        # The host's own refusals and failures keep their meaning over HTTP.
        for status, http_status in (("unavailable", 409), ("failed", 502)):
            change = asyncio.create_task(
                client.put(_HOST_CHROME_PATH, json={"enabled": True}, headers=_OWNER)
            )
            sent = await _next_frame(host, HostChromeBrowserConfigFrame)
            await _reply(
                host,
                HostChromeBrowserConfigResultFrame(
                    request_id=sent.request_id, status=status, error="Chrome didn't change."
                ),
            )
            answer = await change
            assert (answer.status_code, answer.json()["status"]) == (http_status, status)
            assert answer.json()["error"] == "Chrome didn't change."

        # Turned off live on this same app: every Chrome browser route answers before
        # any database work or frame to the host.
        app.state.feature_flags = FeatureFlags()
        setup_path = f"/v1/sessions/{session_id}/resources/chrome_browser/setup"
        with recorded_statements(db_uri) as statements:
            gated_responses = [
                await client.get(_HOST_CHROME_PATH, headers=_OWNER),
                await client.put(_HOST_CHROME_PATH, json={"enabled": True}, headers=_OWNER),
                await client.get(_PROFILE_SETUP_PATH, headers=_OWNER),
                await client.get(setup_path, headers=_OWNER),
                await client.post(f"{setup_path}/cancel", headers=_OWNER),
            ]
        assert statements == []
        for gated in gated_responses:
            assert gated.status_code == 404
        assert not conn.pending_chrome_browser_configs
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(_next_frame(host, HostChromeBrowserConfigFrame), timeout=0.5)

    old_app, old_registry, _ = _app(db_uri)
    old_host = await _connect_host(old_app, old_registry, capabilities=_CONFIG_HOST)
    async with AsyncClient(transport=ASGITransport(app=old_app), base_url="http://test") as client:
        response = await client.put(_HOST_CHROME_PATH, json={"enabled": True}, headers=_OWNER)
    assert (response.status_code, response.json()["status"]) == (409, "not_supported")
    old_conn = old_registry.get(_HOST_ID)
    assert old_host is not None and old_conn is not None
    assert not old_conn.pending_chrome_browser_configs


_COPY_HOST = [*_CONFIG_HOST, CAP_CHROME_COPY_SIGN_INS]


async def test_owner_copies_sign_ins_for_chosen_sites(db_uri: str) -> None:
    app, registry, session_id = _app(db_uri)
    host = await _connect_host(app, registry, capabilities=_COPY_HOST)
    path = f"/v1/sessions/{session_id}/resources/chrome_browser/copy_sign_ins"
    setup_path = f"/v1/sessions/{session_id}/resources/chrome_browser/setup"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert await _status_reply(client, host, setup_path, sign_in_available=False) == {
            "status": "idle",
            "copy_sign_ins_available": True,
        }
        for headers in (_VIEWER, _ADMIN):
            assert (await client.get(path, headers=headers)).status_code == 403
            refused = await client.post(path, json={"domains": ["example.com"]}, headers=headers)
            assert refused.status_code == 403
        for bad in (["https://example.com/"], ["*.example.com"], ["com"], []):
            invalid = await client.post(path, json={"domains": bad}, headers=_OWNER)
            assert (invalid.status_code, invalid.json()["status"]) == (422, "invalid"), bad
        conn = registry.get(_HOST_ID)
        assert conn is not None and not conn.pending_chrome_copy_sign_ins

        preview = asyncio.create_task(client.get(path, headers=_OWNER))
        asked = await _next_frame(host, HostChromeCopySignInsFrame)
        assert (asked.preview, asked.session_id, asked.domains) == (True, session_id, None)
        await _reply(
            host,
            HostChromeCopySignInsResultFrame(
                request_id=asked.request_id,
                status="ok",
                domains=["example.com"],
                source_profile="Work",
            ),
        )
        assert (await preview).json() == {
            "status": "ok",
            "source_profile": "Work",
            "copied": 0,
            "skipped": 0,
            "domains": ["example.com"],
            "domains_copied": [],
            "domains_without_cookies": [],
            "domains_rejected": [],
        }

        copy = asyncio.create_task(
            client.post(path, json={"domains": ["Example.com", "absent.test"]}, headers=_OWNER)
        )
        sent = await _next_frame(host, HostChromeCopySignInsFrame)
        assert (sent.preview, sent.domains) == (False, ["example.com", "absent.test"])
        await _reply(
            host,
            HostChromeCopySignInsResultFrame(
                request_id=sent.request_id,
                status="ok",
                copied=3,
                domains=["example.com", "absent.test"],
                domains_without_cookies=["absent.test"],
                skipped=1,
                source_profile="Work",
            ),
        )
        copied = await copy
        assert (copied.status_code, copied.json()) == (
            200,
            {
                "status": "ok",
                "source_profile": "Work",
                "copied": 3,
                "skipped": 1,
                "domains": ["example.com", "absent.test"],
                "domains_copied": [],
                "domains_without_cookies": ["absent.test"],
                "domains_rejected": [],
            },
        )

        # Without a body, the host uses its setting's domains.
        copy = asyncio.create_task(client.post(path, headers=_OWNER))
        sent = await _next_frame(host, HostChromeCopySignInsFrame)
        assert sent.domains is None
        await _reply(
            host,
            HostChromeCopySignInsResultFrame(
                request_id=sent.request_id,
                status="failed",
                error="The host's Chrome stopped answering.",
                domains=["example.com"],
            ),
        )
        failed = await copy
        assert (failed.status_code, failed.json()["status"]) == (502, "failed")
        assert failed.json()["copied"] == 0

        copy = asyncio.create_task(client.post(path, headers=_OWNER))
        sent = await _next_frame(host, HostChromeCopySignInsFrame)
        await _reply(
            host,
            HostChromeCopySignInsResultFrame(
                request_id=sent.request_id,
                status="refused",
                reason="keychain_denied",
                error="macOS didn't let the host read Chrome's saved sign-ins.",
            ),
        )
        refused_copy = await copy
        assert refused_copy.status_code == 409
        assert refused_copy.json()["reason"] == "keychain_denied"


async def test_every_site_goes_only_to_a_host_that_copies_them_all(db_uri: str) -> None:
    app, registry, session_id = _app(db_uri)
    host = await _connect_host(
        app, registry, capabilities=[*_COPY_HOST, CAP_CHROME_COPY_ALL_SIGN_INS]
    )
    path = f"/v1/sessions/{session_id}/resources/chrome_browser/copy_sign_ins"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        copy = asyncio.create_task(client.post(path, json={"all_sites": True}, headers=_OWNER))
        sent = await _next_frame(host, HostChromeCopySignInsFrame)
        assert (sent.all_sites, sent.domains) == (True, None)
        await _reply(
            host,
            HostChromeCopySignInsResultFrame(
                request_id=sent.request_id,
                status="ok",
                copied=12,
                domains=["a.example", "b.example"],
                domains_copied=["a.example", "b.example"],
            ),
        )
        answer = await copy
        assert (answer.status_code, answer.json()["copied"]) == (200, 12)

    # A host from before it would read the missing sites as its setting's few: refused here.
    old_app, old_registry, old_session = _app(db_uri)
    old_host = await _connect_host(old_app, old_registry, capabilities=_COPY_HOST)
    old_path = f"/v1/sessions/{old_session}/resources/chrome_browser/copy_sign_ins"
    async with AsyncClient(transport=ASGITransport(app=old_app), base_url="http://test") as client:
        refused = await client.post(old_path, json={"all_sites": True}, headers=_OWNER)
    assert refused.status_code == 409
    assert refused.json()["reason"] == "all_sites_unsupported"
    conn = old_registry.get(_HOST_ID)
    assert old_host is not None and conn is not None and not conn.pending_chrome_copy_sign_ins


async def test_a_host_without_the_copy_offers_none_and_gets_no_frame(db_uri: str) -> None:
    app, registry, session_id = _app(db_uri)
    host = await _connect_host(app, registry, capabilities=_CONFIG_HOST)
    path = f"/v1/sessions/{session_id}/resources/chrome_browser/copy_sign_ins"
    setup_path = f"/v1/sessions/{session_id}/resources/chrome_browser/setup"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert await _status_reply(client, host, setup_path, sign_in_available=True) == {
            "status": "idle",
            "sign_in_available": True,
        }
        for response in (
            await client.get(path, headers=_OWNER),
            await client.post(path, json={"domains": ["example.com"]}, headers=_OWNER),
        ):
            assert (response.status_code, response.json()["status"]) == (409, "not_supported")
    conn = registry.get(_HOST_ID)
    assert conn is not None and not conn.pending_chrome_copy_sign_ins


async def test_a_deployment_setting_of_one_part_leaves_the_other_to_the_host(
    db_uri: str,
) -> None:
    """The host takes sign-in and copy sites from separate settings, so saving stays open."""
    deployment = ChromeBrowserProfileSetup(copy_sign_in_domains=["example.com"])
    app, registry, _session_id = _app(db_uri, deployment=deployment)
    host = await _connect_host(app, registry, capabilities=_CONFIG_HOST)
    saved = {"setup_start_url": "https://sso.example.com/start"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        save = asyncio.create_task(
            client.put(_PROFILE_SETUP_PATH, json={"profile_setup": saved}, headers=_OWNER)
        )
        sent = await _next_frame(host, HostChromeProfileSetupConfigFrame)
        assert sent.save and sent.profile_setup is not None
        await _reply(
            host,
            HostChromeProfileSetupConfigResultFrame(
                request_id=sent.request_id, status="ok", profile_setup=sent.profile_setup
            ),
        )
        answer = (await save).json()
    assert (answer["status"], answer["deployment"]) == ("ok", deployment.to_json_object())


async def test_slow_profile_setup_gate_keeps_other_requests_responsive(db_uri: str) -> None:
    workspace = ContextVar("workspace", default="outside-request")
    profile_setup_enabled, entered, release = _blocking_gate(workspace)
    setting = ChromeBrowserProfileSetup(setup_start_url="https://sso.example.com/start")

    app, _registry, _session_id = _app(
        db_uri, deployment=setting, deployment_enabled=profile_setup_enabled
    )

    _add_workspace_middleware(app, workspace)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        slow = asyncio.create_task(
            client.get(_DEPLOYMENT_PROFILE_SETUP_PATH, headers={**_OWNER, "x-workspace": "slow"})
        )
        try:
            assert await asyncio.to_thread(entered.wait, budget(2))
            fast = await asyncio.wait_for(
                client.get(
                    _DEPLOYMENT_PROFILE_SETUP_PATH, headers={**_OWNER, "x-workspace": "fast"}
                ),
                timeout=budget(2),
            )
            assert fast.status_code == 200
            assert fast.json() == {"deployment": setting.to_json_object()}
            assert not slow.done()
        finally:
            release.set()
            completed = await slow
        assert completed.status_code == 200
        assert completed.json() == {"deployment": setting.to_json_object()}


async def test_profile_setup_routes_gate_each_request_in_the_workspace(db_uri: str) -> None:
    workspace = ContextVar("workspace", default="outside-request")
    setting = ChromeBrowserProfileSetup(
        setup_start_url="https://sso.example.com/start",
        copy_sign_in_domains=["example.com"],
        needs_setup_patterns=[f"login-{index}" for index in range(65)],
    )
    settings = {"enabled": True, "disabled": False}
    calls: list[str] = []

    def profile_setup_enabled() -> bool:
        current = workspace.get()
        calls.append(current)
        if current == "error":
            raise RuntimeError("flag unavailable")
        return settings[current]

    prepared = setting.to_json_object()
    app, registry, _session_id = _app(
        db_uri, deployment=setting, deployment_enabled=profile_setup_enabled
    )
    setting.needs_setup_patterns.append("added-after-construction")
    assert calls == []

    _add_workspace_middleware(app, workspace)

    host = await _connect_host(app, registry, capabilities=_CONFIG_HOST)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for current, enabled, expected in (
            ("enabled", True, prepared),
            ("disabled", False, None),
            ("enabled", False, None),
            ("error", False, None),
            ("enabled", True, prepared),
        ):
            settings[current] = enabled
            headers = {**_OWNER, "x-workspace": current}
            for method in ("GET", "PUT"):
                before = len(calls)
                pending = asyncio.create_task(
                    client.request(
                        method, _PROFILE_SETUP_PATH, headers=headers, json={"profile_setup": None}
                    )
                )
                if method == "PUT" and expected is not None:
                    refused = await pending
                    assert (refused.status_code, refused.json()["status"]) == (
                        409,
                        "set_by_deployment",
                    )
                else:
                    frame = await _next_frame(host, HostChromeProfileSetupConfigFrame)
                    assert frame.save == (method == "PUT")
                    await _reply(
                        host,
                        HostChromeProfileSetupConfigResultFrame(
                            request_id=frame.request_id, status="ok"
                        ),
                    )
                    response = await pending
                    assert response.status_code == 200
                    assert response.json()["deployment"] == expected
                assert calls[before:] == [current]
            # The host-independent read follows the same gate, once per request.
            before = len(calls)
            independent = await client.get(_DEPLOYMENT_PROFILE_SETUP_PATH, headers=headers)
            assert (independent.status_code, independent.json()) == (200, {"deployment": expected})
            assert calls[before:] == [current]
