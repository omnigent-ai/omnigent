"""Agent Host Protocol endpoint: ``WS /v1/ahp``.

VS Code (and any other AHP client) connects here to list, open and drive
Omnigent sessions in its own chat UI. The protocol work lives in
:mod:`omnigent.ahp`; this route only picks how the caller is identified,
pumps WebSocket frames into an :class:`~omnigent.ahp.connection.AhpConnection`
and gives it a session backend.

The endpoint exists only while the ``ahp_host`` feature is on
(``OMNIGENT_FEATURES=ahp_host``). The flag is read on every connection, so it
can be turned off without a restart; connections already open stay open.

Identity
--------

- **No auth** (auth disabled) and **local single-user** servers use the
  identity of the WebSocket handshake, exactly like the rest of the API.
- **OIDC with Microsoft Entra ID** ignores the handshake's cookies, so a web
  page can't open the socket with a signed-in user's cookie. The client signs
  in at the protocol level instead: the host advertises an Entra API in
  ``protectedResources`` and validates the access token the client sends with
  ``authenticate`` (see :mod:`omnigent.server.ahp_entra`). A client that
  hasn't signed in within ``SIGN_IN_TIMEOUT_SECONDS`` is disconnected.
- Other modes (header/proxy auth, accounts, OIDC without
  ``OMNIGENT_AHP_ENTRA_RESOURCE``) are not supported yet; the socket is
  closed with a policy violation.

Backend
-------

Each connection reaches sessions through the public HTTP API with the Python
SDK, as the user it authenticated: in OIDC mode with a short-lived token the
server mints for that user. The SDK's session routing sends each session call
to the replica that owns the session's host. By default the API is called on
the address the socket arrived on, which is right for one replica. A
multi-replica deployment sets ``OMNIGENT_AHP_UPSTREAM_URL`` to the routed
internal URL so calls can reach other replicas.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass
from typing import Any, Final

import httpx
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, WebSocketException
from starlette import status

from omnigent.ahp.backend import ClientSessionBackend, SessionBackend
from omnigent.ahp.connection import AhpConnection, Authenticator
from omnigent.server.auth import AuthProvider, UnifiedAuthProvider
from omnigent.server.feature_flags import Feature
from omnigent.stores.permission_store import PermissionStore

_logger = logging.getLogger(__name__)

UPSTREAM_URL_ENV: Final[str] = "OMNIGENT_AHP_UPSTREAM_URL"

#: Lifetime of the tokens minted for the connection's own API calls.
_MINTED_TOKEN_TTL_SECONDS: Final[int] = 300
#: Mint a new token when the cached one has less than this left.
_MINTED_TOKEN_REFRESH_SECONDS: Final[int] = 60
#: How long a client that must sign in through the protocol may stay connected without doing so.
SIGN_IN_TIMEOUT_SECONDS: float = 30.0


class _MintedBearer(httpx.Auth):
    """Send a server-minted bearer token for one user, renewed before expiry.

    :param mint: Returns a fresh token valid for ``_MINTED_TOKEN_TTL_SECONDS``.
    """

    def __init__(self, mint: Callable[[], str | None]) -> None:
        self._mint = mint
        self._token: str | None = None
        self._renew_at = 0.0

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        now = time.monotonic()
        if self._token is None or now >= self._renew_at:
            self._token = self._mint()
            self._renew_at = now + _MINTED_TOKEN_TTL_SECONDS - _MINTED_TOKEN_REFRESH_SECONDS
        if self._token:
            request.headers["Authorization"] = f"Bearer {self._token}"
        yield request


@dataclass(frozen=True)
class _AuthPlan:
    """How connections on this server are identified.

    :param authenticator: Validates protocol-level tokens; ``None`` when the
        handshake identity is used.
    :param mint: Mints an API token for a user; ``None`` when API calls need
        no credential.
    :param unsupported: Why AHP can't run in this auth mode, or ``None``.
    """

    authenticator: Authenticator | None = None
    mint: Callable[[str], str | None] | None = None
    unsupported: str | None = None


def _plan_auth(
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
    admitted: Callable[[str], bool] | None = None,
) -> _AuthPlan:
    if auth_provider is None:
        return _AuthPlan()
    if not isinstance(auth_provider, UnifiedAuthProvider):
        return _AuthPlan(unsupported="this auth provider")
    source = auth_provider._source
    if source == "header" and auth_provider._local_single_user:
        return _AuthPlan()
    if source == "oidc":
        from omnigent.server.ahp_entra import RESOURCE_ENV, EntraAhpConfig, EntraAuthenticator

        config = EntraAhpConfig.from_env(auth_provider._oidc_config)
        if config is None:
            return _AuthPlan(unsupported=f"OIDC without {RESOURCE_ENV}")
        if permission_store is None:
            return _AuthPlan(unsupported="OIDC without a permission store")
        if admitted is None:
            return _AuthPlan(unsupported="OIDC without an admission policy")
        return _AuthPlan(
            authenticator=EntraAuthenticator(config, permission_store, admitted),
            mint=lambda user_id: auth_provider.mint_runner_token(
                user_id, _MINTED_TOKEN_TTL_SECONDS
            ),
        )
    return _AuthPlan(unsupported=f"{source} auth")


def _upstream_url(websocket: WebSocket) -> str:
    """Return the base URL the connection's API calls go to.

    :param websocket: The AHP socket.
    :returns: ``OMNIGENT_AHP_UPSTREAM_URL`` when set, otherwise the address
        the socket arrived on plus the app's root path, e.g.
        ``"http://127.0.0.1:8000"``.
    """
    configured = (os.environ.get(UPSTREAM_URL_ENV) or "").strip()
    if configured:
        return configured.rstrip("/")
    scheme = "https" if websocket.url.scheme == "wss" else "http"
    server = websocket.scope.get("server")
    if server and server[0]:
        host, port = server[0], server[1]
        if host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        if ":" in host:
            host = f"[{host}]"
        netloc = f"{host}:{port}" if port else host
    else:
        netloc = websocket.url.netloc
    root_path = str(websocket.scope.get("root_path") or "").rstrip("/")
    return f"{scheme}://{netloc}{root_path}"


def create_ahp_router(
    *,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    admitted: Callable[[str], bool] | None = None,
    backend_factory: Callable[
        [str, str | None, Callable[[str], str | None] | None], SessionBackend
    ]
    | None = None,
) -> APIRouter:
    """Build the router carrying ``WS /ahp`` (mounted under ``/v1``).

    :param auth_provider: The server's auth provider; ``None`` when auth is off.
    :param permission_store: Lets the Entra path require existing users.
    :param admitted: The OIDC admission policy (domain allowlist, admins,
        invites) that web sign-in applies; the Entra path refuses without it.
    :param backend_factory: Test hook that builds a backend from the upstream
        URL, the user id and the token minter.
    :returns: The router.
    """
    router = APIRouter()
    plan = _plan_auth(auth_provider, permission_store, admitted)
    make_backend = backend_factory or _client_backend

    @router.websocket("/ahp")
    async def ahp(websocket: WebSocket) -> None:
        """Serve one AHP client (see the module docstring)."""
        if not websocket.app.state.feature_flags.enabled(Feature.AHP_HOST):
            raise WebSocketException(
                code=status.WS_1008_POLICY_VIOLATION, reason="AHP host is not enabled"
            )
        if plan.unsupported is not None:
            _logger.warning("AHP connection refused: not supported with %s", plan.unsupported)
            raise WebSocketException(
                code=status.WS_1008_POLICY_VIOLATION,
                reason=f"AHP host is not supported with {plan.unsupported}",
            )
        handshake_user: str | None = None
        if plan.authenticator is None and auth_provider is not None:
            handshake_user = auth_provider.get_user_id(websocket)
            if handshake_user is None:
                raise WebSocketException(
                    code=status.WS_1008_POLICY_VIOLATION, reason="authentication required"
                )

        await websocket.accept()
        upstream = _upstream_url(websocket)
        closed = asyncio.Event()

        async def send(message: dict[str, Any]) -> None:
            if closed.is_set():
                return
            try:
                await websocket.send_text(json.dumps(message, separators=(",", ":")))
            except (WebSocketDisconnect, RuntimeError):
                closed.set()

        async def expired() -> None:
            closed.set()
            with contextlib.suppress(Exception):
                await websocket.close(
                    code=status.WS_1008_POLICY_VIOLATION, reason="Sign-in expired"
                )

        connection = AhpConnection(
            send,
            backend_factory=lambda user_id: make_backend(upstream, user_id, plan.mint),
            authenticator=plan.authenticator,
            user_id=handshake_user,
            server_version=_server_version(),
            on_auth_expired=expired,
        )

        async def close_unless_signed_in() -> None:
            await asyncio.sleep(SIGN_IN_TIMEOUT_SECONDS)
            if connection.authenticated or closed.is_set():
                return
            _logger.info(
                "AHP client did not sign in within %.0f s; closing", SIGN_IN_TIMEOUT_SECONDS
            )
            closed.set()
            with contextlib.suppress(Exception):
                await websocket.close(
                    code=status.WS_1008_POLICY_VIOLATION, reason="Sign-in required"
                )

        # Without this, a client that never signs in could hold a socket open indefinitely.
        sign_in_deadline = (
            asyncio.ensure_future(close_unless_signed_in())
            if plan.authenticator is not None
            else None
        )
        try:
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                text = message.get("text")
                if text is None and message.get("bytes") is not None:
                    text = message["bytes"].decode("utf-8", errors="replace")
                if text is not None:
                    await connection.handle_text(text)
        except WebSocketDisconnect:
            pass
        finally:
            closed.set()
            if sign_in_deadline is not None:
                sign_in_deadline.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sign_in_deadline
            await connection.close()
            with contextlib.suppress(Exception):
                await websocket.close()

    return router


def _client_backend(
    upstream: str, user_id: str | None, mint: Callable[[str], str | None] | None
) -> SessionBackend:
    from omnigent_client import OmnigentClient

    auth = (
        _MintedBearer(lambda: mint(user_id)) if mint is not None and user_id is not None else None
    )
    return ClientSessionBackend(OmnigentClient(base_url=upstream, auth=auth))


def _server_version() -> str:
    from omnigent.version import VERSION

    return VERSION
