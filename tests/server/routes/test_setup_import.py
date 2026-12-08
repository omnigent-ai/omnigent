"""Copying another project's team: the source's team pack, and an owner-reviewed import."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.integration.test_sessions_attribution import _bind_runner
from tests.server.routes.test_project_file_comments import _agent_session
from tests.server.routes.test_project_file_comments import multi_user_app as multi_user_app
from tests.server.routes.test_projects_crud import ALICE, BOB, _as_user
from tests.server.routes.test_projects_crud import multi_user_client as multi_user_client
from tests.server.routes.test_projects_crud import project_agents as project_agents

OWNER = _as_user(ALICE)
STRANGER = "mallory@example.com"


async def _named_project(client: httpx.AsyncClient, name: str) -> dict[str, Any]:
    created = await client.post("/v1/projects", json={"name": name}, headers=OWNER)
    assert created.status_code == 200, created.text
    project = created.json()
    return {**project, "path": f"/v1/projects/{project['id']}"}


async def _source(client: httpx.AsyncClient, db_uri: str) -> dict[str, Any]:
    """Alice's source project: two roles, a mandate, a Design stage and a Lead charter."""
    source = await _named_project(client, "Billing")
    for name, persona in (
        ("Backend Engineer", "You own the export API. Follow the project mandate."),
        ("Reviewer", "You review every change."),
    ):
        made = await client.post(
            f"{source['path']}/identities",
            json={"name": name, "instructions": persona},
            headers=OWNER,
        )
        assert made.status_code == 200, made.text
    patched = await client.patch(
        source["path"],
        json={"mandate": "## Goal\nBilling rules.", "description": "Billing charter."},
        headers=OWNER,
    )
    assert patched.status_code == 200, patched.text
    stages = await client.put(
        f"{source['path']}/tickets/stages",
        json={
            "stages": [
                {"id": "open", "name": "Open"},
                {"id": "design", "name": "Design", "instructions": "Plan first."},
                {"id": "done", "name": "Done", "is_complete": True, "outcome": "done"},
            ]
        },
        headers=OWNER,
    )
    assert stages.status_code == 200, stages.text
    SqlAlchemyProjectStore(db_uri).set_lead_charter(
        source["id"], user_id=ALICE, charter="Secret Lead charter."
    )
    return source


def _lead_headers(db_uri: str, project: dict[str, Any]) -> dict[str, str]:
    return {
        **OWNER,
        **_bind_runner(db_uri, project["main_session_id"]),
        ORCHESTRATION_SOURCE_HEADER: project["main_session_id"],
    }


@pytest.mark.asyncio
async def test_a_team_pack_carries_roles_and_rules_but_never_the_lead_charter(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    source = await _source(client, db_uri)
    shared = await client.post(
        f"{source['path']}/shares", json={"user_id": BOB, "role": "member"}, headers=OWNER
    )
    assert shared.status_code == 200, shared.text
    pack = (await client.get(f"{source['path']}/team-pack", headers=OWNER)).json()
    assert pack["source"] == {"project_id": source["id"], "name": "Billing"}
    assert sorted((role["name"], role["summary"]) for role in pack["roles"]) == [
        ("Backend Engineer", "You own the export API."),
        ("Reviewer", "You review every change."),
    ]
    assert [stage["name"] for stage in pack["stages"]["stages"]] == ["Open", "Design", "Done"]
    assert pack["mandate"] == "## Goal\nBilling rules."
    assert pack["description"] == "Billing charter."
    assert "Secret Lead charter." not in str(pack)
    # A member of the source may read it too; someone outside can't see the project.
    member = await client.get(f"{source['path']}/team-pack", headers=_as_user(BOB))
    assert member.status_code == 200, member.text
    stranger = await client.get(f"{source['path']}/team-pack", headers=_as_user(STRANGER))
    assert stranger.status_code == 404, stranger.text


@pytest.mark.asyncio
async def test_only_another_projects_lead_reads_a_team_pack_as_an_agent(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    source = await _source(client, db_uri)
    target = await _named_project(client, "Invoices")
    as_lead = _lead_headers(db_uri, target)
    read = await client.get(f"{source['path']}/team-pack", headers=as_lead)
    assert read.status_code == 200, read.text
    worker = _agent_session(db_uri, target["id"])
    conversations = SqlAlchemyConversationStore(db_uri)
    lead = conversations.get_conversation(target["main_session_id"])
    assert lead is not None and lead.runner_id is not None
    conversations.set_runner_id(worker, lead.runner_id)
    as_worker = {**as_lead, ORCHESTRATION_SOURCE_HEADER: worker}
    refused = await client.get(f"{source['path']}/team-pack", headers=as_worker)
    assert refused.status_code == 403, refused.text


@pytest.mark.asyncio
async def test_the_owner_imports_a_team_as_a_proposal_to_review(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    source = await _source(client, db_uri)
    target = await _named_project(client, "Invoices")
    await client.post(
        f"{target['path']}/identities",
        json={"name": "Reviewer", "instructions": "Already here."},
        headers=OWNER,
    )
    imported = await client.post(
        f"{target['path']}/setup/proposals/import",
        json={"source_project_id": source["id"]},
        headers=OWNER,
    )
    assert imported.status_code == 200, imported.text
    proposal = imported.json()
    assert proposal["reason"] == "Copied from Billing"
    # The team's own Reviewer stays; only the missing role is proposed.
    assert [role["name"] for role in proposal["roles"]] == ["Backend Engineer"]
    assert proposal["skipped_roles"] == ["Reviewer"]
    # By default stages come along onto an empty board; the mandate and description don't.
    assert [stage["name"] for stage in proposal["stages"]["stages"]] == ["Open", "Design", "Done"]
    assert proposal["mandate"] is None and proposal["description"] is None
    # Nothing changes until the owner applies it.
    roles = (await client.get(f"{target['path']}/identities", headers=OWNER)).json()["data"]
    assert [role["name"] for role in roles if not role["builtin"]] == ["Reviewer"]
    applied = await client.post(
        f"{target['path']}/setup/proposals/{proposal['id']}/apply", json={}, headers=OWNER
    )
    assert applied.status_code == 200, applied.text
    assert [item["status"] for item in applied.json()["results"]] == ["applied", "applied"]


@pytest.mark.asyncio
async def test_an_import_is_the_owners_and_never_copies_stages_onto_a_busy_board(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    source = await _source(client, db_uri)
    target = await _named_project(client, "Invoices")
    shared = await client.post(
        f"{target['path']}/shares", json={"user_id": BOB, "role": "member"}, headers=OWNER
    )
    assert shared.status_code == 200, shared.text
    url = f"{target['path']}/setup/proposals/import"
    body = {"source_project_id": source["id"]}
    for caller, headers, status in (
        ("the target's Lead", _lead_headers(db_uri, target), 403),
        ("a member of the target", _as_user(BOB), 403),
        ("a stranger", _as_user(STRANGER), 404),
    ):
        refused = await client.post(url, json=body, headers=headers)
        assert refused.status_code == status, (caller, refused.text)
    itself = await client.post(url, json={"source_project_id": target["id"]}, headers=OWNER)
    assert itself.status_code == 400, itself.text
    ticket = await client.post(f"{target['path']}/tickets", json={"title": "Busy"}, headers=OWNER)
    assert ticket.status_code in (200, 201), ticket.text
    busy = await client.post(url, json=body, headers=OWNER)
    assert busy.status_code == 400 and "no tickets" in busy.text, busy.text
    roles_only = await client.post(
        url, json={**body, "stages": False, "roles": ["Reviewer"]}, headers=OWNER
    )
    assert roles_only.status_code == 200, roles_only.text
    assert [role["name"] for role in roles_only.json()["roles"]] == ["Reviewer"]
    assert roles_only.json()["stages"] is None
