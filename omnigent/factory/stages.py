"""A Factory project's ticket stages: the ``stages`` document in its Factory settings.

The document is format version 1: ``{"stages": [...], "initial_stage_id": ...}``,
one entry per board column, in order. New tickets start in the first stage, which a
stored ``initial_stage_id`` can't change. The stages marked ``is_complete`` are end
stages, which finish a ticket; they come after every active stage, and without any
the last stage is the only one. Each end stage's outcome, done or cancelled, lives in
the ``stage_outcomes`` setting rather than the document, whose format-1 readers refuse
unknown keys. A project without a document uses :func:`default_stages`. A later
format must add a ``version`` key; a document without one is version 1.

Pure validation lets callers check a document before storing it. Writes go through
:meth:`~omnigent.factory.project_settings.SqlAlchemyFactorySettingsStore.update_stages`,
which also moves the tickets of removed stages.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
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
#: The setting in ``projects.config.factory`` that maps each cancelled end stage to
#: ``"cancelled"``; an end stage it doesn't name is done. Only a stage edit writes it.
STAGE_OUTCOMES_SETTING = "stage_outcomes"
DONE = "done"
CANCELLED = "cancelled"

StageId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")]
StageOutcome = Literal["done", "cancelled"]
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
    is_complete: bool = Field(
        default=False,
        description=(
            "Whether this is an end stage, which finishes a ticket. End stages come after "
            "every active stage; when no stage is one, the last stage is. An edit changes "
            "it only on a stage that sends outcome too, and refuses a change without one. "
            "An edit that sends no outcome at all, as from a client that predates end "
            "stages, keeps each stage's current value, and a new stage is active; with one "
            "end stage, the last stage then ends tickets."
        ),
    )
    outcome: StageOutcome | None = Field(
        default=None,
        description=(
            "An end stage's outcome: done counts as delivered, cancelled is finished without "
            "delivering. Null on active stages. An edit that leaves it out or sends null for "
            "an end stage keeps its current outcome; a new end stage is done."
        ),
    )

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
        """The stage as ticket activity records it, with its outcome but not its instructions."""
        return self.model_dump(mode="json", exclude={"instructions"}, exclude_none=True)


#: Validation context keys: refuse misplaced end stages rather than falling back to the
#: last stage, for an edit that sets them or to a project that has several; and refuse a
#: document without one, for an edit that sets them.
_EXACT_ENDS = "exact_end_stages"
_NAMED_ENDS = "named_end_stages"


def _end_flags(flags: list[bool], *, exact: bool, named: bool) -> list[bool]:
    """Which stages end tickets, given the ``is_complete`` flags a document sets.

    End stages run from the first flagged stage to the last one. Without flags, only the
    last stage does, unless *named*. One misplaced flag, from a client that still takes
    the last stage as the end, also means the last stage, unless *exact*.
    """
    if named and True not in flags:
        raise ValueError("keep at least one end stage")
    first = flags.index(True) if True in flags else len(flags) - 1
    if True in flags and not all(flags[first:]):
        if exact or flags.count(True) > 1:
            raise ValueError(
                "end stages must come after every active stage; add new stages before them"
            )
        first = len(flags) - 1
    if first == 0 and len(flags) > 1:
        raise ValueError("the first stage can't be an end stage, since tickets start there")
    return [index >= first for index in range(len(flags))]


class Stages(BaseModel):
    """A project's stage document, format version 1."""

    model_config = ConfigDict(extra="forbid")

    stages: list[Stage] = Field(min_length=1, max_length=STAGES_MAX)
    initial_stage_id: StageId | None = Field(
        default=None, description="Derived from the first stage; a stored value is ignored."
    )

    @model_validator(mode="after")
    def _derive(self, info: ValidationInfo) -> Stages:
        if len({stage.id for stage in self.stages}) != len(self.stages):
            raise ValueError("stage ids must be unique")
        if len({stage.name.casefold() for stage in self.stages}) != len(self.stages):
            raise ValueError("stage names must be unique")
        context = info.context or {}
        ends = _end_flags(
            [stage.is_complete for stage in self.stages],
            exact=bool(context.get(_EXACT_ENDS)),
            named=bool(context.get(_NAMED_ENDS)),
        )
        self.stages = [
            stage.model_copy(
                update={"is_complete": end, "outcome": (stage.outcome or DONE) if end else None}
            )
            for stage, end in zip(self.stages, ends, strict=True)
        ]
        self.initial_stage_id = self.stages[0].id
        return self

    @property
    def initial(self) -> Stage:
        return self.stages[0]

    def get(self, stage_id: str) -> Stage | None:
        """The stage *stage_id*, or ``None`` when the project has no such stage."""
        return next((stage for stage in self.stages if stage.id == stage_id), None)

    @property
    def end_stages(self) -> list[Stage]:
        """The stages that finish a ticket, in board order."""
        return [stage for stage in self.stages if stage.is_complete]

    def document(self) -> dict[str, Any]:
        """The stored form, without outcomes; :meth:`outcomes` holds them."""
        return self.model_dump(mode="json", exclude={"stages": {"__all__": {"outcome"}}})

    def outcomes(self) -> dict[str, str]:
        """The stored ``stage_outcomes`` setting: each cancelled end stage's outcome."""
        return {stage.id: CANCELLED for stage in self.end_stages if stage.outcome == CANCELLED}

    def view(self) -> dict[str, Any]:
        """The form the API and tools return, with each stage's outcome."""
        return self.model_dump(mode="json")


def stage_settings_fingerprint(stages: Stages) -> str:
    """Identify completion-relevant state; restoring identical settings restores this value."""
    fields = sorted((stage.id, stage.is_complete) for stage in stages.stages)
    return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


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


def validate_stages(
    document: object, *, exact_ends: bool = False, named_ends: bool = False
) -> Stages:
    """*document* as a stage document, normalized.

    :param exact_ends: Refuse misplaced end stages instead of taking one misplaced flag
        to mean the last stage.
    :param named_ends: Refuse a document that marks no end stage instead of taking the
        last stage.
    :raises OmnigentError: ``INVALID_INPUT`` naming the first problem.
    """
    context = {_EXACT_ENDS: exact_ends, _NAMED_ENDS: named_ends}
    try:
        stages = Stages.model_validate(document, context=context)
    except ValidationError as exc:
        error = exc.errors()[0]
        where = ".".join(str(part) for part in error["loc"])
        message = error["msg"].removeprefix("Value error, ")
        raise _invalid(f"Invalid stages{f' at {where}' if where else ''}: {message}") from exc
    if len(json.dumps(stages.document(), separators=(",", ":"))) > STAGES_MAX_STORED:
        raise _invalid("Invalid stages: too long to store; non-ASCII text takes more room")
    return stages


def default_stages() -> Stages:
    """The stages of a project that hasn't defined its own."""
    return Stages(
        stages=[Stage(id=stage_id, name=name) for stage_id, name in _DEFAULT_STAGE_NAMES.items()]
    )


def _stage_entries(document: object) -> list[Mapping[str, Any]] | None:
    """The stage entries of a document shaped like one, else ``None``."""
    entries = document.get("stages") if isinstance(document, Mapping) else None
    if isinstance(entries, list) and all(isinstance(entry, Mapping) for entry in entries):
        return entries
    return None


def _entry_id(entry: Mapping[str, Any]) -> str:
    """A stage entry's id, or ``""``, which no stage has, when it isn't text."""
    stage_id = entry.get("id")
    return stage_id if isinstance(stage_id, str) else ""


def _stored_outcomes(settings: Mapping[str, Any]) -> dict[str, str]:
    stored = settings.get(STAGE_OUTCOMES_SETTING)
    if not isinstance(stored, Mapping):
        return {}
    return {
        key: value
        for key, value in stored.items()
        if isinstance(key, str) and value in (DONE, CANCELLED)
    }


def project_stages(settings: Mapping[str, Any]) -> Stages:
    """The stages in a project's Factory *settings*, or the defaults when it has none,
    with the outcomes ``stage_outcomes`` records. An outcome for a stage that isn't an
    end stage, as an older server's stage edit can leave, is ignored.

    :raises OmnigentError: ``INVALID_INPUT`` for a stored document that no longer
        validates; every write validates, so this means the row was changed directly.
    """
    document = settings.get(STAGES_SETTING)
    if document is None:
        return default_stages()
    entries = _stage_entries(document)
    outcomes = _stored_outcomes(settings)
    if entries is not None and outcomes:
        document = {
            **document,
            "stages": [{"outcome": outcomes.get(_entry_id(entry)), **entry} for entry in entries],
        }
    return validate_stages(document)


def review_stage(settings: Mapping[str, Any], stages: Stages) -> Stage | None:
    """The stage whose tickets go to the project's Reviewer: the one *settings* name,
    else ``review``, else ``code_review``, else the first active stage named Review,
    ignoring case. ``None`` when the project has none of them."""
    chosen = settings.get(REVIEW_STAGE_SETTING)
    candidates = (chosen,) if isinstance(chosen, str) else ()
    for stage_id in (*candidates, *DEFAULT_REVIEW_STAGE_IDS):
        if (stage := stages.get(stage_id)) is not None:
            return stage
    return next(
        (
            stage
            for stage in stages.stages
            if not stage.is_complete
            and stage.name.casefold() == _DEFAULT_STAGE_NAMES["review"].casefold()
        ),
        None,
    )


def _sets_end_stages(document: object) -> bool:
    """Whether an edit sets end stages: it sends ``outcome`` on some stage. A client that
    predates them can't, since an older server refuses the key, and may send positional
    ``is_complete`` flags, which an older server derived from the order."""
    return any("outcome" in entry for entry in _stage_entries(document) or [])


def _with_current_ends(before: Stages, document: object) -> object:
    """*document* with each stage's current ``is_complete`` and ``outcome``, except that a
    stage sending ``outcome`` sets its ``is_complete`` and a non-null outcome; a new stage
    is active.

    :raises OmnigentError: ``INVALID_INPUT`` for an edit that sets end stages and changes
        a stage's ``is_complete`` without its outcome, as a positional guess would.
    """
    entries = _stage_entries(document)
    if entries is None or not isinstance(document, Mapping):
        return document
    sets_ends = _sets_end_stages(document)
    ends = {stage.id: stage for stage in before.end_stages}
    filled: list[Mapping[str, Any]] = []
    for entry in entries:
        current = ends.get(_entry_id(entry))
        flag = entry.get("is_complete")
        changes = "is_complete" in entry and bool(flag) != (current is not None)
        if sets_ends and changes and "outcome" not in entry:
            name = str(entry.get("name") or _entry_id(entry)).strip()
            raise _invalid(
                f"Invalid stages: to make {name} an end stage, send its outcome too"
                if flag
                else f"Invalid stages: to make {name} an active stage, send its outcome as "
                "null too"
            )
        inherited: dict[str, Any] = {"is_complete": current is not None}
        if current is not None:
            inherited["outcome"] = current.outcome
        given = {
            key: value
            for key, value in entry.items()
            if not (key == "is_complete" and "outcome" not in entry)
            and not (key == "outcome" and value is None)
        }
        filled.append({**inherited, **given})
    return {**document, "stages": filled}


def _require_outcomes_on_end_stages(document: object, after: Stages) -> None:
    for entry in _stage_entries(document) or []:
        stage = after.get(_entry_id(entry))
        if stage is not None and entry.get("outcome") is not None and not stage.is_complete:
            raise _invalid(
                f"Invalid stages: only an end stage has an outcome, and {stage.name} isn't "
                "one; set its is_complete too"
            )


def stage_change(before: Stages, document: object, moves: Mapping[str, str]) -> StageChange:
    """Check an edit from *before* to *document*, moving removed stages' tickets by *moves*.

    A stage's ``is_complete`` applies only when the stage sends ``outcome`` too. A null
    outcome keeps an end stage's own, and a new end stage with one is done; otherwise the
    stage keeps its current values, and a new stage is active. An edit that sends an
    outcome sets the end stages exactly:
    it's refused when a stage changes ``is_complete`` without its outcome, or when end
    stages are misplaced or missing. An edit without any outcome, as from a client that
    predates end stages, which can't send one, keeps every stage's end stage status. If
    that puts a project's one end stage before an active stage, the last stage becomes
    the end stage, as before end stages existed; a project with several refuses the edit
    rather than quietly turning some into active stages. An outcome sent for a stage
    that ends up active is refused.

    Every key of *moves* must be a removed stage, and every value a stage that
    survives. A removed stage left out of *moves* must turn out to be empty, which
    only the write can tell.

    :raises OmnigentError: ``INVALID_INPUT`` for an invalid document or move.
    """
    sets_ends = _sets_end_stages(document)
    after = validate_stages(
        _with_current_ends(before, document),
        exact_ends=sets_ends or len(before.end_stages) > 1,
        named_ends=sets_ends,
    )
    _require_outcomes_on_end_stages(document, after)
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
