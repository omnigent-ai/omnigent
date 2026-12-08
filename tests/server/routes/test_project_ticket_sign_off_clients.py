"""A person's sign-off records the app it came from, and the audit lists them by app."""

from __future__ import annotations

from sqlalchemy import select

from omnigent.db.db_models import SqlProjectTicketEvent
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker
from omnigent.entities.project_ticket import TicketActor, UpdateTicket
from tests.server.routes.test_projects_crud import project_agents as project_agents
from tests.server.routes.test_projects_crud import project_app as project_app
from tests.server.routes.test_projects_crud import project_client as project_client

BROWSER = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
CLI = "omnigent-cli/0.24.0 python-httpx/0.28.1"
SCRIPT = "curl/8.5.0"


async def test_each_sign_off_records_its_app_and_the_audit_flags_unknown_ones(
    project_client, project_app
):
    project = (await project_client.post("/v1/projects", json={"name": "Sign-offs"})).json()
    base = f"/v1/projects/{project['id']}/tickets"
    # Created with a sign-off from the board: the created event records it.
    created = await project_client.post(
        base,
        json={"title": "Risky", "labels": [{"key": "risk", "value": "auth"}, {"key": "risk-ok"}]},
        headers={"user-agent": BROWSER},
    )
    assert created.status_code == 201, created.text
    ticket = created.json()
    path = f"{base}/{ticket['id']}"
    labels = [{"key": "risk", "value": "auth"}, {"key": "risk-ok"}]

    async def edit(new_labels: list[dict[str, str]], user_agent: str) -> list[dict[str, str]]:
        response = await project_client.patch(
            path, json={"labels": new_labels}, headers={"user-agent": user_agent}
        )
        assert response.status_code == 200, response.text
        return new_labels

    # The owner's approval from the command-line tool, then owner-ok from a script.
    sha = "b" * 40
    labels = await edit([*labels, {"key": "approved", "value": sha}], CLI)
    labels = await edit([*labels, {"key": "owner-ok", "value": sha}], SCRIPT)
    # A label that isn't a sign-off, and removing one, record no app.
    labels = await edit([*labels, {"key": "area", "value": "board"}], SCRIPT)
    await edit([label for label in labels if label["key"] != "risk-ok"], SCRIPT)
    # An agent's label edit is never a person's sign-off.
    tickets = project_app.state.project_ticket_notifications.tickets
    owner = (await project_client.get(f"{path}/events")).json()["data"][0]["user_id"]
    tickets.update(
        project["id"],
        ticket["id"],
        UpdateTicket(add_labels=[{"key": "waiting", "value": "later"}]),
        TicketActor(user_id=owner, session_id="ab" * 16),
    )

    events = (await project_client.get(f"{path}/events")).json()["data"]
    records = [event["payload"].get("sign_off") for event in events if event["kind"] != "comment"]
    assert records == [
        {"labels": ["risk-ok"], "client": "board", "surface": "web", "user_agent": BROWSER},
        {"labels": ["approved"], "client": "cli", "surface": "cli", "user_agent": CLI},
        {"labels": ["owner-ok"], "client": "unknown", "surface": "script", "user_agent": SCRIPT},
        None,
        None,
        None,
    ]

    audit = (await project_client.get(f"{base}/sign-offs")).json()
    assert audit["counts"] == {
        "board": 1,
        "cli": 1,
        "unknown": 1,
        "assistant": 0,
        "not_recorded": 0,
    }
    assert [entry["labels"] for entry in audit["data"]] == [
        ["owner-ok"],
        ["approved"],
        ["risk-ok"],
    ]
    assert not audit["truncated"]
    flagged = (await project_client.get(f"{base}/sign-offs", params={"client": "unknown"})).json()
    assert [
        (entry["ticket_id"], entry["ticket_title"], entry["labels"], entry["user_agent"])
        for entry in flagged["data"]
    ] == [(ticket["id"], "Risky", ["owner-ok"], SCRIPT)]
    assert flagged["counts"] == audit["counts"]


async def test_the_audit_counts_older_sign_offs_as_not_recorded(
    project_client, project_app, db_uri
):
    project = (await project_client.post("/v1/projects", json={"name": "Older"})).json()
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await project_client.post(base, json={"title": "Before"})).json()
    tickets = project_app.state.project_ticket_notifications.tickets
    owner = (await project_client.get(f"{base}/{ticket['id']}/events")).json()["data"][0][
        "user_id"
    ]
    # A person-shaped actor with no app, as server-side callers build: recorded as unknown.
    tickets.update(
        project["id"],
        ticket["id"],
        UpdateTicket(add_labels=[{"key": "push-ok"}]),
        TicketActor(user_id=owner),
    )
    # An event written before apps were recorded carries only gate_labels_added.
    db = make_named_managed_session_maker(get_or_create_engine(db_uri), query_name_prefix="test")
    with db("strip_sign_off_client") as session:
        row = session.scalars(
            select(SqlProjectTicketEvent)
            .where(SqlProjectTicketEvent.ticket_id == ticket["id"])
            .order_by(SqlProjectTicketEvent.position.desc())
            .limit(1)
        ).one()
        payload = dict(row.payload)
        assert payload.pop("sign_off") == {"labels": ["push-ok"], "client": "unknown"}
        assert payload["gate_labels_added"] == ["push-ok"]
        row.payload = payload

    audit = (await project_client.get(f"{base}/sign-offs")).json()
    assert audit["counts"]["not_recorded"] == 1
    assert [(entry["labels"], entry["client"]) for entry in audit["data"]] == [
        (["push-ok"], "not_recorded")
    ]


async def test_the_audit_rejects_an_unknown_client_filter(project_client):
    project = (await project_client.post("/v1/projects", json={"name": "Filters"})).json()
    response = await project_client.get(
        f"/v1/projects/{project['id']}/tickets/sign-offs", params={"client": "browser"}
    )
    assert response.status_code == 422
