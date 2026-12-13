"""Deleting a project keeps its sessions, unfiled and still listed."""

from __future__ import annotations

import uuid

import pytest

from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

OWNER = "owner@example.com"


def _uid(seed: str) -> str:
    return uuid.uuid5(uuid.NAMESPACE_DNS, seed).hex


@pytest.fixture()
def projects(db_uri: str) -> SqlAlchemyProjectStore:
    return SqlAlchemyProjectStore(db_uri)


def _unfiled_ids(conversations: SqlAlchemyConversationStore) -> set[str]:
    return {c.id for c in conversations.list_conversations(project="", owned_by=None).data}


def test_delete_project_unfiles_its_sessions(
    projects: SqlAlchemyProjectStore, conversation_store: SqlAlchemyConversationStore
) -> None:
    project = projects.create(_uid("gone"), "Gone", OWNER)
    other = projects.create(_uid("kept"), "Kept", OWNER)
    member = conversation_store.create_conversation()
    neighbour = conversation_store.create_conversation()
    conversation_store.set_conversation_project(member.id, project.id)
    conversation_store.set_conversation_project(neighbour.id, other.id)

    assert projects.delete(project.id, user_id=OWNER) is True

    assert conversation_store.get_conversation(member.id).project_id is None
    assert conversation_store.get_conversation(neighbour.id).project_id == other.id
    assert member.id in _unfiled_ids(conversation_store)
    assert neighbour.id not in _unfiled_ids(conversation_store)


def test_delete_of_foreign_project_leaves_sessions_filed(
    projects: SqlAlchemyProjectStore, conversation_store: SqlAlchemyConversationStore
) -> None:
    project = projects.create(_uid("mine"), "Mine", OWNER)
    member = conversation_store.create_conversation()
    conversation_store.set_conversation_project(member.id, project.id)

    assert projects.delete(project.id, user_id="someone-else") is False

    assert conversation_store.get_conversation(member.id).project_id == project.id


def test_session_with_a_deleted_project_is_listed_as_unfiled(
    projects: SqlAlchemyProjectStore, conversation_store: SqlAlchemyConversationStore
) -> None:
    """A project id left behind by an older delete no longer hides the session."""
    live = projects.create(_uid("live"), "Live", OWNER)
    orphan = conversation_store.create_conversation()
    filed = conversation_store.create_conversation()
    conversation_store.set_conversation_project(orphan.id, _uid("deleted-earlier"))
    conversation_store.set_conversation_project(filed.id, live.id)

    unfiled = _unfiled_ids(conversation_store)

    assert orphan.id in unfiled
    assert filed.id not in unfiled
