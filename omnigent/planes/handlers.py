"""The authenticated session-plane API, served only on a separate listener."""

import asyncio
import logging
import secrets
from typing import Any, Protocol

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from omnigent.db.db_models import workspace_scope
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.planes.api import (
    PLANE_API_HEADER,
    PLANE_API_VERSION,
    PLANE_TOKEN_HEADER,
    PlaneError,
    SessionEventsRequest,
    TurnDeliveryReply,
    TurnDeliveryRequest,
)
from omnigent.server.feature_flags import factory_may_be_enabled
from omnigent.server.startup_inputs import deliver_turn_result, session_inputs

_logger = logging.getLogger(__name__)


class PlaneAuth(Protocol):
    """Authenticate the calling service before accepting its workspace claim."""

    def authenticate(self, headers: Headers) -> bool: ...


class SharedTokenAuth:
    """Verify an explicitly supplied shared secret in constant time."""

    def __init__(self, token: str) -> None:
        if not token:
            raise ValueError("A nonempty plane token is required")
        self._token = token.encode("utf-8")

    def authenticate(self, headers: Headers) -> bool:
        supplied = headers.get(PLANE_TOKEN_HEADER, "").encode("utf-8")
        return secrets.compare_digest(supplied, self._token)


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        PlaneError(code=code, message=message).model_dump(exclude_none=True),
        status_code=status,
        headers={PLANE_API_HEADER: PLANE_API_VERSION},
    )


def _create_internal_app(
    owner_app: Any,
    *,
    auth: PlaneAuth,
    operation: str = "Turn delivery",
    disabled_is_gone: bool = False,
) -> FastAPI:
    """Share authentication, errors and versioning between private listeners."""
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.middleware("http")
    async def authenticate(request: Request, call_next: Any) -> Any:
        if not auth.authenticate(request.headers):
            return _error(401, "unauthorized", "Plane authentication failed")
        if not factory_may_be_enabled(owner_app.state.feature_flags):
            if disabled_is_gone:
                return _error(404, "gone", "Factory delivery is disabled")
            return _error(503, "retry", f"{operation} is unavailable")
        response = await call_next(request)
        response.headers[PLANE_API_HEADER] = PLANE_API_VERSION
        return response

    @app.exception_handler(Exception)
    async def unavailable(_request: Request, _exc: Exception) -> JSONResponse:
        _logger.error("%s failed", operation)
        return _error(503, "retry", f"{operation} is unavailable")

    @app.exception_handler(RequestValidationError)
    async def invalid(_request: Request, _exc: RequestValidationError) -> JSONResponse:
        return _error(422, "invalid", f"Invalid {operation.lower()} request")

    @app.exception_handler(HTTPException)
    async def missing(_request: Request, exc: HTTPException) -> JSONResponse:
        return _error(exc.status_code, "not_found", "Plane route not found")

    return app


def create_session_plane_app(session_app: Any, *, auth: PlaneAuth) -> FastAPI:
    """Build the private app explicitly; do not mount it on the public app."""
    app = _create_internal_app(session_app, auth=auth, disabled_is_gone=True)

    @app.post("/internal/v1/sessions/{session_id}/turns")
    async def turn(session_id: str, body: TurnDeliveryRequest) -> Any:
        with workspace_scope(body.workspace_id):
            if not factory_may_be_enabled(session_app.state.feature_flags):
                return _error(404, "gone", "Factory delivery is disabled")
            inputs = session_inputs(session_app)
            if inputs is None:
                return _error(503, "retry", "Turn delivery is unavailable")
            try:
                conv = await asyncio.to_thread(inputs.conversations.get_conversation, session_id)
                if (
                    conv is None
                    or conv.archived
                    or conv.agent_id is None
                    or conv.project_id != body.project_id
                ):
                    return _error(404, "gone", "Session cannot accept this turn")
                factory = getattr(session_app.state, "factory", None)
                # The runtime resolves this project's owner, including shared-session policy.
                if factory is None or not await asyncio.to_thread(
                    factory.session_active, conv, None
                ):
                    return _error(404, "gone", "Factory delivery is disabled")
                result = await deliver_turn_result(
                    session_app,
                    inputs,
                    conv,
                    body.text,
                    user_id=body.user_id,
                    stable_id=body.stable_id,
                    automatic=body.automatic,
                )
            except OmnigentError as exc:
                if exc.code == ErrorCode.CONFLICT:
                    return _error(409, "conflict", "Input already exists")
                if exc.code == ErrorCode.INVALID_INPUT:
                    return _error(422, "invalid", "Invalid turn delivery request")
                raise
            except ValueError:
                return _error(422, "invalid", "Invalid turn delivery request")
            if result is None:
                return _error(503, "retry", "No live delivery target")
            if result is False:
                return _error(404, "gone", "Session cannot accept this turn")
            return TurnDeliveryReply(result=result)

    return app


def create_project_plane_app(project_app: Any, *, auth: PlaneAuth) -> FastAPI:
    """Expose event delivery without starting project workers or adding public routes."""
    from omnigent.planes.inprocess import InProcessSessionEvents

    app = _create_internal_app(project_app, auth=auth, operation="Session events")

    @app.post("/internal/v1/projects/{project_id}/session-events")
    async def events(project_id: str, body: SessionEventsRequest) -> Any:
        with workspace_scope(body.workspace_id):
            runtime = project_app.state.factory
            if runtime is None or not await asyncio.to_thread(
                runtime.session_events_open, project_id
            ):
                return _error(503, "retry", "Session events are unavailable")
            await InProcessSessionEvents(runtime).send(project_id, body)
            return {}

    return app
