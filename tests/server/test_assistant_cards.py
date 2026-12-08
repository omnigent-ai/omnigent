"""Otto's approval card for ask-first writes, and the elicitation extras that carry it."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from omnigent.policies.types import ElicitationRequest
from omnigent.runtime.policies.approval import build_elicitation_request_event
from omnigent.server.assistant_cards import (
    ASSISTANT_CARD_TOOLS,
    assistant_card_extras,
    build_assistant_card,
)

_PROJECT_ID = "0123456789abcdef0123456789abcdef"


@dataclass
class _Project:
    id: str
    name: str


@dataclass
class _Projects:
    """Answers ``get_for_access`` for the projects it holds, like the project store."""

    projects: dict[str, _Project]

    def get_for_access(self, keys: list[str]) -> dict[str, _Project]:
        return {key: self.projects[key] for key in keys if key in self.projects}


class _FailingProjects:
    def get_for_access(self, keys: list[str]) -> dict[str, _Project]:
        raise RuntimeError("store unavailable")


@dataclass
class _Session:
    title: str | None


@dataclass
class _Sessions:
    sessions: dict[str, _Session]

    def get_conversation(self, session_id: str) -> _Session | None:
        return self.sessions.get(session_id)


class _FailingSessions:
    def get_conversation(self, session_id: str) -> None:
        raise RuntimeError("store unavailable")


def _card(tool: str, arguments: dict[str, Any], **stores: Any) -> dict[str, Any]:
    return build_assistant_card(
        tool,
        arguments,
        project_store=stores.get("projects"),
        conversation_store=stores.get("sessions"),
        factory=stores.get("factory"),
    )


def test_every_argument_becomes_a_field_in_the_order_sent() -> None:
    arguments = {
        "project": _PROJECT_ID,
        "title": "Fix the export",
        "description": "Rows drop on page two.",
        "labels": [{"key": "kind", "value": "bug"}, {"key": "triage"}],
        "requested_by": "serena-test Lead",
    }

    card = _card("assistant_ticket_create", arguments)

    assert [field["key"] for field in card["fields"]] == list(arguments)
    labels = next(field for field in card["fields"] if field["key"] == "labels")
    assert labels == {
        "key": "labels",
        "label": "Labels",
        "value": ["kind: bug", "triage"],
    }
    assert card["version"] == 1
    assert card["tool"] == "assistant_ticket_create"
    assert card["action"] == "ticket_create"
    assert card["title"] == "File ticket"
    assert card["requested_by"] == "serena-test Lead"


def test_the_card_arguments_are_the_call_arguments_unchanged() -> None:
    arguments = {"name": "Docs refresh", "labels": [{"key": "area"}]}

    card = _card("assistant_project_create", arguments)
    arguments["name"] = "changed after the card was built"

    assert card["arguments"] == {"name": "Docs refresh", "labels": [{"key": "area"}]}
    assert card["project"] is None
    assert card["items"] == []
    assert card["requested_by"] is None


def test_a_known_project_is_named_on_the_card_with_its_board() -> None:
    projects = _Projects({_PROJECT_ID: _Project(_PROJECT_ID, "Docs")})

    card = _card(
        "assistant_ticket_update", {"project": _PROJECT_ID, "ticket_id": "t1"}, projects=projects
    )

    assert card["project"] == {"id": _PROJECT_ID, "name": "Docs", "board": "tickets"}
    assert card["action"] == "ticket_update"


def test_an_unknown_project_keeps_the_id_and_drops_no_field() -> None:
    arguments = {"project": _PROJECT_ID, "ticket_id": "t1", "title": "New"}

    card = _card("assistant_ticket_update", arguments, projects=_Projects({}))

    assert card["project"] == {"id": _PROJECT_ID, "name": None, "board": None}
    assert [field["key"] for field in card["fields"]] == ["project", "ticket_id", "title"]


def test_a_failing_project_lookup_still_shows_the_id() -> None:
    card = _card(
        "assistant_ticket_create",
        {"project": _PROJECT_ID, "title": "Still here"},
        projects=_FailingProjects(),
    )

    assert card["project"] == {"id": _PROJECT_ID, "name": None, "board": None}
    assert len(card["fields"]) == 2


def test_archive_lists_every_session_with_its_title_or_its_id() -> None:
    sessions = _Sessions(
        {
            "s1": _Session("Refund spike"),
            "s2": _Session(None),
        }
    )

    card = _card(
        "assistant_sessions_archive",
        {"session_ids": ["s1", "s2", "s3"]},
        sessions=sessions,
    )

    assert card["items"] == [
        {"id": "s1", "title": "Refund spike"},
        {"id": "s2", "title": "s2"},
        {"id": "s3", "title": "s3"},
    ]
    assert card["fields"] == [
        {"key": "session_ids", "label": "Sessions", "value": ["s1", "s2", "s3"]}
    ]
    assert card["action"] == "sessions_archive"


def test_a_failing_session_lookup_falls_back_to_the_id() -> None:
    card = _card(
        "assistant_sessions_archive",
        {"session_ids": ["s1"]},
        sessions=_FailingSessions(),
    )

    assert card["items"] == [{"id": "s1", "title": "s1"}]


def test_a_card_is_built_for_each_gated_tool_and_for_no_other() -> None:
    assert set(ASSISTANT_CARD_TOOLS) == {
        "assistant_project_create",
        "assistant_ticket_create",
        "assistant_ticket_update",
        "assistant_role_session_open",
        "assistant_sessions_archive",
        "assistant_sign_off",
        "assistant_answer_prompt",
        "assistant_mandate_proposal",
        "assistant_session_mode",
    }
    assert assistant_card_extras(None, "assistant_flag", {"reason": "x"}) is None
    assert assistant_card_extras(None, "sys_session_list", {}) is None
    assert assistant_card_extras(None, None, {}) is None  # type: ignore[arg-type]
    assert assistant_card_extras(None, "assistant_project_create", "not-an-object") is None


def test_extras_wrap_the_card_under_assistant_card() -> None:
    extras = assistant_card_extras(None, "assistant_project_create", {"name": "Docs"})

    assert extras is not None
    assert extras["assistant_card"]["tool"] == "assistant_project_create"
    assert extras["assistant_card"]["arguments"] == {"name": "Docs"}


def _ask(arguments_preview: str = "{}") -> ElicitationRequest:
    return ElicitationRequest(
        message="Otto needs your approval",
        phase="tool_call",
        policy_names=["ask_first_writes"],
        content_preview=arguments_preview[:1024],
    )


def test_an_elicitation_carries_the_uncapped_card_next_to_the_truncated_preview() -> None:
    long_title = "t" * 3000
    card = _card("assistant_ticket_create", {"project": _PROJECT_ID, "title": long_title})

    event = build_elicitation_request_event(
        "elicit_1", _ask("x" * 5000), extras={"assistant_card": card}
    )

    params = event["params"]
    assert params["content_preview"] == "x" * 1024
    assert params["assistant_card"]["arguments"]["title"] == long_title
    assert params["assistant_card"]["fields"][1]["value"] == long_title


def test_an_elicitation_without_extras_is_unchanged() -> None:
    event = build_elicitation_request_event("elicit_2", _ask())

    assert "assistant_card" not in event["params"]


def test_an_extra_that_clashes_with_a_standard_param_is_refused() -> None:
    with pytest.raises(ValueError, match="clash"):
        build_elicitation_request_event("elicit_3", _ask(), extras={"content_preview": "replaced"})
