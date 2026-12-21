"""Connect/status/disconnect + login-broker routes for harness logins.

Custom router (not the shared OAuth redirect flow): connect is a POST of
the credential payload — a pasted Codex access token / Copilot PAT, or the
harvested Claude/agy credential JSON. The ``login/*`` routes drive the
privilege-separated login broker
(:mod:`omnigent.server.harness_login_broker`): start an attempt, show the
sign-in URL / device code, accept the authorization code once, and poll
until the broker returns the harvested credential, which is validated
(identity + enterprise allowlist) and stored here — the credential itself
is never returned to the browser. Validation and allowlist enforcement
live in :mod:`omnigent.server.harness_logins`; nothing is stored on
rejection and secrets are never logged or returned.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.harness_login_broker import BrokerError
from omnigent.server.harness_logins import (
    HarnessLoginConfig,
    HarnessLoginError,
    derive_harness_login_status,
    parse_and_validate_connect,
)
from omnigent.server.routes._auth_helpers import require_user
from omnigent.stores.credential_store.secret_cipher import SecretTooLargeError

_logger = logging.getLogger(__name__)


class HarnessLoginConnectRequest(BaseModel):
    """Connect payload: the harness credential object (shape per CLI)."""

    credential: dict[str, Any]


class HarnessLoginCodeRequest(BaseModel):
    """Authorization code pasted back from the vendor sign-in page."""

    code: str


def create_connections_harness_login_router(
    config: HarnessLoginConfig,
    store: Any,
    *,
    auth_provider: AuthProvider | None = None,
    client: Any = None,
) -> APIRouter:
    """Build ``/connections/{cli}/status|connect|disconnect|login/*`` routes.

    :param config: Operator config (allowlists, live feature-flag check,
        optional login-broker client).
    :param store: :class:`HarnessLoginConnectionStore` for this CLI.
    :param auth_provider: Identity resolution, or ``None`` (local mode).
    :param client: The same config object (broker resolver shape); unused.
    """
    cli = config.cli
    del client  # config carries everything; client mirrors it for the broker
    router = APIRouter()

    def _gate() -> None:
        if not config.enabled():
            raise HTTPException(status_code=404, detail="not found")
        if config.activity_hook is not None:
            config.activity_hook()

    def _broker() -> Any:
        _gate()
        if config.broker is None or config.broker_flow is None:
            raise HTTPException(status_code=404, detail="login flow not available")
        return config.broker

    def _current_user(request: Request) -> str:
        user_id = require_user(request, auth_provider)
        return user_id if user_id is not None else RESERVED_USER_LOCAL

    def _expected_email(user_id: str) -> str | None:
        # Omnigent user ids are emails in shared deployments; local mode
        # has no identity to bind the harvested login to.
        return user_id if "@" in user_id else None

    @router.get(f"/connections/{cli}/status")
    async def status(request: Request) -> dict[str, object]:
        """Return the caller's connection status. Never surfaces tokens."""
        _gate()
        user_id = _current_user(request)
        connection = await asyncio.to_thread(store.get, user_id)
        metadata = connection.metadata if connection is not None else {}
        return {
            "enabled": True,
            "connected": connection is not None,
            "connected_at": connection.created_at if connection is not None else None,
            "provider": cli,
            "provider_names": list(config.provider_names),
            "restricted": config.restricted,
            "status": metadata.get("status"),
            # Additive: full status machine (connected/expiring/
            # needs_relogin/revoked), derived from expiry + stored state.
            "connection_status": (
                derive_harness_login_status(
                    metadata, expiring_window_seconds=config.expiring_window_seconds
                )
                if connection is not None
                else None
            ),
            "status_reason": metadata.get("status_reason"),
            "expires_at": metadata.get("expires_at"),
            "tenant": metadata.get("tenant") or {},
            "broker_available": config.broker is not None and config.broker_flow is not None,
            "broker_flow": config.broker_flow,
        }

    @router.post(f"/connections/{cli}/connect")
    async def connect(request: Request, body: HarnessLoginConnectRequest) -> dict[str, object]:
        """Validate and store the caller's harness login (own connection only)."""
        _gate()
        user_id = _current_user(request)
        try:
            secret, metadata = await parse_and_validate_connect(config, body.credential)
        except HarnessLoginError as exc:
            _logger.warning("harness login connect rejected: provider=%s user=%s", cli, user_id)
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        try:
            connection = await asyncio.to_thread(
                store.upsert, user_id, secret=secret, metadata=metadata
            )
        except SecretTooLargeError as exc:
            # KMS without envelope writes cannot store a >4 KB login;
            # surface the operator action instead of a 500.
            _logger.warning("harness login too large to store: provider=%s user=%s", cli, user_id)
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _logger.info("harness login connected: provider=%s user=%s", cli, user_id)
        return {
            "connected": True,
            "provider": cli,
            "connected_at": connection.created_at,
            "connection_status": derive_harness_login_status(
                metadata, expiring_window_seconds=config.expiring_window_seconds
            ),
            "expires_at": metadata.get("expires_at"),
            "tenant": metadata.get("tenant") or {},
        }

    @router.post(f"/connections/{cli}/disconnect")
    async def disconnect(request: Request) -> dict[str, bool]:
        """Remove the caller's connection; vending stops immediately."""
        _gate()
        user_id = _current_user(request)
        removed = await asyncio.to_thread(store.delete, user_id)
        return {"disconnected": removed}

    @router.post(f"/connections/{cli}/login/start")
    async def login_start(request: Request) -> dict[str, object]:
        """Start a broker login attempt bound to the caller's session."""
        broker = _broker()
        user_id = _current_user(request)
        try:
            attempt = await broker.start(
                user_id=user_id, cli=cli, expected_email=_expected_email(user_id)
            )
        except BrokerError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return dict(attempt)

    @router.post(f"/connections/{cli}/login/{{attempt_id}}/code")
    async def login_code(
        request: Request, attempt_id: str, body: HarnessLoginCodeRequest
    ) -> dict[str, object]:
        """Submit the authorization code (accepted exactly once)."""
        broker = _broker()
        user_id = _current_user(request)
        try:
            attempt = await broker.submit_code(
                user_id=user_id, attempt_id=attempt_id, code=body.code
            )
        except BrokerError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return dict(attempt)

    @router.get(f"/connections/{cli}/login/{{attempt_id}}")
    async def login_poll(request: Request, attempt_id: str) -> dict[str, object]:
        """Poll an attempt; on completion validate + store, return status."""
        broker = _broker()
        user_id = _current_user(request)
        try:
            attempt = await broker.poll(user_id=user_id, attempt_id=attempt_id)
        except BrokerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        result = attempt.pop("result", None)
        if attempt.get("state") != "completed" or not isinstance(result, dict):
            return dict(attempt)
        # Broker attested identity at harvest; re-check here (defense in
        # depth) and run the same allowlist validation as paste/import,
        # with the attested tenant as the one-shot verifier result.
        email = result.get("email")
        expected = _expected_email(user_id)
        if expected and isinstance(email, str) and email.lower() != expected.lower():
            _logger.warning(
                "harness login broker identity mismatch: provider=%s user=%s", cli, user_id
            )
            return {**attempt, "state": "failed", "error": "signed-in account mismatch"}
        attested = result.get("tenant") if isinstance(result.get("tenant"), dict) else {}

        async def _attested_verifier(_cli: str, _secret: Any) -> dict[str, Any]:
            return dict(attested)

        try:
            secret, metadata = await parse_and_validate_connect(
                replace(config, verifier=_attested_verifier), result["credential"]
            )
        except HarnessLoginError as exc:
            _logger.warning("harness login connect rejected: provider=%s user=%s", cli, user_id)
            return {**attempt, "state": "failed", "error": str(exc)}
        # Record attested identity the payload itself did not carry.
        tenant = {**attested, **(metadata.get("tenant") or {})}
        for key, value in attested.items():
            tenant.setdefault(key, value)
        metadata["tenant"] = tenant
        try:
            connection = await asyncio.to_thread(
                store.upsert, user_id, secret=secret, metadata=metadata
            )
        except SecretTooLargeError as exc:
            _logger.warning("harness login too large to store: provider=%s user=%s", cli, user_id)
            return {**attempt, "state": "failed", "error": str(exc)}
        _logger.info("harness login connected via broker: provider=%s user=%s", cli, user_id)
        return {
            **attempt,
            "connected": True,
            "connected_at": connection.created_at,
            "expires_at": metadata.get("expires_at"),
            "tenant": tenant,
        }

    @router.post(f"/connections/{cli}/login/{{attempt_id}}/cancel")
    async def login_cancel(request: Request, attempt_id: str) -> dict[str, object]:
        broker = _broker()
        user_id = _current_user(request)
        try:
            return dict(await broker.cancel(user_id=user_id, attempt_id=attempt_id))
        except BrokerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    return router
