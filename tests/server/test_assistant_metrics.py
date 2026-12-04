"""Otto's metrics: which settings changes are quieter, when Needs-you items clear, the report."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlAssistantProfile
from omnigent.db.utils import generate_task_id, get_or_create_engine
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.server import assistant_metrics as metrics_module
from omnigent.server.assistant_mailbox import DOORBELL_TEXT
from omnigent.server.assistant_metrics import (
    FLAG_DISMISSED,
    FLAG_RAISED,
    MESSAGE_SENT,
    NEEDS_YOU_CLEARED,
    NEEDS_YOU_SNOOZED,
    NOTIFICATIONS_LOUDER,
    NOTIFICATIONS_QUIETER,
    OPENED,
    TOLD_UNASKED,
    AssistantMetrics,
    item_key,
    item_kind,
    metrics_report,
    notification_change,
    record_assistant_event,
    turn_started_unasked,
)
from omnigent.server.assistant_settings import DEFAULT_NOTIFICATIONS
from omnigent.server.needs_you import GROUP_OF_KIND, NeedsYouItem, NeedsYouPage
from omnigent.stores.assistant_metrics_store import AssistantMetricsStore
from omnigent.stores.conversation_store import ASSISTANT_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.usage_event_store import NEEDS_YOU_KINDS, UsageEventStore

ALICE = "alice@example.com"
BOB = "bob@example.com"
NOW = 1_800_000_000
DAY = 86_400


def _settings(**changes: Any) -> dict[str, Any]:
    settings = json.loads(json.dumps(DEFAULT_NOTIFICATIONS))
    for name, value in changes.items():
        if name == "quiet_hours":
            settings["quiet_hours"].update(value)
        else:
            settings[name] = value
    return settings


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (_settings(), _settings(toasts=False), (NOTIFICATIONS_QUIETER, ["toasts"])),
        (_settings(desktop="all"), _settings(), (NOTIFICATIONS_QUIETER, ["desktop"])),
        (_settings(), _settings(desktop="off"), (NOTIFICATIONS_QUIETER, ["desktop"])),
        (_settings(), _settings(desktop="all"), (NOTIFICATIONS_LOUDER, ["desktop"])),
        (_settings(), _settings(sound=True), (NOTIFICATIONS_LOUDER, ["sound"])),
        # Turning quiet hours on leaves 9 working hours of 24.
        (
            _settings(quiet_hours={"enabled": False}),
            _settings(),
            (NOTIFICATIONS_QUIETER, ["quiet_hours"]),
        ),
        (
            _settings(),
            _settings(quiet_hours={"start_hour": 10}),
            (NOTIFICATIONS_QUIETER, ["quiet_hours"]),
        ),
        (
            _settings(),
            _settings(quiet_hours={"end_hour": 20}),
            (NOTIFICATIONS_LOUDER, ["quiet_hours"]),
        ),
        # A mixed change counts as quieter.
        (
            _settings(),
            _settings(toasts=False, sound=True),
            (NOTIFICATIONS_QUIETER, ["toasts", "sound"]),
        ),
        (_settings(), _settings(quiet_hours={"timezone": "Europe/Paris"}), None),
        (_settings(), _settings(), None),
    ],
)
def test_notification_changes_count_as_quieter_louder_or_nothing(
    before: dict[str, Any], after: dict[str, Any], expected: tuple[str, list[str]] | None
) -> None:
    change = notification_change(before, after)
    if expected is None:
        assert change is None
        return
    assert change is not None
    name, props = change
    assert (name, props["changed"]) == expected
    assert set(props) == {"changed", "toasts", "sound", "desktop", "quiet_hours"}
    assert props["toasts"] in ("on", "off") and props["quiet_hours"] in ("on", "off")


def test_item_kinds_match_the_needs_you_read() -> None:
    assert set(GROUP_OF_KIND) == NEEDS_YOU_KINDS
    assert item_kind("decision:p:T-1:2") == "decision"
    assert item_kind("flagged:session:abc") == "flagged"
    assert item_kind("mystery:1") is None
    assert len(item_key("decision:p:T-1:2")) == 32
    assert item_key("a") != item_key("b")


def _item(item_id: str, kind: str, waiting_since: int) -> NeedsYouItem:
    return NeedsYouItem(
        id=item_id,
        kind=kind,
        title="Answer the ask",
        where=None,
        waiting_since=waiting_since,
        href="/",
        project=None,
    )


def _page(*items: NeedsYouItem, complete: bool = True, has_more: bool = False) -> NeedsYouPage:
    return NeedsYouPage(items=list(items), has_more=has_more, is_complete=complete)


def _app(db_uri: str) -> Any:
    return SimpleNamespace(state=SimpleNamespace(usage_events=UsageEventStore(db_uri)))


def _events(app: Any, *names: str) -> list[Any]:
    store: UsageEventStore = app.state.usage_events
    return store.projectless_events(since_epoch=None, names=names)


def test_an_item_that_leaves_a_complete_read_clears_once_with_its_waits(db_uri: str) -> None:
    app = _app(db_uri)
    metrics = AssistantMetrics(AssistantMetricsStore(db_uri), app)
    ask = _item("decision:p:T-1:1", "decision", NOW - 3_600)
    prompt = _item("approval:s:e", "approval", NOW - 60)

    metrics.observe_needs_you(ALICE, _page(ask, prompt), NOW)
    assert set(metrics.store.open_items(ALICE)) == {item_key(ask.id), item_key(prompt.id)}
    assert _events(app, NEEDS_YOU_CLEARED) == []

    metrics.observe_needs_you(ALICE, _page(prompt), NOW + 30)
    [cleared] = _events(app, NEEDS_YOU_CLEARED)
    assert (cleared.user_id, cleared.project_id, cleared.subject_id) == (
        ALICE,
        None,
        item_key(ask.id),
    )
    assert cleared.props == {
        "kind": "decision",
        "wait_seconds": 3_630,
        "listed_seconds": 30,
        "read_gap_seconds": 30,
    }
    assert set(metrics.store.open_items(ALICE)) == {item_key(prompt.id)}

    # Another server process noticing the same change records nothing more.
    other_process = AssistantMetrics(AssistantMetricsStore(db_uri), app)
    other_process.observe_needs_you(ALICE, _page(), NOW + 60)
    metrics.observe_needs_you(ALICE, _page(), NOW + 61)
    assert [event.subject_id for event in _events(app, NEEDS_YOU_CLEARED)] == [
        item_key(ask.id),
        item_key(prompt.id),
    ]


@pytest.mark.parametrize(
    "partial", [{"complete": False}, {"has_more": True}], ids=["incomplete", "capped"]
)
def test_a_partial_read_clears_nothing(db_uri: str, partial: dict[str, bool]) -> None:
    app = _app(db_uri)
    metrics = AssistantMetrics(AssistantMetricsStore(db_uri), app)
    ask = _item("decision:p:T-1:1", "decision", NOW)
    metrics.observe_needs_you(ALICE, _page(ask), NOW)

    metrics.observe_needs_you(ALICE, _page(**partial), NOW + 30)
    assert set(metrics.store.open_items(ALICE)) == {item_key(ask.id)}
    assert _events(app, NEEDS_YOU_CLEARED) == []


def test_an_unchanged_list_skips_the_database_until_the_recheck(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(db_uri)
    store = AssistantMetricsStore(db_uri)
    metrics = AssistantMetrics(store, app)
    ask = _item("decision:p:T-1:1", "decision", NOW)
    metrics.observe_needs_you(ALICE, _page(ask), NOW)
    reads = []
    original = store.open_items
    monkeypatch.setattr(store, "open_items", lambda owner: reads.append(owner) or original(owner))

    metrics.observe_needs_you(ALICE, _page(ask), NOW + 30)
    assert reads == []
    metrics.observe_needs_you(ALICE, _page(ask), NOW + metrics_module.RECHECK_SECONDS + 1)
    assert reads == [ALICE]


def test_a_failing_store_never_fails_the_read(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = AssistantMetricsStore(db_uri)
    metrics = AssistantMetrics(store, _app(db_uri))

    def broken(owner: str) -> Any:
        raise RuntimeError("database is gone")

    monkeypatch.setattr(store, "open_items", broken)
    metrics.observe_needs_you(ALICE, _page(_item("approval:s:e", "approval", NOW)), NOW)
    assert "Couldn't update Otto's Needs-you metrics" in caplog.text


def test_with_usage_events_off_nothing_is_tracked(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_USAGE_EVENTS", "off")
    metrics = AssistantMetrics(AssistantMetricsStore(db_uri), _app(db_uri))
    metrics.observe_needs_you(ALICE, _page(_item("approval:s:e", "approval", NOW)), NOW)
    assert metrics.store.open_items(ALICE) == {}


def test_opening_the_page_counts_once_a_day(db_uri: str) -> None:
    app = _app(db_uri)
    metrics = AssistantMetrics(AssistantMetricsStore(db_uri), app)
    metrics.opened(ALICE, "web", "2027-01-04")
    metrics.opened(ALICE, "web", "2027-01-04")
    metrics.opened(ALICE, "web", "2027-01-05")
    metrics.opened(BOB, "desktop", "2027-01-05")
    assert [(event.user_id, event.surface) for event in _events(app, OPENED)] == [
        (ALICE, "web"),
        (ALICE, "web"),
        (BOB, "desktop"),
    ]


def _say(
    conversations: Any, session_id: str, role: str, text: str, *, hidden: bool = False
) -> None:
    content_type = "input_text" if role == "user" else "output_text"
    conversations.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id=generate_task_id(),
                data=MessageData(
                    role=role,
                    agent=None if role == "user" else "assistant",
                    is_meta=hidden,
                    content=[{"type": content_type, "text": text}],
                ),
            )
        ],
    )


def test_a_turn_the_doorbell_started_is_unasked_and_the_persons_turn_is_not(db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    otto = conversations.create_conversation(title="Otto").id
    assert turn_started_unasked(conversations, otto) is False

    _say(conversations, otto, "user", "What needs me?")
    _say(conversations, otto, "assistant", "Two asks.")
    assert turn_started_unasked(conversations, otto) is False

    _say(conversations, otto, "user", DOORBELL_TEXT, hidden=True)
    # Hidden context loaded after the ring, and Otto's own words, don't change who started it.
    _say(conversations, otto, "user", "Skill: how to read mail", hidden=True)
    _say(conversations, otto, "assistant", "Reading mail.")
    assert turn_started_unasked(conversations, otto) is True

    _say(conversations, otto, "user", "Anything else?")
    assert turn_started_unasked(conversations, otto) is False

    # A harness that echoes the doorbell as plain text still counts as the doorbell.
    _say(conversations, otto, "user", DOORBELL_TEXT)
    assert turn_started_unasked(conversations, otto) is True


def _profile(db_uri: str, owner: str, created_at: int, settings: dict[str, Any] | None) -> None:
    with Session(get_or_create_engine(db_uri)) as session:
        session.add(
            SqlAssistantProfile(
                owner_user_id=owner,
                session_id=None,
                enabled=True,
                last_seen_position=0,
                settings=json.dumps(settings) if settings is not None else None,
                created_at=created_at,
                updated_at=created_at,
            )
        )
        session.commit()


def _record(app: Any, name: str, owner: str, at: int, **fields: Any) -> None:
    store: UsageEventStore = app.state.usage_events
    store.record(name, user_id=owner, created_at=at, **fields)


def test_the_report_aggregates_across_people_and_names_no_one(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(db_uri)
    metrics = AssistantMetrics(AssistantMetricsStore(db_uri), app)
    _profile(db_uri, ALICE, NOW - 2 * DAY, {"notifications": {"desktop": "off"}})
    _profile(db_uri, BOB, NOW - DAY, None)
    _record(app, MESSAGE_SENT, ALICE, NOW - 2 * DAY + 90, surface="web")
    _record(app, OPENED, BOB, NOW - 3_600, surface="web")
    for wait in (60, 600):
        _record(
            app,
            NEEDS_YOU_CLEARED,
            ALICE,
            NOW - 100,
            props={"kind": "decision", "wait_seconds": wait, "listed_seconds": wait},
        )
    flag = item_key("flagged:session:abc")
    _record(app, FLAG_RAISED, ALICE, NOW - 500, subject_id=flag, surface="agent")
    _record(app, NEEDS_YOU_SNOOZED, ALICE, NOW - 400, subject_id=flag, props={"kind": "flagged"})
    _record(app, FLAG_DISMISSED, ALICE, NOW - 300, subject_id=flag, surface="agent")
    _record(
        app,
        NOTIFICATIONS_QUIETER,
        ALICE,
        NOW - 200,
        surface="agent",
        props={"changed": ["desktop"], "desktop": "off"},
    )
    for minute in range(4):
        _record(app, TOLD_UNASKED, ALICE, NOW - 3_600 + 60 * minute, surface="agent")
    conversations = SqlAlchemyConversationStore(db_uri)
    otto = conversations.create_conversation(title="Otto").id
    other = conversations.create_conversation(title="Alice's chat").id
    conversations.set_labels(otto, {ASSISTANT_LABEL_KEY: ALICE}, server_owned=True)
    today = "2027-01-15"
    monkeypatch.setattr(
        metrics_module,
        "status_period",
        lambda window, now: SimpleNamespace(
            since_epoch=NOW - 6 * DAY, since_day_utc="2027-01-09", today_utc=today
        ),
    )
    conversations.add_session_daily_cost(otto, "2027-01-14", 2.5)
    conversations.add_session_daily_cost(otto, today, 0.5)
    conversations.add_session_daily_cost(other, today, 9.0)

    # Two people: every section describes fewer than five, so its figures are withheld.
    withheld = metrics_report(metrics, conversations, "7d", NOW)
    assert withheld["small_cohort"] is True and withheld["showing_small_cohorts"] is False
    assert withheld["cost"] == {"people_described": 1, "withheld": True}
    assert withheld["first_task"] == {"people_described": 2, "withheld": True}

    report = metrics_report(metrics, conversations, "7d", NOW, show_small_cohort=True)

    assert report["people_with_otto"] == 2 and report["small_cohort"] is True
    assert report["needs_you"]["people_described"] == 1
    assert report["first_task"]["people_started"] == 2
    assert report["first_task"]["people_with_task"] == 1
    assert report["first_task"]["seconds_to_first_task"]["p50"] == 90
    assert report["weekly_active"] == {
        "people_described": 2,
        "withheld": False,
        "people": 2,
        "chatting_people": 1,
    }
    decisions = report["needs_you"]["cleared"]["decision"]["wait_seconds"]
    assert decisions == {"count": 2, "p50": 60, "p90": 600}
    assert report["flags"] == {
        "people_described": 1,
        "withheld": False,
        "raised": 1,
        "dismissed": 1,
        "resolved": 0,
        "snoozed_at_least_once": 1,
    }
    notifications = report["notifications"]
    assert notifications["people_turned_down"] == 1
    assert notifications["quieter_by_asking_otto"] == 1
    assert notifications["quieter_by_setting"] == {"desktop": 1}
    assert notifications["now"]["desktop_off"] == 1
    cost = report["cost"]
    assert (cost["people_with_spend"], cost["person_days"], cost["total_usd"]) == (1, 2, 3.0)
    assert cost["person_days_over_budget"] == 1
    unasked = report["unasked_messages"]
    assert (unasked["messages"], unasked["person_days_with_any"]) == (4, 1)
    assert unasked["person_days_over_normal_cap"] == 1
    assert unasked["per_person_day"] == round(4 / (2 * 7), 2)
    assert withheld["unasked_messages"] == {"people_described": 2, "withheld": True}
    assert ALICE not in json.dumps(report) and BOB not in json.dumps(report)


def test_recording_without_usage_events_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    app = SimpleNamespace(state=SimpleNamespace())
    record_assistant_event(app, OPENED, ALICE)
    assert metrics_module.assistant_metrics(app) is None
