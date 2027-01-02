"""Guard the board an unfiled execution child reaches through its parents, and its limits."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlConversationMetadata
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.access import _INHERITED_LABELS, LineageRows
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.mcp_selection import FACTORY_MCP_SELECTION, MCP_SELECTION_HEADER
from omnigent.memory_availability import MEMORY_HEADER, MEMORY_PREFERENCE_HEADER
from omnigent.server.auth import (
    LEVEL_COMMENT,
    LEVEL_EDIT,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
)
from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL
from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.user_settings_store import open_user_settings_store
from tests._helpers.statements import recorded_statements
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


def _side_chat_of(db_uri: str, parent: dict[str, str]) -> dict[str, str]:
    """A native side chat of *parent*: a child that also names it as its side-chat source."""
    parent_id, _ = _session_of(parent)
    side = _agent_in(db_uri, None, parent_session_id=parent_id, sub_agent_name="side")
    with Session(get_or_create_engine(db_uri)) as session:
        session.execute(
            sa.update(SqlConversationMetadata)
            .where(SqlConversationMetadata.id == _session_of(side)[0])
            .values(side_chat_parent_id=parent_id)
        )
        session.commit()
    return side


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
        assert response.status_code in (403, 404), response.text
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
        "unreadable-parent-cap",
    ],
)
async def test_a_child_never_works_above_what_its_parents_could(
    client_for: Any,  # noqa: F811
    db_uri: str,
    setup: str,
) -> None:
    """Writes from a child stop at the parents' lowest cap, their sharing or a bad cap."""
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


async def test_an_unfiled_child_is_offered_its_parents_board_tools(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    """A child is offered and may use its parent's board tools until the parent is archived."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    parent = _agent_in(db_uri, project_id)
    child = _child_of(db_uri, parent)
    child_id, _ = _session_of(child)

    async def selection() -> dict[str, str]:
        response = await client.get(
            f"/v1/sessions/{child_id}/agent/contents",
            headers={MCP_SELECTION_HEADER: "1", "X-Forwarded-Email": ALICE},
        )
        assert response.status_code == 200, response.text
        return json.loads(response.headers[MCP_SELECTION_HEADER])

    assert (await selection()).get(FACTORY_MCP_SELECTION) == "1"
    failed, before = await _call(client, child, "ticket_create", title="Allowed first")
    assert not failed, before
    SqlAlchemyConversationStore(db_uri).update_conversation(_session_of(parent)[0], archived=True)
    assert FACTORY_MCP_SELECTION not in await selection()
    assert await _refused(client, child, "ticket_create", title="Must be refused")


async def test_comment_sharing_leaves_a_child_its_parents_board(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    """Comment ranks below Edit, so sharing a family for comments isn't edit-sharing."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    parent = _agent_in(db_uri, project_id)
    child = _child_of(db_uri, parent)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(BOB)
    permissions.grant(BOB, _session_of(parent)[0], LEVEL_COMMENT)
    failed, ticket = await _call(client, child, "ticket_create", title="Still allowed")
    assert not failed, ticket


async def test_a_forwarded_cap_on_a_middle_parent_reaches_the_grandchild(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    """An outstanding read-capped input on any ancestor keeps a deeper worker to reads."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    middle = _child_of(db_uri, _agent_in(db_uri, project_id))
    grandchild = _child_of(db_uri, middle)
    failed, before = await _call(client, grandchild, "ticket_create", title="Allowed first")
    assert not failed, before
    _label(db_uri, middle, {FORWARDED_INPUT_CAP_LABEL: json.dumps({"a" * 32: LEVEL_READ})})
    assert await _refused(client, grandchild, "ticket_create", title="Must be refused")
    failed, page = await _call(client, grandchild, "ticket_list")
    assert not failed, page


@pytest.mark.parametrize("gate", ["global-gate-off", "owner-gate-off", "owner-gate-on"])
async def test_one_child_call_reads_the_family_s_grants_once_behind_the_live_gate(
    client_for: Any,  # noqa: F811
    db_uri: str,
    gate: str,
) -> None:
    """A child's tool call takes one grant snapshot, and none while Factory is off for it."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    child = _child_of(db_uri, _agent_in(db_uri, project_id))
    owner_on = gate == "owner-gate-on"
    if gate == "owner-gate-off":
        client._transport.app.state.factory._enabled_for = lambda _user: False
    elif gate == "global-gate-off":
        client._transport.app.state.factory._may_be_enabled = lambda: False
    with recorded_statements(db_uri) as statements:
        response = await _rpc(
            client, child, "tools/call", {"name": "ticket_list", "arguments": {}}
        )
    if owner_on:
        assert response.status_code == 200 and not response.json()["result"].get("isError")
    else:
        assert response.status_code == 403, response.text
    flat = [" ".join(statement.split()) for statement in statements]
    # Only the grant snapshot selects the viewer columns.
    snapshots = [statement for statement in flat if "viewer_matches" in statement]
    assert len(snapshots) == (1 if owner_on else 0), snapshots
    # With or without grants, a bounded owner read selects the family's permission levels,
    # so the gateway and the walk share a single ownership read.
    assert len(_owner_reads(flat)) == (1 if owner_on else 0), _owner_reads(flat)
    # The parent is the row the gateway's access check already read, so the walk's own
    # label projection is never queried.
    assert _walk_reads(flat) == [], flat


def _walk_reads(statements: list[str]) -> list[str]:
    """Label reads with exactly the walk's projection, whatever clauses follow it."""
    projection = re.compile(
        r'conversation_labels\."key" IN \(' + ", ".join([r"\?"] * len(_INHERITED_LABELS)) + r"\)"
    )
    return [statement for statement in statements if projection.search(statement)]


def _owner_reads(statements: list[str]) -> list[str]:
    """Bounded owner reads, with or without grants: both select the family's levels."""
    return [
        statement for statement in statements if "session_permissions.level AS level" in statement
    ]


@pytest.mark.parametrize(
    ("owner_on", "memory_on"),
    [(True, False), (False, False), (True, True)],
    ids=["owner-gate-on", "owner-gate-off", "owner-gate-on-with-memory"],
)
async def test_discovery_reuses_the_access_check_s_rows_and_reads_the_owner_once(
    client_for: Any,  # noqa: F811
    db_uri: str,
    owner_on: bool,
    memory_on: bool,
) -> None:
    """Offering a child its parent's board reads the family owner once and no parent twice."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    child = _child_of(db_uri, _child_of(db_uri, _agent_in(db_uri, project_id)))
    state = client._transport.app.state
    if not owner_on:
        state.factory._enabled_for = lambda _user: False
    if memory_on:
        # Memory discovery needs the same bounded owner, so it must reuse the board's read.
        state.memory_available = lambda: True
        state.user_settings_store = open_user_settings_store(SqlAlchemyConversationStore(db_uri))
    with recorded_statements(db_uri) as statements:
        response = await client.get(
            f"/v1/sessions/{_session_of(child)[0]}/agent/contents",
            headers={MCP_SELECTION_HEADER: "1", "X-Forwarded-Email": ALICE},
        )
    assert response.status_code == 200, response.text
    offered = json.loads(response.headers[MCP_SELECTION_HEADER]).get(FACTORY_MCP_SELECTION)
    assert offered == ("1" if owner_on else None)
    if memory_on:
        assert response.headers.get(MEMORY_HEADER) == "1", response.headers
        assert response.headers.get(MEMORY_PREFERENCE_HEADER) == "1", response.headers
    flat = [" ".join(statement.split()) for statement in statements]
    assert len(_owner_reads(flat)) == (1 if owner_on else 0), _owner_reads(flat)
    assert _walk_reads(flat) == [], flat


@pytest.mark.parametrize("setup", ["capped-root", "archived-root"])
async def test_a_filed_parent_never_hides_its_root_s_limits(
    client_for: Any,  # noqa: F811
    db_uri: str,
    setup: str,
) -> None:
    """Under a parent filed with its root, the root's cap and liveness still bind the child."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    root = _agent_in(db_uri, project_id)
    middle = _agent_in(
        db_uri, project_id, parent_session_id=_session_of(root)[0], sub_agent_name="mid"
    )
    child = _child_of(db_uri, middle)
    failed, before = await _call(client, child, "ticket_create", title="Allowed first")
    assert not failed, before
    if setup == "capped-root":
        _label(db_uri, root, {FORWARDED_INPUT_CAP_LABEL: json.dumps({"a" * 32: LEVEL_READ})})
    else:
        SqlAlchemyConversationStore(db_uri).update_conversation(
            _session_of(root)[0], archived=True
        )
    await _refused(client, child, "ticket_create", title="Above the root's limits")


@pytest.mark.parametrize("root_filing", ["other-project", "unfiled"])
async def test_a_child_never_inherits_a_board_its_root_isn_t_filed_in(
    client_for: Any,  # noqa: F811
    db_uri: str,
    root_filing: str,
) -> None:
    """Under a parent filed apart from its root, a child gets no board.

    Messages between sessions carry the sender's cap only when their roots share a
    project, so a board reached through a differently filed parent could take an
    uncapped relay.
    """
    client = client_for("factory")
    _with_tools(client, db_uri)
    root_project, _ = await _project_with_identity(client, db_uri, factory_on=True)
    middle_project = await _other_project(client, db_uri)
    root = _agent_in(db_uri, root_project if root_filing == "other-project" else None)
    middle = _agent_in(
        db_uri, middle_project, parent_session_id=_session_of(root)[0], sub_agent_name="mid"
    )
    failed, ticket = await _call(client, middle, "ticket_create", title="Middle's own")
    assert not failed, ticket
    child = _child_of(db_uri, middle)
    await _refused(client, child, "ticket_list")
    await _refused(client, child, "ticket_create", title="Through a mixed family")


@pytest.mark.parametrize("shape", ["side-chat", "under-a-side-chat"])
async def test_a_side_chat_never_reaches_its_source_s_board(
    client_for: Any,  # noqa: F811
    db_uri: str,
    shape: str,
) -> None:
    """A side chat, and anything started under one, isn't an execution child."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    side = _side_chat_of(db_uri, _agent_in(db_uri, project_id))
    caller = side if shape == "side-chat" else _child_of(db_uri, side)
    await _refused(client, caller, "ticket_list")
    await _refused(client, caller, "ticket_create", title="From a side chat")
    response = await client.get(
        f"/v1/sessions/{_session_of(caller)[0]}/agent/contents",
        headers={MCP_SELECTION_HEADER: "1", "X-Forwarded-Email": ALICE},
    )
    assert response.status_code == 200, response.text
    assert FACTORY_MCP_SELECTION not in json.loads(response.headers[MCP_SELECTION_HEADER])


def test_an_access_check_keeps_only_the_rows_a_board_walk_can_use() -> None:
    """A deep family's rows past the walk's limit aren't held, and none are with a zero limit."""
    rows = LineageRows(3)
    for index in range(50):
        rows[f"conv_{index}"] = None
    assert list(rows) == ["conv_0", "conv_1", "conv_2"]
    rows["conv_1"] = None
    assert len(rows) == 3
    off = LineageRows(0)
    off["conv_0"] = None
    assert not off
