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
from typing import Annotated, Any, NoReturn

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.exc import StatementError

from omnigent.db.account_authority import current_account_user
from omnigent.db.envelope import EnvelopeCipherUnavailableError
from omnigent.entities import Project
from omnigent.entities.project import is_project_owner
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryCaller, has_creator_controls
from omnigent.factory.beta.memory import (
    MemoryEdit,
    MemoryList,
    MemoryNotFoundError,
    MemorySearch,
    MemorySizeError,
    MemoryWrite,
    ProjectMemory,
    in_prefix,
    validate_path,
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
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.team import FactoryTeam, require_factory_team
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

    def has_creator_controls(self, team: FactoryTeam | None) -> bool:
        """Whether the caller has the creator's controls; *team* is the project's verified team.
        The gate refuses every agent request, so a beta caller is never a capped session."""
        return has_creator_controls(self.is_owner, self.level, team)


async def require_creator_controls(
    runtime: FactoryRuntime, caller: BetaCaller | FactoryCaller
) -> FactoryTeam | None:
    """Read the project's team and refuse a caller without the creator's controls on it, as
    the gate would.

    :returns: The team, for the route to reuse.
    :raises OmnigentError: ``NOT_FOUND`` for a personal project's other members, who never
        see its connections change; ``FORBIDDEN`` below Manager on a team's project.
    """
    team = await asyncio.to_thread(require_factory_team, runtime, caller.project)
    if not caller.has_creator_controls(team):
        raise _not_found() if team is None else _needs_more_access()
    return team


async def require_creator(
    runtime: FactoryRuntime, caller: BetaCaller | FactoryCaller
) -> FactoryTeam | None:
    """Refuse a non-owner without the creator's controls, before the route reads or writes:
    below Manager not found, as an owner-only route answers, and only a Manager reads the team.

    :returns: The team a Manager's check read, for the route to reuse; None for the owner,
        whose check reads no team, so None there doesn't mean a personal project.
    """
    if caller.is_owner:
        return None
    if caller.level < LEVEL_MANAGE:
        raise _not_found()
    return await require_creator_controls(runtime, caller)


async def owner_scope(
    request: Request, caller: BetaCaller, needed: bool
) -> AbstractContextManager[object]:
    """The owner's account scope, when *needed*, for a caller who reads or changes the owner's
    watchers without being the owner."""
    if needed and not caller.is_owner and current_account_user() is not None:
        return await asyncio.to_thread(
            request.app.state.factory_owner_scope, caller.project.user_id
        )
    return nullcontext()


async def creator_write(
    request: Request,
    caller: BetaCaller,
    action: Callable[..., Awaitable[dict[str, Any]]],
    *args: Any,
) -> dict[str, Any]:
    """Run *action*, a change only the creator's controls allow, with the team read once.
    A Manager's change acts on watchers that run as the owner, so all of it runs in the
    owner's account scope."""
    team = await require_creator_controls(request.app.state.factory, caller)
    with await owner_scope(request, caller, True):
        return await action(request, caller, team, *args)


def _not_found() -> OmnigentError:
    return OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)


def _needs_more_access() -> OmnigentError:
    return OmnigentError("You need more access to the project for this", code=ErrorCode.FORBIDDEN)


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
                    raise _needs_more_access()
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


#: What a beta store call raises for :func:`raise_store_failure` to answer.
STORE_FAILURES = (BetaStoreError, EnvelopeCipherUnavailableError, StatementError)


def raise_store_failure(exc: Exception) -> NoReturn:
    """Answer a beta store failure as a beta route does.

    While the cipher is unavailable, the application builds its existing storage-outage
    response. A cap is a conflict that names its limit, and any other
    :class:`BetaStoreError` is refused without naming what's stored.
    """
    if cipher_unavailable(exc):
        # Let the application build its existing storage-outage response.
        underlying = exc.orig if isinstance(exc, StatementError) else exc
        if isinstance(underlying, BetaUnreadableCounterError):
            underlying = underlying.__cause__
        assert isinstance(underlying, EnvelopeCipherUnavailableError)
        raise underlying from None
    if not isinstance(exc, BetaStoreError):
        raise exc
    if isinstance(exc, BetaCapError):
        raise OmnigentError(str(exc), code=ErrorCode.CONFLICT) from exc
    raise OmnigentError(
        "The beta request could not be completed", code=ErrorCode.INVALID_INPUT
    ) from exc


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
            except BetaRateLimitError as exc:
                retry_after = str(exc.retry_after_seconds)
                return _refusal(
                    429,
                    "rate_limited",
                    f"Try again in {retry_after}s",
                    **{"Retry-After": retry_after},
                )
            except STORE_FAILURES as exc:
                raise_store_failure(exc)

        return handle


def memory_routes(router: APIRouter, gate: BetaGate) -> None:
    """Readers browse memory; shared writes need Edit and role writes need creator controls."""
    base = "/v1/projects/{project_id}/memory"
    reader = Annotated[BetaCaller, Depends(gate.project())]
    editor = Annotated[BetaCaller, Depends(gate.project(min_level=LEVEL_EDIT))]

    async def require_memory_write(request: Request, caller: BetaCaller, path: str) -> None:
        if in_prefix(validate_path(path), "/identities"):
            try:
                await require_creator(request.app.state.factory, caller)
            except OmnigentError as exc:
                # Project readers need an access refusal, not a hidden-project response.
                if exc.code == ErrorCode.NOT_FOUND:
                    raise _needs_more_access() from exc
                raise

    @router.put(f"{base}/entry")
    async def memory_write(
        request: Request,
        body: MemoryWrite,
        caller: editor,
    ) -> dict[str, str]:
        await require_memory_write(request, caller, body.path)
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
        await require_memory_write(request, caller, body.path)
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
        await require_memory_write(request, caller, path)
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


#: Functions that add a beta feature's routes to the beta router, given its gate.
ROUTES: list[Callable[[APIRouter, BetaGate], None]] = [memory_routes, telemetry_routes]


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
