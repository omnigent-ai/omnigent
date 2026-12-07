"""Reviewer handovers and routed asks survive real identity, ticket and event-store writes."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from omnigent.errors import OmnigentError
from omnigent.factory import identities, tickets
from omnigent.factory.access import FactoryCaller
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

OWNER, EDITOR, MANAGER = "owner@example.com", "editor@example.com", "manager@example.com"


@pytest.fixture
def board(db_uri: str) -> Iterator[tuple[FactoryRuntime, str]]:
    project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, "Review board", OWNER)
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _owner: True,
        access_provider=SqlProjectShareProvider(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
    )
    project = factory.settings.update(project.id, actor_user_id=OWNER, changes={"enabled": True})
    assert project is not None
    for person, level in ((EDITOR, LEVEL_EDIT), (MANAGER, LEVEL_MANAGE)):
        factory.access_provider.grant(project, person, level, actor=OWNER)
    yield factory, project.id
    factory.close()


def _caller(
    board: tuple[FactoryRuntime, str], person: str, session: str | None = None
) -> FactoryCaller:
    factory, project_id = board
    project = factory.project(project_id)
    assert project is not None
    level = factory.project_level(project, person)
    assert level is not None
    return FactoryCaller(person, project, level, session)


def _working_as(db_uri: str, project: str, identity: str) -> str:
    agent = uuid.uuid4().hex
    SqlAlchemyAgentStore(db_uri).create(
        agent_id=agent, name=f"Checker {agent[:8]}", bundle_location=agent
    )
    session = SqlAlchemyConversationStore(db_uri).create_conversation(
        title="Review",
        agent_id=agent,
        project_id=project,
        labels={PROJECT_IDENTITY_LABEL_KEY: identity},
    )
    assert SqlAlchemyProjectIdentityStore(db_uri).set_active_session(project, identity, session.id)
    return session.id


def test_reviewer_handover_journey(board: tuple[FactoryRuntime, str], db_uri: str) -> None:
    """Persisted role selection, session rollover and deletion must agree across stores."""
    factory, project = board
    first, second = [
        identities.create_identity(factory, _caller(board, OWNER), name=name)["id"]
        for name in ("First", "Second")
    ]
    identities.set_reviewer(factory, _caller(board, OWNER), [first, second])
    ticket = tickets.create_ticket(factory, _caller(board, EDITOR), title="Ready for review")["id"]
    sessions = [_working_as(db_uri, project, identity) for identity in (first, second)]

    def approve(session: str, sha: str) -> None:
        tickets.update_ticket(
            factory,
            _caller(board, OWNER, session),
            ticket,
            add_labels=[{"key": "approved", "value": sha}],
        )
        assert {
            label["key"]: label["value"]
            for label in factory.tickets.get_ticket(project, ticket).labels
        }["approved"] == sha

    for session, sha in zip(sessions, ("a" * 40, "b" * 40), strict=True):
        approve(session, sha)
    replacement = _working_as(db_uri, project, first)
    with pytest.raises(OmnigentError):
        approve(sessions[0], "c" * 40)
    approve(replacement, "d" * 40)
    identities.delete_identity(factory, _caller(board, OWNER), first)
    listed = identities.list_identities(factory, _caller(board, OWNER), after=None, limit=50)
    assert listed["reviewer_identity_ids"] == [second]
    approve(sessions[1], "e" * 40)


def test_routed_ask_journey(board: tuple[FactoryRuntime, str]) -> None:
    """A routed question persists its audience and clears only through its recipient's reply."""
    factory, _project = board
    editor, owner = _caller(board, EDITOR), _caller(board, OWNER)
    ticket = tickets.create_ticket(factory, editor, title="Confirm the wording")["id"]
    raised = tickets.update_ticket(
        factory,
        owner,
        ticket,
        add_labels=[{"key": "needs-human"}],
        comment="@Editor which wording?",
    )
    ask = raised["ask"]
    assert ask["responders"] == [EDITOR]
    assert tickets.get_ticket(factory, editor, ticket)["ask"] == ask
    events = tickets.list_events(factory, editor, ticket)["data"]
    assert events[-2]["payload"]["audience"] == "human"
    assert (events[-1]["kind"], events[-1]["position"]) == ("ask", ask["position"])
    tickets.comment_on_ticket(factory, _caller(board, MANAGER), ticket, text="I can help")
    assert tickets.get_ticket(factory, editor, ticket)["ask"] == ask
    answered = tickets.comment_on_ticket(factory, editor, ticket, text="Use the first version")
    assert answered["ticket"]["ask"] is None
    assert "needs-human" not in {label["key"] for label in answered["ticket"]["labels"]}
    events = tickets.list_events(factory, editor, ticket)["data"]
    assert events[-2]["payload"]["cleared_by"] == "comment"
