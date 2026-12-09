"""Copying another project's team: the source's team pack, and an owner-reviewed import."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, RESERVED_USER_PUBLIC
from omnigent.server.routes import projects as projects_routes
from omnigent.stores.conversation_store import (
    SIDE_CHAT_SOURCE_LABEL_KEY,
    SLACK_RESPONDER_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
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
    # Onto a board with tickets the stages are left out and reported, not refused.
    busy = await client.post(url, json=body, headers=OWNER)
    assert busy.status_code == 200, busy.text
    assert busy.json()["stages"] is None and busy.json()["skipped_parts"] == ["stages"]
    unknown = await client.post(url, json={**body, "roles": ["Designer"]}, headers=OWNER)
    assert unknown.status_code == 400 and "Designer" in unknown.text, unknown.text
    roles_only = await client.post(
        url, json={**body, "stages": False, "roles": ["Reviewer"]}, headers=OWNER
    )
    assert roles_only.status_code == 200, roles_only.text
    assert [role["name"] for role in roles_only.json()["roles"]] == ["Reviewer"]
    assert roles_only.json()["stages"] is None


def _on_lead_runner(
    db_uri: str, project: dict[str, Any], session: str, lead: dict[str, str]
) -> dict[str, str]:
    """Headers for *session* on the Lead's bound runner (*lead*), so only other checks refuse."""
    conversations = SqlAlchemyConversationStore(db_uri)
    lead_session = conversations.get_conversation(project["main_session_id"])
    assert lead_session is not None and lead_session.runner_id is not None
    conversations.set_runner_id(session, lead_session.runner_id)
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, session, LEVEL_OWNER)
    return {**lead, ORCHESTRATION_SOURCE_HEADER: session}


async def _share(client: httpx.AsyncClient, project: dict[str, Any], role: str = "member"):
    shared = await client.post(
        f"{project['path']}/shares", json={"user_id": BOB, "role": role}, headers=OWNER
    )
    assert shared.status_code == 200, shared.text


@pytest.mark.asyncio
async def test_the_lead_cant_read_a_team_its_projects_members_cant_see(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    source = await _source(client, db_uri)
    target = await _named_project(client, "Invoices")
    await _share(client, target)
    as_lead = _lead_headers(db_uri, target)
    # Bob can talk to the target's Lead but can't see the source, so the Lead can't read it.
    refused = await client.get(f"{source['path']}/team-pack", headers=as_lead)
    assert refused.status_code == 403 and "isn't shared with everyone" in refused.text
    await _share(client, source, role="manager")
    # Once Bob can see the source (here as a manager), the Lead may read it, and so may he.
    allowed = await client.get(f"{source['path']}/team-pack", headers=as_lead)
    assert allowed.status_code == 200, allowed.text
    by_manager = await client.get(f"{source['path']}/team-pack", headers=_as_user(BOB))
    assert by_manager.status_code == 200, by_manager.text


@pytest.mark.asyncio
async def test_side_chats_and_slack_responders_cant_read_a_team(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    source = await _source(client, db_uri)
    target = await _named_project(client, "Invoices")
    as_lead = _lead_headers(db_uri, target)
    conversations = SqlAlchemyConversationStore(db_uri)
    lead_id = target["main_session_id"]
    side_chat = conversations.create_conversation(
        project_id=target["id"],
        side_chat_parent_id=lead_id,
        labels={SIDE_CHAT_SOURCE_LABEL_KEY: lead_id},
    ).id
    responder = conversations.create_conversation(
        project_id=target["id"],
        labels={SLACK_RESPONDER_LABEL_KEY: f"{'b' * 32}:1790000001.000100"},
    ).id
    for caller, session, words in (
        ("a side chat", side_chat, "side chat"),
        ("a Slack responder", responder, "responder"),
    ):
        headers = _on_lead_runner(db_uri, target, session, as_lead)
        refused = await client.get(f"{source['path']}/team-pack", headers=headers)
        assert refused.status_code == 403 and words in refused.text, (caller, refused.text)


@pytest.mark.asyncio
async def test_with_the_lead_removed_only_the_router_persona_reads_a_team(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    source = await _source(client, db_uri)
    target = await _named_project(client, "Invoices")
    coordinator = (
        await client.post(
            f"{target['path']}/identities",
            json={"name": "Coordinator", "instructions": "You route the board."},
            headers=OWNER,
        )
    ).json()
    session = _agent_session(db_uri, target["id"], coordinator["id"])
    SqlAlchemyProjectStore(db_uri).set_identity_session(
        target["id"],
        coordinator["id"],
        session,
        user_id=ALICE,
        expected_session_id=coordinator.get("active_session_id"),
    )
    as_lead = _lead_headers(db_uri, target)
    as_coordinator = _on_lead_runner(db_uri, target, session, as_lead)
    routed = await client.put(
        f"{target['path']}/routing",
        json={"router_identity_id": coordinator["id"], "lead_removed": True},
        headers=OWNER,
    )
    assert routed.status_code == 200, routed.text
    lead = await client.get(f"{source['path']}/team-pack", headers=as_lead)
    assert lead.status_code == 403, lead.text
    router = await client.get(f"{source['path']}/team-pack", headers=as_coordinator)
    assert router.status_code == 200, router.text


@pytest.mark.asyncio
async def test_a_retired_role_is_never_in_a_team_pack(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    source = await _source(client, db_uri)
    roles = (await client.get(f"{source['path']}/identities", headers=OWNER)).json()["data"]
    reviewer = next(role for role in roles if role["name"] == "Reviewer")
    retired = await client.post(
        f"{source['path']}/identities/{reviewer['id']}/retire",
        json={"reason": "Merged into the Backend Engineer."},
        headers=OWNER,
    )
    assert retired.status_code == 200, retired.text
    pack = (await client.get(f"{source['path']}/team-pack", headers=OWNER)).json()
    assert [role["name"] for role in pack["roles"]] == ["Backend Engineer"]


@pytest.mark.asyncio
async def test_an_import_past_the_team_size_limit_is_refused(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    source = await _source(client, db_uri)
    target = await _named_project(client, "Invoices")
    for index in range(19):
        made = await client.post(
            f"{target['path']}/identities",
            json={"name": f"Role {index}", "instructions": "You help."},
            headers=OWNER,
        )
        assert made.status_code == 200, made.text
    full = await client.post(
        f"{target['path']}/setup/proposals/import",
        json={"source_project_id": source["id"], "stages": False},
        headers=OWNER,
    )
    assert full.status_code == 409, full.text


@pytest.mark.asyncio
async def test_an_explicit_role_list_skips_roles_the_team_has_and_never_notifies(
    multi_user_app, multi_user_client: httpx.AsyncClient, db_uri: str, monkeypatch
) -> None:
    delivered: list[str] = []

    async def deliver_to_session(app, project, session_id, *, stable_id, text):
        delivered.append(session_id)
        return True

    monkeypatch.setattr(
        multi_user_app.state.project_ticket_notifications, "deliver_to_session", deliver_to_session
    )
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
        json={"source_project_id": source["id"], "roles": ["Reviewer", "Backend Engineer"]},
        headers=OWNER,
    )
    assert imported.status_code == 200, imported.text
    assert imported.json()["skipped_roles"] == ["Reviewer"]
    assert [role["name"] for role in imported.json()["roles"]] == ["Backend Engineer"]
    applied = await client.post(
        f"{target['path']}/setup/proposals/{imported.json()['id']}/apply", json={}, headers=OWNER
    )
    assert applied.status_code == 200, applied.text
    # The owner made this proposal, so there is no proposing session to tell.
    assert delivered == []
    assert applied.json()["notified"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["carol@example.com", RESERVED_USER_PUBLIC])
async def test_the_lead_cant_read_a_team_for_someone_its_session_is_shared_with(
    multi_user_client: httpx.AsyncClient, db_uri: str, reader: str, monkeypatch
) -> None:
    # Effective access counts: a store's direct list can leave out a grant held through a group.
    monkeypatch.setattr(
        SqlAlchemyPermissionStore, "list_direct_for_session", lambda *args, **kwargs: ([], None)
    )
    client = multi_user_client
    source = await _source(client, db_uri)
    target = await _named_project(client, "Invoices")
    as_lead = _lead_headers(db_uri, target)
    # Not a project member, but the Lead session itself is shared with them (or with anyone).
    SqlAlchemyPermissionStore(db_uri).grant(reader, target["main_session_id"], LEVEL_READ)
    refused = await client.get(f"{source['path']}/team-pack", headers=as_lead)
    assert refused.status_code == 403 and "isn't shared with everyone" in refused.text
    if reader == RESERVED_USER_PUBLIC:
        return
    shared = await client.post(
        f"{source['path']}/shares", json={"user_id": reader, "role": "member"}, headers=OWNER
    )
    assert shared.status_code == 200, shared.text
    allowed = await client.get(f"{source['path']}/team-pack", headers=as_lead)
    assert allowed.status_code == 200, allowed.text


@pytest.mark.asyncio
async def test_the_lead_cant_read_a_team_into_a_slack_channel_open_to_outsiders(
    multi_user_app, multi_user_client: httpx.AsyncClient, db_uri: str, monkeypatch
) -> None:
    client = multi_user_client
    source = await _source(client, db_uri)
    target = await _named_project(client, "Invoices")
    as_lead = _lead_headers(db_uri, target)

    class Links:
        def get(self, project_id):  # type: ignore[no-untyped-def]
            return object() if project_id == target["id"] else None

    monkeypatch.setattr(multi_user_app.state, "project_slack_store", Links(), raising=False)
    store = SqlAlchemyProjectStore(db_uri)
    # The channel's members-only setting lives in Slack settings; set it on the record here.
    store.update(target["id"], user_id=ALICE, config={"slack_members_only": False})
    refused = await client.get(f"{source['path']}/team-pack", headers=as_lead)
    assert refused.status_code == 403, refused.text
    # A members-only channel reaches only people who are already on the project.
    store.update(target["id"], user_id=ALICE, config={"slack_members_only": True})
    allowed = await client.get(f"{source['path']}/team-pack", headers=as_lead)
    assert allowed.status_code == 200, allowed.text


@pytest.mark.asyncio
async def test_the_lead_cant_read_a_team_past_the_grants_it_can_check(
    multi_user_client: httpx.AsyncClient, db_uri: str, monkeypatch
) -> None:
    client = multi_user_client
    source = await _source(client, db_uri)
    target = await _named_project(client, "Invoices")
    as_lead = _lead_headers(db_uri, target)
    grants = SqlAlchemyPermissionStore(db_uri)
    for reader in (BOB, "carol@example.com"):
        shared = await client.post(
            f"{source['path']}/shares", json={"user_id": reader, "role": "member"}, headers=OWNER
        )
        assert shared.status_code == 200, shared.text
        grants.grant(reader, target["main_session_id"], LEVEL_READ)
    allowed = await client.get(f"{source['path']}/team-pack", headers=as_lead)
    assert allowed.status_code == 200, allowed.text
    # Everyone can see the source, but grants past the page it checks fail closed.
    monkeypatch.setattr(projects_routes, "_AUDIENCE_GRANT_LIMIT", 1)
    refused = await client.get(f"{source['path']}/team-pack", headers=as_lead)
    assert refused.status_code == 403 and "isn't shared with everyone" in refused.text


@pytest.mark.asyncio
async def test_the_owner_under_another_letter_case_isnt_an_outside_reader(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    source = await _source(client, db_uri)
    target = await _named_project(client, "Invoices")
    as_lead = _lead_headers(db_uri, target)
    SqlAlchemyPermissionStore(db_uri).grant(ALICE.upper(), target["main_session_id"], LEVEL_READ)
    allowed = await client.get(f"{source['path']}/team-pack", headers=as_lead)
    assert allowed.status_code == 200, allowed.text


@pytest.mark.asyncio
async def test_rejecting_all_of_an_import_drops_it(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    source = await _source(client, db_uri)
    target = await _named_project(client, "Invoices")
    imported = (
        await client.post(
            f"{target['path']}/setup/proposals/import",
            json={"source_project_id": source["id"]},
            headers=OWNER,
        )
    ).json()
    reject = f"{target['path']}/setup/proposals/{imported['id']}/reject"
    partly = await client.post(reject, json={"roles": ["Reviewer"]}, headers=OWNER)
    assert partly.status_code == 200, partly.text
    # The owner made it, so no session hears; the rest still waits.
    assert partly.json()["notified"] is False
    listed = (await client.get(f"{target['path']}/setup/proposals", headers=OWNER)).json()["data"]
    assert [role["name"] for role in listed[0]["roles"]] == ["Backend Engineer"]
    rest = await client.post(
        reject, json={"roles": ["Backend Engineer"], "stages": True}, headers=OWNER
    )
    assert rest.status_code == 200, rest.text
    listed = (await client.get(f"{target['path']}/setup/proposals", headers=OWNER)).json()["data"]
    assert listed == []


@pytest.mark.asyncio
async def test_the_lead_cant_replace_an_import_waiting_for_the_owner(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    source = await _source(client, db_uri)
    target = await _named_project(client, "Invoices")
    imported = await client.post(
        f"{target['path']}/setup/proposals/import",
        json={"source_project_id": source["id"]},
        headers=OWNER,
    )
    assert imported.status_code == 200, imported.text
    as_lead = _lead_headers(db_uri, target)
    opened = await client.post(
        f"{target['path']}/setup/proposals", json={"reason": "Setting up."}, headers=as_lead
    )
    assert opened.status_code == 409 and "copied setup waiting" in opened.text, opened.text
    listed = (await client.get(f"{target['path']}/setup/proposals", headers=OWNER)).json()["data"]
    assert [item["id"] for item in listed] == [imported.json()["id"]]
