"""A project's Lead stops another of its sessions' turn, as Escape does; nobody else can."""

from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.routes.sessions import routes_events
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.routes.test_project_intake import CAROL, _agent_headers, _project
from tests.server.routes.test_project_lead_messages import _lead_headers
from tests.server.routes.test_projects_crud import ALICE, BOB, _as_user
from tests.server.routes.test_projects_crud import multi_user_app as multi_user_app
from tests.server.routes.test_projects_crud import multi_user_client as multi_user_client
from tests.server.routes.test_projects_crud import project_agents as project_agents


async def test_only_the_projects_lead_interrupts_a_session_filed_in_its_project(
    multi_user_client, db_uri, monkeypatch
):
    client = multi_user_client
    own = await _project(client, ALICE, "Own factory")
    other = await _project(client, BOB, "Other factory")
    await client.post(
        f"/v1/projects/{own['id']}/shares", json={"user_id": BOB}, headers=_as_user(ALICE)
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    worker = conversations.create_conversation(project_id=own["id"])
    permissions.grant(ALICE, worker.id, LEVEL_OWNER)
    elsewhere = conversations.create_conversation(project_id=other["id"])
    permissions.grant(BOB, elsewhere.id, LEVEL_OWNER)
    # Alice's own session in her other project: she may edit it, but this Lead may not.
    second = await _project(client, ALICE, "Second factory")
    sibling = conversations.create_conversation(project_id=second["id"])
    permissions.grant(ALICE, sibling.id, LEVEL_OWNER)
    unfiled = conversations.create_conversation()
    permissions.grant(ALICE, unfiled.id, LEVEL_OWNER)
    interrupted: list[str] = []
    monkeypatch.setattr(routes_events, "_publish_interrupted", interrupted.append)
    lead = _lead_headers(db_uri, own, ALICE)

    def url(project: dict, session_id: str) -> str:
        return f"/v1/projects/{project['id']}/sessions/{session_id}/interrupt"

    stopped = await client.post(url(own, worker.id), headers=lead)
    assert stopped.status_code == 200, stopped.text
    assert stopped.json() == {"session_id": worker.id, "interrupted": True}
    assert interrupted == [worker.id]

    refused = {
        "an agent that isn't the Lead": (
            url(own, worker.id),
            _agent_headers(db_uri, own["id"], ALICE),
        ),
        "a person": (url(own, worker.id), _as_user(ALICE)),
        "another project's session": (url(own, elsewhere.id), lead),
        "another project's path": (url(other, elsewhere.id), lead),
        "the owner's session in another project": (url(own, sibling.id), lead),
        "the owner's other project's path": (url(second, sibling.id), lead),
        "its own worker under another project's path": (url(second, worker.id), lead),
        "the Lead itself": (url(own, own["main_session_id"]), lead),
        "a session in no project": (url(own, unfiled.id), lead),
        "an outsider": (url(own, worker.id), _as_user(CAROL)),
        "a member posing as the Lead": (url(own, worker.id), {**lead, **_as_user(BOB)}),
    }
    for case, (path, headers) in refused.items():
        response = await client.post(path, headers=headers)
        assert response.status_code in (400, 403, 404), (case, response.status_code, response.text)
    assert interrupted == [worker.id]
