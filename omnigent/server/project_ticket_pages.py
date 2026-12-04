"""Read a project's tickets stage by stage, paging past the store's page limit.

A board read without a stage lists the oldest tickets first, so on a large board its
first page holds only finished work. Readers that need every unfinished ticket list
each stage on its own and page through it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from omnigent.entities.project_ticket import TICKET_PAGE_MAX


@dataclass(frozen=True)
class StageTickets:
    """Tickets read from some stages, each stage's full count, and whether the cap cut it."""

    rows: list[dict[str, Any]]
    totals: dict[str, int]
    truncated: bool


async def board_stages(tickets: Any, project: Any) -> list[dict[str, Any]]:
    """The project's stage definitions, in board order."""
    document = await asyncio.to_thread(tickets.stages, project.id, user_id=project.user_id)
    return document.get("stages", [])


async def tickets_in_stages(
    tickets: Any,
    project: Any,
    stage_ids: Sequence[str],
    *,
    cap: int,
    page_size: int = TICKET_PAGE_MAX,
    updated_since: int | None = None,
) -> StageTickets:
    """At most *cap* tickets from *stage_ids*, stage by stage in that order.

    Every stage's count is read, even after the cap is reached, so a cap of 0 reads
    only the counts. With *updated_since*, only tickets changed at or after that time.
    """
    rows: list[dict[str, Any]] = []
    totals: dict[str, int] = {}
    truncated = False
    for stage_id in stage_ids:
        after: str | None = None
        while True:
            room = cap - len(rows)
            page = await asyncio.to_thread(
                tickets.list,
                project.id,
                user_id=project.user_id,
                stage_id=stage_id,
                after=after,
                # Past the cap, one row is enough to read the stage's count.
                limit=min(max(room, 1), page_size),
                **({} if updated_since is None else {"updated_since": updated_since}),
            )
            data = page.get("data", [])
            if after is None:
                totals[stage_id] = int(page.get("total", len(data)))
            taken = data[: max(room, 0)]
            rows += taken
            if len(taken) < len(data) or (len(rows) >= cap and page.get("has_more")):
                truncated = True
            after = page.get("last_id")
            if len(rows) >= cap or not page.get("has_more") or after is None:
                break
    return StageTickets(rows=rows, totals=totals, truncated=truncated)
