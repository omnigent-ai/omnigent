"""The beta features' HTTP routes, mounted on every server.

A feature adds a function to :data:`ROUTES` that adds its routes to the beta
router. Each route takes its caller from :meth:`BetaGate.project` as a dependency,
which answers 404, as if Factory weren't there, until Factory is on for the caller
and the project and the caller can open the project. The router maps the store's
refusals and never retries one: a cap gives 409 naming the limit, a rate limit
gives 429 with ``Retry-After``, and a cipher that can't be reached right now gives
503. The routes are kept out of the public API reference while Factory is in beta.
"""

# No ``from __future__ import annotations``: FastAPI reads the dependency annotations.
import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import StatementError

from omnigent.db.account_authority import current_account_user
from omnigent.db.envelope import EnvelopeCipherUnavailableError
from omnigent.entities import Project
from omnigent.entities.project import is_project_owner
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.fleet_questions import FleetQuestions, discover_candidates
from omnigent.factory.beta.memory import (
    MemoryEdit,
    MemoryList,
    MemoryNotFoundError,
    MemorySearch,
    MemorySizeError,
    MemoryWrite,
    ProjectMemory,
)
from omnigent.factory.beta.store import (
    BetaCapError,
    BetaNotCalculatedError,
    BetaRateLimitError,
    BetaRefreshBusyError,
    BetaRevisionConflictError,
    BetaStoreError,
    BetaUnreadableCounterError,
    cipher_unavailable,
)
from omnigent.factory.beta.usage import TelemetryOptions, telemetry
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ, AuthProvider
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes.scheduled_task_permissions import request_from_agent


@dataclass(frozen=True)
class BetaCaller:
    """Who is calling a beta route, on which project, at what level.

    :param user_id: The caller, or ``None`` on a single-user server.
    :param project: The project, a Factory project.
    :param level: The caller's ``LEVEL_*`` on it; its owner has ``LEVEL_MANAGE``.
    """

    user_id: str | None
    project: Project
    level: int

    @property
    def is_owner(self) -> bool:
        """Whether the caller owns the project, by ``projects.user_id``."""
        return is_project_owner(self.project, self.user_id)


async def owner_scope(
    request: Request, caller: BetaCaller, needed: bool
) -> AbstractContextManager[object]:
    """The owner's account scope for a reader who reads the owner's watchers, when *needed*."""
    if needed and not caller.is_owner and current_account_user() is not None:
        return await asyncio.to_thread(
            request.app.state.factory_owner_scope, caller.project.user_id
        )
    return nullcontext()


def _not_found() -> OmnigentError:
    return OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)


@dataclass(frozen=True)
class BetaGate:
    """The gate every beta route passes."""

    auth_provider: AuthProvider | None

    def project(
        self, *, min_level: int = LEVEL_READ, owner_only: bool = False
    ) -> Callable[[Request, str], Awaitable[BetaCaller]]:
        """A dependency that lets a person through to the path's ``project_id``.

        It checks, each only after the last passed: the global ``factory`` gate
        and beta storage's readiness, with no query of its own; that a person,
        not a runner for an agent, sent the request; the project, by primary key; its
        opt-in; and the caller's access.

        :param min_level: The least level the route needs: ``LEVEL_READ``,
            ``LEVEL_EDIT`` or ``LEVEL_MANAGE``.
        :param owner_only: Only the project's owner may call.
        :raises OmnigentError: ``NOT_FOUND`` while Factory is off for the project owner or the
            project, or without access (or, with *owner_only*, for anyone else);
            ``FORBIDDEN`` for an agent, or a caller below *min_level*.
        """

        async def caller(request: Request, project_id: str) -> BetaCaller:
            user_id = require_user(request, self.auth_provider)
            factory = getattr(request.app.state, "factory", None)
            if factory is None or not factory.may_be_enabled() or not factory.beta_ready():
                raise _not_found()
            if request_from_agent(request):
                raise OmnigentError(
                    "Only a person can do this, not an agent", code=ErrorCode.FORBIDDEN
                )

            def resolve() -> BetaCaller:
                project = factory.project(project_id)
                if project is None or not factory.project_active(project):
                    raise _not_found()
                if is_project_owner(project, user_id):
                    level: int | None = LEVEL_MANAGE
                elif owner_only:
                    level = None
                else:
                    level = factory.access_provider.level(project, user_id)
                if level is None or level < LEVEL_READ:
                    raise _not_found()
                if level < min_level:
                    raise OmnigentError(
                        "You need more access to the project for this",
                        code=ErrorCode.FORBIDDEN,
                    )
                return BetaCaller(user_id, project, level)

            return await asyncio.to_thread(resolve)

        return caller


def _refusal(
    status: int,
    code: str,
    message: str,
    *,
    fields: dict[str, Any] | None = None,
    **headers: str,
) -> JSONResponse:
    body = {"error": {"code": code, "message": message, **(fields or {})}}
    return JSONResponse(status_code=status, content=body, headers=headers or None)


class BetaRoute(APIRoute):
    """A beta route: each store refusal maps to one status, and none is retried."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except BetaNotCalculatedError as exc:
                return _refusal(
                    409, ErrorCode.CONFLICT, str(exc), fields={"building": exc.building}
                )
            except BetaRefreshBusyError as exc:
                return _refusal(409, "refresh_busy", str(exc))
            except BetaRevisionConflictError as exc:
                return _refusal(409, ErrorCode.CONFLICT, str(exc))
            except BetaCapError as exc:
                what = (
                    "documents of all kinds" if exc.limit == "total" else f"{exc.limit} documents"
                )
                message = f"at most {exc.cap:,} {what} in one project or scope"
                return _refusal(409, ErrorCode.CONFLICT, message)
            except BetaRateLimitError as exc:
                retry_after = str(exc.retry_after_seconds)
                return _refusal(
                    429,
                    "rate_limited",
                    f"Try again in {retry_after}s",
                    **{"Retry-After": retry_after},
                )
            except (BetaStoreError, EnvelopeCipherUnavailableError, StatementError) as exc:
                if cipher_unavailable(exc):
                    # Let the application build its existing storage-outage response.
                    underlying = exc.orig if isinstance(exc, StatementError) else exc
                    if isinstance(underlying, BetaUnreadableCounterError):
                        underlying = underlying.__cause__
                    assert isinstance(underlying, EnvelopeCipherUnavailableError)
                    raise underlying from None
                if not isinstance(exc, BetaStoreError):
                    raise
                raise OmnigentError(
                    "The beta request could not be completed", code=ErrorCode.INVALID_INPUT
                ) from exc

        return handle


def memory_routes(router: APIRouter, gate: BetaGate) -> None:
    """Project memory: readers browse it, and editors write and delete entries."""
    base = "/v1/projects/{project_id}/memory"
    reader = Annotated[BetaCaller, Depends(gate.project())]
    editor = Annotated[BetaCaller, Depends(gate.project(min_level=LEVEL_EDIT))]

    @router.put(f"{base}/entry")
    async def memory_write(
        request: Request,
        body: MemoryWrite,
        caller: editor,
    ) -> dict[str, str]:
        memory = ProjectMemory(request.app.state.factory.beta, caller.project.id)
        try:
            return await asyncio.to_thread(memory.write, body.path, body.text)
        except MemorySizeError as exc:
            # The router's message for a cap is about document counts, so report the size limit.
            raise OmnigentError(str(exc), code=ErrorCode.CONFLICT) from exc

    @router.patch(f"{base}/entry")
    async def memory_edit(
        request: Request,
        body: MemoryEdit,
        caller: editor,
    ) -> dict[str, str | int]:
        memory = ProjectMemory(request.app.state.factory.beta, caller.project.id)
        try:
            return await asyncio.to_thread(memory.edit, body.path, body.edits, body.append_text)
        except MemoryNotFoundError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.NOT_FOUND) from exc
        except MemorySizeError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.CONFLICT) from exc

    @router.get(f"{base}/entry")
    async def memory_read(request: Request, path: str, caller: reader) -> dict[str, str]:
        memory = ProjectMemory(request.app.state.factory.beta, caller.project.id)
        entry = await asyncio.to_thread(memory.read, path)
        if entry is None:
            raise OmnigentError("Memory entry not found", code=ErrorCode.NOT_FOUND)
        return entry

    @router.delete(f"{base}/entry")
    async def memory_delete(
        request: Request,
        path: str,
        caller: editor,
    ) -> dict[str, bool]:
        memory = ProjectMemory(request.app.state.factory.beta, caller.project.id)
        return {"deleted": await asyncio.to_thread(memory.delete, path)}

    @router.get(f"{base}/entries")
    async def memory_list(
        request: Request,
        options: Annotated[MemoryList, Depends()],
        caller: reader,
    ) -> dict[str, Any]:
        memory = ProjectMemory(request.app.state.factory.beta, caller.project.id)
        return await asyncio.to_thread(memory.list_entries, options)

    @router.post(f"{base}/search")
    async def memory_search(
        request: Request,
        body: MemorySearch,
        caller: reader,
    ) -> dict[str, Any]:
        memory = ProjectMemory(request.app.state.factory.beta, caller.project.id)
        return await asyncio.to_thread(memory.search, body)


def telemetry_routes(router: APIRouter, gate: BetaGate) -> None:
    """Let project readers inspect approximate usage totals."""
    reader = Annotated[BetaCaller, Depends(gate.project())]

    @router.get("/v1/projects/{project_id}/telemetry")
    async def project_telemetry(
        request: Request,
        caller: reader,
        options: Annotated[TelemetryOptions, Depends()],
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            telemetry, request.app.state.factory.beta, caller.project.id, options.days
        )


class FleetAskBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    session_id: str
    topic: str = Field(min_length=1, max_length=200)
    question: str = Field(min_length=1, max_length=1500)
    deadline_minutes: int = Field(default=30, ge=1, le=240)


class FleetActionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    session_id: str
    text: str = Field(default="", max_length=3000)


class FleetWithdrawBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    session_id: str | None = None


async def _fleet_session(request: Request, caller: BetaCaller, session_id: str) -> None:
    from omnigent.server.routes._auth_helpers import require_access

    factory = request.app.state.factory
    session = await asyncio.to_thread(factory.project_session, caller.project, session_id)
    if session is None:
        raise _not_found()
    await require_access(
        caller.user_id,
        session_id,
        LEVEL_EDIT,
        request.app.state.permission_store,
        factory.conversation_store,
    )


def fleet_question_routes(router: APIRouter, gate: BetaGate) -> None:
    """Project peer questions, gated by the caller's project access."""
    base = "/v1/projects/{project_id}/fleet-questions"
    reader = Annotated[BetaCaller, Depends(gate.project())]
    editor = Annotated[BetaCaller, Depends(gate.project(min_level=LEVEL_EDIT))]

    @router.get(base)
    async def list_questions(
        request: Request,
        caller: reader,
        state: str | None = None,
        asker_session_id: str | None = None,
        candidate_session_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        service = FleetQuestions(request.app.state.factory.beta, caller.project.id)
        return await asyncio.to_thread(
            service.list_questions,
            state=state,
            asker_session_id=asker_session_id,
            candidate_session_id=candidate_session_id,
            limit=limit,
        )

    @router.post(base)
    async def ask_question(request: Request, body: FleetAskBody, caller: editor) -> dict[str, Any]:
        await _fleet_session(request, caller, body.session_id)
        runtime = request.app.state.factory
        candidates = await asyncio.to_thread(discover_candidates, runtime, caller.project)
        identity = await asyncio.to_thread(
            runtime.session_identity, body.session_id, caller.project.id
        )
        service = FleetQuestions(runtime.beta, caller.project.id)
        return await asyncio.to_thread(
            service.ask,
            body.topic,
            body.question,
            asker_session_id=body.session_id,
            asker_user_id=caller.user_id,
            asker_identity_id=identity,
            deadline_minutes=body.deadline_minutes,
            candidates=candidates,
        )

    @router.get(f"{base}/{{question_id}}")
    async def get_question(request: Request, question_id: str, caller: reader) -> dict[str, Any]:
        service = FleetQuestions(request.app.state.factory.beta, caller.project.id)
        question = await asyncio.to_thread(service.get, question_id)
        if question is None:
            raise _not_found()
        return question

    @router.post(f"{base}/{{question_id}}/answer")
    async def answer_question(
        request: Request, question_id: str, body: FleetActionBody, caller: editor
    ) -> dict[str, Any]:
        await _fleet_session(request, caller, body.session_id)
        runtime = request.app.state.factory
        identity = await asyncio.to_thread(
            runtime.session_identity, body.session_id, caller.project.id
        )
        service = FleetQuestions(runtime.beta, caller.project.id)
        return await asyncio.to_thread(
            service.answer,
            question_id,
            body.text,
            responder_session_id=body.session_id,
            responder_user_id=caller.user_id,
            responder_identity_id=identity,
        )

    @router.post(f"{base}/{{question_id}}/pass")
    async def pass_question(
        request: Request, question_id: str, body: FleetActionBody, caller: editor
    ) -> dict[str, Any]:
        await _fleet_session(request, caller, body.session_id)
        service = FleetQuestions(request.app.state.factory.beta, caller.project.id)
        return await asyncio.to_thread(
            service.record_pass, question_id, session_id=body.session_id, reason=body.text
        )

    @router.post(f"{base}/{{question_id}}/withdraw")
    async def withdraw_question(
        request: Request,
        question_id: str,
        caller: editor,
        body: FleetWithdrawBody | None = None,
    ) -> dict[str, Any]:
        service = FleetQuestions(request.app.state.factory.beta, caller.project.id)
        question = await asyncio.to_thread(service.get, question_id)
        if question is None:
            raise _not_found()
        if caller.level < LEVEL_MANAGE:
            if (
                body is None
                or body.session_id is None
                or question.get("asker_user_id") != caller.user_id
            ):
                raise OmnigentError(
                    "Only the asker or a manager can withdraw", code=ErrorCode.FORBIDDEN
                )
            await _fleet_session(request, caller, body.session_id)
        return await asyncio.to_thread(
            service.withdraw,
            question_id,
            actor_session_id=body.session_id if body is not None else None,
            is_manager=caller.level >= LEVEL_MANAGE,
        )


#: Functions that add a beta feature's routes to the beta router, given its gate.
ROUTES: list[Callable[[APIRouter, BetaGate], None]] = [
    memory_routes,
    telemetry_routes,
    fleet_question_routes,
]


def mount(app: FastAPI, auth_provider: AuthProvider | None) -> None:
    """Mount every beta feature's routes on *app*. Runs no query."""
    from omnigent.factory.beta.connection_rule_reads import (
        add_routes as add_connection_rule_routes,
    )
    from omnigent.factory.beta.cost import add_routes as add_cost_routes
    from omnigent.factory.beta.kpi_values import add_routes as add_kpi_value_routes
    from omnigent.factory.beta.kpis import add_routes as add_kpi_routes
    from omnigent.factory.beta.mandates import add_routes as add_mandate_routes
    from omnigent.factory.beta.pr_metrics import add_routes as add_pr_metrics_routes
    from omnigent.factory.beta.slack_link import add_routes as add_slack_link_routes
    from omnigent.factory.beta.work_rules_tools import add_routes as add_work_rules_routes

    router = APIRouter(route_class=BetaRoute, include_in_schema=False)
    gate = BetaGate(auth_provider)
    add_work_rules_routes(router, gate)
    add_mandate_routes(router, gate)
    add_slack_link_routes(router, gate)
    add_connection_rule_routes(router, gate)
    add_cost_routes(router, gate)
    add_pr_metrics_routes(router, gate)
    add_kpi_routes(router, gate)
    add_kpi_value_routes(router, gate)
    for add_routes in ROUTES:
        add_routes(router, gate)
    app.include_router(router)
