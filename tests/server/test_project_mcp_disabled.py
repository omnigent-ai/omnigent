"""Session launches resolve project MCP disables from the session's project and its owner."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator

import pytest

from omnigent.mcp_disabled_servers import ServerKey
from omnigent.runner.session_init_protocol import (
    build_runner_session_init_payload,
    parse_runner_session_init_envelope,
)
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.project_mcp_disabled import (
    ProjectMcpDisabledResolver,
    project_mcp_disabled_for,
    register_project_mcp_disabled_resolver,
    with_mcp_project_disabled,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements

OWNER = "owner@example.test"
AGENT_ID = "087b7cb7ac30abf4debfaa578d052ec6"
BROWSER = ServerKey("claude", "browser")
TICKETS = ServerKey("codex", "tickets")


class _Gate:
    def __init__(self) -> None:
        self.on = True

    def __call__(self) -> bool:
        return self.on


@pytest.fixture
def stores(db_uri: str) -> tuple[SqlAlchemyProjectStore, SqlAlchemyConversationStore]:
    return SqlAlchemyProjectStore(db_uri), SqlAlchemyConversationStore(db_uri)


@pytest.fixture
def gate(
    stores: tuple[SqlAlchemyProjectStore, SqlAlchemyConversationStore],
) -> Iterator[_Gate]:
    projects, conversations = stores
    gate = _Gate()
    unregister = register_project_mcp_disabled_resolver(
        ProjectMcpDisabledResolver(
            project_store=projects,
            conversation_store=conversations,
            gate=gate,
            feature_flags=FeatureFlags(frozenset({Feature.MCP_DISABLED_SERVERS_CLAUDE})),
        )
    )
    yield gate
    unregister()


def _project(projects: SqlAlchemyProjectStore, *keys: ServerKey) -> str:
    project_id = uuid.uuid4().hex
    projects.create(project_id, f"project-{project_id[:6]}", OWNER)
    for key in keys:
        projects.set_mcp_disabled(project_id, user_id=OWNER, key=key, disabled=True)
    return project_id


async def test_each_session_gets_only_its_own_projects_active_disables(
    stores: tuple[SqlAlchemyProjectStore, SqlAlchemyConversationStore], gate: _Gate
) -> None:
    projects, conversations = stores
    first = _project(projects, BROWSER, TICKETS)
    second = _project(projects, ServerKey("claude", "files", "figma"))
    parent = conversations.create_conversation(agent_id=AGENT_ID, project_id=first)
    # A child co-located on its parent's runner but filed in another project.
    child = conversations.create_conversation(
        agent_id=AGENT_ID, parent_conversation_id=parent.id, project_id=second
    )
    unfiled = conversations.create_conversation(agent_id=AGENT_ID)

    # Codex is not active, so its disable stays with the server.
    assert await project_mcp_disabled_for(parent) == [{"harness": "claude", "server": "browser"}]
    assert await project_mcp_disabled_for(child) == [
        {"harness": "claude", "server": "files", "plugin": "figma"}
    ]
    assert await project_mcp_disabled_for(unfiled) == []


async def test_unfiled_child_uses_its_root_sessions_project(
    stores: tuple[SqlAlchemyProjectStore, SqlAlchemyConversationStore], gate: _Gate
) -> None:
    projects, conversations = stores
    project_id = _project(projects, BROWSER)
    root = conversations.create_conversation(agent_id=AGENT_ID, project_id=project_id)
    child = conversations.create_conversation(agent_id=AGENT_ID, parent_conversation_id=root.id)
    grandchild = conversations.create_conversation(
        agent_id=AGENT_ID, parent_conversation_id=child.id
    )
    assert child.project_id is None

    assert await project_mcp_disabled_for(grandchild) == [
        {"harness": "claude", "server": "browser"}
    ]


async def test_edits_moves_and_deletion_apply_to_the_next_resolution(
    stores: tuple[SqlAlchemyProjectStore, SqlAlchemyConversationStore], gate: _Gate
) -> None:
    projects, conversations = stores
    first = _project(projects, BROWSER)
    second = _project(projects)
    session = conversations.create_conversation(agent_id=AGENT_ID, project_id=first)
    assert await project_mcp_disabled_for(session) == [{"harness": "claude", "server": "browser"}]

    projects.set_mcp_disabled(
        first, user_id=OWNER, key=ServerKey("claude", "github"), disabled=True
    )
    assert len(await project_mcp_disabled_for(session) or []) == 2

    conversations.set_conversation_project(session.id, second)
    moved = conversations.get_conversation(session.id)
    assert moved is not None
    assert await project_mcp_disabled_for(moved) == []

    projects.delete(first, user_id=OWNER)
    stale = conversations.create_conversation(agent_id=AGENT_ID, project_id=second)
    projects.delete(second, user_id=OWNER)
    assert await project_mcp_disabled_for(stale) == []


async def test_nothing_is_read_while_no_family_is_active(
    stores: tuple[SqlAlchemyProjectStore, SqlAlchemyConversationStore], gate: _Gate
) -> None:
    projects, conversations = stores
    session = conversations.create_conversation(
        agent_id=AGENT_ID, project_id=_project(projects, BROWSER)
    )
    payload = build_runner_session_init_payload(session, server_version="test")

    gate.on = False
    with recorded_statements(engines=[projects._engine]) as statements:
        assert await project_mcp_disabled_for(session) is None
        assert await with_mcp_project_disabled(payload, session) is payload
    assert statements == []

    gate.on = True
    with recorded_statements(engines=[projects._engine]) as statements:
        await project_mcp_disabled_for(session)
    assert len([sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]) == 2


async def test_failed_read_leaves_the_field_out(
    stores: tuple[SqlAlchemyProjectStore, SqlAlchemyConversationStore],
    gate: _Gate,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    projects, conversations = stores
    session = conversations.create_conversation(
        agent_id=AGENT_ID, project_id=_project(projects, BROWSER)
    )

    def unavailable(*_args: object, **_kwargs: object) -> None:
        raise ConnectionError("database unavailable")

    monkeypatch.setattr(projects, "resolve_mcp_disabled", unavailable)
    payload = build_runner_session_init_payload(session, server_version="test")
    with caplog.at_level(logging.WARNING):
        assert await with_mcp_project_disabled(payload, session) is payload
    assert "mcp_project_disabled_resolve_failed" in caplog.text


async def test_init_snapshot_carries_the_field_only_once_resolved(
    stores: tuple[SqlAlchemyProjectStore, SqlAlchemyConversationStore], gate: _Gate
) -> None:
    projects, conversations = stores
    session = conversations.create_conversation(
        agent_id=AGENT_ID, project_id=_project(projects, BROWSER)
    )
    payload = build_runner_session_init_payload(session, server_version="test")
    assert "mcp_project_disabled" not in payload["session_init"]["snapshot"]  # type: ignore[index]

    enriched = await with_mcp_project_disabled(payload, session)
    envelope = parse_runner_session_init_envelope(enriched)
    assert envelope is not None
    assert envelope.snapshot.mcp_project_disabled == [{"harness": "claude", "server": "browser"}]
    # A runner re-serializing the snapshot keeps the resolved value.
    assert envelope.snapshot.model_dump(mode="json")["mcp_project_disabled"] == [
        {"harness": "claude", "server": "browser"}
    ]


async def test_no_resolver_reads_nothing(
    stores: tuple[SqlAlchemyProjectStore, SqlAlchemyConversationStore],
) -> None:
    projects, conversations = stores
    session = conversations.create_conversation(
        agent_id=AGENT_ID, project_id=_project(projects, BROWSER)
    )
    assert await project_mcp_disabled_for(session) is None
