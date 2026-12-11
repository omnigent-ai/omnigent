"""The server-wide daily active people, for admins: counts only, never who."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from omnigent.db.utils import now_epoch
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.admin_list import AdminList
from omnigent.server.agent_session_scope import is_agent_connection
from omnigent.server.auth import AuthProvider, effective_admin
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.usage_events import ACTIVITY_EVENTS, RETENTION_DAYS, usage_event_store
from omnigent.stores.permission_store import PermissionStore

_DAY_SECONDS = 86_400


class ActivePeopleDay(BaseModel):
    """One UTC day's counts."""

    day_utc: str = Field(description="The UTC day, e.g. 2026-12-11.")
    weekend: bool = Field(description="Saturday or Sunday, UTC.")
    today: bool = Field(description="Today, still in progress: its counts are so far.")
    opened_app: int = Field(
        description="Distinct signed-in people who used the web, desktop or mobile app."
    )
    active: int = Field(
        description=(
            "Distinct people who did something by hand: sent a message, typed in a "
            "terminal, answered a prompt, or filed, edited or commented on a ticket."
        )
    )
    slack_senders: int = Field(
        description="Distinct Slack users whose messages reached a project session."
    )


class ActivePeople(BaseModel):
    """People active across the whole server per UTC day, oldest first."""

    object: Literal["app.active_people"]
    today_utc: str
    since_day_utc: str
    measured_since: int | None = Field(
        description="When this server first counted someone opening the app (Unix seconds); "
        "earlier days read 0 because nothing was counted then."
    )
    days: list[ActivePeopleDay]


def active_people_days(
    opened: dict[int, int], active: dict[int, int], slack: dict[int, int], *, since: int, now: int
) -> list[dict[str, object]]:
    """Every UTC day from *since* through today, with each count (0 when absent)."""
    today = now - now % _DAY_SECONDS
    rows: list[dict[str, object]] = []
    for start in range(since, today + 1, _DAY_SECONDS):
        day = datetime.fromtimestamp(start, tz=UTC)
        rows.append(
            {
                "day_utc": day.date().isoformat(),
                "weekend": day.weekday() >= 5,
                "today": start == today,
                "opened_app": opened.get(start, 0),
                "active": active.get(start, 0),
                "slack_senders": slack.get(start, 0),
            }
        )
    return rows


def create_app_activity_router(
    *,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
    admin_list: AdminList,
) -> APIRouter:
    router = APIRouter()

    def require_admin(request: Request) -> None:
        """The admin user list's check: the account's admin flag or the admin list."""
        if is_agent_connection(request):
            raise OmnigentError(
                "Agents can't read the server's active people", code=ErrorCode.FORBIDDEN
            )
        caller = require_user(request, auth_provider)
        listed = caller is not None and (
            (permission_store is not None and permission_store.is_admin(caller))
            or admin_list.is_admin(caller)
        )
        if not effective_admin(listed):
            raise OmnigentError("Only server admins can read this", code=ErrorCode.FORBIDDEN)

    @router.get("/admin/active-people", response_model=ActivePeople)
    async def active_people(
        request: Request,
        days: int = Query(
            default=30,
            ge=1,
            le=RETENTION_DAYS,
            description="UTC days to cover, ending today (which is still in progress).",
        ),
    ) -> dict[str, object]:
        """How many people used the app each UTC day, server-wide. Server admins only.

        Counts only: it never says who. Days before this server started counting read 0.
        """
        await asyncio.to_thread(require_admin, request)
        now = now_epoch()
        since = now - now % _DAY_SECONDS - (days - 1) * _DAY_SECONDS
        store = usage_event_store(request.app)
        if store is None:
            opened: dict[int, int] = {}
            active: dict[int, int] = {}
            slack: dict[int, int] = {}
            measured_since = None
        else:

            def read() -> tuple[dict[int, int], dict[int, int], dict[int, int], int | None]:
                return (
                    store.daily_people(("person.seen",), since_epoch=since),
                    store.daily_people(ACTIVITY_EVENTS, since_epoch=since),
                    store.daily_people(("slack.message",), since_epoch=since, by_subject=True),
                    store.first_event_at("person.seen"),
                )

            opened, active, slack, measured_since = await asyncio.to_thread(read)
        return {
            "object": "app.active_people",
            "today_utc": datetime.fromtimestamp(now, tz=UTC).date().isoformat(),
            "since_day_utc": datetime.fromtimestamp(since, tz=UTC).date().isoformat(),
            "measured_since": measured_since,
            "days": active_people_days(opened, active, slack, since=since, now=now),
        }

    return router
