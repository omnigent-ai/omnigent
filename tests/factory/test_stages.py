"""A Factory project's stage document (format 1) and the checks on editing it."""

from __future__ import annotations

from typing import Annotated, Any, Literal

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.stages import (
    STAGES_MAX,
    Stages,
    default_stages,
    project_stages,
    stage_change,
    validate_stages,
)

#: Merged and Cancelled end stages after two active stages.
END_STAGES: dict[str, Any] = {
    "stages": [
        {"id": "open", "name": "Open"},
        {"id": "review", "name": "Review"},
        {"id": "merged", "name": "Merged", "is_complete": True},
        {"id": "cancelled", "name": "Cancelled", "is_complete": True, "outcome": "cancelled"},
    ]
}


class _OlderStage(BaseModel):
    """A stage as the older server's format-1 reader parses it, frozen here."""

    model_config = ConfigDict(extra="forbid")

    id: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")]
    name: str = Field(min_length=1, max_length=60)
    instructions: str = Field(default="", max_length=500)
    color: Literal["gray", "blue", "purple", "pink", "red", "orange", "amber", "green"] | None = (
        None
    )
    icon: (
        Literal[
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
        | None
    ) = None
    is_complete: bool = False


class _OlderStages(BaseModel):
    """The older server's stage document: only the last stage ends tickets."""

    model_config = ConfigDict(extra="forbid")

    stages: list[_OlderStage] = Field(min_length=1, max_length=20)
    initial_stage_id: str | None = None

    @model_validator(mode="after")
    def _derive(self) -> _OlderStages:
        last = len(self.stages) - 1
        self.stages = [
            stage.model_copy(update={"is_complete": index == last})
            for index, stage in enumerate(self.stages)
        ]
        return self


def _document(*stages: tuple[str, str], **extra: Any) -> dict[str, Any]:
    return {"stages": [{"id": stage_id, "name": name} for stage_id, name in stages], **extra}


def _refused(document: object) -> str:
    with pytest.raises(OmnigentError) as refused:
        validate_stages(document)
    assert refused.value.code == ErrorCode.INVALID_INPUT
    return str(refused.value)


def test_a_stored_document_validates_unchanged_and_derives_its_ends() -> None:
    stored = {
        "stages": [
            {
                "id": "todo",
                "name": "To do",
                "instructions": "Triage first.",
                "color": "blue",
                "icon": "circle",
                "is_complete": True,
            },
            {"id": "shipped", "name": "Shipped", "instructions": "", "is_complete": False},
        ],
        "initial_stage_id": "shipped",
    }
    stages = validate_stages(stored)
    # The first stage is where tickets start and the last is complete, whatever was stored.
    assert stages.initial_stage_id == "todo" and stages.initial.name == "To do"
    assert [stage.is_complete for stage in stages.stages] == [False, True]
    assert validate_stages(stages.document()) == stages
    assert stages.document()["stages"][0] == {
        "id": "todo",
        "name": "To do",
        "instructions": "Triage first.",
        "color": "blue",
        "icon": "circle",
        "is_complete": False,
    }
    assert stages.get("shipped") is not None and stages.get("open") is None


def test_projects_without_a_document_use_the_default_stages() -> None:
    defaults = default_stages()
    assert [stage.id for stage in defaults.stages] == ["open", "in_progress", "review", "done"]
    assert project_stages({}) == defaults
    assert project_stages({"stages": _document(("a", "A"))}).initial_stage_id == "a"
    with pytest.raises(OmnigentError):
        project_stages({"stages": {"stages": []}})


@pytest.mark.parametrize(
    "document",
    [
        None,
        [],
        {"stages": []},
        _document(*((f"s{index}", f"S{index}") for index in range(STAGES_MAX + 1))),
        _document(("open", "Open"), ("open", "Again")),
        _document(("open", "Open"), ("other", " open ")),
        _document(("Open", "Open")),
        _document(("1st", "First")),
        _document(("open", "   ")),
        _document(("open", "Open"), unknown=1),
        {"stages": [{"id": "open", "name": "Open", "colour": "red"}]},
        {"stages": [{"id": "open", "name": "Open", "color": "teal"}]},
        {"stages": [{"id": "open", "name": "x" * 61}]},
        {"stages": [{"id": "open", "name": "Open", "instructions": "x" * 501}]},
        # Within every field limit, but too long once escaped for the config.
        {
            "stages": [
                {"id": f"s{index}", "name": f"S{index}", "instructions": "漢" * 500}
                for index in range(STAGES_MAX)
            ]
        },
    ],
)
def test_invalid_documents_are_refused(document: object) -> None:
    assert _refused(document).startswith("Invalid stages")


def test_the_largest_plain_document_fits() -> None:
    document = {
        "stages": [
            {
                "id": f"s{index:02d}" + "x" * 60,
                "name": f"{index:02d}" + "n" * 58,
                "instructions": "i" * 500,
                "color": "purple",
                "icon": "clipboard-list",
            }
            for index in range(STAGES_MAX)
        ]
    }
    assert len(validate_stages(document).stages) == STAGES_MAX


def test_an_edit_moves_only_removed_stages_into_remaining_ones() -> None:
    before = validate_stages(_document(("open", "Open"), ("doing", "Doing"), ("done", "Done")))
    after = _document(("open", "Open"), ("done", "Done"))
    change = stage_change(before, after, {"doing": "done"})
    assert [stage.id for stage in change.stages.stages] == ["open", "done"]
    assert {source: stage.id for source, stage in change.moves.items()} == {"doing": "done"}
    # A removed stage may be left out of the moves; the write checks it's empty.
    assert stage_change(before, after, {}).moves == {}
    for moves in ({"open": "done"}, {"doing": "doing"}, {"doing": "missing"}, {"nope": "done"}):
        with pytest.raises(OmnigentError) as refused:
            stage_change(before, after, moves)
        assert refused.value.code == ErrorCode.INVALID_INPUT
    with pytest.raises(OmnigentError):
        stage_change(before, {"stages": []}, {})


def _ends(stages: Stages) -> list[tuple[str, str | None]]:
    return [(stage.id, stage.outcome) for stage in stages.end_stages]


def test_end_stages_are_done_or_cancelled_and_stored_for_older_readers() -> None:
    stages = validate_stages(END_STAGES)
    assert [(stage.id, stage.is_complete, stage.outcome) for stage in stages.stages] == [
        ("open", False, None),
        ("review", False, None),
        ("merged", True, "done"),
        ("cancelled", True, "cancelled"),
    ]
    # Outcomes are stored in their own setting, so the older server still reads the stages,
    # with only the last one ending tickets; it would refuse an outcome in the document.
    stored = stages.document()
    older = _OlderStages.model_validate(stored)
    assert [stage.is_complete for stage in older.stages] == [False, False, False, True]
    with pytest.raises(ValidationError):
        _OlderStages.model_validate(stages.view())
    assert stages.outcomes() == {"cancelled": "cancelled"}
    assert project_stages({"stages": stored, "stage_outcomes": stages.outcomes()}) == stages
    assert [stage["outcome"] for stage in stages.view()["stages"]] == [
        None,
        None,
        "done",
        "cancelled",
    ]
    cancelled = stages.get("cancelled")
    assert cancelled is not None and cancelled.snapshot() == {
        "id": "cancelled",
        "name": "Cancelled",
        "is_complete": True,
        "outcome": "cancelled",
    }


def test_an_older_servers_stage_edit_leaves_only_its_last_stage_an_end_stage() -> None:
    # An older server reads only the last stage as an end stage, and its stage edit
    # stores that. After rolling forward, earlier end stages are active until edited.
    stages = validate_stages(END_STAGES)
    older = _OlderStages.model_validate(stages.document()).model_dump(mode="json")
    after = project_stages({"stages": older, "stage_outcomes": stages.outcomes()})
    assert _ends(after) == [("cancelled", "cancelled")]
    # It keeps the outcomes setting, whose entries for active stages are ignored.
    stale = {"merged": "cancelled", "open": "unknown", "review": None}
    assert _ends(project_stages({"stages": older, "stage_outcomes": stale})) == [
        ("cancelled", "done")
    ]


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        ([False, True, False, True], "end stages must come after every active stage"),
        ([True, True, True, True], "the first stage can't be an end stage"),
    ],
)
def test_end_stages_must_follow_every_active_stage(flags: list[bool], message: str) -> None:
    document = {
        "stages": [
            {**stage, "is_complete": flag}
            for stage, flag in zip(END_STAGES["stages"], flags, strict=True)
        ]
    }
    refusal = _refused(document)
    assert message in refusal and "Value error" not in refusal


def _edit(*stages: dict[str, Any]) -> dict[str, Any]:
    return {"stages": list(stages)}


OPEN = {"id": "open", "name": "Open"}
REVIEW = {"id": "review", "name": "Review"}
MERGED = {"id": "merged", "name": "Merged"}
CANCELLED = {"id": "cancelled", "name": "Cancelled"}
QA = {"id": "qa", "name": "QA"}


ONE_END = default_stages().document()
DONE = {"id": "done", "name": "Done"}


@pytest.mark.parametrize(
    ("before", "edit", "ends"),
    [
        # Stages that leave the fields out keep them; new stages are active.
        (
            END_STAGES,
            _edit(OPEN, REVIEW, QA, MERGED, CANCELLED),
            [("merged", "done"), ("cancelled", "cancelled")],
        ),
        (
            END_STAGES,
            _edit(OPEN, REVIEW, CANCELLED, MERGED),
            [("cancelled", "cancelled"), ("merged", "done")],
        ),
        # Without any outcome, is_complete is a client's positional guess, and is ignored.
        (
            END_STAGES,
            _edit(
                {**OPEN, "is_complete": False},
                {**REVIEW, "is_complete": False},
                {**MERGED, "is_complete": False},
                {**CANCELLED, "is_complete": True},
            ),
            [("merged", "done"), ("cancelled", "cancelled")],
        ),
        # An edit with outcomes sets end stages; a stage sending one field keeps the other,
        # and a null outcome keeps an end stage's own.
        (
            END_STAGES,
            _edit(
                OPEN, REVIEW, {**MERGED, "outcome": "cancelled"}, {**CANCELLED, "outcome": "done"}
            ),
            [("merged", "cancelled"), ("cancelled", "done")],
        ),
        (
            END_STAGES,
            _edit(OPEN, REVIEW, {**MERGED, "outcome": None}, {**CANCELLED, "outcome": None}),
            [("merged", "done"), ("cancelled", "cancelled")],
        ),
        (
            END_STAGES,
            _edit(OPEN, {**REVIEW, "is_complete": True, "outcome": "done"}, MERGED, CANCELLED),
            [("review", "done"), ("merged", "done"), ("cancelled", "cancelled")],
        ),
        (
            END_STAGES,
            _edit(OPEN, REVIEW, {**MERGED, "is_complete": False, "outcome": None}, CANCELLED),
            [("cancelled", "cancelled")],
        ),
        (
            ONE_END,
            _edit(OPEN, DONE, {**QA, "is_complete": True, "outcome": "cancelled"}),
            [("done", "done"), ("qa", "cancelled")],
        ),
        # A stage's is_complete applies with its own outcome; a null one makes it done.
        (
            ONE_END,
            _edit(
                OPEN, {**REVIEW, "is_complete": True, "outcome": None}, {**DONE, "outcome": None}
            ),
            [("review", "done"), ("done", "done")],
        ),
        # Without its outcome, a stage's unchanged is_complete is harmless.
        (
            END_STAGES,
            _edit(OPEN, REVIEW, {**MERGED, "is_complete": True}, {**CANCELLED, "outcome": "done"}),
            [("merged", "done"), ("cancelled", "done")],
        ),
        # With every end stage removed, the last stage is the end stage.
        (END_STAGES, _edit(OPEN, REVIEW, QA), [("qa", "done")]),
        # With one end stage and no outcomes, a stage after it takes over, as before end
        # stages existed, whether the edit leaves the flags out or sends positional ones.
        (ONE_END, _edit(OPEN, DONE, QA), [("qa", "done")]),
        (
            ONE_END,
            _edit(OPEN, {**DONE, "is_complete": False}, {**QA, "is_complete": True}),
            [("qa", "done")],
        ),
    ],
)
def test_an_edit_keeps_the_end_stages_and_outcomes_it_leaves_out(
    before: dict[str, Any], edit: dict[str, Any], ends: list[tuple[str, str]]
) -> None:
    assert _ends(stage_change(validate_stages(before), edit, {}).stages) == ends


@pytest.mark.parametrize(
    ("before", "edit", "message"),
    [
        # Several end stages are never quietly made active.
        (
            END_STAGES,
            _edit(OPEN, REVIEW, MERGED, CANCELLED, QA),
            "end stages must come after every active stage",
        ),
        (
            END_STAGES,
            _edit(OPEN, MERGED, REVIEW, CANCELLED),
            "end stages must come after every active stage",
        ),
        (
            END_STAGES,
            _edit(OPEN, REVIEW, {**MERGED, "is_complete": True}, {**QA, "is_complete": False}),
            "end stages must come after every active stage",
        ),
        # An edit that sets end stages gets them exactly, so misplaced ones are refused.
        (
            ONE_END,
            _edit(
                OPEN,
                {**REVIEW, "is_complete": True, "outcome": "done"},
                {**DONE, "is_complete": False, "outcome": None},
            ),
            "end stages must come after every active stage",
        ),
        (
            ONE_END,
            _edit(
                {**OPEN, "is_complete": False, "outcome": None},
                {**DONE, "is_complete": False, "outcome": None},
            ),
            "keep at least one end stage",
        ),
        # Changing whether a stage ends tickets takes its outcome, which a positional guess
        # lacks, whichever way it changes.
        (
            END_STAGES,
            _edit(OPEN, REVIEW, {**MERGED, "is_complete": False}, {**CANCELLED, "outcome": None}),
            "to make Merged an active stage, send its outcome as null too",
        ),
        (
            ONE_END,
            _edit(OPEN, {**REVIEW, "is_complete": True}, {**DONE, "outcome": None}),
            "to make Review an end stage, send its outcome too",
        ),
        (
            END_STAGES,
            _edit(
                OPEN, REVIEW, {**QA, "is_complete": True}, MERGED, {**CANCELLED, "outcome": None}
            ),
            "to make QA an end stage, send its outcome too",
        ),
        (
            END_STAGES,
            _edit({**OPEN, "outcome": None}, REVIEW, QA),
            "keep at least one end stage",
        ),
        (
            END_STAGES,
            _edit(OPEN, {**REVIEW, "outcome": "cancelled"}, MERGED, CANCELLED),
            "only an end stage has an outcome, and Review isn't one",
        ),
        (
            END_STAGES,
            _edit({**OPEN, "is_complete": True, "outcome": "done"}, MERGED, CANCELLED),
            "the first stage can't be an end stage",
        ),
    ],
)
def test_an_edit_that_misplaces_end_stages_or_outcomes_is_refused(
    before: dict[str, Any], edit: dict[str, Any], message: str
) -> None:
    with pytest.raises(OmnigentError) as refused:
        stage_change(validate_stages(before), edit, {})
    assert refused.value.code == ErrorCode.INVALID_INPUT
    assert message in str(refused.value) and "Value error" not in str(refused.value)
