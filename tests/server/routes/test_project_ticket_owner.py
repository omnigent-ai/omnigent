"""A ticket's owner: its requester by default, and handed to another project person."""

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server.auth import LEVEL_OWNER
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.integration.test_sessions_attribution import _bind_runner
from tests.server.routes.test_projects_crud import ALICE, BOB, _as_user
from tests.server.routes.test_projects_crud import multi_user_app as multi_user_app
from tests.server.routes.test_projects_crud import multi_user_client as multi_user_client
from tests.server.routes.test_projects_crud import project_agents as project_agents

CAROL = "carol@example.com"


async def _shared_board(client) -> tuple[str, str]:
    """A project ALICE owns and shares with BOB, and its tickets path."""
    project = (
        await client.post("/v1/projects", json={"name": "Owners"}, headers=_as_user(ALICE))
    ).json()
    shared = await client.post(
        f"/v1/projects/{project['id']}/shares", json={"user_id": BOB}, headers=_as_user(ALICE)
    )
    assert shared.status_code in (200, 201), shared.text
    return project["id"], f"/v1/projects/{project['id']}/tickets"


async def _owner_changes(client, base: str, ticket_id: str) -> list[dict]:
    events = (await client.get(f"{base}/{ticket_id}/events", headers=_as_user(ALICE))).json()
    return [
        event["payload"]["changes"]
        for event in events["data"]
        if event["kind"] == "updated" and "owner_id" in event["payload"].get("changes", {})
    ]


async def test_owner_defaults_to_the_requester_and_a_member_can_hand_it_over(
    multi_user_client,
):
    client = multi_user_client
    _, base = await _shared_board(client)
    ticket = (await client.post(base, json={"title": "Ship it"}, headers=_as_user(ALICE))).json()
    assert ticket["owner_id"] == ALICE
    filed_by_bob = (await client.post(base, json={"title": "Bob's"}, headers=_as_user(BOB))).json()
    assert filed_by_bob["owner_id"] == BOB

    handed = await client.put(
        f"{base}/{ticket['id']}/owner", json={"owner_id": BOB}, headers=_as_user(ALICE)
    )
    assert handed.status_code == 200, handed.text
    assert handed.json()["owner_id"] == BOB
    assert handed.json()["requested_by"] == ALICE
    read = (await client.get(f"{base}/{ticket['id']}", headers=_as_user(BOB))).json()
    assert read["owner_id"] == BOB
    assert await _owner_changes(client, base, ticket["id"]) == [{"owner_id": BOB}]

    # Naming the current owner records nothing; a shared member can hand it back.
    again = await client.put(
        f"{base}/{ticket['id']}/owner", json={"owner_id": BOB}, headers=_as_user(BOB)
    )
    assert again.status_code == 200 and again.json()["owner_id"] == BOB
    back = await client.put(
        f"{base}/{ticket['id']}/owner", json={"owner_id": ALICE.upper()}, headers=_as_user(BOB)
    )
    assert back.status_code == 200, back.text
    assert back.json()["owner_id"] == ALICE
    assert await _owner_changes(client, base, ticket["id"]) == [
        {"owner_id": BOB},
        {"owner_id": ALICE},
    ]


async def test_only_project_people_own_tickets_and_the_board_control_is_for_people(
    multi_user_client, db_uri
):
    client = multi_user_client
    project_id, base = await _shared_board(client)
    ticket = (await client.post(base, json={"title": "Keep"}, headers=_as_user(ALICE))).json()
    path = f"{base}/{ticket['id']}/owner"

    outsider = await client.put(path, json={"owner_id": CAROL}, headers=_as_user(ALICE))
    assert outsider.status_code == 400
    assert "owner or a shared member" in outsider.text
    # Someone without access to the project can't change it either.
    stranger = await client.put(path, json={"owner_id": BOB}, headers=_as_user(CAROL))
    assert stranger.status_code == 404

    source = SqlAlchemyConversationStore(db_uri).create_conversation(project_id=project_id)
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, source.id, LEVEL_OWNER)
    agent = {
        **_as_user(ALICE),
        **_bind_runner(db_uri, source.id),
        ORCHESTRATION_SOURCE_HEADER: source.id,
    }
    # Agents set owners through the ticket edit, not the board's owner control.
    refused = await client.put(path, json={"owner_id": BOB}, headers=agent)
    assert refused.status_code == 403
    assert "Only a person" in refused.text

    read = (await client.get(f"{base}/{ticket['id']}", headers=_as_user(ALICE))).json()
    assert read["owner_id"] == ALICE
    assert await _owner_changes(client, base, ticket["id"]) == []


async def test_your_tickets_are_the_ones_you_own(multi_user_client):
    client = multi_user_client
    _, base = await _shared_board(client)
    kept = (await client.post(base, json={"title": "Kept"}, headers=_as_user(ALICE))).json()
    handed = (await client.post(base, json={"title": "Handed"}, headers=_as_user(ALICE))).json()
    bobs = (await client.post(base, json={"title": "Bob's"}, headers=_as_user(BOB))).json()
    moved = await client.put(
        f"{base}/{handed['id']}/owner", json={"owner_id": BOB}, headers=_as_user(ALICE)
    )
    assert moved.status_code == 200, moved.text

    async def mine(user: str) -> set[str]:
        page = (await client.get(f"{base}?mine=true", headers=_as_user(user))).json()
        assert page["total"] == len(page["data"])
        return {row["id"] for row in page["data"]}

    assert await mine(ALICE) == {kept["id"]}
    assert await mine(BOB) == {handed["id"], bobs["id"]}
    # Signing in with different letter case still finds the tickets handed to you.
    assert await mine(BOB.capitalize()) == {handed["id"], bobs["id"]}


def _agent(db_uri: str, project_id: str, user: str) -> tuple[str, dict[str, str]]:
    """A session *user* owns in the project, and the headers its runner sends."""
    source = SqlAlchemyConversationStore(db_uri).create_conversation(project_id=project_id)
    SqlAlchemyPermissionStore(db_uri).grant(user, source.id, LEVEL_OWNER)
    return source.id, {
        **_as_user(user),
        **_bind_runner(db_uri, source.id),
        ORCHESTRATION_SOURCE_HEADER: source.id,
    }


async def test_an_agent_hands_a_ticket_over_through_the_ticket_edit(multi_user_client, db_uri):
    client = multi_user_client
    project_id, base = await _shared_board(client)
    ticket = (await client.post(base, json={"title": "Move"}, headers=_as_user(ALICE))).json()
    session_id, agent = _agent(db_uri, project_id, ALICE)

    handed = await client.patch(
        f"{base}/{ticket['id']}",
        json={"owner_id": BOB.upper(), "stage_id": "in_progress"},
        headers=agent,
    )
    assert handed.status_code == 200, handed.text
    # The share's own ID is stored; the requester and the stage move are unaffected.
    assert handed.json()["owner_id"] == BOB
    assert handed.json()["requested_by"] == ALICE
    assert handed.json()["stage_id"] == "in_progress"
    assert handed.json()["latest_update"] == "Moved to Working"

    events = (await client.get(f"{base}/{ticket['id']}/events", headers=_as_user(ALICE))).json()
    owner_events = [
        event
        for event in events["data"]
        if event["kind"] == "updated" and "owner_id" in event["payload"].get("changes", {})
    ]
    # Its own event, credited to the agent's session, so the board reads "<role> made Bob
    # the owner" beside a separate stage move.
    assert [event["payload"] for event in owner_events] == [{"changes": {"owner_id": BOB}}]
    assert owner_events[0]["session_id"] == session_id
    assert owner_events[0]["user_id"] == ALICE

    # Naming the current owner records nothing.
    again = await client.patch(f"{base}/{ticket['id']}", json={"owner_id": BOB}, headers=agent)
    assert again.status_code == 200
    assert await _owner_changes(client, base, ticket["id"]) == [{"owner_id": BOB}]
    # A person can use the same edit.
    back = await client.patch(
        f"{base}/{ticket['id']}", json={"owner_id": ALICE}, headers=_as_user(BOB)
    )
    assert back.status_code == 200 and back.json()["owner_id"] == ALICE


async def test_agent_owner_changes_follow_the_projects_people_and_a_verified_runner(
    multi_user_client, db_uri
):
    client = multi_user_client
    project_id, base = await _shared_board(client)
    ticket = (await client.post(base, json={"title": "Keep"}, headers=_as_user(ALICE))).json()
    path = f"{base}/{ticket['id']}"
    _, agent = _agent(db_uri, project_id, ALICE)

    outsider = await client.patch(path, json={"owner_id": CAROL}, headers=agent)
    assert outsider.status_code == 400
    assert "owner or a shared member" in outsider.text

    # A runner token this server didn't issue for the session, or none at all.
    forged = await client.patch(
        path,
        json={"owner_id": BOB},
        headers={**agent, RUNNER_TUNNEL_TOKEN_HEADER: "not-the-runner-token"},
    )
    assert forged.status_code == 403
    token_only = {key: value for key, value in agent.items() if key != ORCHESTRATION_SOURCE_HEADER}
    unnamed = await client.patch(path, json={"owner_id": BOB}, headers=token_only)
    assert unnamed.status_code == 403

    # An agent acting for someone who can't edit this project's tickets.
    carol_project = (
        await client.post("/v1/projects", json={"name": "Carol's"}, headers=_as_user(CAROL))
    ).json()
    _, elsewhere = _agent(db_uri, carol_project["id"], CAROL)
    other_board = await client.patch(path, json={"owner_id": BOB}, headers=elsewhere)
    assert other_board.status_code in (403, 404)
    _, stranger = _agent(db_uri, project_id, CAROL)
    no_access = await client.patch(path, json={"owner_id": BOB}, headers=stranger)
    assert no_access.status_code in (403, 404)

    read = (await client.get(path, headers=_as_user(ALICE))).json()
    assert read["owner_id"] == ALICE
    assert await _owner_changes(client, base, ticket["id"]) == []


async def test_an_agent_files_a_ticket_with_an_owner(multi_user_client, db_uri):
    client = multi_user_client
    project_id, base = await _shared_board(client)
    _, agent = _agent(db_uri, project_id, ALICE)

    filed = await client.post(base, json={"title": "Bob's area", "owner_id": BOB}, headers=agent)
    assert filed.status_code == 201, filed.text
    assert filed.json()["owner_id"] == BOB
    assert filed.json()["requested_by"] == ALICE
    events = await client.get(f"{base}/{filed.json()['id']}/events", headers=_as_user(ALICE))
    created = events.json()["data"][0]
    assert created["kind"] == "created" and created["payload"]["owner_id"] == BOB

    # Naming the requester leaves the ticket with its requester; outsiders are refused.
    own = await client.post(base, json={"title": "Mine", "owner_id": ALICE}, headers=agent)
    assert own.status_code == 201 and own.json()["owner_id"] == ALICE
    own_events = await client.get(f"{base}/{own.json()['id']}/events", headers=_as_user(ALICE))
    assert "owner_id" not in own_events.json()["data"][0]["payload"]
    outsider = await client.post(base, json={"title": "No", "owner_id": CAROL}, headers=agent)
    assert outsider.status_code == 400
    forged = await client.post(
        base,
        json={"title": "No", "owner_id": BOB},
        headers={**agent, RUNNER_TUNNEL_TOKEN_HEADER: "not-the-runner-token"},
    )
    assert forged.status_code == 403
