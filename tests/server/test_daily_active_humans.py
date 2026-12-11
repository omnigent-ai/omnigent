"""Daily active people (weekday mean) and spend per finished ticket, as KPI metrics."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.project_kpis import (
    MetricSeries,
    SeriesItem,
    aggregate,
    series_value,
)
from omnigent.stores.project_ticket_store import ProjectTicketStore
from tests.server.routes.test_projects_crud import (  # noqa: F401 - pytest fixtures
    _as_user,
    multi_user_app,
    multi_user_client,
    project_agents,
    project_app,
    project_client,
)


def _at(day: str, hour: int = 12) -> int:
    return int(datetime.fromisoformat(f"{day}T{hour:02d}:00:00").replace(tzinfo=UTC).timestamp())


def _person(user: str, day: str, hour: int = 12) -> SeriesItem:
    return SeriesItem(_at(day, hour), user, "person")


# 2026-03-02 is a Monday; 2026-03-07 and 03-08 are the weekend.
WEEK = ["2026-03-02", "2026-03-03", "2026-03-04", "2026-03-05", "2026-03-06"]


def test_weekday_mean_skips_weekends_and_counts_quiet_weekdays_as_zero() -> None:
    items = [
        _person("ann", "2026-03-02"),
        _person("ann", "2026-03-02", 15),  # Twice in a day still counts once.
        _person("bob", "2026-03-02"),
        _person("ann", "2026-03-03"),
        # Nobody on Wednesday to Friday.
        _person("cat", "2026-03-07"),  # Saturday: ignored.
        _person("dan", "2026-03-08"),  # Sunday: ignored.
    ]
    series = MetricSeries("weekday_mean", items=items)
    # Mon 2 + Tue 1 + Wed..Fri 0 over five weekdays, across the whole Mon-Sun week.
    week = series_value(series, _at("2026-03-02", 0), _at("2026-03-09", 0))
    assert (week.value, week.sample_size) == (0.6, 5)
    # A weekend on its own has no weekdays to average.
    weekend = series_value(series, _at("2026-03-07", 0), _at("2026-03-09", 0))
    assert (weekend.value, weekend.sample_size) == (None, 0)
    # One drill-down day is that day's distinct people.
    assert aggregate("weekday_mean", items[:3]).value == 2


def test_rolling_seven_days_always_cover_five_weekdays() -> None:
    items = [_person(f"user{index}", day) for index, day in enumerate(WEEK)] + [
        _person("weekend", "2026-03-07"),
        _person("early", "2026-03-09"),
    ]
    series = MetricSeries("weekday_mean", items=items)
    # Wed 03-04 through Tue 03-10: Wed, Thu, Fri, Mon, Tue.
    rolling = series_value(series, _at("2026-03-04", 0), _at("2026-03-11", 0))
    assert (rolling.value, rolling.sample_size) == (0.8, 5)


def test_spend_per_finished_ticket_divides_spend_by_distinct_finished_tickets() -> None:
    items = [
        SeriesItem(None, "root", "session", value=9_000_000, day_utc="2026-03-02"),
        SeriesItem(None, "root", "session", value=3_000_000, day_utc="2026-03-03"),
        SeriesItem(_at("2026-03-02"), "t1", "ticket"),
        SeriesItem(_at("2026-03-03"), "t2", "ticket"),
        SeriesItem(_at("2026-03-03", 14), "t2", "ticket"),  # Finished twice: one ticket.
    ]
    value = aggregate("ratio", items)
    assert (value.value, value.sample_size) == (6.0, 2)
    assert aggregate("ratio", items[:2]).value is None


async def test_kpis_and_insights_count_people_not_agents(
    project_client: httpx.AsyncClient,  # noqa: F811 - imported fixture
    db_uri: str,
) -> None:
    created = (await project_client.post("/v1/projects", json={"name": "zz-active"})).json()
    path = f"/v1/projects/{created['id']}"
    stages = (await project_client.get(f"{path}/tickets")).json()["stages"]
    done = next(stage["id"] for stage in stages if stage["is_complete"])
    ticket = (await project_client.post(f"{path}/tickets", json={"title": "By hand"})).json()
    await project_client.patch(f"{path}/tickets/{ticket['id']}", json={"stage_id": done})
    # The Lead acting for the owner isn't a person being active.
    lead = {ORCHESTRATION_SOURCE_HEADER: created["main_session_id"]}
    await project_client.post(
        f"{path}/tickets/{ticket['id']}/comments", json={"text": "Agent note"}, headers=lead
    )
    # Only the person's create and move count; the Lead's comment doesn't.
    activity = ProjectTicketStore(db_uri).human_ticket_activity(
        created["id"], user_id=None, since_epoch=None
    )
    assert [user for user, _ in activity] == ["local", "local"]
    kpis = [
        {
            "name": "Daily active people",
            "metric": "daily_active_humans",
            "why": "Engagement.",
            "target": 1,
            "direction": "at_least",
        },
        {
            "name": "Spend per ticket",
            "metric": "spend_per_finished_ticket_usd",
            "why": "Value for money.",
            "target": 10,
            "direction": "at_most",
        },
    ]
    written = await project_client.put(f"{path}/kpis", json={"kpis": kpis})
    assert written.status_code == 200, written.text
    rows = {row["metric"]: row for row in written.json()["kpis"]}
    today = datetime.now(UTC).date()
    weekday_today = today.weekday() < 5
    items = (
        await project_client.get(
            f"{path}/status/items", params={"metric": "daily_active_humans", "range": "7d"}
        )
    ).json()
    # Today's activity is listed as left out until the day ends (or as a weekend day).
    people = [*items["items"], *items["excluded"]]
    assert {row["id"] for row in people} == {"local"}
    assert all(row["kind"] == "person" for row in people)
    assert items["items"] == []
    reason = "Today: counted once the day ends" if weekday_today else "Weekend: not counted"
    assert {row["reason"] for row in items["excluded"]} == {reason}
    # The project started today, so no finished day has been averaged yet.
    assert items["total"] is None
    assert rows["daily_active_humans"]["value"] is None
    assert rows["daily_active_humans"]["status"] == "no_data"
    # The ticket finished today, so the KPI's full days have none yet; Insights, which
    # includes today, reads $0 over that one ticket.
    assert rows["spend_per_finished_ticket_usd"]["value"] is None
    assert rows["spend_per_finished_ticket_usd"]["status"] == "no_data"
    throughput = (await project_client.get(f"{path}/telemetry")).json()["throughput"]
    assert throughput["daily_active_humans"] == items["total"]
    assert throughput["spend_per_finished_ticket_usd"] == 0


def _people(body: dict) -> list[dict]:
    """Person rows counted or left out: weekend days are listed as left out."""
    return [row for row in (*body["items"], *body["excluded"]) if row["kind"] == "person"]


async def test_the_people_drill_down_follows_the_insights_privacy_rule(
    multi_user_client: httpx.AsyncClient,  # noqa: F811 - imported fixture
) -> None:
    owner, member = _as_user("owner@example.com"), _as_user("member@example.com")
    created = (
        await multi_user_client.post("/v1/projects", json={"name": "zz-private"}, headers=owner)
    ).json()
    path = f"/v1/projects/{created['id']}"
    await multi_user_client.post(
        f"{path}/shares", json={"user_id": "member@example.com"}, headers=owner
    )
    for headers in (owner, member):
        await multi_user_client.post(f"{path}/tickets", json={"title": "Hi"}, headers=headers)
    params = {"metric": "daily_active_humans", "range": "7d"}

    async def read(headers, **extra):
        return await multi_user_client.get(
            f"{path}/status/items", params={**params, **extra}, headers=headers
        )

    as_owner = (await read(owner)).json()
    assert {row["id"] for row in _people(as_owner)} == {
        "owner@example.com",
        "member@example.com",
    }
    assert as_owner["hidden_items"] == 0
    as_member = (await read(member)).json()
    assert [row["id"] for row in _people(as_member)] == ["member@example.com"]
    assert as_member["hidden_items"] == 1
    # Counts are the same for everyone; only names are withheld.
    assert as_member["total"] == as_owner["total"] and as_member["days"] == as_owner["days"]
    agent = {**owner, ORCHESTRATION_SOURCE_HEADER: created["main_session_id"]}
    as_agent = (await read(agent)).json()
    assert (_people(as_agent), as_agent["hidden_items"]) == ([], 2)
    assert as_agent["total"] == as_owner["total"]
    # One person's days: the owner may ask, a member only for themselves, an agent never.
    assert (await read(owner, member="user:member@example.com")).status_code == 200
    assert (await read(member, member="user:member@example.com")).status_code == 200
    assert (await read(member, member="user:owner@example.com")).status_code == 403
    assert (await read(agent, member="user:owner@example.com")).status_code == 403


def test_the_drill_down_lists_each_person_once_a_day_and_weekends_as_left_out() -> None:
    from omnigent.server.project_status import status_period
    from omnigent.server.project_status_items import drilldown

    series = MetricSeries(
        "weekday_mean",
        items=[
            _person("ann", "2026-03-05", 9),
            _person("ann", "2026-03-05", 15),
            _person("bob", "2026-03-06"),
            _person("bob", "2026-03-07"),
        ],
    )
    # Sunday 2026-03-08, so the 7 days are Mon 03-02 to Sun 03-08.
    result = drilldown(series, status_period("7d", _at("2026-03-08", 18)), "7d")
    assert sorted((row["day_utc"], row["id"]) for row in result["items"]) == [
        ("2026-03-05", "ann"),
        ("2026-03-06", "bob"),
    ]
    assert [(row["day_utc"], row["reason"]) for row in result["excluded"]] == [
        ("2026-03-07", "Weekend: not counted")
    ]
    assert result["total"] == 0.4  # Two people over five weekdays.
    assert {day["day_utc"]: day["items"] for day in result["days"]}["2026-03-05"] == 1


# ── Across the whole server, for admins ──────────────────────────────────

BROWSER = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)"}
ADMIN, MEMBER, OTHER = "admin@example.com", "member@example.com", "other@example.com"


def drain_usage_writes() -> None:
    """Wait for the once-per-period usage writes queued on the background writer."""
    from omnigent.server import session_live_state

    session_live_state.submit("test_drain", lambda: None).result(timeout=10)


def test_each_key_records_once_per_period_and_terminal_replies_are_not_typing() -> None:
    from omnigent.server.usage_events import OncePerPeriod, is_typed_terminal_input

    once = OncePerPeriod(86_400)
    day = _at("2026-03-02", 0)
    assert once.first(("ann",), day + 10) and once.first(("bob",), day + 20)
    assert not once.first(("ann",), day + 86_399)
    once.forget(("ann",))  # Its write failed, so the next one records it.
    assert once.first(("ann",), day + 30)
    assert once.first(("ann",), day + 86_400)  # A new UTC day.
    for typed in (b"ls\r", b"\x1b[A", b"\x1bOB", b"\x1b[<0;10;5M", b"\x1b[I" + b"q"):
        assert is_typed_terminal_input(typed), typed
    for reply in (b"", b"\x1b[?1;2c", b"\x1b[>0;95;0c", b"\x1b[12;40R", b"\x1b[0n", b"\x1b[O"):
        assert not is_typed_terminal_input(reply), reply
    assert not is_typed_terminal_input(b"\x1b]11;rgb:0000/0000/0000\x07\x1b[I")


def test_daily_people_counts_distinct_people_per_utc_day_across_projects(db_uri: str) -> None:
    from omnigent.stores.usage_event_store import UsageEventStore

    store = UsageEventStore(db_uri)
    monday, tuesday = _at("2026-03-02", 9), _at("2026-03-03", 23)
    store.record("person.seen", user_id="ann", created_at=monday)
    store.record("person.seen", user_id="bob", created_at=monday + 60)
    store.record("person.seen", user_id="ann", created_at=tuesday)
    store.record("message.sent", project_id="a" * 32, user_id="ann", created_at=monday)
    store.record("ticket.acted", project_id="b" * 32, user_id="ann", created_at=monday)
    store.record("terminal.input", user_id="cat", created_at=tuesday)
    store.record("slack.message", project_id="a" * 32, subject_id="U1", created_at=monday)
    store.record("slack.message", project_id="b" * 32, subject_id="U1", created_at=monday)
    store.record("person.seen", user_id="old", created_at=_at("2026-03-01"))

    since = _at("2026-03-02", 0)
    days = {"monday": _at("2026-03-02", 0), "tuesday": _at("2026-03-03", 0)}
    assert store.daily_people(["person.seen"], since_epoch=since) == {
        days["monday"]: 2,
        days["tuesday"]: 1,
    }
    acted = ["message.sent", "ticket.acted", "terminal.input"]
    assert store.daily_people(acted, since_epoch=since) == {
        days["monday"]: 1,
        days["tuesday"]: 1,
    }
    assert store.daily_people(["slack.message"], since_epoch=since, by_subject=True) == {
        days["monday"]: 1
    }
    assert store.first_event_at("person.seen") == _at("2026-03-01")
    assert store.first_event_at("terminal.input") == tuesday


async def test_admins_see_people_across_projects_and_personal_sessions_counts_only(
    multi_user_client: httpx.AsyncClient,  # noqa: F811 - imported fixture
    multi_user_app,  # noqa: F811 - imported fixture
    db_uri: str,
    monkeypatch,
) -> None:
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.routes.sessions import routes_events
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    client = multi_user_client

    def person(user: str) -> dict[str, str]:
        return {**_as_user(user), **BROWSER}

    # Two people in the web app, each in their own project; repeat visits count once.
    mine = (
        await client.post("/v1/projects", json={"name": "zz-a (throwaway)"}, headers=person(ADMIN))
    ).json()
    theirs = (
        await client.post(
            "/v1/projects", json={"name": "zz-b (throwaway)"}, headers=person(MEMBER)
        )
    ).json()
    for _ in range(3):
        await client.get("/v1/projects", headers=person(MEMBER))
    filed = await client.post(
        f"/v1/projects/{theirs['id']}/tickets", json={"title": "By hand"}, headers=person(MEMBER)
    )
    assert filed.status_code == 201, filed.text
    # Reading a board isn't doing something; nor is anything an agent, runner or CLI does.
    await client.get(f"/v1/projects/{mine['id']}/tickets", headers=person(ADMIN))
    agent = {**person(OTHER), ORCHESTRATION_SOURCE_HEADER: mine["main_session_id"]}
    await client.get("/v1/projects", headers=agent)
    await client.get(
        "/v1/projects", headers={**_as_user(OTHER), "User-Agent": "omnigent-runner/1"}
    )
    await client.get("/v1/projects", headers=_as_user(OTHER))  # The CLI's bare httpx.
    # The admin writes in a personal (unfiled) session and answers its prompt.
    personal = SqlAlchemyConversationStore(db_uri).create_conversation()
    SqlAlchemyPermissionStore(db_uri).grant(ADMIN, personal.id, LEVEL_OWNER)
    message = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "Hi"}]},
    }
    # No runner is connected, so delivery fails after the message is counted.
    await client.post(f"/v1/sessions/{personal.id}/events", json=message, headers=person(ADMIN))

    async def resolved(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(routes_events, "_resolve_elicitation", resolved)
    answer = {"type": "approval", "data": {"elicitation_id": "e1", "action": "accept"}}
    answered = await client.post(
        f"/v1/sessions/{personal.id}/events", json=answer, headers=person(ADMIN)
    )
    assert answered.status_code == 202, answered.text
    drain_usage_writes()

    store = multi_user_app.state.usage_events
    seen = store.daily_people(["person.seen"], since_epoch=0)
    assert list(seen.values()) == [2]
    [unfiled] = [
        event
        for event in store.events(None, since_epoch=None, names=["message.sent"])
        if event.session_id == personal.id
    ]
    assert unfiled.user_id == ADMIN
    [prompt] = store.events(None, since_epoch=None, names=["prompt.answered"])
    assert (prompt.user_id, prompt.session_id) == (ADMIN, personal.id)
    [acted] = store.events(theirs["id"], since_epoch=None, names=["ticket.acted"])
    assert acted.user_id == MEMBER
    assert store.events(mine["id"], since_epoch=None, names=["ticket.acted"]) == []

    # Only an admin may read it; agents never, even an admin's.
    route = "/v1/admin/active-people"
    assert (await client.get(route, headers=person(MEMBER))).status_code == 403
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(ADMIN)
    permissions.set_admin(ADMIN, True)
    admin_agent = {**person(ADMIN), ORCHESTRATION_SOURCE_HEADER: mine["main_session_id"]}
    assert (await client.get(route, headers=admin_agent)).status_code == 403
    assert (await client.get(f"{route}?days=0", headers=person(ADMIN))).status_code == 422
    read = await client.get(f"{route}?days=7", headers=person(ADMIN))
    assert read.status_code == 200, read.text
    body = read.json()
    assert "@" not in read.text  # Counts only, never who.
    assert len(body["days"]) == 7 and body["measured_since"] is not None
    today = body["days"][-1]
    assert today["today"] and today["day_utc"] == body["today_utc"]
    assert (today["opened_app"], today["active"], today["slack_senders"]) == (2, 2, 0)
    assert [day["weekend"] for day in body["days"]] == [
        datetime.fromisoformat(day["day_utc"]).weekday() >= 5 for day in body["days"]
    ]
    assert all(day["opened_app"] == 0 for day in body["days"][:-1])
