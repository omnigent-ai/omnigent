"""A Factory project's ticket stages: the ``stages`` document in its Factory settings.

The document is format version 1: ``{"stages": [...], "initial_stage_id": ...}``,
one entry per board column, in order. New tickets start in the first stage, and the
last is the completed stage; both are derived from the order, so stored copies of
``initial_stage_id`` and ``is_complete`` are recomputed rather than trusted. A
project without a document uses :func:`default_stages`. A later format must add a
``version`` key; a document without one is version 1.

Everything here is pure, so the dogfood converge can check a document before copying
it. Writes go through
:meth:`~omnigent.factory.project_settings.SqlAlchemyFactorySettingsStore.update_stages`,
which also moves the tickets of removed stages.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from omnigent.errors import ErrorCode, OmnigentError

#: The ``stages`` key in ``projects.config.factory``.
STAGES_SETTING = "stages"
#: Most stages one project defines.
STAGES_MAX = 20
#: Most tickets one stage edit moves; a bigger edit is refused.
STAGE_EDIT_TICKET_MAX = 500
#: Largest document as stored, JSON-escaped, so it always fits the project's config.
STAGES_MAX_STORED = 20_000
#: The setting in ``projects.config.factory`` that names the stage whose tickets go to
#: the project's Reviewer, and the stages tried in order when it names none.
REVIEW_STAGE_SETTING = "review_stage"
DEFAULT_REVIEW_STAGE_IDS = ("review", "code_review")

StageId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")]
StageColor = Literal["gray", "blue", "purple", "pink", "red", "orange", "amber", "green"]
StageIcon = Literal[
    "circle-dashed",
    "circle",
    "circle-dot",
    "circle-check",
    "clipboard-list",
    "eye",
    "clock",
    "pause",
    "search",
    "flag",
    "wrench",
    "rocket",
]

_DEFAULT_STAGE_NAMES = {
    "open": "Open",
    "in_progress": "Working",
    "review": "Review",
    "done": "Done",
}


class Stage(BaseModel):
    """One board column."""

    model_config = ConfigDict(extra="forbid")

    id: StageId
    name: str = Field(min_length=1, max_length=60)
    instructions: str = Field(default="", max_length=500)
    color: StageColor | None = None
    icon: StageIcon | None = None
    is_complete: bool = Field(default=False, description="Derived: only the last stage is.")

    @field_validator("name", "instructions")
    @classmethod
    def _trim(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def _require_name(self) -> Stage:
        if not self.name:
            raise ValueError("a stage name must not be empty")
        return self

    def snapshot(self) -> dict[str, Any]:
        """The stage as ticket activity records it, without its instructions."""
        return self.model_dump(mode="json", exclude={"instructions"}, exclude_none=True)


class Stages(BaseModel):
    """A project's stage document, format version 1."""

    model_config = ConfigDict(extra="forbid")

    stages: list[Stage] = Field(min_length=1, max_length=STAGES_MAX)
    initial_stage_id: StageId | None = Field(
        default=None, description="Derived from the first stage; a stored value is ignored."
    )

    @model_validator(mode="after")
    def _derive(self) -> Stages:
        if len({stage.id for stage in self.stages}) != len(self.stages):
            raise ValueError("stage ids must be unique")
        if len({stage.name.casefold() for stage in self.stages}) != len(self.stages):
            raise ValueError("stage names must be unique")
        last = len(self.stages) - 1
        self.stages = [
            stage.model_copy(update={"is_complete": index == last})
            for index, stage in enumerate(self.stages)
        ]
        self.initial_stage_id = self.stages[0].id
        return self

    @property
    def initial(self) -> Stage:
        return self.stages[0]

    def get(self, stage_id: str) -> Stage | None:
        """The stage *stage_id*, or ``None`` when the project has no such stage."""
        return next((stage for stage in self.stages if stage.id == stage_id), None)

    def document(self) -> dict[str, Any]:
        """The stored form."""
        return self.model_dump(mode="json")


@dataclass(frozen=True)
class StageChange:
    """A valid edit from one stage document to another.

    :param stages: The new document.
    :param moves: Each removed stage, to the surviving stage its tickets move to.
    """

    stages: Stages
    moves: Mapping[str, Stage]


def _invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def validate_stages(document: object) -> Stages:
    """*document* as a stage document, normalized.

    :raises OmnigentError: ``INVALID_INPUT`` naming the first problem.
    """
    try:
        stages = Stages.model_validate(document)
    except ValidationError as exc:
        error = exc.errors()[0]
        where = ".".join(str(part) for part in error["loc"])
        raise _invalid(f"Invalid stages{f' at {where}' if where else ''}: {error['msg']}") from exc
    if len(json.dumps(stages.document(), separators=(",", ":"))) > STAGES_MAX_STORED:
        raise _invalid("Invalid stages: too long to store; non-ASCII text takes more room")
    return stages


def default_stages() -> Stages:
    """The stages of a project that hasn't defined its own."""
    return Stages(
        stages=[Stage(id=stage_id, name=name) for stage_id, name in _DEFAULT_STAGE_NAMES.items()]
    )


def project_stages(settings: Mapping[str, Any]) -> Stages:
    """The stages in a project's Factory *settings*, or the defaults when it has none.

    :raises OmnigentError: ``INVALID_INPUT`` for a stored document that no longer
        validates; every write validates, so this means the row was changed directly.
    """
    document = settings.get(STAGES_SETTING)
    return default_stages() if document is None else validate_stages(document)


def review_stage(settings: Mapping[str, Any], stages: Stages) -> Stage | None:
    """The stage whose tickets go to the project's Reviewer: the one *settings* name,
    else ``review``, else ``code_review``. ``None`` when the project has none of them."""
    chosen = settings.get(REVIEW_STAGE_SETTING)
    candidates = (chosen,) if isinstance(chosen, str) else ()
    for stage_id in (*candidates, *DEFAULT_REVIEW_STAGE_IDS):
        if (stage := stages.get(stage_id)) is not None:
            return stage
    return None


def stage_change(before: Stages, document: object, moves: Mapping[str, str]) -> StageChange:
    """Check an edit from *before* to *document*, moving removed stages' tickets by *moves*.

    Every key of *moves* must be a removed stage, and every value a stage that
    survives. A removed stage left out of *moves* must turn out to be empty, which
    only the write can tell.

    :raises OmnigentError: ``INVALID_INPUT`` for an invalid document or move.
    """
    after = validate_stages(document)
    if len(moves) > STAGES_MAX:
        raise _invalid(f"At most {STAGES_MAX} moves")
    removed = {stage.id for stage in before.stages} - {stage.id for stage in after.stages}
    targets: dict[str, Stage] = {}
    for source, target in moves.items():
        if source not in removed:
            raise _invalid(f"{source!r} isn't a stage this edit removes")
        stage = after.get(target)
        if stage is None:
            raise _invalid(f"Tickets can only move to a remaining stage, not {target!r}")
        targets[source] = stage
    return StageChange(after, targets)
