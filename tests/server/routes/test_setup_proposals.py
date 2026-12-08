"""The Lead proposes a whole project setup; only the owner, in person, applies it."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.integration.test_sessions_attribution import _bind_runner
from tests.server.routes.test_project_file_comments import _agent_session
from tests.server.routes.test_project_file_comments import multi_user_app as multi_user_app
from tests.server.routes.test_projects_crud import ALICE, BOB, _as_user
from tests.server.routes.test_projects_crud import multi_user_client as multi_user_client
from tests.server.routes.test_projects_crud import project_agents as project_agents

STRANGER = "mallory@example.com"
OWNER = _as_user(ALICE)
STAGES = {
    "stages": [
        {"id": "open", "name": "Open"},
        {"id": "design", "name": "Design", "instructions": "Post a plan and wait for the OK."},
        {"id": "in_progress", "name": "Working"},
        {"id": "review", "name": "Review"},
        {"id": "done", "name": "Done", "is_complete": True, "outcome": "done"},
    ]
}


def _role(name: str, **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "summary": f"Owns the {name.lower()} work",
        "instructions": f"You are the {name}. Follow the project mandate.",
        **extra,
    }


async def _project(client: httpx.AsyncClient, db_uri: str) -> dict[str, Any]:
    """Alice's project with Bob as a member, its bound Lead, and another bound agent."""
    project = (await client.post("/v1/projects", json={"name": "Setup"}, headers=OWNER)).json()
    path = f"/v1/projects/{project['id']}"
    shared = await client.post(
        f"{path}/shares", json={"user_id": BOB, "role": "member"}, headers=OWNER
    )
    assert shared.status_code == 200, shared.text
    lead_id = project["main_session_id"]
    runner = _bind_runner(db_uri, lead_id)
    worker = _agent_session(db_uri, project["id"])
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_runner_id(worker, conversations.get_conversation(lead_id).runner_id)
    return {
        "id": project["id"],
        "path": path,
        "runner": runner,
        "lead": {**OWNER, **runner, ORCHESTRATION_SOURCE_HEADER: lead_id},
        "worker": {**OWNER, **runner, ORCHESTRATION_SOURCE_HEADER: worker},
    }


async def _propose(
    client: httpx.AsyncClient, project: dict[str, Any], headers: dict[str, str], **body: Any
) -> httpx.Response:
    return await client.post(
        f"{project['path']}/setup/proposals",
        json={"reason": "From the setup interview.", **body},
        headers=headers,
    )


async def _roles(client: httpx.AsyncClient, project: dict[str, Any]) -> dict[str, dict]:
    listed = (await client.get(f"{project['path']}/identities", headers=OWNER)).json()
    return {role["name"]: role for role in listed["data"] if not role["builtin"]}


async def _pending(client: httpx.AsyncClient, project: dict[str, Any]) -> list[dict[str, Any]]:
    listed = await client.get(f"{project['path']}/setup/proposals", headers=OWNER)
    assert listed.status_code == 200, listed.text
    return listed.json()["data"]


@pytest.mark.asyncio
async def test_the_lead_proposes_a_setup_and_only_the_owner_in_person_applies_it(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    body = {
        "roles": [_role("Backend Engineer", scope={"owns": ["API"]}), _role("Reviewer")],
        "description": "## Mission\nShip the export.",
        "mandate": "## Goal\nShip the export.",
        "stages": STAGES,
    }
    # Only the bound Lead proposes: not the owner, a member, another agent or a bare token.
    for caller, headers in (
        ("the owner", OWNER),
        ("a member", _as_user(BOB)),
        ("another agent", project["worker"]),
        ("token only", {**OWNER, **project["runner"]}),
        ("a made-up token", {**OWNER, RUNNER_TUNNEL_TOKEN_HEADER: "zz"}),
    ):
        refused = await _propose(client, project, headers, **body)
        assert refused.status_code == 403, (caller, refused.text)
    proposed = await _propose(client, project, project["lead"], **body)
    assert proposed.status_code == 200, proposed.text
    proposal = proposed.json()
    assert [role["name"] for role in proposal["roles"]] == ["Backend Engineer", "Reviewer"]
    assert proposal["roles"][0]["scope"] == {"owns": ["API"], "excludes": []}
    assert proposal["stale"] == []
    # Proposing hires no one and changes nothing; members can read it.
    assert await _roles(client, project) == {}
    member_view = await client.get(f"{project['path']}/setup/proposals", headers=_as_user(BOB))
    assert [item["id"] for item in member_view.json()["data"]] == [proposal["id"]]

    apply = f"{project['path']}/setup/proposals/{proposal['id']}/apply"
    for caller, headers, status in (
        ("the Lead", project["lead"], 403),
        ("token only", {**OWNER, **project["runner"]}, 403),
        ("a member", _as_user(BOB), 403),
        ("a stranger", _as_user(STRANGER), 404),
    ):
        refused = await client.post(apply, json={}, headers=headers)
        assert refused.status_code == status, (caller, refused.text)
        dismissed = await client.delete(
            f"{project['path']}/setup/proposals/{proposal['id']}", headers=headers
        )
        assert dismissed.status_code == status, (caller, dismissed.text)
    assert await _roles(client, project) == {}

    # The owner unticks the Reviewer and edits the engineer's persona.
    applied = await client.post(
        apply,
        json={
            "roles": ["backend engineer"],
            "instructions": {"Backend Engineer": "You own the API. Follow the project mandate."},
        },
        headers=OWNER,
    )
    assert applied.status_code == 200, applied.text
    result = applied.json()
    assert [(item["item"], item.get("name"), item["status"]) for item in result["results"]] == [
        ("description", None, "applied"),
        ("mandate", None, "applied"),
        ("stages", None, "applied"),
        ("role", "Backend Engineer", "applied"),
        ("role", "Reviewer", "skipped"),
    ]
    assert (result["applied"], result["failed"]) == (4, 0)
    roles = await _roles(client, project)
    assert list(roles) == ["Backend Engineer"]
    engineer = roles["Backend Engineer"]
    assert engineer["instructions"] == "You own the API. Follow the project mandate."
    # The owner approved it, so it is theirs: agents may not rewrite it directly.
    assert engineer["created_by_session_id"] is None
    stored = (await client.get(project["path"], headers=OWNER)).json()
    assert stored["description"] == "## Mission\nShip the export."
    assert stored["mandate"] == "## Goal\nShip the export."
    stages = (await client.get(f"{project['path']}/tickets/stages", headers=OWNER)).json()
    assert [stage["name"] for stage in stages["stages"]][:2] == ["Open", "Design"]
    # Applying consumes it.
    assert await _pending(client, project) == []
    assert (await client.post(apply, json={}, headers=OWNER)).status_code == 404


@pytest.mark.asyncio
async def test_a_part_changed_since_the_proposal_refuses_the_apply_until_unticked(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    proposed = await _propose(
        client, project, project["lead"], roles=[_role("PM")], description="Ship it."
    )
    proposal = proposed.json()
    edited = await client.patch(
        project["path"], json={"description": "The owner's own words."}, headers=OWNER
    )
    assert edited.status_code == 200, edited.text
    assert [item["stale"] for item in await _pending(client, project)] == [["description"]]

    apply = f"{project['path']}/setup/proposals/{proposal['id']}/apply"
    refused = await client.post(apply, json={}, headers=OWNER)
    assert refused.status_code == 409, refused.text
    # Refusing changed nothing and kept the proposal.
    assert await _roles(client, project) == {}
    assert len(await _pending(client, project)) == 1

    applied = await client.post(apply, json={"description": False}, headers=OWNER)
    assert applied.status_code == 200, applied.text
    assert [item["status"] for item in applied.json()["results"]] == ["skipped", "applied"]
    stored = (await client.get(project["path"], headers=OWNER)).json()
    assert stored["description"] == "The owner's own words."
    assert list(await _roles(client, project)) == ["PM"]


@pytest.mark.asyncio
async def test_a_role_that_cannot_be_hired_is_reported_and_the_rest_still_apply(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    proposal = (
        await _propose(client, project, project["lead"], roles=[_role("PM"), _role("Designer")])
    ).json()
    # The owner hires a Designer by hand before applying.
    made = await client.post(
        f"{project['path']}/identities",
        json={"name": "Designer", "instructions": "You design."},
        headers=OWNER,
    )
    assert made.status_code == 200, made.text
    applied = await client.post(
        f"{project['path']}/setup/proposals/{proposal['id']}/apply", json={}, headers=OWNER
    )
    assert applied.status_code == 200, applied.text
    result = applied.json()
    pm, designer = result["results"]
    assert (pm["name"], pm["status"]) == ("PM", "applied")
    assert (designer["name"], designer["status"]) == ("Designer", "failed")
    assert "Designer" in designer["detail"]
    assert (result["applied"], result["failed"]) == (1, 1)
    roles = await _roles(client, project)
    assert sorted(roles) == ["Designer", "PM"]
    assert roles["Designer"]["instructions"] == "You design."


@pytest.mark.asyncio
async def test_proposals_are_checked_against_the_team_and_replace_each_other(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    await client.post(
        f"{project['path']}/identities",
        json={"name": "PM", "instructions": "You are the PM."},
        headers=OWNER,
    )
    clash = await _propose(client, project, project["lead"], roles=[_role("pm")])
    assert clash.status_code == 409, clash.text
    twice = await _propose(client, project, project["lead"], roles=[_role("QA"), _role("qa")])
    assert twice.status_code == 400, twice.text
    empty = await _propose(client, project, project["lead"])
    assert empty.status_code == 400, empty.text
    reserved = await _propose(client, project, project["lead"], roles=[_role("Lead")])
    assert reserved.status_code == 400, reserved.text

    first = (await _propose(client, project, project["lead"], roles=[_role("QA")])).json()
    second = (await _propose(client, project, project["lead"], roles=[_role("Docs")])).json()
    assert [item["id"] for item in await _pending(client, project)] == [second["id"]]
    gone = await client.post(
        f"{project['path']}/setup/proposals/{first['id']}/apply", json={}, headers=OWNER
    )
    assert gone.status_code == 404, gone.text
    dismissed = await client.delete(
        f"{project['path']}/setup/proposals/{second['id']}", headers=OWNER
    )
    assert dismissed.json() == {"id": second["id"], "dismissed": True}
    assert await _pending(client, project) == []
    assert list(await _roles(client, project)) == ["PM"]


@pytest.mark.asyncio
async def test_the_persona_routing_the_board_may_propose_too(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    coordinator = (
        await client.post(
            f"{project['path']}/identities",
            json={"name": "Coordinator", "instructions": "You route the board."},
            headers=OWNER,
        )
    ).json()
    # Before it routes the board, its session is just another agent.
    session = _agent_session(db_uri, project["id"], coordinator["id"])
    SqlAlchemyProjectStore(db_uri).set_identity_session(
        project["id"],
        coordinator["id"],
        session,
        user_id=ALICE,
        expected_session_id=coordinator.get("active_session_id"),
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    lead_runner = conversations.get_conversation(project["lead"][ORCHESTRATION_SOURCE_HEADER])
    conversations.set_runner_id(session, lead_runner.runner_id)
    as_coordinator = {**OWNER, **project["runner"], ORCHESTRATION_SOURCE_HEADER: session}
    refused = await _propose(client, project, as_coordinator, roles=[_role("QA")])
    assert refused.status_code == 403, refused.text

    routed = await client.put(
        f"{project['path']}/routing", json={"router_identity_id": coordinator["id"]}, headers=OWNER
    )
    assert routed.status_code == 200, routed.text
    proposed = await _propose(client, project, as_coordinator, roles=[_role("QA")])
    assert proposed.status_code == 200, proposed.text
    assert proposed.json()["proposed_by"]["session_id"] == session
