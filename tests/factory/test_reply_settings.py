"""Stored reply settings read as the effective values that views and Slack senders use."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.factory.beta.reply_settings import (
    ReplySettings,
    reply_settings,
    stored_reply_settings,
)
from omnigent.factory.managed_tasks import PROVIDERS, SLACK
from omnigent.factory.team import FactoryTeam

JIRA = PROVIDERS["jira"]
TEAM = FactoryTeam("team-1", "principal-1", "host-1")
OFF = ReplySettings(False, False, False)
ALLOW_ONLY = ReplySettings(True, False, False)


@pytest.mark.parametrize(
    ("provider", "stored", "expected"),
    [
        pytest.param(SLACK, {}, ReplySettings(True, False, True), id="missing-allow-is-on"),
        pytest.param(
            SLACK,
            {"ask_ticket_link": True, "reply_as_bot": False},
            ReplySettings(True, True, False),
            id="ask-and-bot-independent",
        ),
        pytest.param(
            SLACK, {"allow_lead_reply": False, "ask_ticket_link": True}, OFF, id="ask-needs-allow"
        ),
        pytest.param(SLACK, {"allow_lead_reply": None}, OFF, id="allow-null-is-off"),
        pytest.param(SLACK, {"allow_lead_reply": "true"}, OFF, id="allow-string-is-off"),
        pytest.param(SLACK, {"allow_lead_reply": 1}, OFF, id="allow-one-is-off"),
        pytest.param(
            SLACK,
            {"ask_ticket_link": "true", "reply_as_bot": None},
            ALLOW_ONLY,
            id="non-boolean-ask-and-bot-off",
        ),
        pytest.param(SLACK, ["allow_lead_reply"], OFF, id="a-list"),
        pytest.param(JIRA, {"reply_as_bot": True}, ALLOW_ONLY, id="jira-never-posts-as-bot"),
    ],
)
def test_reply_settings(provider: Any, stored: Any, expected: ReplySettings) -> None:
    assert reply_settings(provider, stored) == expected


def test_stored_reply_settings_saves_what_the_reader_reads() -> None:
    assert stored_reply_settings(SLACK, {}) == {
        "allow_lead_reply": True,
        "ask_ticket_link": False,
        "reply_as_bot": True,
    }
    assert stored_reply_settings(
        SLACK, {"allow_lead_reply": False, "ask_ticket_link": True, "post_as_bot": True}
    ) == {"allow_lead_reply": False, "ask_ticket_link": False, "reply_as_bot": False}
    assert stored_reply_settings(SLACK, {"post_as_bot": False})["reply_as_bot"] is False
    # Rule bodies can't carry Post as @omni; a provider without a bot never stores it.
    assert stored_reply_settings(JIRA, {"ask_ticket_link": True, "post_as_bot": True}) == {
        "allow_lead_reply": True,
        "ask_ticket_link": True,
    }


@pytest.mark.parametrize(
    ("provider", "stored", "expected"),
    [
        pytest.param(
            SLACK, {"reply_as_bot": False}, ReplySettings(True, False, True), id="bot-forced-on"
        ),
        pytest.param(
            SLACK, {"allow_lead_reply": False}, ReplySettings(False, False, True), id="even-off"
        ),
        pytest.param(JIRA, {}, ALLOW_ONLY, id="no-bot-sender-no-bot"),
    ],
)
def test_a_team_projects_lead_always_posts_as_the_bot(
    provider: Any, stored: Any, expected: ReplySettings
) -> None:
    assert reply_settings(provider, stored, team=TEAM) == expected
    requested = {"post_as_bot": False}
    stored_as = stored_reply_settings(SLACK, requested, team=TEAM)
    assert stored_as["reply_as_bot"] is True
