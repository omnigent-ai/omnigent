"""The Lead proposes a whole project setup; only the owner, in person, applies it."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import sqlalchemy as sa

from omnigent.db.db_models import SqlProjectSetupProposal, SqlProjectSetupRole
from omnigent.entities.project import (
    PROJECT_DESCRIPTION_MAX_BYTES,
    PROJECT_MANDATE_MAX_BYTES,
    SetupRole,
)
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, RESERVED_USER_PUBLIC
from omnigent.server.setup_notices import SETUP_UPDATE_SOURCE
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


def _runner_of(conversations: SqlAlchemyConversationStore, session_id: str) -> str:
    conversation = conversations.get_conversation(session_id)
    assert conversation is not None and conversation.runner_id is not None
    return conversation.runner_id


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
    conversations.set_runner_id(worker, _runner_of(conversations, lead_id))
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
async def test_the_lead_can_read_the_pending_setup_without_changing_it(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A Lead told to re-read the setup (its peek) reads it and leaves every part waiting."""
    client = multi_user_client
    project = await _project(client, db_uri)
    proposal = (
        await _propose(client, project, project["lead"], roles=[_role("PM")], mandate="## Goal")
    ).json()
    before = await _pending(client, project)
    peeked = await client.get(f"{project['path']}/setup/proposals", headers=project["lead"])
    assert peeked.status_code == 200, peeked.text
    assert [item["id"] for item in peeked.json()["data"]] == [proposal["id"]]
    assert await _pending(client, project) == before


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
    # The Lead's setup stays open: the unticked Reviewer still waits, the rest is used up.
    [left] = await _pending(client, project)
    assert [role["name"] for role in left["roles"]] == ["Reviewer"]
    assert (left["description"], left["mandate"], left["stages"]) == (None, None, None)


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
    assert [item["status"] for item in applied.json()["results"]] == ["applied"]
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
    # An empty proposal opens the setup rather than failing.
    empty = await _propose(client, project, project["lead"])
    assert empty.status_code == 200, empty.text
    reserved = await _propose(client, project, project["lead"], roles=[_role("Lead")])
    assert reserved.status_code == 400, reserved.text

    first = (await _propose(client, project, project["lead"], roles=[_role("QA")])).json()
    second = (await _propose(client, project, project["lead"], roles=[_role("Docs")])).json()
    assert [item["id"] for item in await _pending(client, project)] == [second["id"]]
    replaced = await client.post(
        f"{project['path']}/setup/proposals/{first['id']}/apply", json={}, headers=OWNER
    )
    assert replaced.status_code == 409, replaced.text
    assert "replaced by a newer proposal" in replaced.text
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
    conversations.set_runner_id(
        session, _runner_of(conversations, project["lead"][ORCHESTRATION_SOURCE_HEADER])
    )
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


def _as(project: dict[str, Any], session: str) -> dict[str, str]:
    return {**OWNER, **project["runner"], ORCHESTRATION_SOURCE_HEADER: session}


@pytest.mark.asyncio
async def test_a_side_chat_or_slack_responder_of_the_lead_cannot_propose(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    lead_id = project["lead"][ORCHESTRATION_SOURCE_HEADER]
    conversations = SqlAlchemyConversationStore(db_uri)
    runner_id = _runner_of(conversations, lead_id)
    side_chat = conversations.create_conversation(
        project_id=project["id"],
        side_chat_parent_id=lead_id,
        labels={SIDE_CHAT_SOURCE_LABEL_KEY: lead_id},
    ).id
    responder = conversations.create_conversation(
        project_id=project["id"],
        labels={SLACK_RESPONDER_LABEL_KEY: f"{'b' * 32}:1790000001.000100"},
    ).id
    for session in (side_chat, responder):
        SqlAlchemyPermissionStore(db_uri).grant(ALICE, session, LEVEL_OWNER)
        # Both run on the Lead's runner, so only the side-chat and Slack checks refuse them.
        conversations.set_runner_id(session, runner_id)
    for caller, session, words in (
        ("a side chat", side_chat, "side chat"),
        ("a Slack responder", responder, "responder"),
    ):
        refused = await _propose(client, project, _as(project, session), roles=[_role("QA")])
        assert refused.status_code == 403, (caller, refused.text)
        assert words in refused.text, (caller, refused.text)
    assert await _pending(client, project) == []


@pytest.mark.asyncio
async def test_a_part_changed_while_applying_is_reported_stale(
    multi_user_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    proposal = (
        await _propose(
            client, project, project["lead"], roles=[_role("PM")], description="Ship it."
        )
    ).json()
    take = SqlAlchemyProjectStore.take_setup_items

    def take_then_edit(self, project_id, proposal_id, **kwargs):  # type: ignore[no-untyped-def]
        taken = take(self, project_id, proposal_id, **kwargs)
        # The owner edits the description between the stale check and the write.
        self.set_description(
            project_id, user_id=kwargs["user_id"], description="Edited meanwhile."
        )
        return taken

    monkeypatch.setattr(SqlAlchemyProjectStore, "take_setup_items", take_then_edit)
    applied = await client.post(
        f"{project['path']}/setup/proposals/{proposal['id']}/apply", json={}, headers=OWNER
    )
    assert applied.status_code == 200, applied.text
    assert [item["status"] for item in applied.json()["results"]] == ["stale", "applied"]
    stored = (await client.get(project["path"], headers=OWNER)).json()
    assert stored["description"] == "Edited meanwhile."


@pytest.mark.asyncio
async def test_removing_an_occupied_stage_without_moves_fails_alone(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    tickets = f"{project['path']}/tickets"
    ticket = (await client.post(tickets, json={"title": "In review"}, headers=OWNER)).json()
    moved = await client.patch(
        f"{tickets}/{ticket['id']}", json={"stage_id": "review"}, headers=OWNER
    )
    assert moved.status_code == 200, moved.text
    without_review = {
        "stages": [stage for stage in STAGES["stages"] if stage["id"] not in ("review", "design")]
    }
    proposal = (
        await _propose(
            client,
            project,
            project["lead"],
            roles=[_role("PM")],
            description="Ship it.",
            stages=without_review,
        )
    ).json()
    applied = await client.post(
        f"{project['path']}/setup/proposals/{proposal['id']}/apply", json={}, headers=OWNER
    )
    assert applied.status_code == 200, applied.text
    statuses = {item.get("name", item["item"]): item for item in applied.json()["results"]}
    assert statuses["stages"]["status"] == "failed" and statuses["stages"]["detail"]
    assert statuses["description"]["status"] == "applied"
    assert statuses["PM"]["status"] == "applied"
    stages = (await client.get(f"{tickets}/stages", headers=OWNER)).json()
    assert "review" in [stage["id"] for stage in stages["stages"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("part", ["mandate", "stages"])
async def test_a_stale_mandate_or_stages_refuses_the_apply(
    multi_user_client: httpx.AsyncClient, db_uri: str, part: str
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    proposed_part = {"mandate": "## Goal\nShip it."} if part == "mandate" else {"stages": STAGES}
    proposal = (
        await _propose(client, project, project["lead"], roles=[_role("PM")], **proposed_part)
    ).json()
    if part == "mandate":
        edited = await client.patch(
            project["path"], json={"mandate": "## Goal\nThe owner's own."}, headers=OWNER
        )
    else:
        current = (await client.get(f"{project['path']}/tickets/stages", headers=OWNER)).json()
        renamed = [
            {**{key: stage[key] for key in ("id", "name", "instructions")}, "name": stage["name"]}
            for stage in current["stages"]
            if not stage.get("is_complete")
        ]
        renamed[0]["name"] = "Inbox"
        edited = await client.put(
            f"{project['path']}/tickets/stages", json={"stages": renamed}, headers=OWNER
        )
    assert edited.status_code == 200, edited.text
    apply = f"{project['path']}/setup/proposals/{proposal['id']}/apply"
    refused = await client.post(apply, json={}, headers=OWNER)
    assert refused.status_code == 409 and part in refused.text, refused.text
    applied = await client.post(apply, json={part: False}, headers=OWNER)
    assert [item["status"] for item in applied.json()["results"]] == ["applied"]


@pytest.mark.asyncio
async def test_with_the_lead_removed_only_the_router_persona_may_propose(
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
    session = _agent_session(db_uri, project["id"], coordinator["id"])
    SqlAlchemyProjectStore(db_uri).set_identity_session(
        project["id"],
        coordinator["id"],
        session,
        user_id=ALICE,
        expected_session_id=coordinator.get("active_session_id"),
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    lead_id = project["lead"][ORCHESTRATION_SOURCE_HEADER]
    conversations.set_runner_id(session, _runner_of(conversations, lead_id))
    routed = await client.put(
        f"{project['path']}/routing",
        json={"router_identity_id": coordinator["id"], "lead_removed": True},
        headers=OWNER,
    )
    assert routed.status_code == 200, routed.text
    refused = await _propose(client, project, project["lead"], roles=[_role("QA")])
    assert refused.status_code == 403, refused.text
    proposed = await _propose(client, project, _as(project, session), roles=[_role("QA")])
    assert proposed.status_code == 200, proposed.text


@pytest.mark.asyncio
async def test_a_setup_can_clear_the_description_and_mandate(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    seeded = await client.patch(
        project["path"],
        json={"description": "Old charter.", "mandate": "Old rule."},
        headers=OWNER,
    )
    assert seeded.status_code == 200, seeded.text
    proposal = (
        await _propose(client, project, project["lead"], description="", mandate="")
    ).json()
    applied = await client.post(
        f"{project['path']}/setup/proposals/{proposal['id']}/apply", json={}, headers=OWNER
    )
    assert [item["status"] for item in applied.json()["results"]] == ["applied", "applied"]
    stored = (await client.get(project["path"], headers=OWNER)).json()
    assert not stored["description"] and not stored["mandate"]


@pytest.mark.asyncio
async def test_deleting_the_project_drops_its_pending_setup(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    await _propose(client, project, project["lead"], roles=[_role("PM"), _role("QA")])
    deleted = await client.delete(project["path"], headers=OWNER)
    assert deleted.status_code in (200, 204), deleted.text
    engine = sa.create_engine(db_uri)
    try:
        with engine.connect() as connection:
            for model in (SqlProjectSetupProposal, SqlProjectSetupRole):
                count = connection.execute(
                    sa.select(sa.func.count()).select_from(model)
                ).scalar_one()
                assert count == 0, model.__tablename__
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_the_proposing_lead_hears_what_the_owner_did(
    multi_user_app, multi_user_client: httpx.AsyncClient, db_uri: str, monkeypatch
) -> None:
    delivered: list[dict[str, Any]] = []

    class RecordingNotifications:
        async def deliver_to_session(
            self, app, project, session_id, *, stable_id, text, automatic=None
        ):
            delivered.append(
                {"session": session_id, "stable_id": stable_id, "text": text, "kind": automatic}
            )
            return True

    monkeypatch.setattr(
        multi_user_app.state,
        "project_ticket_notifications",
        RecordingNotifications(),
        raising=False,
    )
    client = multi_user_client
    project = await _project(client, db_uri)
    lead = project["lead"][ORCHESTRATION_SOURCE_HEADER]
    applied_one = (await _propose(client, project, project["lead"], roles=[_role("PM")])).json()
    apply = await client.post(
        f"{project['path']}/setup/proposals/{applied_one['id']}/apply", json={}, headers=OWNER
    )
    assert apply.json()["notified"] is True
    dismissed_one = (await _propose(client, project, project["lead"], roles=[_role("QA")])).json()
    await client.delete(f"{project['path']}/setup/proposals/{dismissed_one['id']}", headers=OWNER)
    assert [entry["session"] for entry in delivered] == [lead, lead]
    applied, dismissed = (entry["text"] for entry in delivered)
    assert "accepted parts of your setup proposal" in applied and "- PM: applied" in applied
    assert "dismissed your setup proposal" in dismissed
    # A system update the chat shows as one, and the Lead reads as Omnigent's, not the owner's.
    assert [entry["kind"] for entry in delivered] == ["setup_update", "setup_update"]
    assert applied.startswith(f"[System: Setup update]\nAccepted PM.\n{SETUP_UPDATE_SOURCE}\n")
    assert dismissed.startswith("[System: Setup update]\nEnded the setup.\n")
    # Each outcome has its own stable ID, so a retried delivery can't repeat it.
    assert len({entry["stable_id"] for entry in delivered}) == 2
    assert all(len(entry["stable_id"]) == 32 for entry in delivered)


@pytest.mark.asyncio
async def test_the_outcome_reaches_the_router_when_the_proposer_is_gone(
    multi_user_app, multi_user_client: httpx.AsyncClient, db_uri: str, monkeypatch
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    lead = project["lead"][ORCHESTRATION_SOURCE_HEADER]
    proposal = (await _propose(client, project, project["lead"], roles=[_role("PM")])).json()
    coordinator = (
        await client.post(
            f"{project['path']}/identities",
            json={"name": "Coordinator", "instructions": "You route the board."},
            headers=OWNER,
        )
    ).json()
    session = _agent_session(db_uri, project["id"], coordinator["id"])
    SqlAlchemyProjectStore(db_uri).set_identity_session(
        project["id"],
        coordinator["id"],
        session,
        user_id=ALICE,
        expected_session_id=coordinator.get("active_session_id"),
    )
    routed = await client.put(
        f"{project['path']}/routing", json={"router_identity_id": coordinator["id"]}, headers=OWNER
    )
    assert routed.status_code == 200, routed.text
    tried: list[str] = []

    class LeadGone:
        async def deliver_to_session(
            self, app, project, session_id, *, stable_id, text, automatic=None
        ):
            tried.append(session_id)
            # The proposing Lead session was rolled over, so nothing drains it.
            return session_id != lead

    monkeypatch.setattr(
        multi_user_app.state, "project_ticket_notifications", LeadGone(), raising=False
    )
    applied = await client.post(
        f"{project['path']}/setup/proposals/{proposal['id']}/apply", json={}, headers=OWNER
    )
    assert applied.status_code == 200, applied.text
    assert tried == [lead, session]
    assert applied.json()["notified"] is True


@pytest.mark.asyncio
async def test_apply_reports_when_no_session_could_be_told(
    multi_user_app, multi_user_client: httpx.AsyncClient, db_uri: str, monkeypatch
) -> None:
    class NoOneListening:
        async def deliver_to_session(
            self, app, project, session_id, *, stable_id, text, automatic=None
        ):
            return False

    monkeypatch.setattr(
        multi_user_app.state, "project_ticket_notifications", NoOneListening(), raising=False
    )
    client = multi_user_client
    project = await _project(client, db_uri)
    proposal = (await _propose(client, project, project["lead"], roles=[_role("PM")])).json()
    applied = await client.post(
        f"{project['path']}/setup/proposals/{proposal['id']}/apply", json={}, headers=OWNER
    )
    assert applied.status_code == 200, applied.text
    # The proposer and the router are both gone, so the owner isn't told anyone heard.
    assert applied.json()["notified"] is False


@pytest.mark.asyncio
async def test_the_lead_keeps_a_live_setup_the_owner_decides_part_by_part(
    multi_user_app, multi_user_client: httpx.AsyncClient, db_uri: str, monkeypatch
) -> None:
    delivered: list[dict[str, str]] = []

    class RecordingNotifications:
        async def deliver_to_session(
            self, app, project, session_id, *, stable_id, text, automatic=None
        ):
            delivered.append({"stable_id": stable_id, "text": text})
            return True

    monkeypatch.setattr(
        multi_user_app.state,
        "project_ticket_notifications",
        RecordingNotifications(),
        raising=False,
    )
    client = multi_user_client
    project = await _project(client, db_uri)
    # Before its first question, the Lead opens the setup with nothing in it yet.
    opened = await _propose(client, project, project["lead"])
    assert opened.status_code == 200, opened.text
    assert [(item["roles"], item["mandate"]) for item in await _pending(client, project)] == [
        ([], None)
    ]
    proposal = (
        await _propose(
            client, project, project["lead"], roles=[_role("PM"), _role("QA")], mandate="## Goal"
        )
    ).json()
    url = f"{project['path']}/setup/proposals/{proposal['id']}"
    only_pm = {"roles": ["PM"], "description": False, "mandate": False, "stages": False}
    accepted = await client.post(f"{url}/apply", json=only_pm, headers=OWNER)
    assert accepted.status_code == 200, accepted.text
    assert [(item.get("name"), item["status"]) for item in accepted.json()["results"]] == [
        ("PM", "applied")
    ]
    assert list(await _roles(client, project)) == ["PM"]
    # The rest still waits under the same proposal.
    [left] = await _pending(client, project)
    assert (left["id"], [role["name"] for role in left["roles"]], left["mandate"]) == (
        proposal["id"],
        ["QA"],
        "## Goal",
    )
    reject = f"{url}/reject"
    for caller, headers, status in (
        ("the Lead", project["lead"], 403),
        ("a member", _as_user(BOB), 403),
    ):
        refused = await client.post(reject, json={"roles": ["QA"]}, headers=headers)
        assert refused.status_code == status, (caller, refused.text)
    for body in ({}, {"roles": ["Designer"]}, {"stages": True}):
        invalid = await client.post(reject, json=body, headers=OWNER)
        assert invalid.status_code == 400, (body, invalid.text)
    rejected = await client.post(
        reject, json={"roles": ["qa"], "mandate": True, "note": "No QA yet."}, headers=OWNER
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json() == {
        "id": proposal["id"],
        "rejected": ["QA", "mandate"],
        "notified": True,
    }
    stored = (await client.get(project["path"], headers=OWNER)).json()
    assert not stored.get("mandate")
    # Every part is decided, yet the setup stays under way until the Lead closes it.
    assert [(item["roles"], item["mandate"]) for item in await _pending(client, project)] == [
        ([], None)
    ]
    # The Lead heard each decision once, in its own message.
    accepted_text, rejected_text = (entry["text"] for entry in delivered)
    assert (
        "accepted parts of your setup proposal" in accepted_text
        and "- PM: applied" in accepted_text
    )
    assert (
        'rejected from your setup proposal: QA, mandate. Their note: "No QA yet."' in rejected_text
    )
    assert rejected_text.startswith("[System: Setup update]\nRejected QA and the mandate.\n")
    assert len({entry["stable_id"] for entry in delivered}) == 2

    with_parts = await _propose(client, project, project["lead"], done=True, roles=[_role("Ops")])
    assert with_parts.status_code == 400, with_parts.text
    waiting = (await _propose(client, project, project["lead"], roles=[_role("Ops")])).json()
    too_soon = await _propose(client, project, project["lead"], done=True)
    assert too_soon.status_code == 409 and "still wait" in too_soon.text, too_soon.text
    await client.post(
        f"{project['path']}/setup/proposals/{waiting['id']}/reject",
        json={"roles": ["Ops"]},
        headers=OWNER,
    )
    closed = await _propose(client, project, project["lead"], done=True)
    assert closed.status_code == 200, closed.text
    assert closed.json() == {
        "object": "project.setup_proposal",
        "id": waiting["id"],
        "closed": True,
    }
    assert await _pending(client, project) == []


def _lose_race_to(other: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the next take of a live setup lose *other*'s parts to a decision just before it."""
    take = SqlAlchemyProjectStore.take_setup_items
    raced: list[bool] = []

    def take_after_another(self, project_id, proposal_id, **kwargs):  # type: ignore[no-untyped-def]
        if not raced:
            raced.append(True)
            take(self, project_id, proposal_id, **{**kwargs, **other})
        return take(self, project_id, proposal_id, **kwargs)

    monkeypatch.setattr(SqlAlchemyProjectStore, "take_setup_items", take_after_another)


@pytest.mark.asyncio
async def test_a_decision_that_loses_a_race_reports_only_what_it_removed(
    multi_user_app, multi_user_client: httpx.AsyncClient, db_uri: str, monkeypatch
) -> None:
    delivered: list[str] = []

    class RecordingNotifications:
        async def deliver_to_session(
            self, app, project, session_id, *, stable_id, text, automatic=None
        ):
            delivered.append(text)
            return True

    monkeypatch.setattr(
        multi_user_app.state,
        "project_ticket_notifications",
        RecordingNotifications(),
        raising=False,
    )
    client = multi_user_client
    project = await _project(client, db_uri)
    proposal = (
        await _propose(client, project, project["lead"], roles=[_role("QA")], mandate="## Goal")
    ).json()
    url = f"{project['path']}/setup/proposals/{proposal['id']}"
    # An accept takes the mandate just before this reject of QA and the mandate.
    _lose_race_to({"parts": ["mandate"], "roles": []}, monkeypatch)
    rejected = await client.post(
        f"{url}/reject", json={"roles": ["QA"], "mandate": True}, headers=OWNER
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["rejected"] == ["QA"]
    assert delivered == [delivered[0]] and "rejected from your setup proposal: QA." in delivered[0]
    # With nothing left to take, a decision is refused and the Lead hears nothing.
    reopened = (
        await _propose(client, project, project["lead"], roles=[_role("Ops")], mandate="## Goal")
    ).json()
    url = f"{project['path']}/setup/proposals/{reopened['id']}"
    _lose_race_to({"parts": ["mandate"], "roles": []}, monkeypatch)
    late_reject = await client.post(f"{url}/reject", json={"mandate": True}, headers=OWNER)
    assert late_reject.status_code == 409 and "already" in late_reject.text, late_reject.text
    _lose_race_to({"parts": [], "roles": ["Ops"]}, monkeypatch)
    only_ops = {"roles": ["Ops"], "description": False, "mandate": False, "stages": False}
    late_accept = await client.post(f"{url}/apply", json=only_ops, headers=OWNER)
    assert late_accept.status_code == 409 and "already" in late_accept.text, late_accept.text
    assert len(delivered) == 1
    assert await _roles(client, project) == {}


@pytest.mark.asyncio
async def test_accepting_the_same_part_twice_applies_it_once(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    proposal = (
        await _propose(client, project, project["lead"], roles=[_role("PM")], mandate="## Goal")
    ).json()
    apply = f"{project['path']}/setup/proposals/{proposal['id']}/apply"
    only_mandate = {"roles": [], "description": False, "mandate": True, "stages": False}
    first = await client.post(apply, json=only_mandate, headers=OWNER)
    assert [item["status"] for item in first.json()["results"]] == ["applied"]
    again = await client.post(apply, json=only_mandate, headers=OWNER)
    assert again.status_code == 400, again.text
    only_pm = {"roles": ["PM"], "description": False, "mandate": False, "stages": False}
    hired = await client.post(apply, json=only_pm, headers=OWNER)
    assert hired.status_code == 200, hired.text
    rehired = await client.post(apply, json=only_pm, headers=OWNER)
    assert rehired.status_code == 400 and "no role named" in rehired.text, rehired.text
    assert list(await _roles(client, project)) == ["PM"]


@pytest.mark.asyncio
async def test_opening_a_setup_hands_the_lead_a_small_snapshot_of_the_project(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    for name, persona in (
        ("PM", "You own the roadmap. Keep a weekly changelog for the owner."),
        ("Designer", "You design screens."),
    ):
        made = await client.post(
            f"{project['path']}/identities",
            json={"name": name, "instructions": persona},
            headers=OWNER,
        )
        assert made.status_code == 200, made.text
    roles = await _roles(client, project)
    retired = await client.post(
        f"{project['path']}/identities/{roles['Designer']['id']}/retire",
        json={"reason": "Not needed yet."},
        headers=OWNER,
    )
    assert retired.status_code == 200, retired.text
    patched = await client.patch(
        project["path"], json={"description": "## Mission\n" + "Ship it. " * 300}, headers=OWNER
    )
    assert patched.status_code == 200, patched.text
    ticket = await client.post(f"{project['path']}/tickets", json={"title": "Busy"}, headers=OWNER)
    assert ticket.status_code in (200, 201), ticket.text
    SqlAlchemyProjectStore(db_uri).set_lead_charter(
        project["id"], user_id=ALICE, charter="Secret Lead charter."
    )
    opened = await _propose(client, project, project["lead"])
    assert opened.status_code == 200, opened.text
    snapshot = opened.json()["project"]
    assert snapshot["name"] == "Setup"
    # The team by name and first sentence only; retired roles and the Lead's charter stay out.
    assert snapshot["team"] == [{"name": "PM", "summary": "You own the roadmap."}]
    assert "weekly changelog" not in str(snapshot) and "Secret Lead charter" not in str(snapshot)
    stages = {stage["id"]: stage["has_tickets"] for stage in snapshot["stages"]}
    assert stages["open"] is True and stages["done"] is False
    # A long description is cut to keep the snapshot small.
    assert snapshot["description"].startswith("## Mission\nShip it.")
    assert len(snapshot["description"]) <= 1_200 and snapshot["description"].endswith("…")
    # Proposing parts is an update, not an opening, so it carries no snapshot.
    update = await _propose(client, project, project["lead"], roles=[_role("QA")])
    assert "project" not in update.json()


@pytest.mark.asyncio
async def test_opening_again_keeps_the_lead_setup_under_way(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    proposal = (
        await _propose(client, project, project["lead"], roles=[_role("QA")], mandate="## Goal")
    ).json()
    reopened = await _propose(client, project, project["lead"])
    assert reopened.status_code == 200, reopened.text
    body = reopened.json()
    # The same proposal, with what still waits, plus the snapshot to carry on from.
    assert body["id"] == proposal["id"]
    assert [role["name"] for role in body["roles"]] == ["QA"] and body["mandate"] == "## Goal"
    assert "project" in body
    assert [item["id"] for item in await _pending(client, project)] == [proposal["id"]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reader", "withheld"),
    [(BOB, False), ("carol@example.com", True), (RESERVED_USER_PUBLIC, True)],
)
async def test_the_snapshot_keeps_the_description_from_readers_outside_the_project(
    multi_user_client: httpx.AsyncClient, db_uri: str, reader: str, withheld: bool
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    patched = await client.patch(
        project["path"], json={"description": "Internal plans."}, headers=OWNER
    )
    assert patched.status_code == 200, patched.text
    # Bob is a member; Carol isn't; the public grant reaches anyone.
    lead = project["lead"][ORCHESTRATION_SOURCE_HEADER]
    SqlAlchemyPermissionStore(db_uri).grant(reader, lead, LEVEL_READ)
    snapshot = (await _propose(client, project, project["lead"])).json()["project"]
    assert ("Internal plans." in str(snapshot)) is not withheld
    assert ("description_withheld" in snapshot) is withheld
    assert snapshot["team"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["older than a day", "another session's"])
async def test_opening_again_replaces_a_stale_or_another_sessions_setup(
    multi_user_client: httpx.AsyncClient, db_uri: str, change: str
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    proposal = (await _propose(client, project, project["lead"], roles=[_role("QA")])).json()
    engine = sa.create_engine(db_uri)
    try:
        with engine.begin() as connection:
            row = SqlProjectSetupProposal.__table__
            values = (
                {"created_at": proposal["created_at"] - 25 * 60 * 60}
                if change == "older than a day"
                else {"created_by_session_id": "a" * 32}
            )
            connection.execute(sa.update(row).where(row.c.id == proposal["id"]).values(**values))
    finally:
        engine.dispose()
    reopened = (await _propose(client, project, project["lead"])).json()
    # A fresh interview starts clean instead of inheriting the old setup.
    assert reopened["id"] != proposal["id"] and reopened["roles"] == []


@pytest.mark.asyncio
async def test_the_snapshot_keeps_the_description_from_a_slack_channel_open_to_outsiders(
    multi_user_app, multi_user_client: httpx.AsyncClient, db_uri: str, monkeypatch
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    patched = await client.patch(
        project["path"], json={"description": "Internal plans."}, headers=OWNER
    )
    assert patched.status_code == 200, patched.text
    store = SqlAlchemyProjectStore(db_uri)

    class Links:
        def get(self, project_id):  # type: ignore[no-untyped-def]
            return object() if project_id == project["id"] else None

    monkeypatch.setattr(multi_user_app.state, "project_slack_store", Links(), raising=False)
    # The channel's members-only setting lives in Slack settings; set it on the record here.
    store.update(project["id"], user_id=ALICE, config={"slack_members_only": False})
    opened = (await _propose(client, project, project["lead"])).json()["project"]
    assert "description_withheld" in opened and "Internal plans." not in str(opened)
    store.update(project["id"], user_id=ALICE, config={"slack_members_only": True})
    members_only = (await _propose(client, project, project["lead"])).json()["project"]
    assert members_only["description"] == "Internal plans."


@pytest.mark.asyncio
async def test_the_owner_edits_parts_before_accepting_and_the_lead_hears_it(
    multi_user_app, multi_user_client: httpx.AsyncClient, db_uri: str, monkeypatch
) -> None:
    delivered: list[str] = []

    class RecordingNotifications:
        async def deliver_to_session(
            self, app, project, session_id, *, stable_id, text, automatic=None
        ):
            delivered.append(text)
            return True

    monkeypatch.setattr(
        multi_user_app.state,
        "project_ticket_notifications",
        RecordingNotifications(),
        raising=False,
    )
    client = multi_user_client
    project = await _project(client, db_uri)
    proposal = (
        await _propose(
            client,
            project,
            project["lead"],
            roles=[_role("PM")],
            description="Ship it.",
            mandate="## Goal\nShip.",
            stages=STAGES,
        )
    ).json()
    apply = f"{project['path']}/setup/proposals/{proposal['id']}/apply"
    edited_stages = {
        "stages": [
            {**stage, "name": "Inbox"} if stage["id"] == "open" else stage
            for stage in STAGES["stages"]
        ]
    }
    for body, words in (
        ({"names": {"PM": " "}}, "can't be blank"),
        ({"names": {"Designer": "Design Lead"}}, "no role named"),
        ({"mandate": False, "mandate_text": "## Goal\nMine."}, "isn't among the parts"),
    ):
        refused = await client.post(apply, json=body, headers=OWNER)
        assert refused.status_code == 400 and words in refused.text, (body, refused.text)
    accepted = await client.post(
        apply,
        json={
            "names": {"PM": "Product Lead"},
            "instructions": {"PM": "You own the roadmap."},
            "description_text": "Ship the export weekly.",
            "mandate_text": "## Goal\nShip weekly.",
            "stages_document": edited_stages,
        },
        headers=OWNER,
    )
    assert accepted.status_code == 200, accepted.text
    results = {result.get("name", result["item"]): result for result in accepted.json()["results"]}
    assert results["Product Lead"]["proposed_name"] == "PM"
    assert results["Product Lead"]["persona_edited"] is True
    assert all(results[part]["edited"] for part in ("description", "mandate", "stages"))
    # Each edited part applies exactly as the owner wrote it.
    roles = await _roles(client, project)
    assert list(roles) == ["Product Lead"]
    assert roles["Product Lead"]["instructions"] == "You own the roadmap."
    stored = (await client.get(project["path"], headers=OWNER)).json()
    assert stored["description"] == "Ship the export weekly."
    assert stored["mandate"] == "## Goal\nShip weekly."
    stages = (await client.get(f"{project['path']}/tickets/stages", headers=OWNER)).json()
    assert stages["stages"][0]["name"] == "Inbox"
    # The Lead hears what changed, and that the owner's wording is final.
    [notice] = delivered
    # The summary the chat shows says what the owner changed before accepting.
    assert notice.splitlines()[1] == (
        "Accepted the edited description, the edited mandate, the edited stages and "
        "Product Lead (renamed from PM, persona edited)."
    )
    assert "- Product Lead: applied (renamed from PM; persona edited by the owner)" in notice
    assert "- mandate: applied (as the owner edited it)" in notice
    assert "don't propose your earlier text again" in notice


_NOTHING = {"roles": [], "description": False, "mandate": False, "stages": False}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("edit", "status", "part"),
    [
        ({"roles": ["PM"], "names": {"PM": "lead"}}, 400, "PM"),
        ({"roles": ["PM"], "names": {"PM": "Designer"}}, 409, "PM"),
        ({"roles": ["PM"], "names": {"PM": "x" * 61}}, 422, "PM"),
        ({"roles": ["PM", "QA"], "names": {"PM": "qa"}}, 400, "PM"),
        (
            {"description": True, "description_text": "x" * (PROJECT_DESCRIPTION_MAX_BYTES + 1)},
            400,
            "description",
        ),
        (
            {"mandate": True, "mandate_text": "x" * (PROJECT_MANDATE_MAX_BYTES + 1)},
            400,
            "mandate",
        ),
        (
            {
                "stages": True,
                "stages_document": {
                    "stages": [stage for stage in STAGES["stages"] if stage["id"] != "review"]
                },
            },
            400,
            "stages",
        ),
    ],
)
async def test_a_bad_edit_is_refused_and_leaves_the_part_pending(
    multi_user_client: httpx.AsyncClient, db_uri: str, edit: dict, status: int, part: str
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    made = await client.post(
        f"{project['path']}/identities",
        json={"name": "Designer", "instructions": "You design."},
        headers=OWNER,
    )
    assert made.status_code == 200, made.text
    tickets = f"{project['path']}/tickets"
    ticket = (await client.post(tickets, json={"title": "In review"}, headers=OWNER)).json()
    moved = await client.patch(
        f"{tickets}/{ticket['id']}", json={"stage_id": "review"}, headers=OWNER
    )
    assert moved.status_code == 200, moved.text
    proposal = (
        await _propose(
            client,
            project,
            project["lead"],
            roles=[_role("PM"), _role("QA")],
            description="Ship it.",
            mandate="## Goal\nShip.",
            stages=STAGES,
        )
    ).json()
    refused = await client.post(
        f"{project['path']}/setup/proposals/{proposal['id']}/apply",
        json={**_NOTHING, **edit},
        headers=OWNER,
    )
    assert refused.status_code == status, refused.text
    # Nothing was taken: the part still waits, and nothing was applied.
    [left] = await _pending(client, project)
    waiting = {role["name"] for role in left["roles"]} | {
        name for name in ("description", "mandate", "stages") if left[name] is not None
    }
    assert part in waiting and waiting == {"PM", "QA", "description", "mandate", "stages"}
    assert list(await _roles(client, project)) == ["Designer"]


@pytest.mark.asyncio
async def test_a_rename_on_an_unticked_role_isnt_reported(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    project = await _project(client, db_uri)
    # An owner's copied setup applies in one go and reports the roles left unticked.
    copied = SqlAlchemyProjectStore(db_uri).propose_setup(
        project["id"],
        user_id=ALICE,
        session_id=None,
        reason="Copied from Billing",
        roles=[
            SetupRole(name=name, summary="Owns it.", instructions=f"You are the {name}.")
            for name in ("PM", "QA")
        ],
        description=None,
        mandate=None,
        stages=None,
        base_hashes={},
    )
    assert copied is not None
    applied = await client.post(
        f"{project['path']}/setup/proposals/{copied.id}/apply",
        json={**_NOTHING, "roles": ["QA"], "names": {"PM": "Product Lead"}},
        headers=OWNER,
    )
    assert applied.status_code == 200, applied.text
    # The unticked role is reported as proposed, without the rename the owner discarded.
    assert applied.json()["results"] == [
        {"item": "role", "name": "PM", "status": "skipped"},
        {
            "item": "role",
            "name": "QA",
            "status": "applied",
            "identity_id": applied.json()["results"][1]["identity_id"],
        },
    ]
