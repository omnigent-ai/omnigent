"""Owner-only: the permission modes a harness's admin policy forbids on a connected host.

The New Chat picker greys these out (Genie's ``requirements.toml``, read on the host by
``genie app-server``). Anything short of an answer (an older host, a failed probe, a timeout,
a dropped connection) is an empty map, so the picker shows every mode and the runner still
narrows a forbidden one at thread start.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from typing import Annotated

from fastapi import APIRouter, Path, Request
from pydantic import BaseModel

from omnigent.host.frames import (
    CAP_PERMISSION_POLICY,
    HostPermissionPolicyFrame,
    HostPermissionPolicyResultFrame,
    encode_host_frame,
)
from omnigent.server.auth import AuthProvider
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._host_launch import host_absent_error, resolve_host_owner
from omnigent.stores.host_store import HostStore

logger = logging.getLogger(__name__)

# The host's Genie probe has 10 s; this covers it plus spawning genie.
_PERMISSION_POLICY_TIMEOUT_S = 15.0


class PermissionPolicyResponse(BaseModel):
    """The modes to grey out, e.g. ``{"full-access": "Your Genie admin policy ..."}``."""

    forbidden_modes: dict[str, str]


def create_permission_policy_router(
    host_registry: HostRegistry,
    host_store: HostStore,
    *,
    auth_provider: AuthProvider | None = None,
) -> APIRouter:
    router = APIRouter()

    @router.get("/hosts/{host_id}/harnesses/{harness}/permission-policy")
    async def get_permission_policy(
        request: Request,
        host_id: str,
        harness: Annotated[str, Path(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")],
    ) -> PermissionPolicyResponse:
        user_id = require_user(request, auth_provider)
        host = await asyncio.to_thread(
            resolve_host_owner, user_id=user_id, host_id=host_id, host_store=host_store
        )
        conn = host_registry.get(host_id)
        if conn is None:
            raise host_absent_error(host)
        if CAP_PERMISSION_POLICY not in conn.hello.capabilities:
            return PermissionPolicyResponse(forbidden_modes={})
        forbidden = await request_host_permission_policy(
            host_registry=host_registry, host_conn=conn, harness=harness
        )
        return PermissionPolicyResponse(forbidden_modes=forbidden)

    return router


async def request_host_permission_policy(
    *, host_registry: HostRegistry, host_conn: HostConnection, harness: str
) -> dict[str, str]:
    """Ask the host which of ``harness``'s modes are forbidden; ``{}`` when it can't say.

    :param harness: Harness id, e.g. ``"genie"``.
    :returns: Mode id to reason, e.g. ``{"full-access": "..."}``.
    """
    request_id = secrets.token_hex(8)
    future: asyncio.Future[HostPermissionPolicyResultFrame] = (
        asyncio.get_running_loop().create_future()
    )
    host_conn.pending_permission_policy[request_id] = future
    try:
        host_registry.send_text(
            host_conn,
            encode_host_frame(HostPermissionPolicyFrame(request_id=request_id, harness=harness)),
        )
        result = await asyncio.wait_for(future, timeout=_PERMISSION_POLICY_TIMEOUT_S)
    except (ConnectionError, TimeoutError) as exc:
        logger.info(
            "host %s did not report %s's permission policy (%s)",
            host_conn.host_id,
            harness,
            type(exc).__name__,
        )
        return {}
    finally:
        host_conn.pending_permission_policy.pop(request_id, None)
    if result.status != "ok":
        return {}
    return result.forbidden_modes
