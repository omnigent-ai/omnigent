"""Read state and the Inbox through their routes: cc and ask fan-out at write time, what
a person has read, and the Inbox's access re-check and bounds."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from omnigent.db.db_models import SqlPreference
from omnigent.db.utils import get_or_create_engine
from omnigent.factory import inbox
from omnigent.factory.seen import SeenState, SqlAlchemyFactorySeenStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.ticket_store import (
    INBOX_SETTLED_PAYLOAD_KEY,
    EventActor,
    SqlAlchemyProjectTicketStore,
)
from omnigent.server.auth import LEVEL_EDIT
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.server.routes.test_factory_routes import (
    AS_ALICE,
    AS_BOB,
    _from_agent,
    _project,
    _share,
    _token_only,
)
from tests.server.test_factory_access import _app, _shares
from tests.server.test_project_access_provider import ALICE, BOB

pytestmark = pytest.mark.asyncio
INBOX = "/v1/factory/requests"
CAROL = "carol@example.com"
AS_CAROL = {"X-Forwarded-Email": CAROL}


@pytest_asyncio.fixture
async def board(runtime_init: None, db_uri: str, tmp_path: Path) -> AsyncIterator[Any]:
    """A client, Alice's project with Factory on, and its ticket URL."""
    app, _provider = _app(db_uri, tmp_path, "factory")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        project_id = await _project(client, db_uri)
        yield client, project_id, f"/v1/projects/{project_id}/tickets"
    app.state.factory.close()


def _ok(response: Any) -> Any:
    assert response.status_code == 200, response.text
    return response.json()


async def _inbox(client: httpx.AsyncClient, headers: dict[str, str]) -> list[tuple[str, str]]:
    items = _ok(await client.get(INBOX, headers=headers))["data"]
    return [(item["reason"], item["ticket_id"]) for item in items]


async def test_a_cc_waits_in_the_inbox_until_it_is_read(board: Any, db_uri: str) -> None:
    client, project_id, url = board
    _share(db_uri, project_id, LEVEL_EDIT)
    ticket = _ok(await client.post(url, json={"title": "Copy"}, headers=AS_ALICE))["id"]
    comment = _ok(
        await client.post(
            f"{url}/{ticket}/comments", json={"text": "@bob can you read this?"}, headers=AS_ALICE
        )
    )["comment"]
    assert comment["payload"]["cc"] == [BOB]
    assert await _inbox(client, AS_BOB) == [("cc", ticket)]
    assert await _inbox(client, AS_ALICE) == []
    # Nothing else cc's: an agent, a mention in code, or someone the board isn't shared with.
    for headers, text in (
        (_from_agent(db_uri, ALICE), "@bob look"),
        (AS_ALICE, "see `@bob` in the config"),
        (AS_ALICE, "@carol@example.com look"),
    ):
        posted = _ok(
            await client.post(f"{url}/{ticket}/comments", json={"text": text}, headers=headers)
        )
        assert "cc" not in posted["comment"]["payload"]
    # Reading past it clears it.
    seen = f"{url}/{ticket}/seen"
    _ok(await client.post(seen, json={"position": comment["position"]}, headers=AS_BOB))
    assert await _inbox(client, AS_BOB) == []
    # A description cc's too.
    described = await client.post(
        url, json={"title": "New", "description": "For @Bob"}, headers=AS_ALICE
    )
    assert await _inbox(client, AS_BOB) == [("cc", _ok(described)["id"])]


async def test_an_ask_waits_on_its_responders_until_someone_answers(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, project_id, url = board
    _share(db_uri, project_id, LEVEL_EDIT)
    ticket = _ok(await client.post(url, json={"title": "Bob's"}, headers=AS_BOB))["id"]
    agent = _from_agent(db_uri, ALICE)
    ask = {"add_labels": [{"key": "needs-human"}], "comment": "Which database?"}
    _ok(await client.patch(f"{url}/{ticket}", json=ask, headers=agent))
    # Routed to the requester; the owner may answer but isn't asked.
    assert await _inbox(client, AS_BOB) == [("ask", ticket)]

    assert await _inbox(client, AS_ALICE) == []
    # Bob's answer clears it from every responder's Inbox.
    _ok(await client.post(f"{url}/{ticket}/comments", json={"text": "Postgres"}, headers=AS_BOB))
    assert await _inbox(client, AS_BOB) == []

    # A new ask to someone else replaces it; removing needs-human withdraws it.
    _ok(await client.patch(f"{url}/{ticket}", json=ask, headers=agent))
    assert await _inbox(client, AS_BOB) == [("ask", ticket)]
    to_alice = {"add_labels": [{"key": "needs-human", "value": "@alice ok?"}]}
    _ok(await client.patch(f"{url}/{ticket}", json=to_alice, headers=_from_agent(db_uri, ALICE)))
    assert await _inbox(client, AS_BOB) == []
    assert await _inbox(client, AS_ALICE) == [("ask", ticket)]
    withdraw = {"remove_labels": ["needs-human"]}
    _ok(await client.patch(f"{url}/{ticket}", json=withdraw, headers=_from_agent(db_uri, ALICE)))
    assert await _inbox(client, AS_ALICE) == []

    # An entry whose ticket lost needs-human some other way is dropped when read.
    _ok(await client.patch(f"{url}/{ticket}", json=to_alice, headers=_from_agent(db_uri, ALICE)))
    SqlAlchemyProjectTicketStore(db_uri).update_ticket(
        project_id, ticket, actor=EventActor(user_id=ALICE), labels=[]
    )
    assert await _inbox(client, AS_ALICE) == []

    # Any edit by someone who may answer takes it out of the Inbox; needs-human stays.
    _ok(await client.patch(f"{url}/{ticket}", json=ask, headers=agent))
    assert await _inbox(client, AS_BOB) == [("ask", ticket)]
    edited = await client.patch(f"{url}/{ticket}", json={"title": "Retitled"}, headers=AS_BOB)
    assert _ok(edited)["ask"] is not None
    assert await _inbox(client, AS_BOB) == []

    # Earlier committed ask/answer fan-outs may arrive after a newer ask.
    pending: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    update_each = inbox._update_each

    def delay(*args: Any, **kwargs: Any) -> int:
        pending.append((args, kwargs))
        return 0

    with monkeypatch.context() as delayed:
        delayed.setattr(inbox, "_update_each", delay)
        first = {"add_labels": [{"key": "needs-human", "value": "@bob first question"}]}
        _ok(await client.patch(f"{url}/{ticket}", json=first, headers=agent))
        _ok(await client.post(f"{url}/{ticket}/comments", json={"text": "Done"}, headers=AS_BOB))
    latest = _ok(await client.patch(f"{url}/{ticket}", json=ask, headers=agent))["ask"]
    for args, kwargs in reversed(pending):
        assert update_each(*args, **kwargs) == 0
    state = SqlAlchemyFactorySeenStore(db_uri).get(BOB, project_id)
    assert [entry["position"] for entry in state.asks] == [latest["position"]]
    assert await _inbox(client, AS_BOB) == [("ask", ticket)]
    # Read markers dismiss cc notifications, but an unanswered ask still waits.
    _ok(
        await client.post(
            f"{url}/{ticket}/seen", json={"position": latest["position"]}, headers=AS_BOB
        )
    )
    assert await _inbox(client, AS_BOB) == [("ask", ticket)]

    # A responder edit dismisses the Inbox entry without removing needs-human.
    # Its withdrawal must also prevent the original delayed raise from returning.
    pending.clear()
    with monkeypatch.context() as delayed:
        delayed.setattr(inbox, "_update_each", delay)
        _ok(await client.patch(f"{url}/{ticket}", json=first, headers=agent))
    edited = _ok(await client.patch(f"{url}/{ticket}", json={"title": "Settled"}, headers=AS_BOB))
    assert edited["ask"] is not None
    assert await _inbox(client, AS_BOB) == []
    settled = SqlAlchemyProjectTicketStore(db_uri).latest_event(project_id, ticket, "ask")
    assert settled is not None and settled.payload[INBOX_SETTLED_PAYLOAD_KEY] is True
    events = _ok(await client.get(f"{url}/{ticket}/events", headers=AS_ALICE))["data"]
    assert all(INBOX_SETTLED_PAYLOAD_KEY not in event["payload"] for event in events)
    # Settlement survives eviction of the responder's entire preference row.
    assert SqlAlchemyFactorySeenStore(db_uri).delete_project(project_id, [BOB]) == 1
    for args, kwargs in pending:
        assert update_each(*args, **kwargs) == 0
    assert await _inbox(client, AS_BOB) == []

    # An older routed responder cannot reappear after a newer ask reroutes it.
    pending.clear()
    with monkeypatch.context() as delayed:
        delayed.setattr(inbox, "_update_each", delay)
        _ok(await client.patch(f"{url}/{ticket}", json=ask, headers=agent))
    _ok(await client.patch(f"{url}/{ticket}", json=to_alice, headers=agent))
    # The authoritative generation also protects responders after preference eviction.
    assert SqlAlchemyFactorySeenStore(db_uri).delete_project(project_id, [BOB]) == 1
    for args, kwargs in pending:
        assert update_each(*args, **kwargs) == 0
    assert await _inbox(client, AS_BOB) == []
    assert await _inbox(client, AS_ALICE) == [("ask", ticket)]


async def test_a_failed_inbox_update_doesnt_fail_the_write(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client, project_id, url = board
    _share(db_uri, project_id, LEVEL_EDIT)
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    SqlProjectShareProvider(db_uri).grant(project, CAROL, LEVEL_EDIT, actor=ALICE)
    ticket = _ok(await client.post(url, json={"title": "Bob's"}, headers=AS_BOB))["id"]
    # Bob's row can't be written; everyone else's can.
    original = SqlAlchemyFactorySeenStore.update

    def update(store: Any, user_id: str, board_id: str, change: Any) -> SeenState:
        if user_id == BOB:
            raise RuntimeError(f"row for {user_id} is gone")
        return original(store, user_id, board_id, change)

    counted: list[tuple[str, int]] = []
    monkeypatch.setattr(SqlAlchemyFactorySeenStore, "update", update)
    monkeypatch.setattr(inbox, "_count_failures", lambda *failure: counted.append(failure))
    text = "@bob @carol the launch plan"
    with caplog.at_level(logging.WARNING, logger=inbox.__name__):
        posted = await client.post(
            f"{url}/{ticket}/comments", json={"text": text}, headers=AS_ALICE
        )
    # The comment is stored once and the request succeeds; Carol's cc still lands.
    assert sorted(_ok(posted)["comment"]["payload"]["cc"]) == [BOB, CAROL]
    events = _ok(await client.get(f"{url}/{ticket}/events", headers=AS_ALICE))["data"]
    assert [event["kind"] for event in events].count("comment") == 1
    assert await _inbox(client, AS_CAROL) == [("cc", ticket)]
    assert counted == [("cc", 1)]
    [logged] = [record.getMessage() for record in caplog.records if record.name == inbox.__name__]
    assert "RuntimeError" in logged and ticket in logged
    assert "launch plan" not in logged and BOB not in logged
    # Raising an ask and withdrawing it succeed the same way.
    ask = {"add_labels": [{"key": "needs-human"}], "comment": "Which database?"}
    raised = _ok(
        await client.patch(f"{url}/{ticket}", json=ask, headers=_from_agent(db_uri, ALICE))
    )
    assert raised["ask"] is not None
    withdraw = {"remove_labels": ["needs-human"]}
    _ok(await client.patch(f"{url}/{ticket}", json=withdraw, headers=AS_BOB))
    assert counted == [("cc", 1), ("ask", 1), ("withdraw", 1)]


@pytest.mark.parametrize("board_count", [1, 3])
async def test_the_inbox_rechecks_access_and_reads_a_bounded_set_of_tickets(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, board_count: int
) -> None:
    client, project_id, url = board
    project_ids = [project_id]
    for _ in range(board_count - 1):
        project_ids.append(await _project(client, db_uri))
    tickets = []
    for project_id in project_ids:
        _share(db_uri, project_id, LEVEL_EDIT)
        url = f"/v1/projects/{project_id}/tickets"
        for index in range(3):
            ticket = _ok(await client.post(url, json={"title": f"t{index}"}, headers=AS_ALICE))[
                "id"
            ]
            await client.post(f"{url}/{ticket}/comments", json={"text": "@bob"}, headers=AS_ALICE)
            tickets.append(ticket)
    assert {ticket for _, ticket in await _inbox(client, AS_BOB)} == set(tickets)
    monkeypatch.setattr(inbox, "HUMAN_REQUEST_MAX", 2)
    with recorded_statements(db_uri) as statements:
        page = _ok(await client.get(INBOX, params={"limit": board_count}, headers=AS_BOB))
        assert len(page["data"]) == 2
    assert len([sql for sql in statements if "FROM project_tickets" in sql]) == 2
    assert page["next_cursor"] is not None
    if board_count == 3:
        assert len(page["next_cursor"]) > 200
    # A new earlier board must not displace the unfinished boards from their cursor.
    client._transport.app.state.factory.seen.update(BOB, "0" * 32, lambda state, now: None)
    found = [item["ticket_id"] for item in page["data"]]
    while page["next_cursor"] is not None:
        with recorded_statements(db_uri) as statements:
            page = _ok(
                await client.get(INBOX, params={"after": page["next_cursor"]}, headers=AS_BOB)
            )
        assert len([sql for sql in statements if "FROM project_tickets" in sql]) <= 2
        found.extend(item["ticket_id"] for item in page["data"])
    assert len(found) == len(tickets) and set(found) == set(tickets)
    for project_id in project_ids:
        _shares(db_uri, project_id, None)
    assert await _inbox(client, AS_BOB) == []
    for malformed in ("not-a-project", "inbox:[null,42,2,[]]", "inbox:{}"):
        bad = await client.get(INBOX, params={"after": malformed}, headers=AS_BOB)
        assert bad.status_code == 400


async def test_people_mark_what_they_have_read(board: Any, db_uri: str) -> None:
    client, project_id, url = board
    _share(db_uri, project_id, LEVEL_EDIT)
    ticket = _ok(await client.post(url, json={"title": "Read me"}, headers=AS_ALICE))["id"]
    read_state = f"/v1/projects/{project_id}/read-state"
    [state] = _ok(await client.get(read_state, headers=AS_BOB))["data"]
    assert (state["unread"], state["seen_position"], state["last_position"]) == (True, None, 0)
    seen = f"{url}/{ticket}/seen"
    for from_agent in (_from_agent(db_uri, BOB), _token_only(BOB)):
        refused = await client.post(seen, json={"position": 0}, headers=from_agent)
        assert refused.status_code == 403, refused.text
    marked = _ok(await client.post(seen, json={"position": 99}, headers=AS_BOB))
    assert marked == {"ticket_id": ticket, "seen_position": 0}
    [state] = _ok(await client.get(read_state, headers=AS_BOB))["data"]
    assert state["unread"] is False
    await client.post(f"{url}/{ticket}/comments", json={"text": "news"}, headers=AS_ALICE)
    [state] = _ok(await client.get(read_state, headers=AS_BOB))["data"]
    assert (state["unread"], state["seen_position"], state["last_position"]) == (True, 0, 1)
    # Alice's state is her own.
    [own] = _ok(await client.get(read_state, headers=AS_ALICE))["data"]
    assert own["seen_position"] is None
    missing = await client.post(
        f"{url}/{uuid.uuid4().hex}/seen", json={"position": 0}, headers=AS_BOB
    )
    assert missing.status_code == 404


async def test_deleting_the_project_removes_everyones_read_state(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("omnigent.factory.runtime.PROJECT_DELETE_MAX_BATCHES", 1)
    monkeypatch.setattr("omnigent.factory.runtime.SHARED_PROJECT_PAGE", 1)
    monkeypatch.setattr("omnigent.factory.share_provider.DELETE_BATCH", 1)
    client, project_id, url = board
    _share(db_uri, project_id, LEVEL_EDIT)
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    SqlProjectShareProvider(db_uri).grant(project, CAROL, LEVEL_EDIT, actor=ALICE)
    ticket = _ok(await client.post(url, json={"title": "t"}, headers=AS_ALICE))["id"]
    for headers in (AS_ALICE, AS_BOB, AS_CAROL):
        _ok(await client.post(f"{url}/{ticket}/seen", json={"position": 0}, headers=headers))

    def rows() -> int:
        count = sa.select(sa.func.count()).where(SqlPreference.key == f"factory_seen:{project_id}")
        with get_or_create_engine(db_uri).connect() as conn:
            return conn.execute(count).scalar_one()

    assert rows() == 3
    deleted = await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE)
    assert deleted.status_code in (200, 204), deleted.text
    assert rows() == 0
