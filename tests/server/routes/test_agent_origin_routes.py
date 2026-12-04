"""An agent's request is never a person's, whichever agent headers it sends or leaves off.

A runner token marks an agent. Each person-only action below is refused when the
request carries the token with no source header, a source that names no session, or
another project's session; the owner in person can still do it.
"""

from typing import Any
from uuid import uuid4

import httpx
import pytest

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server.auth import LEVEL_OWNER
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.integration.test_sessions_attribution import _bind_runner
from tests.server.routes.test_projects_crud import ALICE, _as_user
from tests.server.routes.test_projects_crud import multi_user_app as multi_user_app
from tests.server.routes.test_projects_crud import multi_user_client as multi_user_client
from tests.server.routes.test_projects_crud import project_agents as project_agents

SHA = "a" * 40


def _agent_session(db_uri: str, project_id: str) -> tuple[str, dict[str, str]]:
    """One of Alice's agent sessions in *project_id*, bound to a runner; its token headers."""
    session = SqlAlchemyConversationStore(db_uri).create_conversation(project_id=project_id)
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, session.id, LEVEL_OWNER)
    return session.id, _bind_runner(db_uri, session.id)


async def _project(client: httpx.AsyncClient) -> dict[str, Any]:
    response = await client.post(
        "/v1/projects",
        json={"name": f"zz-{uuid4().hex[:8]}"},
        headers={**_as_user(ALICE), "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _unnamed_agents(client: httpx.AsyncClient, db_uri: str, project_id: str):
    """Agent headers that don't name a session of this project, by name."""
    _, token = _agent_session(db_uri, project_id)
    other = await _project(client)
    other_session, other_token = _agent_session(db_uri, other["id"])
    return {
        "token only": {**_as_user(ALICE), **token},
        "made-up token only": {**_as_user(ALICE), RUNNER_TUNNEL_TOKEN_HEADER: "zz-made-up"},
        "token and a made-up source": {
            **_as_user(ALICE),
            **token,
            ORCHESTRATION_SOURCE_HEADER: uuid4().hex,
        },
        "another project's session": {
            **_as_user(ALICE),
            **other_token,
            ORCHESTRATION_SOURCE_HEADER: other_session,
        },
    }


TICKET_EDITS: dict[str, dict[str, Any]] = {
    "risk-ok": {"add_labels": [{"key": "risk-ok"}]},
    "product-ok": {"add_labels": [{"key": "product-ok"}]},
    "owner-ok": {"add_labels": [{"key": "owner-ok"}]},
    "approved": {"add_labels": [{"key": "approved", "value": SHA}]},
    "kind": {"add_labels": [{"key": "kind", "value": "feature"}]},
    "final update": {"comment": "Done and delivered.", "final": True, "stage_id": "done"},
}


@pytest.mark.parametrize("edit", sorted(TICKET_EDITS))
async def test_unnamed_agents_cant_make_a_persons_ticket_edits(
    multi_user_client: httpx.AsyncClient, db_uri: str, edit: str
) -> None:
    project = await _project(multi_user_client)
    tickets = f"/v1/projects/{project['id']}/tickets"
    for caller, headers in (
        await _unnamed_agents(multi_user_client, db_uri, project["id"])
    ).items():
        ticket = (
            await multi_user_client.post(tickets, json={"title": "t"}, headers=_as_user(ALICE))
        ).json()
        refused = await multi_user_client.patch(
            f"{tickets}/{ticket['id']}", json=TICKET_EDITS[edit], headers=headers
        )
        assert refused.status_code == 403, (caller, refused.text)
        stored = (
            await multi_user_client.get(f"{tickets}/{ticket['id']}", headers=_as_user(ALICE))
        ).json()
        stored = stored.get("ticket", stored)
        assert {label["key"] for label in stored["labels"]} == set(), caller


async def test_the_owner_in_person_still_signs_off(
    multi_user_client: httpx.AsyncClient,
) -> None:
    project = await _project(multi_user_client)
    tickets = f"/v1/projects/{project['id']}/tickets"
    ticket = (
        await multi_user_client.post(tickets, json={"title": "t"}, headers=_as_user(ALICE))
    ).json()
    signed = await multi_user_client.patch(
        f"{tickets}/{ticket['id']}",
        json={"add_labels": [{"key": "risk-ok"}, {"key": "product-ok"}]},
        headers=_as_user(ALICE),
    )
    assert signed.status_code == 200, signed.text


async def test_an_unnamed_agent_cant_answer_a_needs_human_ask(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    project = await _project(multi_user_client)
    tickets = f"/v1/projects/{project['id']}/tickets"
    asker, asker_token = _agent_session(db_uri, project["id"])
    agent = {**_as_user(ALICE), **asker_token, ORCHESTRATION_SOURCE_HEADER: asker}
    for caller, headers in (
        await _unnamed_agents(multi_user_client, db_uri, project["id"])
    ).items():
        ticket = (
            await multi_user_client.post(tickets, json={"title": "t"}, headers=_as_user(ALICE))
        ).json()
        asked = await multi_user_client.patch(
            f"{tickets}/{ticket['id']}",
            json={
                "add_labels": [{"key": "needs-human", "value": "question"}],
                "comment": f"@{ALICE} is this OK?",
                "audience": "human",
            },
            headers=agent,
        )
        assert asked.status_code == 200, asked.text
        answer = await multi_user_client.post(
            f"{tickets}/{ticket['id']}/comments", json={"text": "Yes."}, headers=headers
        )
        assert answer.status_code == 403, (caller, answer.text)
        stored = (
            await multi_user_client.get(f"{tickets}/{ticket['id']}", headers=_as_user(ALICE))
        ).json()
        stored = stored.get("ticket", stored)
        assert "needs-human" in {label["key"] for label in stored["labels"]}, caller


async def test_unnamed_agents_cant_change_a_projects_people_only_settings(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    project = await _project(multi_user_client)
    path = f"/v1/projects/{project['id']}"
    role = (
        await multi_user_client.post(
            f"{path}/identities", json={"name": "PM", "instructions": "x"}, headers=_as_user(ALICE)
        )
    ).json()
    actions = {
        "routing": ("PUT", f"{path}/routing", {"router_identity_id": None, "lead_removed": True}),
        "the Lead": ("PATCH", f"{path}/identities/orchestrator", {"instructions": "x"}),
        "an owner-made role": ("PATCH", f"{path}/identities/{role['id']}", {"instructions": "y"}),
        "removing a role": ("DELETE", f"{path}/identities/{role['id']}", None),
        "a project file": ("GET", f"{path}/files", None),
    }
    callers = await _unnamed_agents(multi_user_client, db_uri, project["id"])
    for caller, headers in callers.items():
        for action, (method, url, body) in actions.items():
            refused = await multi_user_client.request(method, url, json=body, headers=headers)
            assert refused.status_code == 403, (caller, action, refused.text)
        # An agent may create a role, but only as itself: never one that counts as owner-made.
        created = await multi_user_client.post(
            f"{path}/identities",
            json={"name": f"QA {caller}", "instructions": "x"},
            headers=headers,
        )
        if caller == "another project's session":
            assert created.status_code == 200, created.text
            assert created.json()["created_by_session_id"] == headers[ORCHESTRATION_SOURCE_HEADER]
        else:
            assert created.status_code == 403, (caller, created.text)
    roles = (await multi_user_client.get(f"{path}/identities", headers=_as_user(ALICE))).json()
    kept = next(entry for entry in roles["data"] if entry["id"] == role["id"])
    assert kept["instructions"] == "x"


async def test_no_agent_deletes_a_project(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Only the owner deletes a project, even one with no tickets."""
    project = await _project(multi_user_client)
    session, token = _agent_session(db_uri, project["id"])
    callers = {
        **(await _unnamed_agents(multi_user_client, db_uri, project["id"])),
        "the project's own agent": {
            **_as_user(ALICE),
            **token,
            ORCHESTRATION_SOURCE_HEADER: session,
        },
    }
    for caller, headers in callers.items():
        refused = await multi_user_client.delete(f"/v1/projects/{project['id']}", headers=headers)
        assert refused.status_code == 403, (caller, refused.text)
    deleted = await multi_user_client.delete(
        f"/v1/projects/{project['id']}", headers=_as_user(ALICE)
    )
    assert deleted.status_code == 200, deleted.text
