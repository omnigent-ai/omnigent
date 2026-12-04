"""Spend by role and by ticket: the attribution rules, and telemetry's role filter."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest

from omnigent.server.project_spend_attribution import (
    FINISHED_GRACE_S,
    finished_spans,
    spend_by_role,
    spend_by_ticket,
)
from omnigent.server.project_status import LEAD_MEMBER_KEY, WORKERS_MEMBER_KEY
from omnigent.server.project_status_spend import micros_to_cents
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.routes.test_projects_crud import (  # noqa: F401 - pytest fixtures
    _bind_runner,
    project_agents,
    project_app,
    project_client,
)

DAY = "2026-06-10"
NOON = int(datetime(2026, 6, 10, 12, tzinfo=UTC).timestamp())


def test_roles_pool_people_and_keep_each_agent_role() -> None:
    rows = [
        ("lead", DAY, 1_000_000, LEAD_MEMBER_KEY),
        ("pm", DAY, 2_500_000, "identity:pm"),
        ("ann", DAY, 300_000, "user:ann@example.com"),
        ("bob", DAY, 200_000, "user:bob@example.com"),
        ("worker", DAY, 100_000, WORKERS_MEMBER_KEY),
    ]
    assert [
        (row["name"], row["spend_usd"]) for row in spend_by_role(rows, {"identity:pm": "PM"})
    ] == [
        ("PM", 2.5),
        ("Lead", 1.0),
        ("People's own chats", 0.5),
        ("Other agents", 0.1),
    ]


def test_a_session_day_goes_to_tickets_it_acted_on_else_its_open_links() -> None:
    rows = [
        # Acted on A twice and B once that day: split 2:1.
        ("pm", DAY, 3_000_000, "identity:pm"),
        # A sub-agent's events count for its root.
        ("lead", DAY, 1_000_000, LEAD_MEMBER_KEY),
        # No activity: split over linked tickets still open that day (C and D, not done E).
        ("reviewer", DAY, 2_000_001, "identity:reviewer"),
        # Nothing to credit.
        ("idle", DAY, 500_000, "identity:idle"),
    ]
    root_of = {"lead-sub": "lead"}
    activity = [
        ("A", "pm", NOON),
        ("A", "pm", NOON + 1),
        ("B", "pm", NOON),
        ("F", "lead-sub", NOON),
    ]
    links = [
        ("C", "reviewer", NOON - 86_400),
        ("D", "reviewer", NOON - 86_400),
        ("E", "reviewer", NOON - 86_400),
        # Linked only after the day ended.
        ("G", "idle", NOON + 86_400),
    ]
    finished = {"E": NOON - 86_400, "D": NOON}
    split = spend_by_ticket(rows, root_of, activity, links, finished, {"A": "Alpha"}, top=3)
    assert [(row["ticket_id"], row["title"], row["spend_usd"]) for row in split["tickets"]] == [
        ("A", "Alpha", 2.0),
        # The odd micro-dollar of an even split goes to one ticket, so D edges out B, C and F.
        ("D", None, 1.0),
        ("B", None, 1.0),
    ]
    assert (split["tickets_with_spend"], split["other_tickets_usd"]) == (5, 2.0)
    assert (split["attributed_usd"], split["unattributed_usd"]) == (6.0, 0.5)
    # No double counting: every session-day is split once, so the parts add up to all spend.
    listed = sum(row["spend_usd"] for row in split["tickets"])
    assert listed + split["other_tickets_usd"] == split["attributed_usd"]
    assert (
        split["attributed_usd"] + split["unattributed_usd"]
        == micros_to_cents(sum(row[2] for row in rows)) / 100
    )


async def test_telemetry_splits_spend_and_filters_to_one_role(
    project_client: httpx.AsyncClient,  # noqa: F811 - imported fixture
    db_uri: str,
) -> None:
    created = (await project_client.post("/v1/projects", json={"name": "zz-spend"})).json()
    path = f"/v1/projects/{created['id']}"
    pm = (
        await project_client.post(f"{path}/identities", json={"name": "PM", "instructions": "x"})
    ).json()
    stages = (await project_client.get(f"{path}/tickets")).json()["stages"]
    done = next(stage["id"] for stage in stages if stage["is_complete"])
    mine = (
        await project_client.post(
            f"{path}/tickets",
            json={"title": "PM work", "labels": [{"key": "assignee", "value": "PM"}]},
        )
    ).json()
    other = (await project_client.post(f"{path}/tickets", json={"title": "Other"})).json()
    for ticket in (mine, other):
        await project_client.patch(f"{path}/tickets/{ticket['id']}", json={"stage_id": done})
    worker = _bind_runner(db_uri, pm["active_session_id"], "pm-secret")
    commented = await project_client.post(
        f"{path}/tickets/{mine['id']}/comments", json={"text": "On it"}, headers=worker
    )
    assert commented.status_code < 300, commented.text
    conversations = SqlAlchemyConversationStore(db_uri)
    today = datetime.now(UTC).date().isoformat()
    conversations.add_session_daily_cost(pm["active_session_id"], today, 3.0)
    conversations.add_session_daily_cost(created["main_session_id"], today, 1.25)

    body = (await project_client.get(f"{path}/telemetry")).json()
    spend = body["spend"]
    assert body["throughput"]["spend_usd"] == spend["total_usd"] == 4.25
    assert {row["name"]: row["spend_usd"] for row in spend["by_role"]} == {"PM": 3.0, "Lead": 1.25}
    by_ticket = spend["by_ticket"]
    assert by_ticket["tickets"] == [
        {"ticket_id": mine["id"], "title": "PM work", "spend_usd": 3.0}
    ]
    assert by_ticket["attributed_usd"] + by_ticket["unattributed_usd"] == 4.25
    assert body["role"] is None and body["throughput"]["tickets_shipped"] == 2

    role = (await project_client.get(f"{path}/telemetry", params={"identity_id": pm["id"]})).json()
    assert role["role"] == {"identity_id": pm["id"], "name": "PM"}
    assert (role["throughput"]["tickets_shipped"], role["throughput"]["spend_usd"]) == (1, 3.0)
    assert [row["name"] for row in role["spend"]["by_role"]] == ["PM"]
    assert role["spend"]["total_usd"] == 3.0
    missing = await project_client.get(f"{path}/telemetry", params={"identity_id": "nope"})
    assert missing.status_code == 404


def test_helpers_count_for_the_nearest_creator_with_a_role() -> None:
    from omnigent.server.project_spend_attribution import SessionParents, credit_roles

    creators = {
        "helper": "sub-helper-parent",
        "sub-helper-parent": "pm-session",
        "lead-helper": "lead-session",
        "orphan": "gone",
        "loop-a": "loop-b",
        "loop-b": "loop-a",
    }
    members = {
        "sub-helper-parent": WORKERS_MEMBER_KEY,
        "pm-session": "identity:pm",
        "lead-session": LEAD_MEMBER_KEY,
        "loop-a": WORKERS_MEMBER_KEY,
        "loop-b": WORKERS_MEMBER_KEY,
    }
    rows = [
        ("helper", DAY, 1, WORKERS_MEMBER_KEY),
        ("lead-helper", DAY, 2, WORKERS_MEMBER_KEY),
        ("orphan", DAY, 3, WORKERS_MEMBER_KEY),
        ("loop-a", DAY, 4, WORKERS_MEMBER_KEY),
        ("pm-session", DAY, 5, "identity:pm"),
    ]
    resolved, parts = credit_roles(
        rows,
        lambda ids: {i: SessionParents(creator=creators[i]) for i in ids if i in creators},
        lambda ids: {i: members[i] for i in ids if i in members},
    )
    assert [member for *_, member in resolved] == [
        "identity:pm",  # Two levels up, through another helper.
        LEAD_MEMBER_KEY,
        WORKERS_MEMBER_KEY,  # Its creator is gone.
        WORKERS_MEMBER_KEY,  # A cycle never resolves.
        "identity:pm",
    ]
    assert sum(micros for _, _, micros, _ in resolved) == sum(micros for _, _, micros, _ in rows)
    assert parts == {
        "helper": "helpers",
        "lead-helper": "helpers",
        "orphan": "helpers",
        "loop-a": "helpers",
        "pm-session": "own",
    }


def test_side_chats_count_for_the_session_they_were_opened_from() -> None:
    from omnigent.server.project_spend_attribution import SessionParents, credit_roles

    owner = "user:owner@example.com"
    parents = {
        # A person's side chat beside the Lead, and one beside a Lead helper.
        "lead-side": SessionParents(side_chat_source="lead"),
        "helper-side": SessionParents(creator="lead", side_chat_source="helper"),
        "helper": SessionParents(creator="lead"),
        # A role's scheduled run is a side chat of the role's session.
        "pm-run": SessionParents(side_chat_source="pm"),
        # A helper started from a Lead side chat counts for the Lead too.
        "side-helper": SessionParents(creator="lead-side"),
        "lost-side": SessionParents(side_chat_source="deleted"),
        "ann-side": SessionParents(side_chat_source="ann"),
    }
    members = {
        "lead": LEAD_MEMBER_KEY,
        "helper": WORKERS_MEMBER_KEY,
        "pm": "identity:pm",
        "lead-side": owner,
        "ann": "user:ann@example.com",
    }
    rows = [
        ("lead-side", DAY, 1, owner),
        ("helper-side", DAY, 2, owner),
        ("pm-run", DAY, 3, owner),
        ("side-helper", DAY, 4, WORKERS_MEMBER_KEY),
        ("lost-side", DAY, 5, owner),
        ("ann-side", DAY, 6, "user:bob@example.com"),
        ("lead", DAY, 7, LEAD_MEMBER_KEY),
    ]
    resolved, parts = credit_roles(
        rows,
        lambda ids: {i: parents[i] for i in ids if i in parents},
        lambda ids: {i: members[i] for i in ids if i in members},
    )
    assert [(root, member, parts[root]) for root, _, _, member in resolved] == [
        ("lead-side", LEAD_MEMBER_KEY, "side_chats"),
        ("helper-side", LEAD_MEMBER_KEY, "side_chats"),
        ("pm-run", "identity:pm", "side_chats"),
        ("side-helper", LEAD_MEMBER_KEY, "helpers"),
        ("lost-side", owner, "side_chats"),  # Its source is gone: it stays its owner's.
        ("ann-side", "user:ann@example.com", "side_chats"),
        ("lead", LEAD_MEMBER_KEY, "own"),
    ]


def test_slack_responders_count_for_the_lead_as_a_slack_part() -> None:
    from omnigent.server.project_spend_attribution import SessionParents, credit_roles

    owner = "user:owner@example.com"
    parents = {
        # Started by the server for one Slack thread: no role, no creator.
        "thread": SessionParents(slack_responder=True),
        # A side chat someone opened beside it, and a helper it started.
        "thread-side": SessionParents(side_chat_source="thread"),
        "thread-helper": SessionParents(creator="thread"),
        # A responder that already runs as a role keeps that role.
        "pm-thread": SessionParents(slack_responder=True),
        "lead-side": SessionParents(side_chat_source="lead"),
    }
    members = {"thread": owner, "lead": LEAD_MEMBER_KEY, "pm-thread": "identity:pm"}
    rows = [
        ("thread", DAY, 1, owner),
        ("thread-side", DAY, 2, owner),
        ("thread-helper", DAY, 3, WORKERS_MEMBER_KEY),
        ("pm-thread", DAY, 4, "identity:pm"),
        ("lead-side", DAY, 5, owner),
        ("lead", DAY, 6, LEAD_MEMBER_KEY),
        ("ann", DAY, 7, "user:ann@example.com"),
    ]

    def credit(**kwargs: str) -> list[tuple[str, str, str]]:
        resolved, parts = credit_roles(
            rows,
            lambda ids: {i: parents[i] for i in ids if i in parents},
            lambda ids: {i: members[i] for i in ids if i in members},
            **kwargs,
        )
        assert sum(micros for _, _, micros, _ in resolved) == 28
        return [(root, member, parts[root]) for root, _, _, member in resolved]

    assert credit() == [
        ("thread", LEAD_MEMBER_KEY, "slack"),
        ("thread-side", LEAD_MEMBER_KEY, "slack"),
        ("thread-helper", LEAD_MEMBER_KEY, "slack"),
        ("pm-thread", "identity:pm", "slack"),
        ("lead-side", LEAD_MEMBER_KEY, "side_chats"),
        ("lead", LEAD_MEMBER_KEY, "own"),
        ("ann", "user:ann@example.com", "own"),
    ]
    # Once a project picks another role to answer Slack, its threads count for that role.
    assert [member for _, member, _ in credit(slack_member="identity:comms")][:4] == [
        "identity:comms",
        "identity:comms",
        "identity:comms",
        "identity:pm",
    ]


def test_a_roles_parts_sum_to_its_total_to_the_cent() -> None:
    rows = [
        ("lead", DAY, 1_234_567, LEAD_MEMBER_KEY),
        ("old-lead", "2026-06-09", 3_335_000, LEAD_MEMBER_KEY),
        ("helper", DAY, 2_005_000, LEAD_MEMBER_KEY),
        ("helper", "2026-06-09", 5_000, LEAD_MEMBER_KEY),
        ("side", DAY, 1_004_999, LEAD_MEMBER_KEY),
        ("slack-thread", DAY, 990_000, LEAD_MEMBER_KEY),
        ("pm", DAY, 2_500_000, "identity:pm"),
    ]
    part_of = {
        "lead": "own",
        "old-lead": "own",
        "helper": "helpers",
        "side": "side_chats",
        "slack-thread": "slack",
    }
    by_role = {row["name"]: row for row in spend_by_role(rows, {"identity:pm": "PM"}, part_of)}
    lead = by_role["Lead"]
    parts = {part["key"]: round(part["spend_usd"] * 100) for part in lead["parts"]}
    # 456.9567 + 201 + 100.4999 + 99 cents total 857.4566: the floors sum to 856, and the
    # missing cent goes to the largest remainder, so the parts add up to the role's 857.
    assert sum(parts.values()) == round(lead["spend_usd"] * 100) == micros_to_cents(8_574_566)
    assert parts == {"own": 457, "helpers": 201, "side_chats": 100, "slack": 99}
    assert [part["name"] for part in lead["parts"]] == [
        "Coordination",
        "Helper sessions",
        "Side chats",
        "Slack",
    ]
    assert by_role["PM"]["parts"] == [
        {"key": "own", "name": "Own sessions", "spend_usd": 2.5},
        {"key": "helpers", "name": "Helper sessions", "spend_usd": 0.0},
        {"key": "side_chats", "name": "Side chats", "spend_usd": 0.0},
        {"key": "slack", "name": "Slack", "spend_usd": 0.0},
    ]


def test_part_rounding_never_loses_or_invents_a_cent() -> None:
    from omnigent.server.project_spend_attribution import _split_cents

    for parts in (
        {"own": 9_000, "helpers": 9_000, "side_chats": 9_000},  # 2.7 cents -> 3
        {"own": 4_999, "helpers": 4_999, "side_chats": 0},  # 0.9998 cents -> 1
        {"own": 15_000, "helpers": 5_000, "side_chats": 5_000},  # 2.5 cents -> 3
        {"own": 1, "helpers": 0, "side_chats": 0},
    ):
        cents = _split_cents(sum(parts.values()), parts)
        assert sum(cents.values()) == micros_to_cents(sum(parts.values())), parts
        assert all(cents[part] >= 0 for part in cents)
        assert all(cents[part] == 0 for part, micros in parts.items() if micros == 0), parts


async def test_telemetry_credits_a_helper_to_the_role_that_started_it(
    project_client: httpx.AsyncClient,  # noqa: F811 - imported fixture
    db_uri: str,
) -> None:
    import sqlalchemy as sa

    from omnigent.db.db_models import SqlConversationMetadata
    from omnigent.db.utils import get_or_create_engine
    from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY

    created = (await project_client.post("/v1/projects", json={"name": "zz-helpers"})).json()
    path = f"/v1/projects/{created['id']}"
    pm = (
        await project_client.post(f"{path}/identities", json={"name": "PM", "instructions": "x"})
    ).json()
    conversations = SqlAlchemyConversationStore(db_uri)
    helper = conversations.create_conversation(
        project_id=created["id"],
        labels={CREATED_BY_SESSION_LABEL_KEY: pm["active_session_id"]},
    )
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlConversationMetadata)
            .where(SqlConversationMetadata.id == helper.id)
            .values(family_id=uuid4().hex)
        )
    today = datetime.now(UTC).date().isoformat()
    conversations.add_session_daily_cost(helper.id, today, 2.0)
    conversations.add_session_daily_cost(pm["active_session_id"], today, 1.0)

    spend = (await project_client.get(f"{path}/telemetry")).json()["spend"]
    assert {row["name"]: row["spend_usd"] for row in spend["by_role"]} == {"PM": 3.0}
    assert spend["total_usd"] == 3.0
    role = (await project_client.get(f"{path}/telemetry", params={"identity_id": pm["id"]})).json()
    assert role["throughput"]["spend_usd"] == 3.0


async def test_telemetry_splits_the_leads_spend_into_coordination_helpers_and_side_chats(
    project_client: httpx.AsyncClient,  # noqa: F811 - imported fixture
    db_uri: str,
) -> None:
    import sqlalchemy as sa

    from omnigent.db.db_models import SqlConversationMetadata
    from omnigent.db.utils import get_or_create_engine
    from omnigent.stores.conversation_store import (
        CREATED_BY_SESSION_LABEL_KEY,
        SIDE_CHAT_LABEL_KEY,
        SIDE_CHAT_SOURCE_LABEL_KEY,
    )
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    created = (await project_client.post("/v1/projects", json={"name": "zz-lead-split"})).json()
    path = f"/v1/projects/{created['id']}"
    pm = (
        await project_client.post(f"{path}/identities", json={"name": "PM", "instructions": "x"})
    ).json()
    conversations = SqlAlchemyConversationStore(db_uri)
    old_lead = created["main_session_id"]
    # The Lead rolls over: its first session is retired and a new one takes over.
    new_lead = conversations.create_conversation(project_id=created["id"]).id
    projects = SqlAlchemyProjectStore(db_uri)
    owner = projects.get(created["id"], user_id=None).user_id
    projects.set_main_session(
        created["id"], new_lead, user_id=owner, expected_main_session_id=old_lead
    )

    def helper_of(creator: str) -> str:
        helper = conversations.create_conversation(
            project_id=created["id"], labels={CREATED_BY_SESSION_LABEL_KEY: creator}
        )
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.update(SqlConversationMetadata)
                .where(SqlConversationMetadata.id == helper.id)
                .values(family_id=old_lead)
            )
        return helper.id

    def side_chat_of(source: str) -> str:
        return conversations.create_conversation(
            project_id=created["id"],
            labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: source},
            side_chat_parent_id=source,
        ).id

    old_helper = helper_of(old_lead)
    sub_agent = conversations.create_conversation(
        kind="sub_agent", parent_conversation_id=old_helper
    ).id
    new_helper = helper_of(new_lead)
    lead_side = side_chat_of(new_lead)
    pm_run = side_chat_of(pm["active_session_id"])
    own_chat = conversations.create_conversation(project_id=created["id"]).id
    today = datetime.now(UTC).date().isoformat()
    for session_id, usd in (
        (old_lead, 1.0),
        (new_lead, 2.0),
        (old_helper, 4.0),
        (sub_agent, 0.5),
        (new_helper, 8.0),
        (lead_side, 16.0),
        (pm["active_session_id"], 32.0),
        (pm_run, 0.25),
        (own_chat, 64.0),
    ):
        conversations.add_session_daily_cost(session_id, today, usd)

    spend = (await project_client.get(f"{path}/telemetry")).json()["spend"]
    by_role = {row["name"]: row for row in spend["by_role"]}
    assert {name: row["spend_usd"] for name, row in by_role.items()} == {
        "People's own chats": 64.0,
        "PM": 32.25,
        "Lead": 31.5,
    }
    lead_parts = {part["name"]: part["spend_usd"] for part in by_role["Lead"]["parts"]}
    # Both Lead sessions' own turns; both Lead sessions' helpers, with the sub-agent.
    assert lead_parts == {
        "Coordination": 3.0,
        "Helper sessions": 12.5,
        "Side chats": 16.0,
        "Slack": 0.0,
    }
    assert sum(lead_parts.values()) == by_role["Lead"]["spend_usd"]
    assert [(part["key"], part["spend_usd"]) for part in by_role["PM"]["parts"]] == [
        ("own", 32.0),
        ("helpers", 0.0),
        ("side_chats", 0.25),
        ("slack", 0.0),
    ]
    assert spend["total_usd"] == sum(row["spend_usd"] for row in spend["by_role"]) == 127.75
    role = (await project_client.get(f"{path}/telemetry", params={"identity_id": pm["id"]})).json()
    assert role["throughput"]["spend_usd"] == 32.25


async def test_telemetry_credits_a_slack_responder_and_its_sub_agent_to_the_lead(
    project_client: httpx.AsyncClient,  # noqa: F811 - imported fixture
    db_uri: str,
) -> None:
    from omnigent.server.slack_responder import responder_label, responder_title
    from omnigent.stores.conversation_store import SLACK_RESPONDER_LABEL_KEY

    created = (await project_client.post("/v1/projects", json={"name": "zz-slack-split"})).json()
    path = f"/v1/projects/{created['id']}"
    conversations = SqlAlchemyConversationStore(db_uri)
    # As ensure_responder starts one: a plain project session, labeled by the server.
    responder = conversations.create_conversation(
        project_id=created["id"], title=responder_title("1700000000.000100")
    ).id
    conversations.set_labels(
        responder,
        {SLACK_RESPONDER_LABEL_KEY: responder_label(uuid4().hex, "1700000000.000100")},
        server_owned=True,
    )
    sub_agent = conversations.create_conversation(
        kind="sub_agent", parent_conversation_id=responder
    ).id
    own_chat = conversations.create_conversation(project_id=created["id"]).id
    today = datetime.now(UTC).date().isoformat()
    for session_id, usd in (
        (created["main_session_id"], 2.0),
        (responder, 4.0),
        (sub_agent, 0.5),
        (own_chat, 8.0),
    ):
        conversations.add_session_daily_cost(session_id, today, usd)

    spend = (await project_client.get(f"{path}/telemetry")).json()["spend"]
    by_role = {row["name"]: row for row in spend["by_role"]}
    assert {name: row["spend_usd"] for name, row in by_role.items()} == {
        "People's own chats": 8.0,
        "Lead": 6.5,
    }
    lead_parts = {part["key"]: part["spend_usd"] for part in by_role["Lead"]["parts"]}
    assert lead_parts == {"own": 2.0, "helpers": 0.0, "side_chats": 0.0, "slack": 4.5}
    assert sum(lead_parts.values()) == by_role["Lead"]["spend_usd"]
    assert spend["total_usd"] == 14.5


def test_a_turn_keeps_its_ticket_when_the_session_later_works_on_another() -> None:
    noon = NOON
    rows = [("s", DAY, 3_000_000, "identity:pm")]
    turns = [("s", noon + 10, 1_000_000), ("s", noon + 20, 2_000_000)]
    acted_a = [("A", "s", noon)]
    first = spend_by_ticket(rows, {}, acted_a, [], {}, {}, turns=turns)
    assert {row["ticket_id"]: row["spend_usd"] for row in first["tickets"]} == {"A": 3.0}
    # No new spend, but the session then works on B and is linked to C.
    later = spend_by_ticket(
        rows, {}, [*acted_a, ("B", "s", noon + 30)], [("C", "s", noon + 40)], {}, {}, turns=turns
    )
    assert {row["ticket_id"]: row["spend_usd"] for row in later["tickets"]} == {"A": 3.0}
    # The day-level split it replaces would have moved half of A's spend to B.
    old = spend_by_ticket(rows, {}, [*acted_a, ("B", "s", noon + 30)], [], {}, {})
    assert {row["ticket_id"]: row["spend_usd"] for row in old["tickets"]} == {"A": 1.5, "B": 1.5}


def _entry(at: int, complete: bool) -> dict:
    return {"stage_id": "merged" if complete else "in_progress", "is_complete": complete, "at": at}


def test_a_finished_ticket_stops_taking_later_turns_after_a_grace_period() -> None:
    start = int(datetime(2026, 6, 10, 0, 6, tzinfo=UTC).timestamp())
    done = start + 19 * 60  # filed 00:06, merged 00:25, the same UTC day
    histories = {"A": [_entry(start, False), _entry(done, True)]}
    turns = [
        ("worker", done - 60, 1_000_000),  # still working on A
        ("worker", done + FINISHED_GRACE_S - 60, 2_000_000),  # the landing/final-update turn
        ("worker", done + FINISHED_GRACE_S + 60, 4_000_000),  # after acting on B
        ("worker", done + 3 * 3600, 8_000_000),  # B is still open, so B (not the link L)
        ("lead", done + 2 * 3600, 16_000_000),  # only acted on A, which is long finished
    ]
    rows = [
        ("worker", DAY, 15_000_000, "identity:analytics"),
        ("lead", DAY, 16_000_000, LEAD_MEMBER_KEY),
    ]
    activity = [
        ("A", "worker", start),
        ("A", "worker", done - 120),
        ("A", "lead", done - 60),
        ("B", "worker", done + FINISHED_GRACE_S),
    ]
    links = [("L", "worker", start)]
    finished = {"A": done}
    split = spend_by_ticket(
        rows, {}, activity, links, finished, {}, turns=turns, spans=finished_spans(histories)
    )
    by_ticket = {row["ticket_id"]: row["spend_usd"] for row in split["tickets"]}
    # A keeps its own turns and the one inside the grace period; later turns go to B.
    assert by_ticket == {"A": 3.0, "B": 12.0}
    # The Lead's later turn no longer lands on finished A; with no open link it's unattributed.
    assert split["unattributed_usd"] == 16.0
    # Role and project totals are untouched: every micro-dollar is still credited once.
    assert split["attributed_usd"] + split["unattributed_usd"] == 31.0


def test_a_reopened_ticket_is_credited_again_from_its_reopening() -> None:
    noon = NOON
    histories = {
        "A": [
            _entry(noon - 3600, False),
            _entry(noon, True),
            _entry(noon + 2 * 3600, False),  # reopened
        ]
    }
    spans = finished_spans(histories)
    assert spans == {"A": [(noon, noon + 2 * 3600)]}
    rows = [("s", DAY, 3_000_000, "identity:pm")]
    activity = [("A", "s", noon - 60)]
    turns = [
        ("s", noon + 3600, 1_000_000),  # A finished an hour ago: not A
        ("s", noon + 2 * 3600 + 60, 2_000_000),  # reopened: A again
    ]
    # Currently open, so it isn't in `finished`; its earlier finished stretch still counts.
    split = spend_by_ticket(rows, {}, activity, [], {}, {}, turns=turns, spans=spans)
    assert {row["ticket_id"]: row["spend_usd"] for row in split["tickets"]} == {"A": 2.0}
    assert split["unattributed_usd"] == 1.0
    # Finishing twice gives two stretches; the open one has no end.
    twice = finished_spans(
        {"B": [_entry(noon, True), _entry(noon + 60, False), _entry(noon + 120, True)]}
    )
    assert twice == {"B": [(noon, noon + 60), (noon + 120, None)]}


def test_turn_attribution_adds_up_with_unlogged_spend_and_open_links() -> None:
    noon = NOON
    rows = [("s", DAY, 5_000_000, "identity:pm"), ("t", DAY, 1_000_000, "identity:pm")]
    turns = [
        # Before any activity: the open linked ticket L takes it.
        ("s", noon - 100, 1_000_000),
        # After acting on A.
        ("s", noon + 10, 2_000_000),
        # Logged more than the day row recorded: scaled down to fit.
        ("t", noon, 1_500_000),
    ]
    links = [("L", "s", noon - 3600), ("D", "s", noon - 3600)]
    # D finished before the first turn, so it isn't open then.
    finished = {"D": noon - 1800}
    split = spend_by_ticket(rows, {}, [("A", "s", noon)], links, finished, {}, turns=turns)
    by_ticket = {row["ticket_id"]: row["spend_usd"] for row in split["tickets"]}
    # s: L $1 and A $2 from turns; its $2 not logged goes by the day rule (A).
    assert by_ticket == {"A": 4.0, "L": 1.0}
    # t: $1 scaled from $1.50 logged, no activity or links, so unattributed.
    assert (split["attributed_usd"], split["unattributed_usd"]) == (5.0, 1.0)


def test_a_priced_turn_logs_its_cost_in_the_usage_log(db_uri: str) -> None:
    from omnigent.server import usage_events
    from omnigent.server.routes._sessions.helpers import _record_daily_cost
    from omnigent.stores.usage_event_store import UsageEventStore

    conversations = SqlAlchemyConversationStore(db_uri)
    project_id = uuid4().hex
    root = conversations.create_conversation(project_id=project_id)
    child = conversations.create_conversation(parent_conversation_id=root.id)
    store = UsageEventStore(db_uri)
    usage_events.set_turn_cost_store(store)
    try:
        _record_daily_cost(child, 0.25, conversations)
        usage_events.record_turn_cost(conversations, child.id, root.id, None, 1).result(timeout=5)
    finally:
        usage_events.set_turn_cost_store(None)
    events = store.events(project_id, since_epoch=None, names=("cost.recorded",))
    # A sub-agent's turn is filed under its root session's project.
    assert [(event.session_id, event.props) for event in events] == [
        (child.id, {"micros": 250_000}),
        (child.id, {"micros": 1}),
    ]


def test_recording_a_turn_cost_never_blocks_or_fails_the_turn(db_uri: str) -> None:
    import threading
    import time

    from omnigent.server import usage_events
    from omnigent.server.routes._sessions.helpers import _record_daily_cost

    conversations = SqlAlchemyConversationStore(db_uri)
    project_id = uuid4().hex
    root = conversations.create_conversation(project_id=project_id)
    child = conversations.create_conversation(parent_conversation_id=root.id)
    release = threading.Event()
    written: list[dict] = []

    class SlowThenFailingStore:
        def record(self, name: str, **fields: object) -> None:
            release.wait(5)
            written.append({"name": name, **fields})
            raise RuntimeError("usage log unavailable")

    usage_events.set_turn_cost_store(SlowThenFailingStore())
    try:
        started = time.monotonic()
        _record_daily_cost(child, 0.25, conversations)
        assert time.monotonic() - started < 1.0  # The slow write didn't hold the turn.
        future = usage_events.record_turn_cost(conversations, child.id, root.id, None, 250_000)
        release.set()
        assert future.result(timeout=5) is None  # The failure was logged and swallowed.
    finally:
        usage_events.set_turn_cost_store(None)
    # A sub-agent's turn is filed under its root session's project.
    assert written[0] == {
        "name": "cost.recorded",
        "project_id": project_id,
        "session_id": child.id,
        "props": {"micros": 250_000},
        "created_at": written[0]["created_at"],
    }
    assert usage_events.record_turn_cost(conversations, child.id, root.id, None, 1) is None


async def test_per_ticket_spend_nests_across_the_24h_7d_and_30d_windows(
    project_client: httpx.AsyncClient,  # noqa: F811 - imported fixture
    project_app: Any,  # noqa: F811 - imported fixture
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each window attributes a session-day from that whole day, so the windows nest.

    The 24h window starts mid-yesterday but its spend covers yesterday whole. Read from
    its start time, yesterday's earlier turns and ticket activity were missing, so their
    spend went by the whole-day fallback to whatever was worked on later, finished tickets
    included, or to unattributed: 24h could report more than 7d and 30d.
    """
    import sqlalchemy as sa

    from omnigent.db.db_models import SqlProjectTicketEvent
    from omnigent.db.utils import get_or_create_engine
    from omnigent.server.routes import project_telemetry
    from omnigent.stores.project_ticket_store import _identifier

    now = int(datetime(2026, 6, 11, 12, tzinfo=UTC).timestamp())
    monkeypatch.setattr(project_telemetry, "now_epoch", lambda: now)

    def at(hour: int) -> int:
        return int(datetime(2026, 6, 10, hour, tzinfo=UTC).timestamp())

    created = (await project_client.post("/v1/projects", json={"name": "zz-nest"})).json()
    path = f"/v1/projects/{created['id']}"
    roles = [
        (
            await project_client.post(
                f"{path}/identities", json={"name": name, "instructions": "x"}
            )
        ).json()
        for name in ("PM", "QA")
    ]
    pm, qa = (role["active_session_id"] for role in roles)
    done = next(
        stage["id"]
        for stage in (await project_client.get(f"{path}/tickets")).json()["stages"]
        if stage["is_complete"]
    )

    async def ticket(title: str, session: str, secret: str, hours: list[int], finish: bool):
        made = (await project_client.post(f"{path}/tickets", json={"title": title})).json()
        headers = _bind_runner(db_uri, session, secret)
        said = await project_client.post(
            f"{path}/tickets/{made['id']}/comments", json={"text": "On it"}, headers=headers
        )
        assert said.status_code < 300, said.text
        if finish:
            await project_client.patch(f"{path}/tickets/{made['id']}", json={"stage_id": done})
        # Created, commented on and (when finished) moved, at these hours yesterday.
        with get_or_create_engine(db_uri).begin() as connection:
            for position, hour in enumerate(hours):
                connection.execute(
                    sa.update(SqlProjectTicketEvent)
                    .where(
                        SqlProjectTicketEvent.ticket_id == _identifier(made["id"]),
                        SqlProjectTicketEvent.position == position,
                    )
                    .values(created_at=at(hour))
                )
        return made["id"]

    # PM works on A in the early morning and finishes it at 03:00, then on B in the evening.
    a = await ticket("A", pm, "pm-secret", [0, 1, 3], finish=True)
    b = await ticket("B", pm, "pm-secret", [18, 19], finish=False)
    # QA works on C before the 24h window's start (12:00 yesterday).
    c = await ticket("C", qa, "qa-secret", [4, 4], finish=False)
    conversations = SqlAlchemyConversationStore(db_uri)
    usage = project_app.state.usage_events
    for session, hour, usd in ((pm, 2, 3.0), (pm, 20, 1.0), (qa, 5, 2.0)):
        usage.record(
            "cost.recorded",
            project_id=created["id"],
            session_id=session,
            props={"micros": int(usd * 1_000_000)},
            created_at=at(hour),
        )
    conversations.add_session_daily_cost(pm, "2026-06-10", 4.0)
    conversations.add_session_daily_cost(qa, "2026-06-10", 2.0)

    split: dict[str, dict[str, float]] = {}
    for window in ("24h", "7d", "30d"):
        spend = (await project_client.get(f"{path}/telemetry", params={"window": window})).json()[
            "spend"
        ]["by_ticket"]
        split[window] = {row["ticket_id"]: row["spend_usd"] for row in spend["tickets"]}
        split[window]["unattributed"] = spend["unattributed_usd"]
    for key in (a, b, c, "unattributed"):
        assert split["24h"].get(key, 0) <= split["7d"].get(key, 0) <= split["30d"].get(key, 0), (
            key,
            split,
        )
    # Every window credits the same turns: A's morning, B's evening, C's before noon.
    expected = {a: 3.0, b: 1.0, c: 2.0, "unattributed": 0.0}
    assert split["24h"] == split["7d"] == split["30d"] == expected


async def test_a_tickets_cost_is_only_the_turns_spent_on_it_not_its_linked_sessions(
    project_client: httpx.AsyncClient,  # noqa: F811 - imported fixture
    project_app: Any,  # noqa: F811 - imported fixture
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long-running role session works A, then B: each ticket's cost is its own turns.

    The badge used to add up each linked session's all-time cost, so every ticket a
    role's chat was linked to showed that chat's whole lifetime spend.
    """
    import sqlalchemy as sa

    from omnigent.db.db_models import SqlProjectTicket, SqlProjectTicketEvent
    from omnigent.db.utils import get_or_create_engine
    from omnigent.stores.project_ticket_store import _identifier

    def at(hour: int) -> int:
        return int(datetime(2026, 6, 10, hour, tzinfo=UTC).timestamp())

    created = (await project_client.post("/v1/projects", json={"name": "zz-ticket-cost"})).json()
    path = f"/v1/projects/{created['id']}"
    roles = [
        (
            await project_client.post(
                f"{path}/identities", json={"name": name, "instructions": "x"}
            )
        ).json()
        for name in ("Designer", "Reviewer")
    ]
    designer, reviewer = (role["active_session_id"] for role in roles)
    done = next(
        stage["id"]
        for stage in (await project_client.get(f"{path}/tickets")).json()["stages"]
        if stage["is_complete"]
    )

    async def ticket(title: str, steps: list[tuple[str, str, int]], finish: int) -> str:
        """Create a ticket at *steps*' first hour and finish it at *finish*.

        Each step is ``(session, secret, hour)``: that session comments then.
        """
        made = (await project_client.post(f"{path}/tickets", json={"title": title})).json()
        await project_client.post(
            f"{path}/tickets/{made['id']}/sessions", json={"session_id": designer}
        )
        hours = [steps[0][2], steps[0][2]]  # Created, then linked to the designer's chat.
        for session, secret, hour in steps:
            said = await project_client.post(
                f"{path}/tickets/{made['id']}/comments",
                json={"text": "Working"},
                headers=_bind_runner(db_uri, session, secret),
            )
            assert said.status_code < 300, said.text
            hours.append(hour)
        await project_client.patch(f"{path}/tickets/{made['id']}", json={"stage_id": done})
        hours.append(finish)
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.update(SqlProjectTicket)
                .where(SqlProjectTicket.id == _identifier(made["id"]))
                .values(created_at=at(hours[0]))
            )
            for position, hour in enumerate(hours):
                connection.execute(
                    sa.update(SqlProjectTicketEvent)
                    .where(
                        SqlProjectTicketEvent.ticket_id == _identifier(made["id"]),
                        SqlProjectTicketEvent.position == position,
                    )
                    .values(created_at=at(hour))
                )
        return made["id"]

    # The designer's chat worked on A in the morning; the reviewer looked at it once.
    a = await ticket("A", [(designer, "d-secret", 2), (reviewer, "r-secret", 4)], finish=6)
    # Then the same chat worked on B in the afternoon.
    b = await ticket("B", [(designer, "d-secret", 14)], finish=16)
    conversations = SqlAlchemyConversationStore(db_uri)
    usage = project_app.state.usage_events
    # A sub-agent of the designer's chat helps with B: its turn counts for its root.
    helper = conversations.create_conversation(parent_conversation_id=designer).id
    for session, hour, usd in (
        (designer, 1, 50.0),  # Before either ticket: neither gets it.
        (designer, 3, 3.0),
        (reviewer, 5, 0.5),
        (designer, 15, 2.0),
        (helper, 15, 1.0),
    ):
        usage.record(
            "cost.recorded",
            project_id=created["id"],
            session_id=session,
            props={"micros": int(usd * 1_000_000)},
            created_at=at(hour),
        )
    conversations.add_session_daily_cost(designer, "2026-06-10", 56.0)
    conversations.add_session_daily_cost(reviewer, "2026-06-10", 0.5)
    # Each session's own running total, which the badge used to show whole.
    conversations.set_session_usage(designer, {"total_cost_usd": 55.0})
    conversations.set_session_usage(reviewer, {"total_cost_usd": 0.5})

    # Only the ticket's own root families' turns are read, not the whole project's.
    asked: list[list[str]] = []
    read_turns = usage.session_micros

    def recording_reads(*args: Any, **kwargs: Any) -> list[tuple[str, int, int]]:
        if kwargs.get("session_ids") is not None:
            asked.append(sorted(kwargs["session_ids"]))
        return read_turns(*args, **kwargs)

    monkeypatch.setattr(usage, "session_micros", recording_reads)
    cost_a = (await project_client.get(f"{path}/tickets/{a}/cost")).json()
    cost_b = (await project_client.get(f"{path}/tickets/{b}/cost")).json()
    assert asked == [sorted([designer, helper, reviewer]), sorted([designer, helper])]
    assert cost_a["cost_usd"] == 3.5
    assert {row["session_id"]: row["cost_usd"] for row in cost_a["sessions"]} == {
        designer: 3.0,
        reviewer: 0.5,
    }
    assert cost_b["cost_usd"] == 3.0
    assert cost_b["sessions"] == [{"session_id": designer, "cost_usd": 3.0, "nested": False}]
    assert (cost_a["session_count"], cost_b["session_count"]) == (2, 1)
    # The same turns as telemetry's spend by ticket, over all time.
    telemetry = (await project_client.get(f"{path}/telemetry", params={"window": "all"})).json()
    by_ticket = {
        row["ticket_id"]: row["spend_usd"] for row in telemetry["spend"]["by_ticket"]["tickets"]
    }
    assert (by_ticket[a], by_ticket[b]) == (3.5, 3.0)
