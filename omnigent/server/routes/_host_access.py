"""An extension point for deployments that restrict which hosts a caller may use.

``GET /hosts`` also accepts ``app.state.host_list_scope``, an async callable taking
``(request, user_id)`` before any host read. Return ``None`` for the usual list or
an in-memory iterable of host id strings, consumed on the event loop, retaining
only the caller's own hosts. A bare str or bytes value fails with 500 before reads.
At most ``HOST_LIST_SCOPE_MAX_INPUT_IDS`` (1000) input ids are accepted, reading
only limit + 1 items before rejecting excess input. Ids are then deduplicated in
order after UUID normalization and capped at ``HOST_LIST_SCOPE_MAX_IDS`` (100)
distinct ids. Either excess fails with 500 before any host read. A non-empty scope
costs one batch query, or two on D1 above 99 ids; results retain scope order.
An empty scope reads no hosts.
It runs only with an authenticated caller; neither hook is installed by default.
"""

import asyncio

from fastapi import Request

from omnigent.server.auth import (
    CONNECTION_IDENTITY_KEY,
    AuthProvider,
    UnifiedAuthProvider,
    authenticate_connection,
    connection_identity_matches,
)
from omnigent.server.routes._auth_helpers import require_user
from omnigent.util.uuid import normalize_uuid

HOST_LIST_SCOPE_MAX_IDS = 100
HOST_LIST_SCOPE_MAX_INPUT_IDS = 1000


class HostAccessCheck:
    """An extension point for deployments that restrict which hosts a caller may use.

    Attach with ``APIRouter(dependencies=[Depends(HostAccessCheck(auth_provider))])``.
    Set ``app.state.host_access_check`` to an async callable taking ``(request,
    user_id, host_id)``; it may raise ``HTTPException``. Path ``host_id`` takes precedence.
    Routers with a ``host_id`` query field opt in with ``check_query_host_id=True``;
    then the last query value applies and blanks stay with the route's validation.
    The hook receives bare lowercase hex for any accepted UUID spelling and other
    values unchanged; the route still receives the original value.
    Body host ids and hosts resolved from sessions are outside this check.
    For the built-in provider, reuse request identity or validate in a worker;
    the provider restores account authority in the request's task. Other providers
    resolve in a worker here and resolve again in their routes as before.
    Attached routers serve HTTP requests, so the identity cannot outlive a request.
    With no callable or with auth off, no caller resolution or I/O runs.
    """

    def __init__(
        self, auth_provider: AuthProvider | None, *, check_query_host_id: bool = False
    ) -> None:
        self._auth_provider = auth_provider
        self.check_query_host_id = check_query_host_id

    async def __call__(self, request: Request) -> None:
        if self._auth_provider is None:
            return
        check = getattr(request.app.state, "host_access_check", None)
        if check is None:
            return
        if "host_id" in request.path_params:
            host_id = request.path_params["host_id"]
        elif self.check_query_host_id:
            host_id = request.query_params.get("host_id")
        else:
            return
        if host_id is None or host_id == "":
            return
        if isinstance(self._auth_provider, UnifiedAuthProvider):
            identity = request.scope.get(CONNECTION_IDENTITY_KEY)
            if not connection_identity_matches(identity, self._auth_provider):
                request.scope[CONNECTION_IDENTITY_KEY] = await asyncio.to_thread(
                    authenticate_connection, self._auth_provider, request
                )
            user_id = require_user(request, self._auth_provider)
        else:
            user_id = await asyncio.to_thread(require_user, request, self._auth_provider)
        await check(request, user_id, normalize_uuid(host_id))
