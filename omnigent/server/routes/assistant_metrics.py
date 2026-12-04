"""Otto's metrics routes: the page's open beacon, and the aggregate report for admins.

``POST /v1/assistant/opened`` is a person's call: it records that they opened Otto's page, at most
once a day. ``GET /v1/assistant/metrics`` returns aggregates across everyone with Otto, never a row
per person, and only to an admin; a section describing fewer than 5 people is withheld unless
asked for. Agents are refused both.
"""

from __future__ import annotations

import asyncio
import functools
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, Response

from omnigent.db.utils import now_epoch
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.assistant_metrics import MetricsWindow, assistant_metrics, metrics_report
from omnigent.server.auth import AuthProvider, effective_admin, local_single_user_enabled
from omnigent.server.routes._assistant_authority import assistant_feature_gate, person_owner
from omnigent.stores import ConversationStore, PermissionStore
from omnigent.telemetry.surface import resolve_client_surface


def create_assistant_metrics_router(
    *,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    auth_provider: AuthProvider | None,
) -> APIRouter:
    """Build Otto's metrics routes (mounted under ``/v1``).

    :param conversations: Resolves which sessions' spend is Otto's, by their label.
    :param permissions: Decides who is an admin; ``None``, or a local single-user server, makes
        the one user the admin.
    :param auth_provider: Auth provider; ``None`` when auth is off.
    """
    router = APIRouter(dependencies=[Depends(assistant_feature_gate)])

    @router.post("/assistant/opened", status_code=204)
    async def opened(request: Request) -> Response:
        _, owner = person_owner(request, auth_provider)
        metrics = assistant_metrics(request.app)
        if metrics is not None:
            day = datetime.fromtimestamp(now_epoch(), tz=UTC).date().isoformat()
            await asyncio.to_thread(
                metrics.opened, owner, resolve_client_surface(request.headers), day
            )
        return Response(status_code=204)

    @router.get("/assistant/metrics")
    async def read_metrics(
        request: Request,
        window: Annotated[
            MetricsWindow, Query(description="7d or 30d, in UTC days, as on the Summary page.")
        ] = "7d",
        show_small_cohort: Annotated[
            bool,
            Query(
                description=(
                    "Return a section's figures even when it describes fewer than 5 people, "
                    "so they describe individuals. Off unless asked for."
                )
            ),
        ] = False,
    ) -> dict[str, Any]:
        user_id, _ = person_owner(request, auth_provider)
        if not (permissions is None or local_single_user_enabled()) and not (
            user_id is not None
            and effective_admin(await asyncio.to_thread(permissions.is_admin, user_id))
        ):
            raise OmnigentError("Only an admin can read Otto's metrics", code=ErrorCode.FORBIDDEN)
        metrics = assistant_metrics(request.app)
        if metrics is None:
            return {"object": "assistant.metrics", "window": window, "measured": False}
        return await asyncio.to_thread(
            functools.partial(
                metrics_report,
                metrics,
                conversations,
                window,
                now_epoch(),
                show_small_cohort=show_small_cohort,
            )
        )

    return router
