"""Connect/status/disconnect routes for per-user harness logins (#18240).

Custom router (not the shared OAuth redirect flow): connect is a POST of
the credential payload — a pasted Codex access token / Copilot PAT, or the
harvested Claude/agy credential JSON the future login broker will submit.
Validation and enterprise-allowlist enforcement live in
:mod:`omnigent.server.harness_logins`; nothing is stored on rejection and
secrets are never logged or returned.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.harness_logins import (
    HarnessLoginConfig,
    HarnessLoginError,
    parse_and_validate_connect,
)
from omnigent.server.routes._auth_helpers import require_user

_logger = logging.getLogger(__name__)


class HarnessLoginConnectRequest(BaseModel):
    """Connect payload: the harness credential object (shape per CLI)."""

    credential: dict[str, Any]


def create_connections_harness_login_router(
    config: HarnessLoginConfig,
    store: Any,
    *,
    auth_provider: AuthProvider | None = None,
    client: Any = None,
) -> APIRouter:
    """Build ``/connections/{cli}/status|connect|disconnect`` routes.

    :param config: Operator config (allowlists, live feature-flag check).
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

    def _current_user(request: Request) -> str:
        user_id = require_user(request, auth_provider)
        return user_id if user_id is not None else RESERVED_USER_LOCAL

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
            "expires_at": metadata.get("expires_at"),
            "tenant": metadata.get("tenant") or {},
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
        connection = await asyncio.to_thread(
            store.upsert, user_id, secret=secret, metadata=metadata
        )
        _logger.info("harness login connected: provider=%s user=%s", cli, user_id)
        return {
            "connected": True,
            "provider": cli,
            "connected_at": connection.created_at,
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

    return router
