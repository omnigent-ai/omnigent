"""Factory-scoped memory owners, resolved from a session's project role binding.

These use a real Factory runtime and stores. The only thing the resolver does not
touch is the memory store itself, which it must not reach on a refusal.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from omnigent.db.db_models import current_workspace_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import identities as factory_identities
from omnigent.factory.access import FactoryCaller
from omnigent.factory.identity_store import (
    LEAD_IDENTITY_UUID,
    SqlAlchemyProjectIdentityStore,
    identity_key,
)
from omnigent.factory.role_agents import role_agent_id
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.server.memory_scope import factory_memory_actor, parse_memory_scope
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.memory_store import MemoryActor
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.session import bundle_files

OWNER = "owner@example.com"
_DEFAULT_AGENT_SPEC = (
    b"spec_version: 1\nname: default-agent\nexecutor:\n  config:\n    harness: claude-native\n"
)


@pytest.fixture
def factory(db_uri: str, tmp_path: Path) -> Iterator[FactoryRuntime]:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    runtime = FactoryRuntime(
        db_uri,
        enabled_for=lambda _owner: True,
        access_provider=SqlProjectShareProvider(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
        agent_store=SqlAlchemyAgentStore(db_uri),
        agent_cache=AgentCache(artifacts, tmp_path / "cache"),
        artifact_store=artifacts,
        conversation_store=SqlAlchemyConversationStore(db_uri),
    )
    yield runtime
    runtime.close()


def _project(db_uri: str, factory: FactoryRuntime, config: dict | None = None) -> str:
    """An enabled Factory project, with its Lead."""
    name = f"Board {uuid.uuid4().hex[:6]}"
    project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, name, OWNER, config)
    factory.settings.update(project.id, actor_user_id=OWNER, changes={"enabled": True})
    return project.id


def _agent(db_uri: str) -> str:
    """A server agent, which every identity may run."""
    agent_id = uuid.uuid4().hex
    SqlAlchemyAgentStore(db_uri).create(
        agent_id=agent_id, name=f"Agent {agent_id[:8]}", bundle_location=agent_id
    )
    return agent_id


def _session(db_uri: str, project_id: str | None, identity_id: str | None) -> str:
    """A session in *project_id*, bound to *identity_id* when given."""
    labels = {PROJECT_IDENTITY_LABEL_KEY: identity_id} if identity_id else None
    return (
        SqlAlchemyConversationStore(db_uri)
        .create_conversation(
            title="Role session", agent_id=_agent(db_uri), project_id=project_id, labels=labels
        )
        .id
    )


def _role(
    db_uri: str,
    project_id: str,
    name: str,
    *,
    agent_id: str | None = None,
    active: bool = True,
) -> tuple[str, str]:
    """A role with its active session; returns the identity and session ids."""
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    identity = identities.create_identity(
        project_id, actor_user_id=OWNER, name=name, agent_id=agent_id
    )
    session_id = _session(db_uri, project_id, identity.id)
    if active:
        assert identities.set_active_session(project_id, identity.id, session_id)
    return identity.id, session_id


def _lead_session(db_uri: str, project_id: str) -> str:
    session_id = _session(db_uri, project_id, LEAD_IDENTITY_UUID)
    assert SqlAlchemyProjectIdentityStore(db_uri).set_active_session(
        project_id, LEAD_IDENTITY_UUID, session_id
    )
    return session_id


def _conversation(db_uri: str, session_id: str):
    conversation = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conversation is not None
    return conversation


def _resolve(factory: FactoryRuntime, db_uri: str, session_id: str, scope: str, *, writing: bool):
    return factory_memory_actor(factory, _conversation(db_uri, session_id), scope, writing=writing)


def _refused(factory, db_uri, session_id, scope, *, writing, code=ErrorCode.FORBIDDEN):
    with pytest.raises(OmnigentError) as caught:
        _resolve(factory, db_uri, session_id, scope, writing=writing)
    assert caught.value.code == code
    return caught.value.message


def test_parse_memory_scope_accepts_only_the_two_scopes_and_none() -> None:
    assert parse_memory_scope("agent") == "agent"
    assert parse_memory_scope("project") == "project"
    for bad in ("", "user", "Project", "team"):
        with pytest.raises(OmnigentError) as caught:
            parse_memory_scope(bad)
        assert caught.value.code == ErrorCode.INVALID_INPUT


def test_lead_reads_and_writes_project_memory(db_uri: str, factory: FactoryRuntime) -> None:
    project_id = _project(db_uri, factory)
    lead = _lead_session(db_uri, project_id)

    expected = MemoryActor("project", project_id)
    assert _resolve(factory, db_uri, lead, "project", writing=True) == expected
    assert _resolve(factory, db_uri, lead, "project", writing=False) == expected


def test_a_role_reads_project_memory_but_only_the_lead_writes_it(
    db_uri: str, factory: FactoryRuntime
) -> None:
    project_id = _project(db_uri, factory)
    _lead_session(db_uri, project_id)
    _, reviewer = _role(db_uri, project_id, "Reviewer")

    expected = MemoryActor("project", project_id)
    assert _resolve(factory, db_uri, reviewer, "project", writing=False) == expected
    message = _refused(factory, db_uri, reviewer, "project", writing=True)
    assert "Lead" in message


def test_a_role_with_its_own_agent_gets_that_agents_memory(
    db_uri: str, factory: FactoryRuntime
) -> None:
    project_id = _project(db_uri, factory)
    agent_id = _agent(db_uri)
    _, session_id = _role(db_uri, project_id, "Coder", agent_id=agent_id)

    expected = MemoryActor("agent", agent_id)
    assert _resolve(factory, db_uri, session_id, "agent", writing=True) == expected
    assert _resolve(factory, db_uri, session_id, "agent", writing=False) == expected


def test_distinct_agents_have_distinct_memory(db_uri: str, factory: FactoryRuntime) -> None:
    project_id = _project(db_uri, factory)
    _, first = _role(db_uri, project_id, "Coder", agent_id=_agent(db_uri))
    _, second = _role(db_uri, project_id, "Tester", agent_id=_agent(db_uri))

    assert _resolve(factory, db_uri, first, "agent", writing=True) != _resolve(
        factory, db_uri, second, "agent", writing=True
    )


def test_one_agent_used_by_roles_in_two_projects_shares_its_memory(
    db_uri: str, factory: FactoryRuntime
) -> None:
    agent_id = _agent(db_uri)
    first_project, second_project = _project(db_uri, factory), _project(db_uri, factory)
    _, first = _role(db_uri, first_project, "Coder", agent_id=agent_id)
    _, second = _role(db_uri, second_project, "Coder", agent_id=agent_id)

    assert (
        _resolve(factory, db_uri, first, "agent", writing=True)
        == _resolve(factory, db_uri, second, "agent", writing=True)
        == MemoryActor("agent", agent_id)
    )


def test_a_role_without_its_own_agent_gets_no_agent_memory(
    db_uri: str, factory: FactoryRuntime
) -> None:
    project_id = _project(db_uri, factory, {"agent_id": _agent(db_uri)})
    _, session_id = _role(db_uri, project_id, "Planner")

    message = _refused(factory, db_uri, session_id, "agent", writing=False)
    assert "no agent of its own" in message


def test_a_regular_session_gets_no_factory_scope(db_uri: str, factory: FactoryRuntime) -> None:
    session_id = _session(db_uri, None, None)
    _refused(factory, db_uri, session_id, "project", writing=False)
    _refused(factory, db_uri, session_id, "agent", writing=True)


def test_an_unbound_child_session_gets_no_factory_scope(
    db_uri: str, factory: FactoryRuntime
) -> None:
    project_id = _project(db_uri, factory)
    child = _session(db_uri, project_id, None)
    _refused(factory, db_uri, child, "project", writing=False)
    _refused(factory, db_uri, child, "project", writing=True)


def test_a_session_the_role_has_moved_on_from_reads_but_cannot_write(
    db_uri: str, factory: FactoryRuntime
) -> None:
    project_id = _project(db_uri, factory)
    agent_id = _agent(db_uri)
    identity_id, stale = _role(db_uri, project_id, "Coder", agent_id=agent_id)
    fresh = _session(db_uri, project_id, identity_id)
    assert SqlAlchemyProjectIdentityStore(db_uri).set_active_session(
        project_id, identity_id, fresh
    )

    assert _resolve(factory, db_uri, stale, "agent", writing=False) == MemoryActor(
        "agent", agent_id
    )
    _refused(factory, db_uri, stale, "agent", writing=True)
    assert _resolve(factory, db_uri, fresh, "agent", writing=True) == MemoryActor(
        "agent", agent_id
    )


def test_a_role_without_an_active_session_cannot_write(
    db_uri: str, factory: FactoryRuntime
) -> None:
    project_id = _project(db_uri, factory)
    _, idle = _role(db_uri, project_id, "Idle", agent_id=_agent(db_uri), active=False)
    _refused(factory, db_uri, idle, "agent", writing=True)


def test_roles_created_without_chosen_agent_resolve_distinct_copied_agent_owners(
    db_uri: str, factory: FactoryRuntime
) -> None:
    assert factory.artifact_store is not None
    default_agent_id = uuid.uuid4().hex
    factory.artifact_store.put(
        f"{default_agent_id}/bundle", bundle_files({"config.yaml": _DEFAULT_AGENT_SPEC})
    )
    SqlAlchemyAgentStore(db_uri).create(
        agent_id=default_agent_id,
        name="default-agent",
        bundle_location=f"{default_agent_id}/bundle",
    )
    project_id = _project(db_uri, factory, {"agent_id": default_agent_id})
    project = factory.project(project_id)
    assert project is not None
    caller = FactoryCaller(project=project, user_id=OWNER, level=LEVEL_MANAGE)

    coder = factory_identities.create_identity(factory, caller, name="Coder")
    tester = factory_identities.create_identity(factory, caller, name="Tester")
    coder_id = identity_key(coder["id"])
    tester_id = identity_key(tester["id"])
    assert coder_id is not None and tester_id is not None

    expected_coder_agent = role_agent_id(
        current_workspace_id(), project_id, coder_id, default_agent_id
    )
    expected_tester_agent = role_agent_id(
        current_workspace_id(), project_id, tester_id, default_agent_id
    )
    assert expected_coder_agent != default_agent_id
    assert expected_coder_agent != expected_tester_agent

    identities = SqlAlchemyProjectIdentityStore(db_uri)
    coder_session = _session(db_uri, project_id, coder_id)
    tester_session = _session(db_uri, project_id, tester_id)
    assert identities.set_active_session(project_id, coder_id, coder_session)
    assert identities.set_active_session(project_id, tester_id, tester_session)

    coder_actor = _resolve(factory, db_uri, coder_session, "agent", writing=True)
    tester_actor = _resolve(factory, db_uri, tester_session, "agent", writing=True)
    assert coder_actor == MemoryActor("agent", expected_coder_agent)
    assert tester_actor == MemoryActor("agent", expected_tester_agent)
    assert coder_actor != tester_actor
