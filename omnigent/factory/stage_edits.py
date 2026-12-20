"""Stage edits shared by the board's route and agent tools."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from omnigent.entities import Conversation
from omnigent.factory.access import FactoryCaller, not_found
from omnigent.factory.runtime import COORDINATION_LABEL_KEYS, FactoryRuntime
from omnigent.factory.stages import STAGES_MAX, Stage
from omnigent.factory.tickets import require_level
from omnigent.server.auth import LEVEL_EDIT


class StageEdit(BaseModel):
    """A project's new stages, and where the tickets of removed stages go."""

    model_config = ConfigDict(extra="forbid")

    stages: list[Stage] = Field(min_length=1, max_length=STAGES_MAX)
    moves: dict[str, str] = Field(default_factory=dict, max_length=STAGES_MAX)


def set_stages(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    body: StageEdit,
    *,
    conversation: Conversation | None = None,
) -> dict[str, Any]:
    """Replace stages as an Editor, collecting push-only events for moved tickets."""
    require_level(caller, LEVEL_EDIT)
    factory.require_coordination(
        caller.source_session_id,
        "Editing stages",
        label_keys=COORDINATION_LABEL_KEYS if conversation is not None else None,
        conversation=conversation,
    )
    recorded: list[Any] = []
    stages = factory.settings.update_stages(
        caller.project.id,
        actor=caller.actor,
        actor_level=caller.level,
        authority=caller.authority,
        # Unsent fields keep their completion flags and outcomes.
        document=body.model_dump(mode="json", exclude={"moves"}, exclude_unset=True),
        moves=body.moves,
        recorded=recorded,
    )
    for event in recorded:
        factory.ticket_events_pushed(event, (event,))
    factory.ticket_activity_hinted(caller.project.id, {event.ticket_id for event in recorded})
    if stages is None:
        raise not_found()
    return stages.view()
