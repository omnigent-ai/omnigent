"""A Factory project's stage document (format 1) and the checks on editing it."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.stages import (
    STAGES_MAX,
    default_stages,
    project_stages,
    stage_change,
    validate_stages,
)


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
