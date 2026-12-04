"""Identity session states: one batched read, with the same answers as one check per role."""

from __future__ import annotations

import uuid

from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.project_identities import (
    identity_session_state,
    identity_session_states,
    session_state_of,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

OWNER = "owner@example.com"
OTHER = "other@example.com"


async def test_each_roles_session_state_matches_its_own_check(db_uri: str) -> None:
    """Live, busy, archived, foreign, unshared, missing and absent sessions, batched or not."""
    projects = SqlAlchemyProjectStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    project = projects.create(uuid.uuid4().hex, "Team", OWNER)
    elsewhere = projects.create(uuid.uuid4().hex, "Elsewhere", OWNER)

    def session(owner: str, *, in_project: str = project.id) -> str:
        created = conversations.create_conversation(title="role", project_id=in_project)
        permissions.grant(owner, created.id, LEVEL_OWNER)
        return created.id

    idle, busy, archived = session(OWNER), session(OWNER), session(OWNER)
    conversations.set_session_live_status(busy, "running")
    conversations.update_conversation(archived, archived=True)
    foreign = session(OWNER, in_project=elsewhere.id)
    unshared = session(OTHER)
    missing = uuid.uuid4().hex
    expected = {
        idle: "idle",
        busy: "busy",
        archived: "archived",
        foreign: "unavailable",
        unshared: "unavailable",
        missing: "missing",
    }

    ids = [*expected, None]
    states = await identity_session_states(project, ids, conversations, permissions)
    assert {
        session_id: session_state_of(states, session_id) for session_id in expected
    } == expected
    assert session_state_of(states, None) == "absent"
    for session_id in ids:
        single = await identity_session_state(project, session_id, conversations, permissions)
        assert single == (expected[session_id] if session_id else "absent")

    # An admin owner reads every session in the project; nothing else changes.
    permissions.set_admin(OWNER, True)
    as_admin = await identity_session_states(project, ids, conversations, permissions)
    assert as_admin == {**expected, unshared: "idle"}
    # Without a permission store every session is readable; without sessions none is.
    assert (await identity_session_states(project, ids, conversations, None))[unshared] == "idle"
    assert await identity_session_states(project, ids, None, permissions) == dict.fromkeys(
        expected, "unavailable"
    )
