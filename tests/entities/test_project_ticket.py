import pytest
from pydantic import ValidationError

from omnigent.entities.project_ticket import (
    LEGACY_STATUS_CODES,
    TICKET_OUTCOMES_CONFIG_KEY,
    CommentOnTicket,
    CreateTicket,
    LinkTicketSession,
    TicketOutput,
    TicketStage,
    TicketStageDefinition,
    TicketStages,
    UpdateTicket,
    UpdateTicketStages,
    active_stage_ids,
    configured_outcomes,
    default_ticket_stages,
    done_stage_ids,
    end_stage_ids,
    last_active_stage_id,
    review_stage_id,
    stage_outcome,
    with_configured_outcomes,
    working_stage_ids,
)


def test_title_only_and_key_value_labels():
    assert CreateTicket(title="  Ship it  ").model_dump() == {
        "title": "Ship it",
        "description": "",
        "labels": [],
        "requested_by": None,
        "owner_id": None,
    }
    # A blank owner means none was given, on create and on edit.
    assert CreateTicket(title="Work", owner_id="  ").owner_id is None
    assert UpdateTicket(owner_id=" bob@example.com ").owner_id == "bob@example.com"
    assert UpdateTicket(owner_id="  ").owner_id is None
    ticket = CreateTicket(title="Review", labels=[{"key": "needs-human", "value": "approval"}])
    assert ticket.labels[0].key == "needs-human"
    assert UpdateTicket(labels=None).model_dump(exclude_none=True) == {"final": False}
    assert UpdateTicket(labels=[]).model_dump(exclude_none=True) == {"labels": [], "final": False}
    with pytest.raises(ValidationError):
        CreateTicket(title=" ")
    with pytest.raises(ValidationError):
        CreateTicket(title="Review", labels=[{"key": "team"}, {"key": " team "}])


@pytest.mark.parametrize("model,required", [(CreateTicket, {"title": "Work"}), (UpdateTicket, {})])
@pytest.mark.parametrize("value", [None, [], [{"key": "needs-human"}]])
def test_old_tags_arguments_are_rejected(model, required, value):
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        model.model_validate({**required, "tags": value, "labels": []})
    schema = model.model_json_schema()
    assert "labels" in schema["properties"] and "tags" not in schema["properties"]
    assert set(schema["$defs"]["TicketLabel"]["properties"]) == {"key", "value"}


@pytest.mark.parametrize("model,required", [(CreateTicket, {"title": "Work"}), (UpdateTicket, {})])
@pytest.mark.parametrize(
    "labels",
    [
        [{"key": " "}],
        [{"key": "x" * 65}],
        [{"key": "area", "value": "x" * 257}],
        [{"key": "area"}, {"key": " area "}],
        [{"key": str(index)} for index in range(21)],
        [{"key": "area", "other": "unknown"}],
    ],
)
def test_labels_retain_bounded_unique_key_value_validation(model, required, labels):
    with pytest.raises(ValidationError):
        model.model_validate({**required, "labels": labels})
    valid = [{"key": str(index), "value": "x" * 256} for index in range(19)]
    valid.append({"key": "x" * 64, "value": None})
    assert len(model.model_validate({**required, "labels": valid}).labels) == 20


def test_stage_ids_are_dynamic_and_comments_have_no_notification_option():
    assert UpdateTicket(stage_id="investigating").stage_id == "investigating"
    assert UpdateTicket(stage_id="done").stage_id == "done"
    assert UpdateTicket(stage_id="resolved", comment=" Tested ").comment == "Tested"
    with pytest.raises(ValidationError):
        CommentOnTicket(text="Progress", notify_orchestrator=False)


def test_stage_codes_and_generic_content_are_independent():
    assert {name: LEGACY_STATUS_CODES[name] for name in ("open", "in_progress", "done")} == {
        "open": 0,
        "in_progress": 1,
        "done": 2,
    }
    assert len(set(LEGACY_STATUS_CODES.values())) == 5
    assert UpdateTicket(stage_id="investigating", description="Approach and done when").description
    assert UpdateTicket(stage_id="review").stage_id == "review"
    assert (
        UpdateTicket(stage_id="verifying", comment="Verify the attached demo").stage_id
        == "verifying"
    )
    with pytest.raises(ValidationError):
        UpdateTicket(comment=" ")


@pytest.mark.parametrize(
    "field", ["plan", "review_summary", "completion_summary", "review_action", "lead_session_id"]
)
@pytest.mark.parametrize("value", [None, "", "Saved text"])
def test_removed_ticket_fields_are_rejected_not_translated(field, value):
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        UpdateTicket.model_validate({field: value})
    assert field not in UpdateTicket.model_json_schema()["properties"]


def test_stage_definitions_have_stable_defaults_and_trimmed_content():
    defaults = default_ticket_stages()
    assert [stage.id for stage in defaults.stages] == [
        "open",
        "in_progress",
        "review",
        "done",
    ]
    assert defaults.initial_stage_id == "open"
    assert [stage.id for stage in defaults.stages if stage.is_complete] == ["done"]
    assert all(stage.color is None and stage.icon is None for stage in defaults.stages)
    renamed = TicketStage(id="open", name=" New ", instructions=" Investigate first ")
    assert renamed.name == "New" and renamed.instructions == "Investigate first"
    assert renamed.id == "open"
    defaults.stages[0].name = "Changed"
    assert default_ticket_stages().stages[0].name == "Open"


@pytest.mark.parametrize("count", [1, 3])
def test_start_is_derived_from_order_and_the_last_stage_ends_without_flags(count):
    stages = [
        TicketStage(id=f"stage-{index}", name=str(index), color="red", icon="circle-check")
        for index in range(count)
    ]
    configuration = TicketStages(stages=stages, initial_stage_id="missing")
    assert configuration.initial_stage_id == stages[0].id
    assert [stage.id for stage in configuration.stages if stage.is_complete] == [stages[-1].id]
    assert configuration.stages[-1].outcome == "done"
    reordered = TicketStages(stages=list(reversed(stages)))
    assert reordered.initial_stage_id == stages[-1].id
    assert [stage.id for stage in reordered.stages if stage.is_complete] == [stages[0].id]
    assert all(stage.color == "red" and stage.icon == "circle-check" for stage in reordered.stages)
    assert TicketStages.model_validate_json(reordered.model_dump_json()) == reordered


def test_several_end_stages_keep_their_flags_and_outcomes():
    configuration = TicketStages(
        stages=[
            TicketStage(id="open", name="Open"),
            TicketStage(id="review", name="Review", outcome="cancelled"),
            TicketStage(id="merged", name="Merged", is_complete=True),
            TicketStage(id="cancelled", name="Cancelled", is_complete=True, outcome="cancelled"),
        ]
    )
    assert [(stage.id, stage.is_complete, stage.outcome) for stage in configuration.stages] == [
        ("open", False, None),
        ("review", False, None),
        ("merged", True, "done"),
        ("cancelled", True, "cancelled"),
    ]
    stored = configuration.stored()
    assert all("outcome" not in stage for stage in stored["stages"])
    # An older server's model reads the stored document: no keys it doesn't know.
    assert set(stored["stages"][0]) == set(TicketStageDefinition.model_fields) | {"is_complete"}
    assert active_stage_ids(configuration.stages) == ["open", "review"]
    assert working_stage_ids(configuration.stages) == ["review"]
    assert end_stage_ids(configuration.stages) == ["merged", "cancelled"]
    assert last_active_stage_id(configuration.stages) == "review"


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        ([False, True, False, True], "end stages must come after every other stage"),
        ([True, False, True], "end stages must come after every other stage"),
        ([True, True, True], "the first stage can't be an end stage"),
    ],
)
def test_end_stages_come_after_the_active_ones(flags, message):
    stages = [
        TicketStage(id=f"stage-{index}", name=str(index), is_complete=flag)
        for index, flag in enumerate(flags)
    ]
    with pytest.raises(ValidationError, match=message):
        TicketStages(stages=stages)


@pytest.mark.parametrize("flagged", [0, 1])
def test_one_misplaced_end_flag_falls_back_to_the_last_stage(flagged):
    # Older clients send the stages back reordered with the old flag still on them.
    stages = [
        TicketStage(id=f"stage-{index}", name=str(index), is_complete=index == flagged)
        for index in range(3)
    ]
    configuration = TicketStages(stages=stages)
    assert end_stage_ids(configuration.stages) == ["stage-2"]


def test_outcomes_come_from_the_stage_then_from_config():
    stored = [
        {"id": "open", "name": "Open", "is_complete": False},
        {"id": "merged", "name": "Merged", "is_complete": True},
        {"id": "cancelled", "name": "Cancelled", "is_complete": True},
    ]
    config = {TICKET_OUTCOMES_CONFIG_KEY: {"cancelled": "cancelled", "open": "cancelled"}}
    assert configured_outcomes(config) == {"cancelled": "cancelled", "open": "cancelled"}
    assert configured_outcomes({TICKET_OUTCOMES_CONFIG_KEY: {"x": "other"}}) == {}
    assert stage_outcome(stored, "cancelled", config) == "cancelled"
    assert stage_outcome(stored, "merged", config) == "done"
    assert stage_outcome(stored, "open", config) is None
    assert done_stage_ids(stored, config) == ["merged"]
    assert done_stage_ids(stored) == ["merged", "cancelled"]
    filled = TicketStages.model_validate(with_configured_outcomes({"stages": stored}, config))
    assert [stage.outcome for stage in filled.stages] == [None, "done", "cancelled"]
    returned = [stage.model_dump() for stage in filled.stages]
    assert done_stage_ids(returned) == ["merged"]
    assert stage_outcome(returned, "cancelled") == "cancelled"


def test_the_review_stage_is_never_an_end_stage():
    stages = [
        TicketStage(id="open", name="Open"),
        TicketStage(id="review", name="Review"),
        TicketStage(id="merged", name="Merged review", is_complete=True),
        TicketStage(id="cancelled", name="Cancelled", is_complete=True),
    ]
    assert review_stage_id([stage.model_dump() for stage in stages]) == "review"
    with pytest.raises(ValidationError, match="not an end stage"):
        UpdateTicketStages(stages=stages, pinned_review_stage_id="merged")
    assert UpdateTicketStages(stages=stages, pinned_review_stage_id="review").sent_end_flags
    unflagged = [stage.model_dump(exclude={"is_complete"}) for stage in stages[:2]]
    assert not UpdateTicketStages.model_validate({"stages": unflagged}).sent_end_flags


@pytest.mark.parametrize(
    "appearance",
    [{"color": "#ff0000"}, {"color": "unknown"}, {"icon": "unknown"}, {"icon": "<svg />"}],
)
def test_stage_appearance_is_limited_to_supported_choices(appearance):
    with pytest.raises(ValidationError):
        TicketStage(id="custom", name="Custom", **appearance)


@pytest.mark.parametrize(
    "changes",
    [
        {"stages": []},
        {"stages": [{"id": "open", "name": "A"}, {"id": "open", "name": "B"}]},
        {"stages": [{"id": "open", "name": " New "}, {"id": "other", "name": "new"}]},
        {"stages": [{"id": "open", "name": " "}]},
        {"stages": [{"id": "open", "name": "x" * 61}]},
        {"stages": [{"id": "open", "name": "New", "instructions": "x" * 501}]},
        {"stages": [{"id": "../other", "name": "New"}]},
        {"stages": [{"id": "x" * 65, "name": "New"}]},
        {"stages": [{"id": f"stage-{index}", "name": str(index)} for index in range(21)]},
    ],
)
def test_stage_configuration_validation(changes):
    with pytest.raises(ValidationError):
        TicketStages.model_validate({**default_ticket_stages().model_dump(), **changes})


@pytest.mark.parametrize("moves", [{"open": "done"}, {"removed": "missing"}])
def test_stage_removal_targets_must_survive(moves):
    with pytest.raises(ValidationError):
        UpdateTicketStages(**default_ticket_stages().model_dump(), moves=moves)


def test_session_involvement_is_optional_bounded_and_only_changes_on_attach():
    assert LinkTicketSession(session_id="worker").involvement is None
    assert LinkTicketSession(session_id="worker", involvement=None).involvement is None
    assert (
        LinkTicketSession(session_id="worker", involvement=" Plan the work ").involvement
        == "Plan the work"
    )
    assert LinkTicketSession(session_id="worker", involvement="  ").involvement == ""
    assert LinkTicketSession(session_id="worker", action="remove").action == "remove"
    with pytest.raises(ValidationError):
        LinkTicketSession(session_id="worker", involvement="x" * 301)
    with pytest.raises(ValidationError, match="only valid"):
        LinkTicketSession(session_id="worker", action="remove", involvement="")


@pytest.mark.parametrize("suffix", ["", "/files", "?view=1#discussion"])
def test_pr_outputs_are_canonical(suffix):
    output = TicketOutput(
        type="pull_request", url="https://GIT.example.com/team/repo/pull/42" + suffix
    )
    assert output.url == "https://git.example.com/team/repo/pull/42"


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "https://user:pass@example.com/pull/1",
        "https://example.com/issues/1",
        "https://example.com/pull/0",
        "https://example.com/pull/1\n",
    ],
)
def test_invalid_outputs_are_rejected(url):
    with pytest.raises(ValidationError):
        TicketOutput(type="pull_request", url=url)
