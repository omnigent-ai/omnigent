"""Field bounds on the scheduled-task requests, checked before any route logic."""

from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from omnigent.errors import OmnigentError
from omnigent.server.routes.scheduled_tasks import (
    _DETAILS_WITHOUT_WORKFLOW_MSG,
    _PROMPT_OR_WORKFLOW_MSG,
    _PROMPT_WITH_WORKFLOW_MSG,
    CreateScheduledTaskRequest,
    UpdateScheduledTaskRequest,
    _new_task_max_retries,
    _resolve_create_timezone,
)
from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_BODY = {
    "name": "reminder",
    "prompt": "ping",
    "rrule": "FREQ=DAILY;BYHOUR=9",
    "agent_id": "ag_1",
}


def test_omitted_timezone_keeps_the_documented_utc_default() -> None:
    assert CreateScheduledTaskRequest(**_BODY).timezone == "UTC"
    timezone_schema = CreateScheduledTaskRequest.model_json_schema()["properties"]["timezone"]
    assert timezone_schema["default"] == "UTC"


@pytest.mark.parametrize(
    ("fields", "recorded", "expected"),
    [
        ({}, "America/Chicago", "UTC"),
        ({"timezone": None}, "America/Chicago", "America/Chicago"),
        ({"timezone": None}, None, "UTC"),
        ({"timezone": "UTC"}, "America/Chicago", "UTC"),
        ({"timezone": "Asia/Tokyo"}, "America/Chicago", "Asia/Tokyo"),
    ],
    ids=["legacy-omission", "opt-in", "no-preference", "explicit-utc", "explicit-zone"],
)
def test_timezone_selection_requires_explicit_opt_in(
    fields: dict[str, str | None], recorded: str | None, expected: str
) -> None:
    store = Mock(spec=ScheduledTaskStore)
    store.get_default_timezone.return_value = recorded
    request = CreateScheduledTaskRequest(**{**_BODY, **fields})

    assert _resolve_create_timezone(request, store, "owner@example.com") == expected
    if "timezone" in fields and fields["timezone"] is None:
        store.get_default_timezone.assert_called_once_with("owner@example.com")
    else:
        store.get_default_timezone.assert_not_called()


# 253402300800 is one second past 9999-12-31T23:59:59Z, the last one datetime formats.
@pytest.mark.parametrize("first_run_at", [0, 253402300800])
def test_out_of_range_first_run_at_is_rejected(first_run_at: int) -> None:
    # Rejected before any datetime formatting in the route can overflow.
    with pytest.raises(ValidationError, match="first_run_at"):
        CreateScheduledTaskRequest(**_BODY, first_run_at=first_run_at)


def test_last_formattable_first_run_at_is_accepted() -> None:
    assert CreateScheduledTaskRequest(**_BODY, first_run_at=253402300799).first_run_at == (
        253402300799
    )


@pytest.mark.parametrize("max_retries", [-1, 6])
def test_max_retries_outside_its_bounds_is_rejected(max_retries: int) -> None:
    with pytest.raises(ValidationError, match="max_retries"):
        CreateScheduledTaskRequest(**_BODY, max_retries=max_retries)
    with pytest.raises(ValidationError, match="max_retries"):
        UpdateScheduledTaskRequest(max_retries=max_retries)


@pytest.mark.parametrize("max_retries", [0, 5])
def test_max_retries_at_its_bounds_is_accepted(max_retries: int) -> None:
    assert CreateScheduledTaskRequest(**_BODY, max_retries=max_retries).max_retries == max_retries
    assert UpdateScheduledTaskRequest(max_retries=max_retries).max_retries == max_retries


_REMINDER = {
    "rrule": "FREQ=YEARLY;BYMONTH=3;BYMONTHDAY=14;BYHOUR=9;BYMINUTE=30;COUNT=1",
    "session_mode": "continue",
    "session_id": "conv_1",
    "kind": "reminder",
}


_TRIGGER = {
    "prompt": "This automation watches GitHub and starts one Omnigent session for each issue.",
    "session_mode": "continue",
}


def _server(*, retries: bool) -> SimpleNamespace:
    """A request to a server that has, or lacks, automation retries."""
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(automation_retries_enabled=retries))
    )


@pytest.mark.parametrize(
    ("retries", "fields", "saved"),
    [
        (True, {}, 2),
        # An explicit 0 turns the default down, and any other count replaces it.
        (True, {"max_retries": 0}, 0),
        (True, {"max_retries": 4}, 4),
        # Continuing one session doesn't make an automation a trigger.
        (True, {"session_mode": "continue"}, 2),
        # A trigger polls again within minutes, and a reminder is completed without a
        # retry, unless the create asks for some.
        (True, _TRIGGER, 0),
        (True, {**_TRIGGER, "max_retries": 3}, 3),
        (True, _REMINDER, 0),
        (True, {**_REMINDER, "max_retries": 1}, 1),
        # A server without retries saves none.
        (False, {}, 0),
        (False, {"max_retries": 0}, 0),
    ],
    ids=[
        "left_out",
        "turned_off",
        "chosen",
        "continued_session_left_out",
        "trigger_left_out",
        "trigger_chosen",
        "reminder_left_out",
        "reminder_chosen",
        "no_retries_left_out",
        "no_retries_turned_off",
    ],
)
def test_a_new_task_gets_default_retries_only_as_a_scheduled_automation_that_leaves_them_out(
    retries: bool, fields: dict[str, object], saved: int
) -> None:
    body = CreateScheduledTaskRequest(**{**_BODY, **fields})
    assert _new_task_max_retries(_server(retries=retries), body) == saved


def test_a_new_task_is_refused_retries_the_server_does_not_have() -> None:
    body = CreateScheduledTaskRequest(**_BODY, max_retries=1)
    with pytest.raises(OmnigentError, match="max_retries needs automation retries"):
        _new_task_max_retries(_server(retries=False), body)


_ONE_TIME = "FREQ=YEARLY;BYMONTH=11;BYMONTHDAY=14;BYHOUR=15;BYMINUTE=0;BYSECOND=0;COUNT=1"


def test_tasks_are_automations_unless_marked() -> None:
    assert CreateScheduledTaskRequest(**_BODY).kind == "automation"


def test_a_reminder_is_a_one_time_message_into_a_given_session() -> None:
    body = {**_BODY, "rrule": _ONE_TIME, "session_mode": "continue", "session_id": "conv_1"}
    assert CreateScheduledTaskRequest(**body, kind="reminder").kind == "reminder"


@pytest.mark.parametrize(
    "fields",
    [
        {"session_mode": "continue", "session_id": "conv_1"},
        {"rrule": _ONE_TIME, "session_mode": "continue"},
    ],
    ids=["recurring", "no_session"],
)
def test_a_reminder_that_does_not_fit_is_rejected(fields: dict[str, str]) -> None:
    with pytest.raises(ValidationError, match="kind 'reminder' needs"):
        CreateScheduledTaskRequest(**{**_BODY, **fields}, kind="reminder")


def test_an_unknown_kind_is_rejected() -> None:
    with pytest.raises(ValidationError, match="kind"):
        CreateScheduledTaskRequest(**_BODY, kind="trigger")


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"workflow_id": "0123456789abcdef0123456789abcdef"}, _PROMPT_WITH_WORKFLOW_MSG),
        ({"workflow_details": "Only bugs"}, _DETAILS_WITHOUT_WORKFLOW_MSG),
        ({"prompt": None}, _PROMPT_OR_WORKFLOW_MSG),
    ],
    ids=["prompt-with-workflow", "details-without-workflow", "neither"],
)
def test_a_create_names_either_a_prompt_or_a_workflow(
    fields: dict[str, object], message: str
) -> None:
    with pytest.raises(ValidationError, match=re.escape(message)):
        CreateScheduledTaskRequest(**{**_BODY, **fields})
