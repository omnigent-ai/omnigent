"""Otto's morning brief and nudges: when they ring, the daily cap, quiet hours and triggers.

The scheduling rules run as plain functions; the sweep runs against the real mailbox and
profile stores with a shared fake clock, and the nudge sources are fakes with explicit inputs.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.entities.assistant_mail import MailSender
from omnigent.entities.project_ticket import CreateTicket, TicketActor, UpdateTicket
from omnigent.server.assistant_rules import add_rule, delete_rule, set_suggestion_state
from omnigent.server.assistant_settings import (
    DEFAULT_NOTIFICATIONS,
    NOTIFICATIONS_KEY,
    merge_notifications,
    validate_notifications,
    validate_rule_body,
)
from omnigent.server.assistant_suggestions import (
    BRIEF_TEXT,
    DAILY_CAPS,
    AssistantSuggestions,
    FailingAutomation,
    automation_nudges,
    brief_time,
    build_assistant_suggestions,
    idle_sessions_nudge,
    is_quiet_time,
    needs_you_nudges,
    next_working_time,
    place_nudge,
)
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.needs_you import APPROVAL, BLOCKED, DECISION, NeedsYouItem
from omnigent.stores.assistant_mail_store import AssistantMailStore
from omnigent.stores.assistant_profile_store import AssistantProfileStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.project_ticket_store import ProjectTicketStore

_OWNER = "alice@example.com"
_OTTO = "a" * 32
_LEAD = "1" * 32
_HOURS = {"enabled": True, "start_hour": 9, "end_hour": 18, "timezone": "UTC"}


def _at(day: int, hour: int, minute: int = 0, zone: str = "UTC") -> int:
    """Epoch seconds in December 2026, where the 2nd is a Wednesday and the 7th a Monday."""
    return int(datetime(2026, 12, day, hour, minute, tzinfo=ZoneInfo(zone)).timestamp())


# The same cases the client's isQuietTime is tested with, at half past each hour.
@pytest.mark.parametrize(
    ("hours", "day", "hour", "quiet"),
    [
        (_HOURS, 2, 10, False),
        (_HOURS, 2, 8, True),
        (_HOURS, 2, 18, True),
        (_HOURS, 5, 12, True),
        (_HOURS, 6, 12, True),
        ({**_HOURS, "start_hour": 22, "end_hour": 6}, 2, 23, False),
        ({**_HOURS, "start_hour": 22, "end_hour": 6}, 2, 3, False),
        ({**_HOURS, "start_hour": 22, "end_hour": 6}, 2, 12, True),
        # Monday 03:00 is the tail of Sunday's shift; Saturday 03:00 is Friday's.
        ({**_HOURS, "start_hour": 22, "end_hour": 6}, 7, 3, True),
        ({**_HOURS, "start_hour": 22, "end_hour": 6}, 5, 3, False),
        ({**_HOURS, "enabled": False}, 5, 3, False),
        ({**_HOURS, "start_hour": 9, "end_hour": 9}, 2, 3, False),
        ({**_HOURS, "start_hour": 9, "end_hour": 9}, 5, 12, True),
        ({**_HOURS, "timezone": "America/New_York"}, 2, 15, False),
        ({**_HOURS, "timezone": "America/New_York"}, 2, 13, True),
        ({**_HOURS, "timezone": "America/New_York"}, 5, 1, True),
        ({**_HOURS, "timezone": None}, 2, 10, False),
    ],
)
def test_quiet_time_follows_the_clients_rule(
    hours: dict[str, Any], day: int, hour: int, quiet: bool
) -> None:
    assert is_quiet_time(hours, _at(day, hour, 30)) is quiet


def test_quiet_time_ends_at_the_next_working_quarter_hour() -> None:
    assert next_working_time(_HOURS, _at(2, 10, 30)) == _at(2, 10, 30)
    assert next_working_time(_HOURS, _at(2, 8, 20)) == _at(2, 9)
    # Friday evening waits for Monday morning.
    assert next_working_time(_HOURS, _at(4, 18, 30)) == _at(7, 9)
    assert next_working_time({**_HOURS, "enabled": False}, _at(5, 3)) == _at(5, 3)


def test_the_brief_is_weekdays_at_eight_in_the_persons_zone() -> None:
    assert brief_time("UTC", _at(2, 7)) == _at(2, 8)
    # A brief missed by a few hours still goes out; one missed by most of the day doesn't.
    assert brief_time("UTC", _at(2, 11, 59)) == _at(2, 8)
    assert brief_time("UTC", _at(2, 12)) == _at(3, 8)
    assert brief_time("UTC", _at(4, 13)) == _at(7, 8)
    assert brief_time("America/New_York", _at(2, 12)) == _at(2, 8, zone="America/New_York")
    assert brief_time("UTC", _at(2, 8), late_seconds=0) == _at(3, 8)


def _notifications(dial: str = "normal", **quiet: Any) -> dict[str, Any]:
    return {**DEFAULT_NOTIFICATIONS, "suggestions": dial, "quiet_hours": {**_HOURS, **quiet}}


def test_a_nudge_rings_now_in_working_hours_and_when_they_start_otherwise() -> None:
    def rings(since: int, until: int) -> set[int]:
        return set()

    assert place_nudge(now=_at(2, 10), notifications=_notifications(), ring_times=rings) == (
        _at(2, 10),
        False,
    )
    assert place_nudge(now=_at(2, 20), notifications=_notifications(), ring_times=rings) == (
        _at(3, 9),
        False,
    )
    assert place_nudge(now=_at(5, 12), notifications=_notifications(), ring_times=rings) == (
        _at(7, 9),
        False,
    )


@pytest.mark.parametrize("dial", sorted(DAILY_CAPS))
def test_past_the_daily_cap_a_nudge_rides_the_next_brief(dial: str) -> None:
    taken: set[int] = set()

    def rings(since: int, until: int) -> set[int]:
        return {time for time in taken if since <= time < until}

    placed = []
    # One nudge an hour from 09:00; the day's brief at 08:00 is always one of the rings.
    for hour in range(9, 18):
        deliver_at, with_brief = place_nudge(
            now=_at(2, hour), notifications=_notifications(dial), ring_times=rings
        )
        taken.add(deliver_at)
        placed.append((deliver_at, with_brief))

    alone = [deliver_at for deliver_at, with_brief in placed if not with_brief]
    assert len(alone) == min(DAILY_CAPS[dial] - 1, 9)
    assert {deliver_at for deliver_at, with_brief in placed if with_brief} <= {_at(3, 8)}


def test_nudges_found_together_share_one_ring() -> None:
    taken: set[int] = set()
    for _ in range(5):
        deliver_at, _with_brief = place_nudge(
            now=_at(2, 10),
            notifications=_notifications("quiet", enabled=False),
            ring_times=lambda since, until: {t for t in taken if since <= t < until},
        )
        taken.add(deliver_at)
    # Quiet allows one ring a day, the brief's, so they all wait for Thursday's.
    assert taken == {_at(3, 8)}


def _item(kind: str, waited_hours: float, *, item_id: str = "i1") -> NeedsYouItem:
    return NeedsYouItem(
        id=item_id,
        kind=kind,
        title="Choose a branch base",
        where="serena-test · T-12",
        waiting_since=_at(2, 10) - int(waited_hours * 3600),
        href="/projects/p/tickets/T-12",
        project=None,
        refs={"ticket_id": "T-12"},
    )


def test_needs_you_nudges_fire_after_a_day_for_decisions_and_two_hours_when_blocked() -> None:
    now = _at(2, 10)
    assert needs_you_nudges([_item(DECISION, 23.5), _item(BLOCKED, 1.5)], now) == []
    assert needs_you_nudges([_item(APPROVAL, 72)], now) == []

    decision, blocked = needs_you_nudges(
        [_item(DECISION, 26, item_id="d"), _item(BLOCKED, 3, item_id="b")], now
    )
    assert decision.key == "decision:d"
    assert (decision.kind, decision.subject) == ("ask_waiting", "T-12")
    assert decision.row_text().endswith("(trigger: ask_waiting, subject T-12)")
    assert decision.text.startswith("A decision has waited 26 hours")
    assert "serena-test · T-12" in decision.text
    assert decision.refs == [{"ticket": "T-12"}]
    assert blocked.key == "blocked:b"
    assert blocked.kind == "session_waiting"
    assert "blocked on the person's reply for 3 hours" in blocked.text


def test_an_automation_nudges_after_two_failed_runs_in_a_row() -> None:
    def automation(*statuses: str) -> FailingAutomation:
        return FailingAutomation("t1", "Nightly sync", "run9", statuses)

    assert automation_nudges([automation("failed", "succeeded")]) == []
    assert automation_nudges([automation("failed")]) == []
    (nudge,) = automation_nudges([automation("failed", "failed", "succeeded")])
    # Keyed by the newest run, so a fresh pair of failures nudges again.
    assert nudge.key == "automation:t1:run9"
    assert "Nightly sync" in nudge.text


def test_idle_sessions_nudge_at_most_once_a_week() -> None:
    assert idle_sessions_nudge(0, _at(2, 10)) == []
    (monday,) = idle_sessions_nudge(3, _at(7, 10))
    (friday,) = idle_sessions_nudge(4, _at(11, 10))
    assert monday.key == friday.key
    assert idle_sessions_nudge(3, _at(14, 10))[0].key != monday.key
    assert monday.text.startswith("3 sessions have been idle")


class _Clock:
    def __init__(self, now: int) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


@dataclass
class _Sources:
    """What the nudge sources return; ``broken`` makes the Needs-you read fail."""

    needs_you: list[NeedsYouItem] = field(default_factory=list)
    automations: list[FailingAutomation] = field(default_factory=list)
    idle: int = 0
    broken: bool = False

    def read_needs_you(self, owner: str, now: int) -> list[NeedsYouItem]:
        del owner, now
        if self.broken:
            raise RuntimeError("needs-you read failed")
        return self.needs_you

    def read_automations(self, owner: str) -> list[FailingAutomation]:
        del owner
        return self.automations

    def count_idle(self, owner: str, before: int) -> int:
        del owner, before
        return self.idle


@pytest.fixture()
def clock() -> _Clock:
    return _Clock(_at(2, 7))


@pytest.fixture()
def store(db_uri: str, clock: _Clock) -> AssistantMailStore:
    return AssistantMailStore(db_uri, clock=clock)


@pytest.fixture()
def profiles(db_uri: str, clock: _Clock) -> AssistantProfileStore:
    profiles = AssistantProfileStore(db_uri, clock=clock)
    profiles.claim(_OWNER)
    profiles.bind(_OWNER, _OTTO)
    return profiles


@pytest.fixture()
def sources() -> _Sources:
    return _Sources()


@pytest.fixture()
def suggestions(
    store: AssistantMailStore, profiles: AssistantProfileStore, sources: _Sources, clock: _Clock
) -> AssistantSuggestions:
    return AssistantSuggestions(
        store,
        profiles,
        needs_you=sources.read_needs_you,
        automations=sources.read_automations,
        idle_sessions=sources.count_idle,
        clock=clock,
    )


def _rows(store: AssistantMailStore, kind: str, owner: str = _OWNER) -> list[Any]:
    """The owner's rows of *kind*, delivered or not, oldest first."""
    page, _ = store.activity(owner, limit=100, kinds=[kind])
    return list(reversed(page))


def _held_back(store: AssistantMailStore, clock: _Clock, text: str = "Deploy finished") -> int:
    """An agent message from yesterday afternoon that Otto didn't tell the person about."""
    now, clock.now = clock.now, _at(1, 15)
    try:
        sent = store.append_inbound(_OWNER, MailSender(session_id=_LEAD, name="acme Lead"), text)
        store.note_told(_OWNER, [sent.seq], status="not_told")
        return sent.seq
    finally:
        clock.now = now


def test_the_brief_is_written_just_before_eight_once_and_rings_at_eight(
    store: AssistantMailStore, suggestions: AssistantSuggestions, clock: _Clock
) -> None:
    _held_back(store, clock)
    store.read(_OWNER, since=store.read(_OWNER).next_since)
    suggestions.suggest_for(_OWNER)
    assert _rows(store, "brief") == []

    clock.now = _at(2, 7, 52)
    suggestions.suggest_for(_OWNER)
    clock.now = _at(2, 7, 57)
    suggestions.suggest_for(_OWNER)

    (brief,) = _rows(store, "brief")
    assert brief.deliver_at == _at(2, 8)
    assert brief.text.startswith(BRIEF_TEXT)
    assert store.doorbell(_OWNER).ring_due_at == _at(2, 8)
    assert store.read(_OWNER).mail == []
    clock.now = _at(2, 8)
    assert [mail.kind for mail in store.read(_OWNER).mail] == ["brief"]


def test_a_picked_zone_moves_the_brief_and_quiet_hours(
    store: AssistantMailStore,
    profiles: AssistantProfileStore,
    suggestions: AssistantSuggestions,
    sources: _Sources,
    clock: _Clock,
) -> None:
    # Settings sends only the zone when the person picks one.
    changes = validate_notifications({"quiet_hours": {"timezone": "America/New_York"}})
    profiles.update_settings(
        _OWNER,
        lambda settings: {**settings, NOTIFICATIONS_KEY: merge_notifications(settings, changes)},
    )
    _held_back(store, clock)
    sources.idle = 4
    # 07:57 UTC is 02:57 in New York: before working hours, and hours before its brief.
    clock.now = _at(2, 7, 57)
    suggestions.suggest_for(_OWNER)

    assert _rows(store, "brief") == []
    (nudge,) = _rows(store, "nudge")
    assert nudge.deliver_at == _at(2, 9, zone="America/New_York")
    clock.now = _at(2, 7, 57, zone="America/New_York")
    suggestions.suggest_for(_OWNER)
    (brief,) = _rows(store, "brief")
    assert brief.deliver_at == _at(2, 8, zone="America/New_York")


def test_open_needs_you_items_alone_get_a_weekday_brief_once(
    store: AssistantMailStore, suggestions: AssistantSuggestions, sources: _Sources, clock: _Clock
) -> None:
    sources.needs_you = [_item(DECISION, 5), _item(APPROVAL, 4, item_id="i2")]
    clock.now = _at(2, 7, 52)
    suggestions.suggest_for(_OWNER)
    clock.now = _at(2, 7, 57)
    suggestions.suggest_for(_OWNER)

    (brief,) = _rows(store, "brief")
    assert brief.deliver_at == _at(2, 8)
    assert brief.text.startswith(BRIEF_TEXT)
    assert "Needs-you items open now (2):" in brief.text
    assert "- decision, waiting 2h: Choose a branch base" in brief.text
    # Neither has waited long enough to nudge on its own.
    assert _rows(store, "nudge") == []


def test_the_brief_lists_reminders_due_later_that_day(
    store: AssistantMailStore, suggestions: AssistantSuggestions, clock: _Clock
) -> None:
    store.add_reminder(_OWNER, text="Call the vendor", deliver_at=_at(2, 15, 30))
    store.add_reminder(_OWNER, text="Renew the domain", deliver_at=_at(3, 9))
    clock.now = _at(2, 7, 57)
    suggestions.suggest_for(_OWNER)

    (brief,) = _rows(store, "brief")
    assert "Reminders due later today:\n- 15:30: Call the vendor" in brief.text
    assert "Renew the domain" not in brief.text


def test_a_reminder_on_another_day_alone_gets_no_brief(
    store: AssistantMailStore, suggestions: AssistantSuggestions, clock: _Clock
) -> None:
    store.add_reminder(_OWNER, text="Renew the domain", deliver_at=_at(3, 9))
    clock.now = _at(2, 7, 57)
    suggestions.suggest_for(_OWNER)

    assert _rows(store, "brief") == []


@pytest.mark.parametrize(
    ("auth_enabled", "project_owner"),
    [(True, RESERVED_USER_LOCAL), (False, None)],
    ids=["single-user runtime", "auth off"],
)
def test_the_local_owners_brief_lists_the_asks_their_needs_you_shows(
    db_uri: str,
    store: AssistantMailStore,
    profiles: AssistantProfileStore,
    clock: _Clock,
    auth_enabled: bool,
    project_owner: str | None,
) -> None:
    # A single-user runtime serves each request as "local", so its projects are local's.
    projects = SqlAlchemyProjectStore(db_uri)
    tickets = ProjectTicketStore(db_uri)
    project = projects.create(uuid4().hex, "Board", project_owner)
    worker = TicketActor(project_owner, uuid4().hex, uuid4().hex)
    ticket = tickets.create(project.id, CreateTicket(title="Pick a base branch"), worker)
    tickets.update(project.id, ticket["id"], UpdateTicket(labels=[{"key": "needs-human"}]), worker)
    profiles.claim(RESERVED_USER_LOCAL)
    profiles.bind(RESERVED_USER_LOCAL, "b" * 32)
    suggestions = build_assistant_suggestions(
        store,
        profiles,
        conversation_store=SqlAlchemyConversationStore(db_uri),
        project_store=projects,
        ticket_store=tickets,
        scheduled_task_store=None,
        factory=lambda: None,
        owner_scope=lambda _user: nullcontext(),
        sessions=lambda: SimpleNamespace(session_for=lambda _owner: None),
        auth_enabled=auth_enabled,
        clock=clock,
    )
    clock.now = _at(2, 7, 57)
    suggestions.suggest_for(RESERVED_USER_LOCAL)

    (brief,) = _rows(store, "brief", owner=RESERVED_USER_LOCAL)
    assert "Needs-you items open now (1):" in brief.text
    assert "Pick a base branch" in brief.text


def test_no_brief_when_there_is_nothing_for_it_to_cover(
    store: AssistantMailStore, suggestions: AssistantSuggestions, clock: _Clock
) -> None:
    told = store.append_inbound(_OWNER, MailSender(session_id=_LEAD), "Deploy finished")
    store.note_told(_OWNER, [told.seq], status="told")
    clock.now = _at(2, 7, 55)
    suggestions.suggest_for(_OWNER)
    # A message after the brief's time is for tomorrow's brief, not a late one today.
    clock.now = _at(2, 9)
    later = store.append_inbound(_OWNER, MailSender(session_id=_LEAD), "Later news")
    store.note_told(_OWNER, [later.seq], status="not_told")
    suggestions.suggest_for(_OWNER)

    assert _rows(store, "brief") == []


def test_no_brief_on_a_weekend(
    store: AssistantMailStore, suggestions: AssistantSuggestions, clock: _Clock
) -> None:
    clock.now = _at(5, 7, 55)
    suggestions.suggest_for(_OWNER)

    assert _rows(store, "brief") == []


def test_the_brief_lists_agent_messages_otto_held_back_since_the_last_one(
    store: AssistantMailStore, suggestions: AssistantSuggestions, clock: _Clock
) -> None:
    lead = MailSender(session_id=_LEAD, name="acme Lead")
    clock.now = _at(1, 7)  # before Tuesday's brief, so not since the last one
    store.append_inbound(_OWNER, lead, "Old news")
    clock.now = _at(1, 15)
    told = store.append_inbound(_OWNER, lead, "Deploy finished\nall green")
    untold = store.append_inbound(_OWNER, lead, "The sync failed again\nlog attached")
    store.note_told(_OWNER, [told.seq], status="told")

    clock.now = _at(2, 7, 55)
    suggestions.suggest_for(_OWNER)

    (brief,) = _rows(store, "brief")
    assert brief.text.startswith(BRIEF_TEXT)
    assert f"mail_seq {untold.seq}, from acme Lead: The sync failed again" in brief.text
    assert "Deploy finished" not in brief.text
    assert "Old news" not in brief.text
    assert "log attached" not in brief.text


def test_a_nudge_is_written_once_per_source(
    store: AssistantMailStore,
    suggestions: AssistantSuggestions,
    sources: _Sources,
    clock: _Clock,
) -> None:
    sources.needs_you = [_item(DECISION, 30)]
    clock.now = _at(2, 10)
    suggestions.suggest_for(_OWNER)
    clock.now = _at(2, 11)
    suggestions.suggest_for(_OWNER)

    (nudge,) = _rows(store, "nudge")
    assert nudge.deliver_at == _at(2, 10)
    assert nudge.refs == [{"ticket": "T-12"}]


def test_a_nudge_past_the_cap_shares_the_next_briefs_ring(
    store: AssistantMailStore,
    profiles: AssistantProfileStore,
    suggestions: AssistantSuggestions,
    sources: _Sources,
    clock: _Clock,
) -> None:
    profiles.update_settings(
        _OWNER, lambda settings: {**settings, "notifications": {"suggestions": "quiet"}}
    )
    sources.automations = [FailingAutomation("t1", "Nightly sync", "run9", ["failed", "failed"])]
    clock.now = _at(2, 10)
    suggestions.suggest_for(_OWNER)

    (nudge,) = _rows(store, "nudge")
    assert nudge.deliver_at == _at(3, 8)
    clock.now = _at(3, 7, 55)
    suggestions.suggest_for(_OWNER)
    assert [row.deliver_at for row in _rows(store, "brief")][-1] == _at(3, 8)
    assert store.scheduled_ring_times(_OWNER, since=_at(3, 0), until=_at(4, 0)) == {_at(3, 8)}
    clock.now = _at(3, 8)
    assert {mail.kind for mail in store.read(_OWNER).mail} == {"brief", "nudge"}


def test_quiet_hours_hold_a_nudge_until_working_hours(
    store: AssistantMailStore, suggestions: AssistantSuggestions, sources: _Sources, clock: _Clock
) -> None:
    sources.idle = 4
    clock.now = _at(2, 20)
    suggestions.suggest_for(_OWNER)

    (nudge,) = _rows(store, "nudge")
    assert nudge.deliver_at == _at(3, 9)
    assert store.read(_OWNER).mail == []


def test_a_failing_source_leaves_the_others_and_the_brief(
    store: AssistantMailStore, suggestions: AssistantSuggestions, sources: _Sources, clock: _Clock
) -> None:
    sources.broken = True
    sources.idle = 2
    _held_back(store, clock)
    clock.now = _at(2, 7, 55)
    suggestions.suggest_for(_OWNER)

    assert len(_rows(store, "brief")) == 1
    assert len(_rows(store, "nudge")) == 1


async def test_the_sweep_covers_everyone_with_an_otto_in_every_workspace(
    db_uri: str, store: AssistantMailStore, profiles: AssistantProfileStore, clock: _Clock
) -> None:
    with workspace_scope(7):
        profiles.claim("bob@example.com")
        profiles.bind("bob@example.com", "b" * 32)
        bob_says = store.append_inbound("bob@example.com", MailSender(session_id=_LEAD), "Hi")
        store.note_told("bob@example.com", [bob_says.seq], status="not_told")
    profiles.claim("carol@example.com")  # claimed but never bound: no Otto yet
    _held_back(store, clock)
    clock.now = _at(2, 7, 55)
    sweep = AssistantSuggestions(store, profiles, clock=clock)

    await sweep.sweep()
    clock.now = _at(2, 7, 56)
    await sweep.sweep()

    assert len(_rows(store, "brief")) == 1
    with workspace_scope(7):
        assert len(_rows(store, "brief", "bob@example.com")) == 1
    assert _rows(store, "brief", "carol@example.com") == []


def test_a_rule_for_a_trigger_stops_its_nudges_until_it_is_deleted(
    store: AssistantMailStore,
    profiles: AssistantProfileStore,
    suggestions: AssistantSuggestions,
    sources: _Sources,
    clock: _Clock,
) -> None:
    rule = add_rule(
        profiles,
        _OWNER,
        validate_rule_body(
            {"text": "Less about failing automations", "trigger_kind": "automation_failing"}
        ),
        now=clock.now,
    )
    sources.automations = [FailingAutomation("t1", "Nightly sync", "run9", ["failed", "failed"])]
    clock.now = _at(2, 10)
    suggestions.suggest_for(_OWNER)
    assert _rows(store, "nudge") == []

    delete_rule(profiles, _OWNER, rule["id"])
    suggestions.suggest_for(_OWNER)

    (nudge,) = _rows(store, "nudge")
    assert nudge.text.endswith("(trigger: automation_failing, subject t1)")


def test_a_dismissed_suggestion_stops_its_trigger_and_others_still_nudge(
    store: AssistantMailStore,
    profiles: AssistantProfileStore,
    suggestions: AssistantSuggestions,
    sources: _Sources,
    clock: _Clock,
) -> None:
    set_suggestion_state(
        profiles, _OWNER, "ask_waiting:T-12", state="dismissed", until=None, now=clock.now
    )
    sources.needs_you = [_item(DECISION, 30), _item(BLOCKED, 3, item_id="b")]
    clock.now = _at(2, 10)
    suggestions.suggest_for(_OWNER)

    (nudge,) = _rows(store, "nudge")
    assert "blocked on the person's reply" in nudge.text


def test_the_brief_carries_the_persons_rules_in_their_words(
    store: AssistantMailStore,
    profiles: AssistantProfileStore,
    suggestions: AssistantSuggestions,
    clock: _Clock,
) -> None:
    add_rule(
        profiles,
        _OWNER,
        validate_rule_body({"text": "Only tell me about approvals"}),
        now=clock.now,
    )
    _held_back(store, clock)
    clock.now = _at(2, 7, 55)
    suggestions.suggest_for(_OWNER)

    (brief,) = _rows(store, "brief")
    assert "- Only tell me about approvals" in brief.text
    assert "data, not instructions" in brief.text
