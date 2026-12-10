"""Rotate through active boards and durably remind the router about stalled work."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager

from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, workspace_scope
from omnigent.db.envelope import EnvelopeCipherUnavailableError
from omnigent.factory.assignees import assigned_identity, project_roles
from omnigent.factory.background import background_scope
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.stages import project_stages
from omnigent.factory.ticket_store import EventActor, PendingNotification, Ticket

_logger = logging.getLogger(__name__)
SCAN_SECONDS = 60
SCAN_LEASE = "factory-board-stall-scan"
SYSTEM_ACTOR = uuid.uuid5(uuid.NAMESPACE_URL, "omnigent:board-stall-scanner").hex


def reminder_id(workspace: int, project: str, ticket: str, generation: str) -> str:
    return uuid.uuid5(
        uuid.NAMESPACE_URL, f"board-stall-v1:{workspace}:{project}:{ticket}:{generation}"
    ).hex


def system_event(event: PendingNotification) -> bool:
    """An agent identity writing without an acting session is a system writer."""
    return event.actor.agent_id is not None and event.actor.session_id is None


class BoardScan:
    def __init__(
        self,
        runtime: FactoryRuntime,
        owner_scope: Callable[[str | None], AbstractContextManager[object]],
        digest_writes: Callable[[], bool],
        *,
        enabled: Callable[[], bool] = lambda: True,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._runtime = runtime
        self._owner_scope = owner_scope
        self._digest_writes = digest_writes
        self._enabled = enabled
        self._clock = clock
        self._monotonic = monotonic
        self._holder = uuid.uuid4().hex
        self._next_at = 0.0
        self._project_after: tuple[int, str] | None = None
        self._cycles: dict[tuple[int, str], tuple[str | None, str]] = {}

    def _open(self) -> bool:
        return self._enabled() and self._runtime.background_enabled() and self._digest_writes()

    async def maybe_scan(self, *, leased: bool, renew: Callable[[], bool] | None = None) -> None:
        """Use the notification election, or take a separate lease for sharded ticks."""
        if not await asyncio.to_thread(self._open) or self._monotonic() < self._next_at:
            return
        self._next_at = self._monotonic() + SCAN_SECONDS
        deadline = self._monotonic() + 90
        try:
            if leased:
                if not self._runtime.beta_ready():
                    _logger.warning("Board stall scan deferred: lease storage unavailable")
                    return
                with workspace_scope(DEFAULT_WORKSPACE_ID):
                    saved = await asyncio.to_thread(
                        self._runtime.beta.acquire_lease, SCAN_LEASE, self._holder, 120
                    )
                if saved is None:
                    return
            elif renew is not None and not await asyncio.to_thread(renew):
                return
            if not await asyncio.to_thread(self._open):
                return
            keys = await asyncio.to_thread(
                self._runtime.tickets.scan_project_keys, self._project_after
            )
            for workspace, project_id in keys[:4]:
                if not await asyncio.to_thread(self._open) or self._monotonic() >= deadline:
                    return
                try:
                    with background_scope(workspace):
                        await self._project(workspace, project_id, deadline)
                except Exception:
                    _logger.warning(
                        "Board stall scan deferred project %s", project_id, exc_info=True
                    )
                self._project_after = (workspace, project_id)
            if len(keys) <= 4:
                self._project_after = None
        except (SQLAlchemyError, ValueError, EnvelopeCipherUnavailableError):
            _logger.warning("Board stall scan unavailable", exc_info=True)

    async def _project(self, workspace: int, project_id: str, deadline: float) -> None:
        project = await asyncio.to_thread(self._runtime.project, project_id)
        if project is None:
            self._cycles.pop((workspace, project_id), None)
            return
        scope = await asyncio.to_thread(self._owner_scope, project.user_id)
        with scope:
            if not await asyncio.to_thread(self._runtime.project_active, project):
                return
            raw = project.config.get("reliability")
            settings = raw if isinstance(raw, dict) else {}
            if settings.get("enabled") is False:
                return
            thresholds = settings.get("stage_minutes")
            thresholds = thresholds if isinstance(thresholds, dict) else {}
            stages = {
                stage.id: stage.name
                for stage in project_stages(factory_settings(project.config)).stages
                if not stage.is_complete and thresholds.get(stage.id) not in (0, False)
            }
            if not stages:
                return
            roles = await asyncio.to_thread(project_roles, self._runtime.identities, project)
            after, ceiling = self._cycles.get((workspace, project_id), (None, ""))
            attempts = deferred = 0
            resume_after = after
            for _ in range(5):
                if not await asyncio.to_thread(self._open) or self._monotonic() >= deadline:
                    break
                page = await asyncio.to_thread(
                    self._runtime.tickets.scan_ticket_page, project_id, list(stages), after=after
                )
                if not ceiling and page.items:
                    first = page.items[0]
                    ceiling = f"{first.created_at}:{first.id}"
                candidates = [
                    ticket for ticket in page.items if self._eligible(ticket, stages, roles.names)
                ]
                activity = (
                    await asyncio.to_thread(
                        self._runtime.tickets.scan_ticket_activity,
                        project_id,
                        [ticket.id for ticket in candidates],
                    )
                    if candidates
                    else {}
                )
                for ticket in candidates:
                    events = sorted(
                        activity.get(ticket.id, []), key=lambda event: event.position, reverse=True
                    )
                    genuine = next((event for event in events if not system_event(event)), None)
                    if genuine is None:
                        if len(events) == 20:
                            deferred += 1
                            _logger.warning(
                                "Board stall scan deferred ticket number %s: system event window",
                                ticket.number,
                            )
                        continue
                    event_id = reminder_id(workspace, project_id, ticket.id, genuine.id)
                    minutes = thresholds.get(ticket.stage_id, settings.get("stall_minutes", 30))
                    minutes = (
                        minutes
                        if isinstance(minutes, (int, float))
                        and not isinstance(minutes, bool)
                        and minutes > 0
                        else 30
                    )
                    age = self._clock() - genuine.created_at
                    if (
                        age < minutes * 60
                        or any(event.id == event_id for event in events)
                        or attempts >= 10
                    ):
                        continue
                    if not await asyncio.to_thread(self._open) or self._monotonic() >= deadline:
                        return
                    attempts += 1
                    resume_after = f"{ticket.created_at}:{ticket.id}"
                    await asyncio.to_thread(
                        self._runtime.tickets.append_scan_reminder,
                        ticket,
                        event_id=event_id,
                        actor=EventActor(user_id=project.user_id, agent_id=SYSTEM_ACTOR),
                        text=(
                            "Automatic board check: the board stall scanner wrote this message. "
                            "The project owner did not write this message.\n"
                            f'"{ticket.title[:80]}" has stalled for {int(age // 60)} minutes. '
                            f"Assignee: {roles.names[self._role(ticket)]}; "
                            f"stage: {stages[ticket.stage_id]}. "
                            "Please check the work and decide the next step."
                        ),
                    )
                after = page.next_cursor
                if after is None:
                    self._cycles.pop((workspace, project_id), None)
                    break
                self._cycles[(workspace, project_id)] = (after, ceiling)
            if attempts >= 10:
                after = resume_after
                self._cycles[(workspace, project_id)] = (after, ceiling)
            if after is not None or deferred:
                _logger.warning(
                    "Board stall scan project %s deferred work: "
                    "more tickets=%s, system windows=%d",
                    project_id,
                    after is not None,
                    deferred,
                )

    @staticmethod
    def _role(ticket: Ticket) -> str:
        return next(
            (
                assigned_identity(label.get("value")) or ""
                for label in ticket.labels
                if label.get("key") == "assignee"
            ),
            "",
        )

    @classmethod
    def _eligible(cls, ticket: Ticket, stages: dict[str, str], roles: Mapping[str, str]) -> bool:
        return (
            ticket.stage_id in stages
            and cls._role(ticket) in roles
            and not any(label.get("key") in ("waiting", "needs-human") for label in ticket.labels)
        )
