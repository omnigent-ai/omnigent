"""Handing a project to a member: only the owner offers, only the recipient accepts, in person.

Acceptance needs the recipient's own connected host, and hands over what ran as the
old owner: their Lead and role sessions are archived, and their automations and the
project's Slack link are paused.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

import httpx
from fastapi import FastAPI

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_slack_store import ProjectSlackStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.routes.test_agent_origin_routes import _agent_session, _project
from tests.server.routes.test_projects_crud import ALICE, BOB, _as_user
from tests.server.routes.test_projects_crud import multi_user_app as multi_user_app
from tests.server.routes.test_projects_crud import multi_user_client as multi_user_client
from tests.server.routes.test_projects_crud import project_agents as project_agents

CAROL = "carol@example.com"
MANAGER = "manager@example.com"
STRANGER = "mallory@example.com"


@dataclass
class _Connection:
    owner: str
    registered_with_managed_token: bool = False


class _Hosts:
    """A host registry with one connected host per listed owner."""

    def __init__(self, *owners: str) -> None:
        self._hosts = {f"host-{owner}": _Connection(owner) for owner in owners}

    def online_host_ids(self) -> list[str]:
        return list(self._hosts)

    def get(self, host_id: str) -> _Connection | None:
        return self._hosts.get(host_id)


@dataclass
class _Task:
    id: str
    user_id: str
    project_id: str
    state: str = "active"


class _Tasks:
    """The scheduled-task store calls a handover makes."""

    def __init__(self, *tasks: _Task) -> None:
        self.tasks = {task.id: task for task in tasks}

    def list(self, *, owner_user_id: str, project_id: str) -> list[_Task]:
        return [
            task
            for task in self.tasks.values()
            if task.user_id == owner_user_id and task.project_id == project_id
        ]

    def update(self, task_id: str, *, state: str) -> _Task:
        self.tasks[task_id] = replace(self.tasks[task_id], state=state)
        return self.tasks[task_id]


async def _shared_project(client: httpx.AsyncClient) -> tuple[str, str]:
    """Alice's project, with Bob and Carol as members and a Manager."""
    project = await _project(client)
    path = f"/v1/projects/{project['id']}"
    for member, role in ((BOB, "member"), (CAROL, "member"), (MANAGER, "manager")):
        shared = await client.post(
            f"{path}/shares", json={"user_id": member, "role": role}, headers=_as_user(ALICE)
        )
        assert shared.status_code == 200, shared.text
    return project["id"], path


async def _offer(
    client: httpx.AsyncClient, path: str, headers: dict[str, str], **body: Any
) -> httpx.Response:
    return await client.post(f"{path}/transfer", json={"user_id": BOB, **body}, headers=headers)


async def test_only_the_owner_offers_and_only_the_recipient_resolves(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    project_id, path = await _shared_project(client)
    session, token = _agent_session(db_uri, project_id)
    agents = {
        "its own agent": {**_as_user(ALICE), **token, ORCHESTRATION_SOURCE_HEADER: session},
        "token only": {**_as_user(ALICE), **token},
        "a made-up token": {**_as_user(ALICE), RUNNER_TUNNEL_TOKEN_HEADER: "zz-made-up"},
        "a source only": {**_as_user(ALICE), ORCHESTRATION_SOURCE_HEADER: session},
    }
    people = {"a member": (CAROL, 403), "a Manager": (MANAGER, 403), "a stranger": (STRANGER, 404)}

    for caller, headers in agents.items():
        refused = await _offer(client, path, headers)
        assert refused.status_code == 403, (caller, refused.text)
        read = await client.get(f"{path}/transfer", headers=headers)
        assert read.status_code == 403, (caller, read.text)
    for caller, (user, status) in people.items():
        refused = await _offer(client, path, _as_user(user))
        assert refused.status_code == status, (caller, refused.text)
    to_stranger = await client.post(
        f"{path}/transfer", json={"user_id": STRANGER}, headers=_as_user(ALICE)
    )
    assert to_stranger.status_code == 400, to_stranger.text

    offered = await _offer(client, path, _as_user(ALICE), old_owner_role="leave")
    assert offered.status_code == 200, offered.text
    transfer = offered.json()["transfer"]
    assert (transfer["to_user_id"], transfer["status"], transfer["old_owner_role"]) == (
        BOB,
        "offered",
        "leave",
    )
    again = await _offer(client, path, _as_user(ALICE))
    assert again.status_code == 409, again.text

    # Only the two parties see it; the recipient learns what blocks acceptance.
    for user, visible in ((ALICE, True), (BOB, True), (CAROL, False), (MANAGER, False)):
        status = (await client.get(f"{path}/transfer", headers=_as_user(user))).json()
        assert (status["transfer"] is not None) is visible, user
    blockers = (await client.get(f"{path}/transfer", headers=_as_user(BOB))).json()
    assert blockers["accept_blockers"] == ["no_host"]
    listed = (await client.get("/v1/project-transfers", headers=_as_user(BOB))).json()
    assert [offer["id"] for offer in listed["data"]] == [transfer["id"]]
    assert (await client.get("/v1/project-transfers", headers=_as_user(CAROL))).json() == {
        "object": "list",
        "data": [],
    }

    base = f"{path}/transfer/{transfer['id']}"
    for action, allowed in (("withdraw", ALICE), ("decline", BOB), ("accept", BOB)):
        for caller, headers in agents.items():
            refused = await client.post(f"{base}/{action}", headers=headers)
            assert refused.status_code == 403, (action, caller, refused.text)
        for user in (ALICE, BOB, CAROL, MANAGER, STRANGER):
            if user == allowed:
                continue
            refused = await client.post(f"{base}/{action}", headers=_as_user(user))
            assert refused.status_code == 404, (action, user, refused.text)

    # Without a connected host of their own, Bob can't accept yet.
    no_host = await client.post(f"{base}/accept", headers=_as_user(BOB))
    assert no_host.status_code == 409, no_host.text
    assert "Connect your Omnigent host" in no_host.text
    # Alice's host doesn't count for Bob.
    multi_user_app.state.host_registry = _Hosts(ALICE)
    assert (await client.post(f"{base}/accept", headers=_as_user(BOB))).status_code == 409

    declined = await client.post(f"{base}/decline", headers=_as_user(BOB))
    assert declined.status_code == 200, declined.text
    assert declined.json()["transfer"]["status"] == "declined"
    assert (await client.post(f"{base}/withdraw", headers=_as_user(ALICE))).status_code == 409
    project = (await client.get(path, headers=_as_user(ALICE))).json()
    assert project["shared"] is False


async def test_accepting_hands_the_project_over(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    project_id, path = await _shared_project(client)
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    projects = SqlAlchemyProjectStore(db_uri)
    lead = conversations.create_conversation(project_id=project_id)
    permissions.grant(ALICE, lead.id, LEVEL_OWNER)
    current = projects.get(project_id, user_id=ALICE)
    assert current is not None
    projects.set_main_session(
        project_id, lead.id, user_id=ALICE, expected_main_session_id=current.main_session_id
    )
    role = (
        await client.post(
            f"{path}/identities",
            json={"name": "Reviewer", "instructions": "Review every change."},
            headers=_as_user(ALICE),
        )
    ).json()
    role_session = conversations.create_conversation(project_id=project_id)
    permissions.grant(ALICE, role_session.id, LEVEL_OWNER)
    identity = projects.get_identity(project_id, role["id"], user_id=ALICE)
    assert identity is not None
    projects.set_identity_session(
        project_id,
        role["id"],
        role_session.id,
        user_id=ALICE,
        expected_session_id=identity.active_session_id,
    )
    other_task = _Task("other-task", CAROL, project_id)
    tasks = _Tasks(
        _Task("alice-task", ALICE, project_id),
        _Task("alice-paused", ALICE, project_id, state="paused"),
        other_task,
    )
    slack = ProjectSlackStore(db_uri)
    slack.claim(
        project_id,
        slack_team_id="T0",
        channel_id="C0",
        channel_name="factory",
        destination={},
        owner_user_id=ALICE,
        actor_user_id=ALICE,
    )
    slack.set_state(project_id, "active", actor_user_id=ALICE)
    multi_user_app.state.scheduled_task_store = tasks
    multi_user_app.state.project_slack_store = slack
    multi_user_app.state.host_registry = _Hosts(BOB)
    # A real host store, so the config's malformed host ID is looked up and cleared.
    multi_user_app.state.host_store = HostStore(db_uri)
    await client.patch(
        path,
        json={"config": {"host_id": "host-alice", "model": "example-model"}},
        headers=_as_user(ALICE),
    )

    offered = await _offer(
        client, path, _as_user(ALICE), old_owner_role="leave", keep_old_owner_approver=True
    )
    transfer = offered.json()["transfer"]
    accepted = await client.post(f"{path}/transfer/{transfer['id']}/accept", headers=_as_user(BOB))
    assert accepted.status_code == 200, accepted.text
    result = accepted.json()["transfer"]
    assert result["status"] == "accepted"
    summary = result["summary"]
    assert summary["handover_complete"] is True
    assert summary["archived_session_ids"] == [lead.id, role_session.id]
    assert summary["paused_scheduled_task_ids"] == ["alice-task"]
    assert summary["slack"] == "paused"
    assert summary["cleared_config_keys"] == ["host_id", "host_type", "workspace"]

    # Bob owns it; Alice left, so she no longer reaches it.
    project = (await client.get(path, headers=_as_user(BOB))).json()
    assert project["shared"] is False and project["owner_user_id"] == BOB
    assert project["main_session_id"] is None
    assert project["config"] == {"model": "example-model", "product_approvers": [ALICE]}
    assert (await client.get(path, headers=_as_user(ALICE))).status_code == 404
    for session_id in (lead.id, role_session.id):
        conversation = conversations.get_conversation(session_id)
        assert conversation is not None and conversation.archived
        grant = permissions.get(BOB, session_id)
        assert grant is not None and grant.level == LEVEL_READ
    assert tasks.tasks["alice-task"].state == "paused"
    assert tasks.tasks["other-task"] == other_task
    binding = slack.get(project_id)
    assert binding is not None and binding.state == "needs_reconnect"

    # Accepting again just reports the finished handover.
    repeat = await client.post(f"{path}/transfer/{transfer['id']}/accept", headers=_as_user(BOB))
    assert repeat.status_code == 200, repeat.text
    assert repeat.json()["transfer"]["status"] == "accepted"
