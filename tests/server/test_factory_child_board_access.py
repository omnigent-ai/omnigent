"""Guard the board an unfiled execution child reaches through its parents, and its limits."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ, RESERVED_USER_PUBLIC
from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.routes.test_factory_identity_sessions import (
    ALICE,
    PROJECT_AGENT_ID,
    _agent_in,
    _project_with_identity,
    client_for,  # noqa: F401
)
from tests.server.routes.test_factory_routes import BOB
from tests.server.test_factory_tools import _call, _rpc, _session_of, _with_tools

pytestmark = pytest.mark.asyncio


def _child_of(
    db_uri: str, parent: dict[str, str], project_id: str | None = None
) -> dict[str, str]:
    """An execution child of *parent*, unfiled as the session create route leaves it."""
    parent_id, _ = _session_of(parent)
    return _agent_in(db_uri, project_id, parent_session_id=parent_id, sub_agent_name="worker")


def _label(db_uri: str, headers: dict[str, str], labels: dict[str, str]) -> None:
    SqlAlchemyConversationStore(db_uri).set_labels(_session_of(headers)[0], labels)


async def _other_project(client: Any, db_uri: str) -> str:
    """A second Factory project of the same owner."""
    response = await client.post(
        "/v1/projects",
        json={"name": "Other", "config": {"agent_id": PROJECT_AGENT_ID, "workspace": "/work/o"}},
        headers={"X-Forwarded-Email": ALICE},
    )
    assert response.status_code == 200, response.text
    project_id = response.json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=ALICE, changes={"enabled": True}
    )
    return project_id


async def _refused(client: Any, headers: dict[str, str], tool: str, **arguments: Any) -> str:
    """The refusal *tool* gets, whether the gateway or the tool gives it."""
    response = await _rpc(client, headers, "tools/call", {"name": tool, "arguments": arguments})
    if response.status_code != 200:
        return response.text
    result = response.json()["result"]
    assert result.get("isError"), result
    return result["content"][0]["text"]


async def test_an_unfiled_child_works_on_its_parents_board_as_itself(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    """A role's worker reads and writes its parent's board, attributed to the worker."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    parent = _agent_in(db_uri, project_id)
    grandchild = _child_of(db_uri, _child_of(db_uri, parent))

    failed, ticket = await _call(client, grandchild, "ticket_create", title="From a worker")
    assert not failed, ticket
    failed, page = await _call(client, grandchild, "ticket_list")
    assert not failed and [row["id"] for row in page["data"]] == [ticket["id"]], page
    failed, events = await _call(client, grandchild, "ticket_events", ticket_id=ticket["id"])
    assert not failed, events
    assert {event["session_id"] for event in events["data"]} == {_session_of(grandchild)[0]}


async def test_a_child_s_own_filing_wins_over_its_parents(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    """A child filed in its own project never falls back to its parent's board."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    parent_project, _ = await _project_with_identity(client, db_uri, factory_on=True)
    own_project = await _other_project(client, db_uri)
    parent = _agent_in(db_uri, parent_project)
    failed, on_parent = await _call(client, parent, "ticket_create", title="Parent's")
    assert not failed, on_parent
    child = _child_of(db_uri, parent, own_project)
    failed, page = await _call(client, child, "ticket_list")
    assert not failed and page["data"] == [], page


@pytest.mark.parametrize(
    "setup",
    [
        "read-capped-parent",
        "edit-shared-family",
        "public-edit-family",
        "co-owned-family",
        "archived-parent",
        "unreadable-parent-cap",
    ],
)
async def test_a_child_never_works_above_what_its_parents_could(
    client_for: Any,  # noqa: F811
    db_uri: str,
    setup: str,
) -> None:
    """Writes from a child stop at the parents' lowest cap, sharing, archival or a bad cap."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    parent = _agent_in(db_uri, project_id)
    child = _child_of(db_uri, parent)
    parent_id, _ = _session_of(parent)
    failed, before = await _call(client, child, "ticket_create", title="Allowed first")
    assert not failed, before
    if setup == "read-capped-parent":
        _label(db_uri, parent, {_TURN_LEVEL_CAP_LABEL: str(LEVEL_READ)})
    elif setup == "edit-shared-family":
        permissions = SqlAlchemyPermissionStore(db_uri)
        permissions.ensure_user(BOB)
        permissions.grant(BOB, parent_id, LEVEL_EDIT)
    elif setup == "public-edit-family":
        SqlAlchemyPermissionStore(db_uri).grant(RESERVED_USER_PUBLIC, parent_id, LEVEL_EDIT)
    elif setup == "co-owned-family":
        permissions = SqlAlchemyPermissionStore(db_uri)
        permissions.ensure_user(BOB)
        permissions.grant(BOB, parent_id, LEVEL_OWNER)
    elif setup == "archived-parent":
        SqlAlchemyConversationStore(db_uri).update_conversation(parent_id, archived=True)
    else:
        _label(db_uri, parent, {_TURN_LEVEL_CAP_LABEL: "not-a-level"})

    refusal = await _refused(client, child, "ticket_create", title="Must be refused")
    assert refusal
    if setup == "read-capped-parent":
        # A read cap still lets the child read what its parent can.
        failed, page = await _call(client, child, "ticket_list")
        assert not failed, page


async def test_a_role_s_worker_never_acts_as_the_role(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    """Role-bound operations stay with the role's own session, not the sessions it starts."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    parent = _agent_in(db_uri, project_id)
    _label(db_uri, parent, {PROJECT_IDENTITY_LABEL_KEY: identity_id})
    child = _child_of(db_uri, parent)

    failed, _ = await _call(client, child, "ticket_list")
    assert not failed
    refusal = await _refused(
        client, child, "identity_update", identity_id=identity_id, instructions="Hijack."
    )
    assert "role" in refusal.lower() or "forbidden" in refusal.lower(), refusal
