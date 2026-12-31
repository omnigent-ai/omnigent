"""The authenticated session-plane API, served only on a separate listener."""

import asyncio
import logging
import secrets
from typing import Any, Protocol

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response

from omnigent.db.account_authority import account_authority_scope
from omnigent.db.db_models import workspace_scope
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.planes.api import (
    DELEGATED_ROLE_SESSION_PATH,
    GUARDED_COMMENT_OPERATION,
    GUARDED_UPDATE_OPERATION,
    PLANE_API_HEADER,
    PLANE_API_VERSION,
    PLANE_TOKEN_HEADER,
    PRIORITY_CREATE_OPERATION,
    PRIORITY_UPDATE_OPERATION,
    ROLE_DELEGATION_HEADER,
    ROLE_SESSION_PATH,
    SESSION_PROMPT_ANSWER_PATH,
    TICKET_WRITE_HEADER,
    TICKET_WRITE_PATH,
    PlaneError,
    RoleSessionRequest,
    SessionEventsRequest,
    SessionPromptAnswerReply,
    SessionPromptAnswerRequest,
    TicketActivityRequest,
    TicketCommentRequest,
    TicketCreateRequest,
    TicketIntakeRequest,
    TicketUpdateRequest,
    TicketWriteError,
    TurnDeliveryReply,
    TurnDeliveryRequest,
    WithdrawForwardsReply,
    WithdrawForwardsRequest,
)
from omnigent.server.feature_flags import deployment_gate_enabled, factory_may_be_enabled
from omnigent.server.startup_inputs import deliver_turn_result, factory_input_saved, session_inputs
from omnigent.stores.factory_delivery import FactoryDeliveryCollision, FactoryDeliveryDeferred
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, is_session_closed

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


def _error(
    status: int,
    code: str,
    message: str,
    *,
    delivery_refused: bool = False,
    retry_after: int | None = None,
) -> JSONResponse:
    return JSONResponse(
        PlaneError(
            code=code, message=message, delivery_refused=delivery_refused, retry_after=retry_after
        ).model_dump(exclude_none=True),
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
            if request.url.path.rstrip("/") in (ROLE_SESSION_PATH, DELEGATED_ROLE_SESSION_PATH):
                return _error(503, "retry", "Role session creation is unavailable")
            if disabled_is_gone:
                return _error(404, "gone", "Factory delivery is disabled", delivery_refused=True)
            return _error(503, "retry", f"{operation} is unavailable")
        response = await call_next(request)
        response.headers[PLANE_API_HEADER] = PLANE_API_VERSION
        if request.url.path.rstrip("/") == DELEGATED_ROLE_SESSION_PATH:
            response.headers[ROLE_DELEGATION_HEADER] = "1"
        return response

    @app.exception_handler(Exception)
    async def unavailable(_request: Request, _exc: Exception) -> JSONResponse:
        if _request.url.path.rstrip("/") in (ROLE_SESSION_PATH, DELEGATED_ROLE_SESSION_PATH):
            _logger.error("Session-plane request failed")
            return _error(503, "retry", "Plane request is unavailable")
        _logger.error("%s failed", operation)
        return _error(503, "retry", f"{operation} is unavailable")

    @app.exception_handler(RequestValidationError)
    async def invalid(_request: Request, _exc: RequestValidationError) -> JSONResponse:
        if _request.url.path.rstrip("/") in (ROLE_SESSION_PATH, DELEGATED_ROLE_SESSION_PATH):
            return _error(422, "invalid", "Invalid plane request")
        return _error(422, "invalid", f"Invalid {operation.lower()} request")

    @app.exception_handler(HTTPException)
    async def missing(_request: Request, exc: HTTPException) -> JSONResponse:
        return _error(exc.status_code, "not_found", "Plane route not found")

    return app


def create_session_plane_app(session_app: Any, *, auth: PlaneAuth) -> FastAPI:
    """Build the private app explicitly; do not mount it on the public app."""
    app = _create_internal_app(session_app, auth=auth, disabled_is_gone=True)

    @app.post(SESSION_PROMPT_ANSWER_PATH)
    async def answer_prompt(body: SessionPromptAnswerRequest) -> Any:
        from omnigent.planes.inprocess import InProcessTurnDelivery

        with workspace_scope(body.workspace_id):
            try:
                return await InProcessTurnDelivery(
                    session_app, session_inputs(session_app)
                ).answer_prompt(body)
            except WrongReplicaError:
                return SessionPromptAnswerReply(outcome="unsupported")
            except OmnigentError as exc:
                if exc.code in (ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND):
                    return _error(403, "forbidden", exc.message)
                if exc.code == ErrorCode.INVALID_INPUT:
                    return _error(422, "invalid", exc.message, delivery_refused=True)
                return _error(
                    503, "unavailable", "Prompt answer is unavailable", delivery_refused=True
                )
            except Exception:
                _logger.exception("Prompt answer failed before delivery")
                return _error(
                    503, "unavailable", "Prompt answer is unavailable", delivery_refused=True
                )

    @app.post("/internal/v1/sessions/{session_id}/turns")
    async def turn(session_id: str, body: TurnDeliveryRequest) -> Any:
        with workspace_scope(body.workspace_id):
            if not factory_may_be_enabled(session_app.state.feature_flags):
                return _error(404, "gone", "Factory delivery is disabled", delivery_refused=True)
            if body.user_id is not None and len(body.user_id) > 128:
                return _error(422, "invalid", "Delivery author is too long", delivery_refused=True)
            if body.level_cap is not None:
                # This API saves no cap with the turn, so it must not run a capped turn uncapped.
                return _error(
                    422, "invalid", "This API can't keep a turn's level cap", delivery_refused=True
                )
            inputs = session_inputs(session_app)
            if inputs is None:
                return _error(503, "retry", "Turn delivery is unavailable")
            try:
                label_keys = tuple(sorted({CLOSED_LABEL_KEY, *(body.label_keys or ())}))
                conv = await asyncio.to_thread(
                    inputs.conversations.get_conversation, session_id, label_keys=label_keys
                )
                if conv is None or conv.project_id != body.project_id:
                    return _error(
                        404, "gone", "Session cannot accept this turn", delivery_refused=True
                    )
                if conv.archived or is_session_closed(
                    conv.labels, conv.title, conversation_id=conv.id
                ):
                    if await asyncio.to_thread(
                        factory_input_saved, inputs.conversations, session_id, body.stable_id
                    ):
                        return TurnDeliveryReply(result="saved")
                    return _error(
                        404, "gone", "Session cannot accept this turn", delivery_refused=True
                    )
                if conv.agent_id is None:
                    return _error(
                        404, "gone", "Session cannot accept this turn", delivery_refused=True
                    )
                factory = getattr(session_app.state, "factory", None)
                # The runtime resolves this project's owner, including shared-session policy.
                if factory is None or not await asyncio.to_thread(
                    factory.session_active, conv, None
                ):
                    return _error(
                        404, "gone", "Factory delivery is disabled", delivery_refused=True
                    )
                result = await deliver_turn_result(
                    session_app,
                    inputs,
                    conv,
                    body.text,
                    user_id=body.user_id,
                    stable_id=body.stable_id,
                    automatic=body.automatic,
                    label_keys=label_keys,
                    delivery_claim=body.delivery_claim,
                    factory_delivery=True,
                    factory_connection_delivery=body.connection_delivery,
                )
            except FactoryDeliveryDeferred as exc:
                return _error(
                    429,
                    "capacity",
                    "Receipt capacity unavailable; retry on the next pass",
                    retry_after=exc.retry_after,
                )
            except FactoryDeliveryCollision:
                return _error(409, "conflict", "Delivery id belongs to another message")
            except OmnigentError as exc:
                if exc.code == ErrorCode.CONFLICT:
                    return _error(409, "conflict", "Input already exists")
                raise
            if result is None:
                return _error(503, "retry", "No live delivery target")
            if result is False:
                return _error(
                    404, "gone", "Session cannot accept this turn", delivery_refused=True
                )
            return TurnDeliveryReply(result=result)

    @app.post("/internal/v1/turns/withdraw-forwards")
    async def withdraw_forwards(body: WithdrawForwardsRequest) -> Any:
        from omnigent.planes.inprocess import withdraw_link_forwards

        with workspace_scope(body.workspace_id):
            if not factory_may_be_enabled(session_app.state.feature_flags):
                return _error(404, "gone", "Factory delivery is disabled")
            inputs = session_inputs(session_app)
            if inputs is None:
                return _error(503, "retry", "Turn delivery is unavailable")
            dropped = await withdraw_link_forwards(
                inputs, body.session_id, body.project_id, body.binding_id
            )
            if dropped is None:
                return _error(404, "gone", "Session is not in this project")
            return WithdrawForwardsReply(dropped=dropped)

    @app.options(DELEGATED_ROLE_SESSION_PATH)
    async def delegated_role_support() -> dict[str, bool]:
        return {"starter_authority": True}

    @app.post(ROLE_SESSION_PATH)
    @app.post(DELEGATED_ROLE_SESSION_PATH)
    async def role_session(request: Request, body: RoleSessionRequest) -> Any:
        with (
            workspace_scope(body.workspace_id),
            account_authority_scope(
                body.authority.user_id if body.authority else None,
                body.authority.generation if body.authority else None,
            ),
        ):
            if not factory_may_be_enabled(session_app.state.feature_flags):
                return _error(503, "retry", "Role session creation is unavailable")
            try:
                return await session_app.state.role_session_create.create(body)
            except WrongReplicaError as exc:
                from omnigent.server.app import _wrong_replica_error_body

                return JSONResponse(_wrong_replica_error_body(request, exc), status_code=400)
            except OmnigentError as exc:
                status, code = {
                    ErrorCode.UNAUTHORIZED: (401, "account_revoked"),
                    ErrorCode.NOT_FOUND: (404, "gone"),
                    ErrorCode.CONFLICT: (409, "conflict"),
                    ErrorCode.INVALID_INPUT: (422, "invalid"),
                    ErrorCode.FORBIDDEN: (422, "invalid"),
                    ErrorCode.RUNNER_UNAVAILABLE: (503, "retry"),
                }.get(exc.code, (503, "retry"))
                return _error(status, code, exc.message)
            except ValueError:
                return _error(503, "retry", "Role session creation is unavailable")

    @app.post("/internal/v1/projects/{project_id}/ticket-activity")
    async def ticket_activity(project_id: str, body: TicketActivityRequest) -> Any:
        # The project plane posts here, because board sockets are served by this plane.
        with workspace_scope(body.workspace_id):
            runtime = session_app.state.factory
            # Unknown or closed projects, and a missing runtime, answer 409. A 404 from the
            # middleware means the deployment has Factory off.
            if runtime is None or not await asyncio.to_thread(
                runtime.session_events_open, project_id
            ):
                return _error(409, "not_found", "Ticket activity project is unavailable")
            await asyncio.to_thread(
                runtime.ticket_activity_received,
                body.workspace_id,
                project_id,
                body.ticket_ids,
            )
            return {}

    return app


def create_ticket_write_plane_app(project_app: Any, *, auth: PlaneAuth) -> FastAPI:
    """Serve only ticket writes on the authenticated private project listener."""
    from omnigent.factory.runtime import collect_ticket_writes
    from omnigent.factory.ticket_routes import handle_ticket_writes
    from omnigent.planes.inprocess import InProcessTicketWrites
    from omnigent.planes.ticket_writes import WriteRequest, invoke_ticket_writer
    from omnigent.server.sharing_settings import PublicSharingPolicyMiddleware

    app = _create_internal_app(project_app, auth=auth, operation="Ticket writes")
    public_policy = getattr(project_app.state, "public_sharing_max_level", None)
    if public_policy is not None:
        app.add_middleware(PublicSharingPolicyMiddleware, max_level=public_policy)

    @app.middleware("http")
    async def ticket_writes_gate(request: Request, call_next: Any) -> Any:
        runtime = project_app.state.factory
        if runtime is None or not deployment_gate_enabled(
            runtime.ticket_writes_enabled, "ticket_writes"
        ):
            return Response(status_code=404)
        return await call_next(request)

    async def write(body: WriteRequest) -> JSONResponse:
        with workspace_scope(body.workspace_id), collect_ticket_writes() as changes:

            async def publish() -> None:
                with workspace_scope(body.workspace_id):
                    try:
                        await handle_ticket_writes(
                            None, getattr(project_app.state, "factory_push", None), changes
                        )
                    except Exception:
                        _logger.exception("Could not push a project-plane ticket write")

            runtime = project_app.state.factory
            if runtime is None:
                result = TicketWriteError(
                    code="storage_unavailable", message="Ticket writes are unavailable"
                )
            else:
                try:
                    result = await invoke_ticket_writer(
                        InProcessTicketWrites(runtime, app=project_app), body
                    )
                except Exception:
                    _logger.exception("Ticket write completion failed")
                    result = TicketWriteError(
                        code="outcome_unknown", message="The ticket write outcome is unknown"
                    )
                finally:
                    await publish()
            return JSONResponse(
                result.model_dump(mode="json"),
                status_code=result.status_code if isinstance(result, TicketWriteError) else 200,
                headers={TICKET_WRITE_HEADER: "1"},
            )

    @app.post(TICKET_WRITE_PATH + "/create")
    @app.post(f"{TICKET_WRITE_PATH}/{PRIORITY_CREATE_OPERATION}")
    async def create_ticket(body: TicketCreateRequest) -> JSONResponse:
        return await write(body)

    @app.post(f"{TICKET_WRITE_PATH}/{GUARDED_UPDATE_OPERATION}")
    @app.post(TICKET_WRITE_PATH + "/update")
    @app.post(f"{TICKET_WRITE_PATH}/{PRIORITY_UPDATE_OPERATION}")
    async def update_ticket(body: TicketUpdateRequest) -> JSONResponse:
        return await write(body)

    @app.post(f"{TICKET_WRITE_PATH}/{GUARDED_COMMENT_OPERATION}")
    @app.post(TICKET_WRITE_PATH + "/comment")
    async def comment_on_ticket(body: TicketCommentRequest) -> JSONResponse:
        return await write(body)

    @app.post(TICKET_WRITE_PATH + "/intake")
    async def intake_ticket(body: TicketIntakeRequest) -> JSONResponse:
        return await write(body)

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
