"""The person's rules for Otto's suggestions, and snoozed or dismissed suggestions.

Writes run against the real profile store; ``suppressed`` reads the settings document they write.
"""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.assistant_rules import (
    add_rule,
    delete_rule,
    edit_rule,
    rules_view,
    set_suggestion_state,
    suppressed,
)
from omnigent.server.assistant_settings import (
    MAX_RULES,
    MAX_SUGGESTION_STATES,
    parse_suggestion_id,
    suggestion_id,
    validate_rule_body,
    validate_rule_edit,
    validate_rule_id,
)
from omnigent.stores.assistant_profile_store import AssistantProfileStore

_OWNER = "alice@example.com"
_NOW = 2_000_000


@pytest.fixture()
def profiles(db_uri: str) -> AssistantProfileStore:
    return AssistantProfileStore(db_uri)


def _rule(**fields: Any) -> dict[str, str | None]:
    return validate_rule_body({"text": "Less like this", **fields})


def _suppressed(profiles: AssistantProfileStore, **trigger: Any) -> bool:
    fields = {"kind": "ask_waiting", "subject": "T-12", "project_id": "p1", **trigger}
    return suppressed(profiles.get_settings(_OWNER), now=_NOW, **fields)


def test_a_suggestion_id_is_its_trigger_and_round_trips() -> None:
    assert suggestion_id("ask_waiting", "T-12", "ab12") == "ask_waiting:T-12"
    assert parse_suggestion_id("ask_waiting:T-12") == ("ask_waiting", "T-12")
    # Without a subject it gets a token that no trigger can name.
    assert suggestion_id("brief", None, "ab12") == "brief:~ab12"
    assert parse_suggestion_id("brief:~ab12") == ("brief", None)


@pytest.mark.parametrize(
    "value", ["", "ask_waiting", "unknown:T-1", "ask_waiting:", "ask_waiting:a b", 5, "x" * 200]
)
def test_an_unknown_suggestion_id_is_refused(value: object) -> None:
    with pytest.raises(OmnigentError) as caught:
        parse_suggestion_id(value)
    assert caught.value.code == ErrorCode.INVALID_INPUT


@pytest.mark.parametrize(
    "body",
    [
        {"text": ""},
        {"text": "x" * 201},
        {"text": "ok", "trigger_kind": "everything"},
        {"text": "ok", "project_id": "has space"},
        {"text": "ok", "from_suggestion": "nope"},
        {"text": "ok", "extra": True},
        ["text"],
    ],
)
def test_a_bad_rule_is_refused(body: object) -> None:
    with pytest.raises(OmnigentError) as caught:
        validate_rule_body(body)
    assert caught.value.code == ErrorCode.INVALID_INPUT


def test_a_rule_keeps_the_persons_words_on_one_line() -> None:
    assert validate_rule_body({"text": "  Less about\n the nightly sync  "})["text"] == (
        "Less about the nightly sync"
    )
    assert validate_rule_edit({"text": "Only approvals"}) == "Only approvals"
    with pytest.raises(OmnigentError) as caught:
        validate_rule_id("../r_1")
    assert caught.value.code == ErrorCode.NOT_FOUND


def test_a_rule_for_a_kind_or_a_project_stops_matching_triggers(
    profiles: AssistantProfileStore,
) -> None:
    add_rule(profiles, _OWNER, _rule(trigger_kind="automation_failing"), now=_NOW)
    assert _suppressed(profiles, kind="automation_failing", subject="t9") is True
    assert _suppressed(profiles) is False

    add_rule(profiles, _OWNER, _rule(text="Less about acme", project_id="p1"), now=_NOW)
    assert _suppressed(profiles) is True
    assert _suppressed(profiles, project_id="p2") is False

    both = add_rule(
        profiles, _OWNER, _rule(trigger_kind="session_waiting", project_id="p3"), now=_NOW
    )
    assert _suppressed(profiles, kind="session_waiting", project_id="p3") is True
    assert _suppressed(profiles, kind="session_waiting", project_id="p4") is False

    delete_rule(profiles, _OWNER, both["id"])
    assert _suppressed(profiles, kind="session_waiting", project_id="p3") is False


def test_a_free_text_rule_is_for_otto_to_read_not_a_filter(
    profiles: AssistantProfileStore,
) -> None:
    add_rule(profiles, _OWNER, _rule(text="Only tell me about approvals"), now=_NOW)

    assert _suppressed(profiles) is False
    assert rules_view(profiles.get_settings(_OWNER), _NOW)["rules"][0]["text"] == (
        "Only tell me about approvals"
    )


def test_the_same_rule_twice_is_kept_once_and_the_list_is_capped(
    profiles: AssistantProfileStore,
) -> None:
    first = add_rule(profiles, _OWNER, _rule(trigger_kind="sessions_idle"), now=_NOW)
    again = add_rule(profiles, _OWNER, _rule(trigger_kind="sessions_idle"), now=_NOW + 5)
    assert again["id"] == first["id"]

    for index in range(MAX_RULES - 1):
        add_rule(profiles, _OWNER, _rule(text=f"Rule {index}"), now=_NOW)
    with pytest.raises(OmnigentError) as caught:
        add_rule(profiles, _OWNER, _rule(text="One more"), now=_NOW)
    assert caught.value.code == ErrorCode.CONFLICT


def test_editing_a_rule_changes_only_its_words(profiles: AssistantProfileStore) -> None:
    rule = add_rule(profiles, _OWNER, _rule(project_id="p1"), now=_NOW)

    edited = edit_rule(profiles, _OWNER, rule["id"], "Nothing about acme", now=_NOW + 9)

    assert (edited["text"], edited["project_id"], edited["updated_at"]) == (
        "Nothing about acme",
        "p1",
        _NOW + 9,
    )
    with pytest.raises(OmnigentError) as caught:
        edit_rule(profiles, _OWNER, "r_000000000000", "x", now=_NOW)
    assert caught.value.code == ErrorCode.NOT_FOUND


def test_a_dismissed_or_snoozed_suggestion_stops_its_trigger(
    profiles: AssistantProfileStore,
) -> None:
    set_suggestion_state(
        profiles, _OWNER, "ask_waiting:T-12", state="dismissed", until=None, now=_NOW
    )
    assert _suppressed(profiles) is True
    assert _suppressed(profiles, subject="T-13") is False

    set_suggestion_state(
        profiles, _OWNER, "session_waiting:s1", state="snoozed", until=_NOW + 60, now=_NOW
    )
    assert _suppressed(profiles, kind="session_waiting", subject="s1") is True
    # The snooze ends, and the trigger nudges again.
    settings = profiles.get_settings(_OWNER)
    assert not suppressed(
        settings, kind="session_waiting", subject="s1", project_id=None, now=_NOW + 61
    )
    assert rules_view(settings, _NOW + 61)["suggestions"] == {
        "ask_waiting:T-12": {"state": "dismissed", "until": None}
    }


def test_suggestion_states_keep_only_the_newest(profiles: AssistantProfileStore) -> None:
    for index in range(MAX_SUGGESTION_STATES + 2):
        set_suggestion_state(
            profiles,
            _OWNER,
            f"ask_waiting:T-{index}",
            state="dismissed",
            until=None,
            now=_NOW + index,
        )

    states = rules_view(profiles.get_settings(_OWNER), _NOW)["suggestions"]
    assert len(states) == MAX_SUGGESTION_STATES
    assert "ask_waiting:T-0" not in states
    assert f"ask_waiting:T-{MAX_SUGGESTION_STATES + 1}" in states
