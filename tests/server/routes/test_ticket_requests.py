import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import update
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlProjectTicket
from omnigent.db.utils import get_or_create_engine
from omnigent.entities.project_ticket import (
    CommentOnTicket,
    CreateTicket,
    TicketActor,
    UpdateTicket,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.project_ticket_store import ProjectTicketStore
from tests.server.routes.test_projects_crud import ALICE, BOB, _as_user
from tests.server.routes.test_projects_crud import multi_user_app as multi_user_app
from tests.server.routes.test_projects_crud import multi_user_client as multi_user_client
from tests.server.routes.test_projects_crud import project_agents as project_agents

PATH = "/v1/inbox/ticket-requests"


async def _requests(client, user: str) -> list[str]:
    response = await client.get(PATH, headers=_as_user(user))
    assert response.status_code == 200, response.text
    # The viewer's own recent answers are receipts, not asks.
    return sorted(
        item["title"] for item in response.json()["data"] if item["reason"] != "answered"
    )


async def test_needs_human_asks_reach_only_their_responders_and_clear_for_all(
    multi_user_client, db_uri
):
    client = multi_user_client
    project = (
        await client.post("/v1/projects", json={"name": "Asks"}, headers=_as_user(ALICE))
    ).json()
    shared = await client.post(
        f"/v1/projects/{project['id']}/shares", json={"user_id": BOB}, headers=_as_user(ALICE)
    )
    assert shared.status_code == 200, shared.text
    # Approvers are typed by hand: one listed in other letter case still gets and answers asks.
    configured = await client.patch(
        f"/v1/projects/{project['id']}",
        json={"config": {"product_approvers": [BOB.upper()]}},
        headers=_as_user(ALICE),
    )
    assert configured.status_code == 200, configured.text

    store = ProjectTicketStore(db_uri)
    worker = TicketActor(ALICE, uuid4().hex, uuid4().hex)
    tickets = {}
    for title, kind in (("Feature", "feature"), ("Fix", "fix")):
        ticket = store.create(
            project["id"],
            CreateTicket(title=title, labels=[{"key": "kind", "value": kind}]),
            # Bob's feature needs product-ok; the owner's own fix doesn't.
            TicketActor(BOB if kind == "feature" else ALICE),
        )
        store.update(
            project["id"],
            ticket["id"],
            UpdateTicket(labels=[{"key": "kind", "value": kind}, {"key": "needs-human"}]),
            worker,
        )
        tickets[title] = ticket["id"]

    # A feature awaiting product-ok goes to every approver; other asks only to the owner.
    assert await _requests(client, ALICE) == ["Feature", "Fix"]
    assert await _requests(client, BOB) == ["Feature"]

    # One approver answering clears it for both, while the label is still set.
    base = f"/v1/projects/{project['id']}/tickets"
    answered = await client.post(
        f"{base}/{tickets['Feature']}/comments",
        json={"text": "Looks good, adding product-ok."},
        headers=_as_user(BOB),
    )
    assert answered.status_code in (200, 201), answered.text
    assert await _requests(client, ALICE) == ["Fix"]
    assert await _requests(client, BOB) == []

    # Removing the label clears the owner's ask.
    cleared = await client.patch(
        f"{base}/{tickets['Fix']}",
        json={"labels": [{"key": "kind", "value": "fix"}]},
        headers=_as_user(ALICE),
    )
    assert cleared.status_code == 200, cleared.text
    assert await _requests(client, ALICE) == []


async def test_inbox_sessions_open_their_one_ticket_and_asks_carry_their_question(
    multi_user_client, db_uri
):
    client = multi_user_client
    project = (
        await client.post("/v1/projects", json={"name": "Routes"}, headers=_as_user(ALICE))
    ).json()
    conversations = SqlAlchemyConversationStore(db_uri)
    worker = conversations.create_conversation(project_id=project["id"]).id
    lead = conversations.create_conversation(project_id=project["id"]).id
    store = ProjectTicketStore(db_uri)
    titles = ("Worker's ticket", "Another ticket")
    ids = [
        store.create(project["id"], CreateTicket(title=title), TicketActor(ALICE))["id"]
        for title in titles
    ]
    actor = TicketActor(ALICE, worker)
    store.link_session(project["id"], ids[0], worker, "attach", actor)
    for ticket_id in ids:
        store.link_session(project["id"], ticket_id, lead, "attach", TicketActor(ALICE, lead))

    path = f"{PATH}/sessions"
    mapped = await client.get(
        path, params=[("session_id", worker), ("session_id", lead)], headers=_as_user(ALICE)
    )
    assert mapped.status_code == 200, mapped.text
    # The worker opens its one ticket; a session on several tickets keeps its chat.
    assert mapped.json()["data"] == {
        worker: {
            "ticket_id": ids[0],
            "title": titles[0],
            "project_id": project["id"],
            "project_name": "Routes",
        }
    }
    # Someone without access to the project learns nothing.
    outsider = await client.get(path, params={"session_id": worker}, headers=_as_user(BOB))
    assert outsider.json()["data"] == {}

    # The ask links to the asking session's question, not the label change.
    store.update(project["id"], ids[0], UpdateTicket(labels=[{"key": "needs-human"}]), actor)
    store.comment(project["id"], ids[0], CommentOnTicket(text="Which option?"), actor)
    request = (await client.get(PATH, headers=_as_user(ALICE))).json()["data"][0]
    events = store.events(project["id"], ids[0], user_id=ALICE)["data"]
    question = next(event for event in events if event["payload"].get("text") == "Which option?")
    assert request["question"] == "Which option?"
    assert request["ask_position"] == question["position"]


async def test_a_person_who_raises_an_ask_neither_sees_nor_answers_it(multi_user_client, db_uri):
    client = multi_user_client
    project = (
        await client.post("/v1/projects", json={"name": "Owner asks"}, headers=_as_user(ALICE))
    ).json()
    await client.post(
        f"/v1/projects/{project['id']}/shares", json={"user_id": BOB}, headers=_as_user(ALICE)
    )
    await client.patch(
        f"/v1/projects/{project['id']}",
        json={"config": {"product_approvers": [BOB]}},
        headers=_as_user(ALICE),
    )
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (
        await client.post(
            base,
            json={"title": "Bob's feature", "labels": [{"key": "kind", "value": "feature"}]},
            headers=_as_user(BOB),
        )
    ).json()
    raised = await client.patch(
        f"{base}/{ticket['id']}",
        json={
            "labels": [{"key": "kind", "value": "feature"}, {"key": "needs-human"}],
            "comment": "Bob, can you OK this?",
        },
        headers=_as_user(ALICE),
    )
    assert raised.status_code == 200, raised.text
    followup = await client.post(
        f"{base}/{ticket['id']}/comments", json={"text": "Any thoughts?"}, headers=_as_user(ALICE)
    )
    assert followup.status_code == 201, followup.text
    # The owner asked Bob: only Bob sees it, and the owner's follow-up doesn't answer it.
    assert await _requests(client, ALICE) == []
    bob = (await client.get(PATH, headers=_as_user(BOB))).json()["data"]
    assert [item["title"] for item in bob] == ["Bob's feature"]
    assert bob[0]["question"] == "Bob, can you OK this?" and bob[0]["raised_by_user_id"] == ALICE


async def test_agents_and_inbox_name_exactly_the_configured_product_approvers(multi_user_client):
    client = multi_user_client
    carol = "carol@example.com"
    project = (
        await client.post("/v1/projects", json={"name": "Approvers"}, headers=_as_user(ALICE))
    ).json()
    for member in (BOB, carol):
        await client.post(
            f"/v1/projects/{project['id']}/shares",
            json={"user_id": member},
            headers=_as_user(ALICE),
        )
    await client.patch(
        f"/v1/projects/{project['id']}",
        json={"config": {"product_approvers": [BOB]}},
        headers=_as_user(ALICE),
    )
    base = f"/v1/projects/{project['id']}/tickets"
    labels = [{"key": "kind", "value": "feature"}]
    ticket = (
        await client.post(base, json={"title": "Gated", "labels": labels}, headers=_as_user(BOB))
    ).json()
    path = f"{base}/{ticket['id']}"

    # Ticket reads list the owner first, then the configured approvers; members aren't in it.
    read = (await client.get(path, headers=_as_user(carol))).json()
    assert read["product_approvers"] == [ALICE, BOB]

    # A member who isn't an approver is told who can approve and how to become one.
    refused = await client.patch(
        path,
        json={"labels": [*labels, {"key": "product-ok", "value": "yes"}]},
        headers=_as_user(carol),
    )
    assert refused.status_code == 403, refused.text
    message = refused.json()["error"]["message"]
    assert f"{ALICE}, {BOB}" in message
    assert f"ask {ALICE} to add you under Product approvers in project settings" in message

    # The Inbox routes the product ask to exactly the people agents are told to ask.
    raised = await client.patch(
        path, json={"labels": [*labels, {"key": "needs-human"}]}, headers=_as_user(carol)
    )
    assert raised.status_code == 200, raised.text
    for viewer in (ALICE, BOB):
        items = (await client.get(PATH, headers=_as_user(viewer))).json()["data"]
        assert [item["responders"] for item in items] == [sorted(read["product_approvers"])]
    assert (await client.get(PATH, headers=_as_user(carol))).json()["data"] == []

    # An approver adding product-ok answers the ask for everyone, owner included.
    approved = await client.patch(
        path,
        json={"labels": [*labels, {"key": "needs-human"}, {"key": "product-ok", "value": "yes"}]},
        headers=_as_user(BOB),
    )
    assert approved.status_code == 200, approved.text
    for viewer in (ALICE, BOB):
        assert (await client.get(PATH, headers=_as_user(viewer))).json()["data"] == []


async def test_an_approver_cannot_clear_what_only_the_owner_can_answer(multi_user_client, db_uri):
    client = multi_user_client
    project = (
        await client.post("/v1/projects", json={"name": "Owner gates"}, headers=_as_user(ALICE))
    ).json()
    await client.post(
        f"/v1/projects/{project['id']}/shares", json={"user_id": BOB}, headers=_as_user(ALICE)
    )
    await client.patch(
        f"/v1/projects/{project['id']}",
        json={"config": {"product_approvers": [BOB]}},
        headers=_as_user(ALICE),
    )
    store = ProjectTicketStore(db_uri)
    worker = TicketActor(ALICE, uuid4().hex, uuid4().hex)
    base = f"/v1/projects/{project['id']}/tickets"
    feature = [{"key": "kind", "value": "feature"}]
    product_ok = {"key": "product-ok", "value": "yes"}
    risk = {"key": "risk", "value": "migration"}

    def raise_ask(title: str, labels: list[dict], requester: str = BOB) -> str:
        ticket = store.create(project["id"], CreateTicket(title=title), TicketActor(requester))
        store.update(
            project["id"],
            ticket["id"],
            UpdateTicket(labels=[*labels, {"key": "needs-human"}]),
            worker,
        )
        return f"{base}/{ticket['id']}"

    # One ask covering product-ok and risk-ok: Bob's product-ok leaves the risk-ok part,
    # which Alice or Bob (a product approver, though he requested it) may still give.
    risky = raise_ask("Risky feature", [*feature, risk])
    assert await _requests(client, BOB) == ["Risky feature"]
    approved = await client.patch(
        risky,
        json={"labels": [*feature, risk, {"key": "needs-human"}, product_ok]},
        headers=_as_user(BOB),
    )
    assert approved.status_code == 200, approved.text

    # A question on the owner's own approved feature: Bob's comment doesn't answer it.
    question = raise_ask("Owner question", [*feature, product_ok], requester=ALICE)
    commented = await client.post(
        f"{question}/comments", json={"text": "Looks fine to me."}, headers=_as_user(BOB)
    )
    assert commented.status_code == 201, commented.text

    assert await _requests(client, ALICE) == ["Owner question", "Risky feature"]
    assert await _requests(client, BOB) == ["Risky feature"]


async def test_a_persons_cc_lists_the_ticket_in_a_members_inbox_until_read(
    multi_user_client, db_uri
):
    client = multi_user_client
    project = (
        await client.post("/v1/projects", json={"name": "Cc"}, headers=_as_user(ALICE))
    ).json()
    shared = await client.post(
        f"/v1/projects/{project['id']}/shares", json={"user_id": BOB}, headers=_as_user(ALICE)
    )
    assert shared.status_code == 200, shared.text
    store = ProjectTicketStore(db_uri)
    ticket = store.create(project["id"], CreateTicket(title="Export"), TicketActor(ALICE))
    path = f"/v1/projects/{project['id']}/tickets/{ticket['id']}"

    # An agent naming a person doesn't cc them; agents ask with needs-human instead.
    store.comment(
        project["id"],
        ticket["id"],
        CommentOnTicket(text="@Bob have a look"),
        TicketActor(ALICE, uuid4().hex, uuid4().hex),
    )
    posted = await client.post(
        f"{path}/comments", json={"text": "@Bob can you check the CSV?"}, headers=_as_user(ALICE)
    )
    assert posted.status_code == 201, posted.text

    response = await client.get(PATH, headers=_as_user(BOB))
    [entry] = response.json()["data"]
    assert entry["reason"] == "cc" and entry["title"] == "Export"
    assert entry["raised_by_user_id"] == ALICE
    assert entry["question"] == "@Bob can you check the CSV?"
    # The commenter isn't cc'd, and the cc is recorded on the comment for display.
    assert await _requests(client, ALICE) == []
    events = (await client.get(f"{path}/events", headers=_as_user(BOB))).json()["data"]
    assert events[-1]["payload"]["cc"] == [{"user_id": BOB, "name": "Bob"}]
    assert "mentions" not in events[-1]["payload"]

    # Reading the ticket past the comment clears it.
    seen = await client.put(
        f"{path}/read-state",
        json={"seen_position": entry["ask_position"]},
        headers=_as_user(BOB),
    )
    assert seen.status_code == 200, seen.text
    assert await _requests(client, BOB) == []


async def test_a_new_tickets_description_ccs_the_people_it_names(multi_user_client):
    client = multi_user_client
    project = (
        await client.post("/v1/projects", json={"name": "Filed"}, headers=_as_user(ALICE))
    ).json()
    shared = await client.post(
        f"/v1/projects/{project['id']}/shares", json={"user_id": BOB}, headers=_as_user(ALICE)
    )
    assert shared.status_code == 200, shared.text
    created = await client.post(
        f"/v1/projects/{project['id']}/tickets",
        json={"title": "Stories", "description": "Make sure @Bob reviews these. @Lead, plan it."},
        headers=_as_user(ALICE),
    )
    assert created.status_code == 201, created.text

    [entry] = (await client.get(PATH, headers=_as_user(BOB))).json()["data"]
    assert entry["reason"] == "cc" and entry["title"] == "Stories"
    assert entry["question"] == "Make sure @Bob reviews these. @Lead, plan it."
    assert await _requests(client, ALICE) == []
    path = f"/v1/projects/{project['id']}/tickets/{created.json()['id']}"
    [event] = (await client.get(f"{path}/events", headers=_as_user(BOB))).json()["data"]
    assert event["kind"] == "created"
    assert event["payload"]["cc"] == [{"user_id": BOB, "name": "Bob"}]
    # Team members it names are recorded and woken, as on a comment.
    assert [mention["name"] for mention in event["payload"]["mentions"]] == ["Lead"]


async def test_an_approver_gives_risk_ok_on_any_ticket_their_own_included(
    multi_user_client, db_uri
):
    client = multi_user_client
    project = (
        await client.post("/v1/projects", json={"name": "Approver risk"}, headers=_as_user(ALICE))
    ).json()
    await client.post(
        f"/v1/projects/{project['id']}/shares", json={"user_id": BOB}, headers=_as_user(ALICE)
    )
    await client.patch(
        f"/v1/projects/{project['id']}",
        json={"config": {"product_approvers": [BOB]}},
        headers=_as_user(ALICE),
    )
    store = ProjectTicketStore(db_uri)
    worker = TicketActor(ALICE, uuid4().hex, uuid4().hex)
    base = f"/v1/projects/{project['id']}/tickets"
    risk = [{"key": "risk", "value": "migration"}, {"key": "needs-human"}]

    def ask(title: str, requester: str) -> str:
        ticket = store.create(project["id"], CreateTicket(title=title), TicketActor(requester))
        store.update(project["id"], ticket["id"], UpdateTicket(labels=risk), worker)
        return f"{base}/{ticket['id']}"

    alices = ask("Alice's risky fix", ALICE), "Alice's risky fix"
    bobs = ask("Bob's risky fix", BOB), "Bob's risky fix"
    # Bob, a product approver, is asked for risk-ok on both, his own request included.
    assert sorted(await _requests(client, BOB)) == sorted([alices[1], bobs[1]])
    for path, _ in (bobs, alices):
        given = await client.patch(
            path, json={"add_labels": [{"key": "risk-ok"}]}, headers=_as_user(BOB)
        )
        assert given.status_code == 200, given.text
        assert {label["key"] for label in given.json()["labels"]} == {"risk", "risk-ok"}
    assert await _requests(client, ALICE) == []


async def test_a_plain_question_goes_to_the_member_who_requested_the_ticket(
    multi_user_client, db_uri
):
    client = multi_user_client
    carol = "carol@example.com"
    project = (
        await client.post("/v1/projects", json={"name": "Routing"}, headers=_as_user(ALICE))
    ).json()
    for member in (BOB, carol):
        shared = await client.post(
            f"/v1/projects/{project['id']}/shares",
            json={"user_id": member},
            headers=_as_user(ALICE),
        )
        assert shared.status_code == 200, shared.text
    await client.patch(
        f"/v1/projects/{project['id']}",
        json={"config": {"product_approvers": [carol]}},
        headers=_as_user(ALICE),
    )
    store = ProjectTicketStore(db_uri)
    worker = TicketActor(ALICE, uuid4().hex, uuid4().hex)
    base = f"/v1/projects/{project['id']}/tickets"

    def raise_ask(title: str, question: str, labels: list[dict] | None = None) -> str:
        ticket = store.create(project["id"], CreateTicket(title=title), TicketActor(BOB))
        store.update(
            project["id"],
            ticket["id"],
            UpdateTicket(labels=[*(labels or []), {"key": "needs-human"}], comment=question),
            worker,
        )
        return ticket["id"]

    plain = raise_ask("Bob's export", "CSV or JSON?")
    named = raise_ask("Bob's report", "@Carol can you pick the chart type?")
    risky = raise_ask("Bob's migration", "OK to migrate?", [{"key": "risk", "value": "db"}])

    async def responders(ticket_id: str) -> list[str]:
        got = await client.get(f"{base}/{ticket_id}", headers=_as_user(ALICE))
        return got.json()["waiting_on"]["responders"]

    # A plain question waits on the requester; one that names someone waits on them.
    assert await responders(plain) == [BOB]
    assert await responders(named) == [carol]
    # A sign-off ask keeps its approvers: the owner and the approver who didn't request it.
    assert await responders(risky) == sorted([ALICE, carol])
    assert await _requests(client, BOB) == ["Bob's export"]
    assert await _requests(client, carol) == ["Bob's migration", "Bob's report"]
    assert await _requests(client, ALICE) == ["Bob's migration"]

    # The requester can't clear a sign-off ask by commenting.
    commented = await client.post(
        f"{base}/{risky}/comments", json={"text": "Sure, go ahead."}, headers=_as_user(BOB)
    )
    assert commented.status_code == 201, commented.text
    assert await responders(risky) == sorted([ALICE, carol])

    # The owner isn't asked a member's question but can still answer it.
    answered = await client.post(
        f"{base}/{plain}/comments", json={"text": "JSON, please."}, headers=_as_user(ALICE)
    )
    assert answered.status_code == 201, answered.text
    assert await _requests(client, BOB) == []


async def test_an_agents_ask_naming_members_reaches_their_inboxes(multi_user_client, db_uri):
    client = multi_user_client
    kasey, elise = "kasey.uhlenhuth@example.com", "elise.gonzales@example.com"
    project = (
        await client.post("/v1/projects", json={"name": "Named"}, headers=_as_user(ALICE))
    ).json()
    for member in (kasey, elise):
        shared = await client.post(
            f"/v1/projects/{project['id']}/shares",
            json={"user_id": member},
            headers=_as_user(ALICE),
        )
        assert shared.status_code == 200, shared.text
    store = ProjectTicketStore(db_uri)
    worker = TicketActor(ALICE, uuid4().hex, uuid4().hex)
    ticket = store.create(project["id"], CreateTicket(title="Stories"), TicketActor(ALICE))
    fyi = store.create(project["id"], CreateTicket(title="FYI only"), TicketActor(ALICE))
    # Display names with a space, as an agent writes them.
    store.update(
        project["id"],
        ticket["id"],
        UpdateTicket(
            labels=[{"key": "needs-human"}],
            comment="@Kasey Uhlenhuth @Elise Gonzales which stories matter most?",
            audience="human",
        ),
        worker,
    )
    # Without needs-human, an agent's @mention doesn't cc a person.
    store.comment(
        project["id"],
        fyi["id"],
        CommentOnTicket(text="@Elise Gonzales heads up", audience="human"),
        worker,
    )
    got = await client.get(
        f"/v1/projects/{project['id']}/tickets/{ticket['id']}", headers=_as_user(ALICE)
    )
    assert got.json()["waiting_on"]["responders"] == [elise, kasey]
    assert await _requests(client, elise) == ["Stories"]
    assert await _requests(client, kasey) == ["Stories"]
    # A person's cc on a ticket that also asks the viewer shows once, as the ask.
    filed = await client.post(
        f"/v1/projects/{project['id']}/tickets",
        json={"title": "Roadmap", "description": "@Elise Gonzales please weigh in."},
        headers=_as_user(ALICE),
    )
    assert filed.status_code == 201, filed.text
    assert await _requests(client, elise) == ["Roadmap", "Stories"]
    store.update(
        project["id"],
        filed.json()["id"],
        UpdateTicket(
            labels=[{"key": "needs-human"}],
            comment="@Elise Gonzales Q3 or Q4?",
            audience="human",
        ),
        worker,
    )
    listed = (await client.get(PATH, headers=_as_user(elise))).json()["data"]
    assert sorted((item["title"], item["reason"]) for item in listed) == [
        ("Roadmap", "owner"),
        ("Stories", "owner"),
    ]
    assert await _requests(client, ALICE) == []


async def test_a_plain_question_on_a_feature_goes_to_the_requester_not_the_approvers(
    multi_user_client, db_uri
):
    client = multi_user_client
    carol = "carol@example.com"
    project = (
        await client.post("/v1/projects", json={"name": "Whimsy"}, headers=_as_user(ALICE))
    ).json()
    for member in (BOB, carol):
        await client.post(
            f"/v1/projects/{project['id']}/shares",
            json={"user_id": member},
            headers=_as_user(ALICE),
        )
    await client.patch(
        f"/v1/projects/{project['id']}",
        json={"config": {"product_approvers": [carol]}},
        headers=_as_user(ALICE),
    )
    store = ProjectTicketStore(db_uri)
    worker = TicketActor(ALICE, uuid4().hex, uuid4().hex)
    feature = [{"key": "kind", "value": "feature"}]
    base = f"/v1/projects/{project['id']}/tickets"

    def raise_ask(title: str, question: str) -> str:
        ticket = store.create(
            project["id"], CreateTicket(title=title, labels=feature), TicketActor(BOB)
        )
        store.update(
            project["id"],
            ticket["id"],
            UpdateTicket(labels=[*feature, {"key": "needs-human"}], comment=question),
            worker,
        )
        return ticket["id"]

    question = raise_ask("Whimsy", "Bob: which whimsy ideas should we build?")
    approval = raise_ask("Launch", "Carol, can you add product-ok so this can land?")

    async def waiting(ticket_id: str) -> dict:
        got = await client.get(f"{base}/{ticket_id}", headers=_as_user(ALICE))
        return got.json()["waiting_on"]

    # A question on a feature waits on its requester; a product-ok ask on approvers.
    plain = await waiting(question)
    assert (plain["reason"], plain["responders"], plain["ask_kind"]) == (
        "owner",
        [BOB],
        "question",
    )
    ask = await waiting(approval)
    assert ask["reason"] == "product-ok" and carol in ask["responders"]
    assert ask["ask_kind"] == "sign-off"
    # The box beside the question still says the product OK is owed, and by whom.
    got = (await client.get(f"{base}/{question}", headers=_as_user(BOB))).json()
    assert got["pending_sign_offs"] == [{"key": "product-ok", "approvers": sorted([ALICE, carol])}]
    inbox = (await client.get(PATH, headers=_as_user(BOB))).json()["data"]
    assert [item["ask_kind"] for item in inbox] == ["question"]
    assert await _requests(client, BOB) == ["Whimsy"]
    assert await _requests(client, carol) == ["Launch"]


async def test_only_a_request_for_an_owed_sign_off_goes_to_every_approver(
    multi_user_client, db_uri
):
    """Mentioning a sign-off in passing keeps a question plain, and an @mention wins."""
    client = multi_user_client
    carol = "carol@example.com"
    project = (
        await client.post("/v1/projects", json={"name": "Signals"}, headers=_as_user(ALICE))
    ).json()
    for member in (BOB, carol):
        await client.post(
            f"/v1/projects/{project['id']}/shares",
            json={"user_id": member},
            headers=_as_user(ALICE),
        )
    await client.patch(
        f"/v1/projects/{project['id']}",
        json={"config": {"product_approvers": [carol]}},
        headers=_as_user(ALICE),
    )
    store = ProjectTicketStore(db_uri)
    worker = TicketActor(ALICE, uuid4().hex, uuid4().hex)
    feature = [{"key": "kind", "value": "feature"}]
    risk = [{"key": "risk", "value": "db"}]
    base = f"/v1/projects/{project['id']}/tickets"

    def raise_ask(title: str, question: str, labels: list[dict]) -> str:
        ticket = store.create(
            project["id"], CreateTicket(title=title, labels=labels), TicketActor(BOB)
        )
        store.update(
            project["id"],
            ticket["id"],
            UpdateTicket(labels=[*labels, {"key": "needs-human"}], comment=question),
            worker,
        )
        return ticket["id"]

    passing = "Each one still needs product-ok from an approver, and one also needs risk-ok."
    owners = raise_ask("Where to build", f"@Alice, main or the branch? {passing}", feature)
    unaddressed = raise_ask("Docs", f"Which docs page first? {passing}", feature)
    sign_off = raise_ask("Launch", "@Alice @Carol: can one of you add `product-ok`?", feature)
    named_risky = raise_ask("Index", f"@Carol, which index should it add? {passing}", risk)
    bare_risky = raise_ask("Migrate", "OK to migrate?", risk)

    async def routed(ticket_id: str) -> tuple[str, list[str], str]:
        got = await client.get(f"{base}/{ticket_id}", headers=_as_user(ALICE))
        waiting = got.json()["waiting_on"]
        return waiting["reason"], waiting["responders"], waiting["ask_kind"]

    # A question that names someone goes to them, whatever sign-offs it mentions.
    assert await routed(owners) == ("owner", [ALICE], "question")
    assert await routed(named_risky) == ("owner", [carol], "question")
    # Un-addressed, a feature's question goes to its requester, as before.
    assert await routed(unaddressed) == ("owner", [BOB], "question")
    # Asking for an owed sign-off, or a bare ask on a risk ticket, stays with the approvers.
    approvers = sorted([ALICE, carol])
    assert await routed(sign_off) == ("product-ok", approvers, "sign-off")
    assert await routed(bare_risky) == ("risk-ok", approvers, "sign-off")
    assert await _requests(client, ALICE) == ["Launch", "Migrate", "Where to build"]
    assert await _requests(client, carol) == ["Index", "Launch", "Migrate"]
    assert await _requests(client, BOB) == ["Docs"]


async def test_an_answer_keeps_a_receipt_of_what_became_of_it(multi_user_client, db_uri):
    client = multi_user_client
    project = (
        await client.post("/v1/projects", json={"name": "Receipt"}, headers=_as_user(ALICE))
    ).json()
    await client.post(
        f"/v1/projects/{project['id']}/shares", json={"user_id": BOB}, headers=_as_user(ALICE)
    )
    store = ProjectTicketStore(db_uri)
    worker = TicketActor(ALICE, uuid4().hex, uuid4().hex)
    ticket = store.create(project["id"], CreateTicket(title="Charts"), TicketActor(BOB))
    store.update(
        project["id"],
        ticket["id"],
        UpdateTicket(labels=[{"key": "needs-human"}], comment="Charts in the PDF? A) yes B) no"),
        worker,
    )
    path = f"/v1/projects/{project['id']}/tickets/{ticket['id']}"

    async def receipt() -> dict | None:
        return (await client.get(path, headers=_as_user(BOB))).json()["my_answer"]

    assert await receipt() is None
    answered = await client.post(
        f"{path}/comments", json={"text": "Decision: A"}, headers=_as_user(BOB)
    )
    assert answered.status_code == 201, answered.text
    got = await receipt()
    assert got["text"] == "Decision: A" and got["asker_session_id"] == worker.session_id
    assert got["delivery"] == "waiting" and got["replied_at"] is None
    # The Inbox keeps it under the viewer's recent answers.
    [entry] = (await client.get(PATH, headers=_as_user(BOB))).json()["data"]
    assert entry["reason"] == "answered" and entry["answer"]["delivery"] == "waiting"
    # Nudge waits for the timeout.
    nudged = await client.post(f"{path}/nudge", headers=_as_user(BOB))
    assert nudged.json() == {"delivered": False, "reason": "too soon"}

    events = (await client.get(f"{path}/events", headers=_as_user(BOB))).json()["data"]
    [answer] = [event for event in events if event["position"] == got["position"]]
    store.mark_notified(project["id"], ticket["id"], answer["id"])
    assert (await receipt())["delivery"] == "sent"
    store.comment(project["id"], ticket["id"], CommentOnTicket(text="On it"), worker)
    got = await receipt()
    assert got["delivery"] == "replied" and got["replied_by_session_id"] == worker.session_id


def _filed_at(db_uri: str, ticket_id: str, created_at: int) -> None:
    """Backdate a ticket, as if it were filed at *created_at*."""
    with Session(get_or_create_engine(db_uri)) as session:
        session.execute(
            update(SqlProjectTicket)
            .where(SqlProjectTicket.id == ticket_id)
            .values(created_at=created_at)
        )
        session.commit()


async def test_a_ticket_nobody_picks_up_reaches_the_owners_inbox_until_triaged(
    multi_user_client, db_uri, monkeypatch
):
    client = multi_user_client
    projects = SqlAlchemyProjectStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    project = projects.create(uuid4().hex, "zz-triage (throwaway)", ALICE)
    projects.add_share(project.id, BOB, user_id=ALICE)
    lead = conversations.create_conversation(project_id=project.id).id
    projects.set_main_session(project.id, lead, user_id=ALICE)
    # Without a router, nobody is meant to pick tickets up.
    no_lead = projects.create(uuid4().hex, "zz-no-lead (throwaway)", ALICE)
    store = ProjectTicketStore(db_uri)
    now = int(time.time())

    def wake(minutes: int) -> str:
        return (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat() + " look again"

    cases = {
        "Untriaged": (project.id, TicketActor(BOB), [], 20),
        "Blank assignee": (project.id, TicketActor(ALICE), [{"key": "assignee"}], 20),
        "Wait passed": (
            project.id,
            TicketActor(ALICE),
            [{"key": "waiting", "value": wake(-30)}],
            40,
        ),
        "Just filed": (project.id, TicketActor(BOB), [], 2),
        "Wait just passed": (
            project.id,
            TicketActor(ALICE),
            [{"key": "waiting", "value": wake(-3)}],
            40,
        ),
        "Parked": (project.id, TicketActor(ALICE), [{"key": "waiting", "value": wake(60)}], 40),
        "Assigned": (
            project.id,
            TicketActor(ALICE),
            [{"key": "assignee", "value": "Platform Engineer"}],
            20,
        ),
        "Asked": (project.id, TicketActor(BOB), [{"key": "needs-human"}], 20),
        "Agent filed": (project.id, TicketActor(ALICE, lead, uuid4().hex), [], 20),
        "No lead": (no_lead.id, TicketActor(ALICE), [], 20),
    }
    ids = {}
    for title, (project_id, actor, labels, minutes_ago) in cases.items():
        ticket = store.create(project_id, CreateTicket(title=title, labels=labels), actor)
        _filed_at(db_uri, ticket["id"], now - minutes_ago * 60)
        ids[title] = ticket["id"]

    async def triage(user: str) -> dict[str, dict]:
        response = await client.get(PATH, headers=_as_user(user))
        assert response.status_code == 200, response.text
        return {
            item["title"]: item for item in response.json()["data"] if item["reason"] == "triage"
        }

    owner = await triage(ALICE)
    assert sorted(owner) == ["Blank assignee", "Untriaged", "Wait passed"]
    assert owner["Untriaged"]["raised_by_user_id"] == BOB
    assert owner["Untriaged"]["responders"] == [ALICE]
    assert owner["Untriaged"]["stage"]["id"] == "open"
    # A passed wake-up counts from its time, not from when the ticket was filed.
    assert owner["Wait passed"]["raised_at"] == pytest.approx(now - 30 * 60, abs=5)
    # Only the owner gets it, not the member who filed it.
    assert await triage(BOB) == {}
    # The loop wakes the Lead sooner, about the same kind of ticket.
    soon = store.untriaged(project.id, user_id=ALICE, before=now - 5 * 60)
    assert sorted(ticket["title"] for ticket in soon) == [
        "Blank assignee",
        "Untriaged",
        "Wait passed",
    ]

    base = f"/v1/projects/{project.id}/tickets"
    assigned = await client.patch(
        f"{base}/{ids['Untriaged']}",
        json={"labels": [{"key": "assignee", "value": "Platform Engineer"}]},
        headers=_as_user(ALICE),
    )
    assert assigned.status_code == 200, assigned.text
    moved = await client.patch(
        f"{base}/{ids['Wait passed']}", json={"stage_id": "in_progress"}, headers=_as_user(ALICE)
    )
    assert moved.status_code == 200, moved.text
    assert sorted(await triage(ALICE)) == ["Blank assignee"]

    monkeypatch.setenv("OMNIGENT_TICKET_TRIAGE_INBOX_SECONDS", "0")
    assert await triage(ALICE) == {}
