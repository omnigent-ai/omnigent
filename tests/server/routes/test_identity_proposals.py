"""Agents propose new role personas or a Lead charter; only the owner, in person, applies one."""

from typing import Any

import httpx
import pytest

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.routes.test_agent_origin_routes import _agent_session, _project
from tests.server.routes.test_projects_crud import ALICE, BOB, _as_user
from tests.server.routes.test_projects_crud import multi_user_app as multi_user_app
from tests.server.routes.test_projects_crud import multi_user_client as multi_user_client
from tests.server.routes.test_projects_crud import project_agents as project_agents

STRANGER = "mallory@example.com"


async def _setup(client: httpx.AsyncClient, db_uri: str) -> dict[str, Any]:
    """Alice's project with an owner-made Reviewer, Bob as a member, and a bound agent."""
    project = await _project(client)
    path = f"/v1/projects/{project['id']}"
    role = (
        await client.post(
            f"{path}/identities",
            json={"name": "Reviewer", "instructions": "Review every change."},
            headers=_as_user(ALICE),
        )
    ).json()
    shared = await client.post(
        f"{path}/shares", json={"user_id": BOB, "role": "member"}, headers=_as_user(ALICE)
    )
    assert shared.status_code == 200, shared.text
    session, token = _agent_session(db_uri, project["id"])
    return {
        "project": project,
        "path": path,
        "role": role,
        "agent": {**_as_user(ALICE), **token, ORCHESTRATION_SOURCE_HEADER: session},
        "token_only": {**_as_user(ALICE), **token},
        "session": session,
    }


async def _propose(
    client: httpx.AsyncClient, setup: dict[str, Any], **body: Any
) -> httpx.Response:
    identity = body.pop("identity", setup["role"]["id"])
    headers = body.pop("headers", None) or setup["agent"]
    return await client.post(
        f"{setup['path']}/identities/{identity}/proposals",
        json={
            "instructions": "Review every change, docs included.",
            "reason": "Owner asked.",
            **body,
        },
        headers=headers,
    )


async def _role_instructions(client: httpx.AsyncClient, setup: dict[str, Any]) -> str:
    roles = (await client.get(f"{setup['path']}/identities", headers=_as_user(ALICE))).json()
    return next(r for r in roles["data"] if r["id"] == setup["role"]["id"])["instructions"]


async def test_an_agent_proposes_and_only_the_owner_in_person_applies_it(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    setup = await _setup(multi_user_client, db_uri)
    proposed = await _propose(multi_user_client, setup)
    assert proposed.status_code == 200, proposed.text
    proposal = proposed.json()["proposal"]
    assert proposal["identity_name"] == "Reviewer"
    assert proposal["current_instructions"] == "Review every change."
    assert proposal["session_id"] == setup["session"] and proposal["stale"] is False
    # Proposing changes nothing.
    assert await _role_instructions(multi_user_client, setup) == "Review every change."

    accept = f"{setup['path']}/identities/proposals/{proposal['id']}/accept"
    for caller, headers, status in (
        ("its own agent", setup["agent"], 403),
        ("token only", setup["token_only"], 403),
        ("a made-up token", {**_as_user(ALICE), RUNNER_TUNNEL_TOKEN_HEADER: "zz"}, 403),
        ("a member", _as_user(BOB), 403),
        ("a stranger", _as_user(STRANGER), 404),
    ):
        refused = await multi_user_client.post(accept, headers=headers)
        assert refused.status_code == status, (caller, refused.text)
        dismissed = await multi_user_client.delete(
            f"{setup['path']}/identities/proposals/{proposal['id']}", headers=headers
        )
        assert dismissed.status_code == status, (caller, dismissed.text)
    assert await _role_instructions(multi_user_client, setup) == "Review every change."

    applied = await multi_user_client.post(accept, headers=_as_user(ALICE))
    assert applied.status_code == 200, applied.text
    assert applied.json() == {
        "id": proposal["id"],
        "identity_id": setup["role"]["id"],
        "accepted": True,
    }
    assert await _role_instructions(multi_user_client, setup) == (
        "Review every change, docs included."
    )
    listed = await multi_user_client.get(
        f"{setup['path']}/identities/proposals", headers=_as_user(ALICE)
    )
    assert listed.json()["data"] == []


async def test_a_proposal_for_the_lead_changes_its_charter_only_once_accepted(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    setup = await _setup(multi_user_client, db_uri)
    proposed = await _propose(
        multi_user_client, setup, identity="orchestrator", instructions="Coordinate the board."
    )
    assert proposed.status_code == 200, proposed.text
    proposal = proposed.json()["proposal"]
    assert proposal["identity_name"] == "Lead" and proposal["current_instructions"] == ""
    store = SqlAlchemyProjectStore(db_uri)

    def charter() -> str | None:
        project = store.get(setup["project"]["id"], user_id=ALICE)
        assert project is not None
        return project.lead_charter

    assert charter() is None
    applied = await multi_user_client.post(
        f"{setup['path']}/identities/proposals/{proposal['id']}/accept", headers=_as_user(ALICE)
    )
    assert applied.status_code == 200, applied.text
    assert charter() == "Coordinate the board."


async def test_a_stale_proposal_cant_overwrite_newer_text(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    setup = await _setup(multi_user_client, db_uri)
    proposal = (await _propose(multi_user_client, setup)).json()["proposal"]
    edited = await multi_user_client.patch(
        f"{setup['path']}/identities/{setup['role']['id']}",
        json={"instructions": "Review every change; block on missing tests."},
        headers=_as_user(ALICE),
    )
    assert edited.status_code == 200, edited.text
    listed = (
        await multi_user_client.get(f"{setup['path']}/identities/proposals", headers=_as_user(BOB))
    ).json()["data"]
    assert [(entry["id"], entry["stale"]) for entry in listed] == [(proposal["id"], True)]
    refused = await multi_user_client.post(
        f"{setup['path']}/identities/proposals/{proposal['id']}/accept", headers=_as_user(ALICE)
    )
    assert refused.status_code == 409, refused.text
    assert await _role_instructions(multi_user_client, setup) == (
        "Review every change; block on missing tests."
    )
    dismissed = await multi_user_client.delete(
        f"{setup['path']}/identities/proposals/{proposal['id']}", headers=_as_user(ALICE)
    )
    assert dismissed.status_code == 200, dismissed.text
    assert dismissed.json()["accepted"] is False


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"instructions": "Review every change."}, 400),
        ({"reason": "  "}, 400),
        ({"instructions": "x" * 8001}, 400),
        ({"identity": "0" * 32}, 404),
        ({"ticket_id": "0" * 32}, 404),
    ],
    ids=["unchanged text", "blank reason", "oversized text", "unknown role", "unknown ticket"],
)
async def test_a_proposal_must_change_something_real(
    multi_user_client: httpx.AsyncClient, db_uri: str, body: dict[str, Any], status: int
) -> None:
    setup = await _setup(multi_user_client, db_uri)
    refused = await _propose(multi_user_client, setup, **body)
    assert refused.status_code == status, refused.text


async def test_who_may_propose(multi_user_client: httpx.AsyncClient, db_uri: str) -> None:
    """People with access and the project's agents may; token-only agents and strangers can't."""
    setup = await _setup(multi_user_client, db_uri)
    by_member = await _propose(multi_user_client, setup, headers=_as_user(BOB))
    assert by_member.status_code == 200, by_member.text
    assert by_member.json()["proposal"]["proposed_by"] == BOB
    assert (
        await _propose(multi_user_client, setup, headers=setup["token_only"])
    ).status_code == 403
    assert (
        await _propose(multi_user_client, setup, headers=_as_user(STRANGER))
    ).status_code == 404


async def test_resolving_posts_the_owners_note_on_the_asking_ticket(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    """The owner's note answers the needs-human ask the agent raised for the change."""
    setup = await _setup(multi_user_client, db_uri)
    tickets = f"{setup['path']}/tickets"
    ticket = (
        await multi_user_client.post(tickets, json={"title": "t"}, headers=_as_user(ALICE))
    ).json()
    asked = await multi_user_client.patch(
        f"{tickets}/{ticket['id']}",
        json={
            "add_labels": [{"key": "needs-human", "value": "Approve the Reviewer change?"}],
            "comment": f"@{ALICE} please approve the proposed Reviewer change.",
            "audience": "human",
        },
        headers=setup["agent"],
    )
    assert asked.status_code == 200, asked.text
    proposal = (await _propose(multi_user_client, setup, ticket_id=ticket["id"])).json()[
        "proposal"
    ]
    assert proposal["ticket_id"] == ticket["id"]
    linked = await multi_user_client.get(
        f"{setup['path']}/identities/proposals",
        params={"ticket_id": ticket["id"]},
        headers=_as_user(ALICE),
    )
    assert [entry["id"] for entry in linked.json()["data"]] == [proposal["id"]]

    applied = await multi_user_client.post(
        f"{setup['path']}/identities/proposals/{proposal['id']}/accept", headers=_as_user(ALICE)
    )
    assert applied.status_code == 200, applied.text
    stored = (
        await multi_user_client.get(f"{tickets}/{ticket['id']}", headers=_as_user(ALICE))
    ).json()
    stored = stored.get("ticket", stored)
    assert "needs-human" not in {label["key"] for label in stored["labels"]}
    comments = (
        await multi_user_client.get(
            f"{tickets}/{ticket['id']}/events", params={"kind": "comment"}, headers=_as_user(ALICE)
        )
    ).json()["data"]
    note = comments[-1]
    assert note["user_id"] == ALICE and note["session_id"] is None
    assert note["payload"]["text"] == (
        "Approved the proposed change to the Reviewer role's instructions. "
        "It applies from Reviewer's next session."
    )


async def test_resolving_leaves_an_ask_the_proposer_didnt_raise_open(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Another session's question stays open; the owner's note is only a work update."""
    setup = await _setup(multi_user_client, db_uri)
    tickets = f"{setup['path']}/tickets"
    ticket = (
        await multi_user_client.post(tickets, json={"title": "t"}, headers=_as_user(ALICE))
    ).json()
    other, token = _agent_session(db_uri, setup["project"]["id"])
    asked = await multi_user_client.patch(
        f"{tickets}/{ticket['id']}",
        json={
            "add_labels": [{"key": "needs-human", "value": "Which release?"}],
            "comment": f"@{ALICE} which release should this go in?",
            "audience": "human",
        },
        headers={**_as_user(ALICE), **token, ORCHESTRATION_SOURCE_HEADER: other},
    )
    assert asked.status_code == 200, asked.text
    proposal = (await _propose(multi_user_client, setup, ticket_id=ticket["id"])).json()[
        "proposal"
    ]
    dismissed = await multi_user_client.delete(
        f"{setup['path']}/identities/proposals/{proposal['id']}", headers=_as_user(ALICE)
    )
    assert dismissed.status_code == 200, dismissed.text
    stored = (
        await multi_user_client.get(f"{tickets}/{ticket['id']}", headers=_as_user(ALICE))
    ).json()
    stored = stored.get("ticket", stored)
    assert "needs-human" in {label["key"] for label in stored["labels"]}
    notes = (
        await multi_user_client.get(
            f"{tickets}/{ticket['id']}/events",
            params={"kind": "execution"},
            headers=_as_user(ALICE),
        )
    ).json()["data"]
    assert [note["payload"]["text"] for note in notes] == [
        "Dismissed the proposed change to the Reviewer role's instructions, so nothing changed."
    ]
    assert notes[0]["user_id"] == ALICE and notes[0]["session_id"] is None


async def test_removing_a_role_drops_its_proposals(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    setup = await _setup(multi_user_client, db_uri)
    assert (await _propose(multi_user_client, setup)).status_code == 200
    removed = await multi_user_client.delete(
        f"{setup['path']}/identities/{setup['role']['id']}", headers=_as_user(ALICE)
    )
    assert removed.status_code == 200, removed.text
    listed = await multi_user_client.get(
        f"{setup['path']}/identities/proposals", headers=_as_user(ALICE)
    )
    assert listed.json()["data"] == []
