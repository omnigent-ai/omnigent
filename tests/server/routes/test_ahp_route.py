"""``WS /v1/ahp``: the feature gate, auth modes and frame pumping."""

from __future__ import annotations

import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import FastAPI
from starlette.requests import Request
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from omnigent.ahp.connection import AuthGrant
from omnigent.ahp.protocol import AhpErrorCode
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from omnigent.server.oidc import OIDCConfig
from omnigent.server.routes import ahp as ahp_route
from omnigent.server.routes.ahp import _AuthPlan, _plan_auth, create_ahp_router
from omnigent.stores.permission_store import PermissionStore
from tests._helpers.websocket import receive_json_before
from tests.ahp._fakes import FakeBackend


def _app(features: str, **router_kwargs: Any) -> tuple[FastAPI, list[tuple[str, str | None]]]:
    backend = FakeBackend()
    backend.add_session("conv_1")
    calls: list[tuple[str, str | None]] = []

    def factory(
        upstream: str, user_id: str | None, mint: Callable[[str], str | None] | None
    ) -> FakeBackend:
        calls.append((upstream, user_id))
        return backend

    app = FastAPI()
    app.state.feature_flags = resolve_feature_flags({FEATURES_ENV_VAR: features})
    app.include_router(create_ahp_router(backend_factory=factory, **router_kwargs), prefix="/v1")
    return app, calls


def _call(socket: Any, request_id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
    socket.send_json({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
    deadline = time.monotonic() + 5
    while True:
        frame = receive_json_before(socket, deadline)
        if frame.get("id") == request_id:
            return frame


def test_handshake_is_refused_while_the_feature_is_off() -> None:
    app, calls = _app("")

    with TestClient(app) as client, pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect("/v1/ahp"):
            pass

    assert refused.value.code == 1008
    assert calls == []


def test_open_server_serves_sessions_over_the_socket() -> None:
    app, calls = _app("ahp_host")

    with TestClient(app) as client, client.websocket_connect("/v1/ahp") as socket:
        initialized = _call(socket, 1, "initialize", {"protocolVersions": ["1.0.0"]})
        listed = _call(socket, 2, "listSessions", {})
        pong = _call(socket, 3, "ping", {})

    assert initialized["result"]["protocolVersion"] == "1.0.0"
    assert [item["resource"] for item in listed["result"]["items"]] == ["ahp-session:/conv_1"]
    assert "error" not in pong
    assert calls == [("http://testserver:80", None)]


def test_local_single_user_server_uses_the_handshake_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OMNIGENT_AUTH_HEADER", raising=False)
    provider = UnifiedAuthProvider("header", local_single_user=True)
    app, calls = _app("ahp_host", auth_provider=provider)

    with TestClient(app) as client, client.websocket_connect("/v1/ahp") as socket:
        _call(socket, 1, "initialize", {"protocolVersions": ["1.0.0"]})
        _call(socket, 2, "listSessions", {})

    assert [user for _, user in calls] == ["local"]


def test_upstream_url_can_be_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_AHP_UPSTREAM_URL", "https://omnigent.internal.example.com/")
    app, calls = _app("ahp_host")

    with TestClient(app) as client, client.websocket_connect("/v1/ahp") as socket:
        _call(socket, 1, "initialize", {"protocolVersions": ["1.0.0"]})
        _call(socket, 2, "listSessions", {})

    assert calls == [("https://omnigent.internal.example.com", None)]


def test_auth_modes_without_protocol_sign_in_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OMNIGENT_AHP_ENTRA_RESOURCE", raising=False)
    provider = UnifiedAuthProvider("header", local_single_user=False)
    app, calls = _app("ahp_host", auth_provider=provider)

    with TestClient(app) as client, pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect("/v1/ahp"):
            pass

    assert refused.value.code == 1008
    assert "header auth" in (refused.value.reason or "")
    assert calls == []


def _oidc_provider() -> UnifiedAuthProvider:
    oidc = SimpleNamespace(
        issuer="https://login.example.com/tenant-1/v2.0",
        client_id="11111111-2222-3333-4444-555555555555",
        jwks_uri="https://login.example.com/keys",
        email_claim="preferred_username",
        skip_email_verification=True,
        cookie_secret=b"0" * 32,
        session_cookie_name="ap_session",
    )
    return UnifiedAuthProvider("oidc", oidc_config=cast(OIDCConfig, oidc))


class _Users:
    def user_exists(self, user_id: str) -> bool:
        return True


def test_entra_server_asks_the_client_to_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_AHP_ENTRA_RESOURCE", "api://omnigent-test")
    app, calls = _app(
        "ahp_host",
        auth_provider=_oidc_provider(),
        permission_store=cast(PermissionStore, _Users()),
        admitted=lambda _email: True,
    )

    with TestClient(app) as client, client.websocket_connect("/v1/ahp") as socket:
        initialized = _call(socket, 1, "initialize", {"protocolVersions": ["1.0.0"]})
        listed = _call(socket, 2, "listSessions", {})

    [agent] = initialized["result"]["snapshots"][0]["state"]["agents"]
    assert [resource["resource"] for resource in agent["protectedResources"]] == [
        "api://omnigent-test"
    ]
    assert listed["error"]["code"] == AhpErrorCode.AUTH_REQUIRED
    assert calls == []


def test_entra_client_that_never_signs_in_is_disconnected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_AHP_ENTRA_RESOURCE", "api://omnigent-test")
    monkeypatch.setattr(ahp_route, "SIGN_IN_TIMEOUT_SECONDS", 0.2)
    app, calls = _app(
        "ahp_host",
        auth_provider=_oidc_provider(),
        permission_store=cast(PermissionStore, _Users()),
        admitted=lambda _email: True,
    )

    with TestClient(app) as client, client.websocket_connect("/v1/ahp") as socket:
        _call(socket, 1, "initialize", {"protocolVersions": ["1.0.0"]})
        with pytest.raises(WebSocketDisconnect) as closed:
            # Pings alone don't count as signing in.
            while True:
                _call(socket, 2, "ping", {})
                time.sleep(0.05)

    assert closed.value.code == 1008
    assert closed.value.reason == "Sign-in required"
    assert calls == []


class _AcceptingAuthenticator:
    def protected_resources(self) -> list[dict[str, Any]]:
        return [{"resource": "api://omnigent-test"}]

    async def authenticate(self, resource: str, token: str) -> AuthGrant:
        return AuthGrant(user_id="dev@example.com", expires_at=None)


def test_signed_in_client_outlives_the_sign_in_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ahp_route,
        "_plan_auth",
        lambda *_args: _AuthPlan(authenticator=_AcceptingAuthenticator()),
    )
    monkeypatch.setattr(ahp_route, "SIGN_IN_TIMEOUT_SECONDS", 0.2)
    app, calls = _app("ahp_host")

    with TestClient(app) as client, client.websocket_connect("/v1/ahp") as socket:
        _call(socket, 1, "initialize", {"protocolVersions": ["1.0.0"]})
        signed_in = _call(
            socket, 2, "authenticate", {"resource": "api://omnigent-test", "token": "t"}
        )
        time.sleep(0.4)
        listed = _call(socket, 3, "listSessions", {})

    assert "error" not in signed_in
    assert [item["resource"] for item in listed["result"]["items"]] == ["ahp-session:/conv_1"]
    assert [user for _, user in calls] == ["dev@example.com"]


def test_entra_sign_in_needs_the_web_admission_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_AHP_ENTRA_RESOURCE", "api://omnigent-test")

    plan = _plan_auth(_oidc_provider(), cast(PermissionStore, _Users()))

    assert plan.unsupported == "OIDC without an admission policy"


def test_entra_server_calls_the_api_with_a_token_minted_for_the_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_AHP_ENTRA_RESOURCE", "api://omnigent-test")
    provider = _oidc_provider()

    plan = _plan_auth(provider, cast(PermissionStore, _Users()), lambda _email: True)

    assert plan.unsupported is None
    assert plan.mint is not None
    token = plan.mint("dev@example.com")
    assert token is not None
    request = Request(
        {"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]}
    )
    assert provider.get_user_id(request) == "dev@example.com"
