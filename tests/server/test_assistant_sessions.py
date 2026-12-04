"""Which session is Otto: the label, the profile row and the session owner must all agree."""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlAssistantProfile
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.assistant_sessions import (
    NoAssistantSessions,
    ProfileAssistantSessions,
    set_assistant_label,
)
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL
from omnigent.stores.assistant_profile_store import AssistantProfileStore
from omnigent.stores.conversation_store import ASSISTANT_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

_ALICE = "alice@example.com"
_BOB = "bob@example.com"


@pytest.fixture
def stores(
    db_uri: str,
) -> tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore, AssistantProfileStore]:
    return (
        SqlAlchemyConversationStore(db_uri),
        SqlAlchemyPermissionStore(db_uri),
        AssistantProfileStore(db_uri),
    )


def _session(
    conversations: SqlAlchemyConversationStore,
    permissions: SqlAlchemyPermissionStore | None,
    *,
    owner: str | None,
    label: str | None = None,
) -> str:
    """A top-level session with *owner* as its owner, and *label* written as the server would."""
    session_id = conversations.create_conversation(title="Otto").id
    if owner is not None and permissions is not None:
        permissions.ensure_user(owner)
        permissions.grant(owner, session_id, LEVEL_OWNER)
    if label is not None:
        set_assistant_label(conversations, session_id, label)
    return session_id


def _bind(profiles: AssistantProfileStore, owner: str, session_id: str) -> None:
    profiles.claim(owner)
    profiles.bind(owner, session_id)


def _point_profile_at(db_uri: str, owner: str, session_id: str) -> None:
    """Move the owner's binding, as a later rollover will."""
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        row = session.get(SqlAssistantProfile, (0, owner))
        assert row is not None
        row.session_id = session_id
        session.commit()


def test_the_current_session_answers_for_its_owner(stores, db_uri: str) -> None:
    conversations, permissions, profiles = stores
    current = _session(conversations, permissions, owner=_ALICE, label=_ALICE)
    _bind(profiles, _ALICE, current)
    sessions = ProfileAssistantSessions(conversations, permissions, profiles)

    assert sessions.session_for(_ALICE) == current
    assert sessions.owner_of(current) == _ALICE
    assert sessions.owner_of(current, include_former=True) == _ALICE


def test_a_former_session_answers_only_with_include_former(stores, db_uri: str) -> None:
    conversations, permissions, profiles = stores
    former = _session(conversations, permissions, owner=_ALICE, label=_ALICE)
    _bind(profiles, _ALICE, former)
    current = _session(conversations, permissions, owner=_ALICE, label=_ALICE)
    _point_profile_at(db_uri, _ALICE, current)
    sessions = ProfileAssistantSessions(conversations, permissions, profiles)

    assert sessions.session_for(_ALICE) == current
    assert sessions.owner_of(former) is None
    assert sessions.owner_of(former, include_former=True) == _ALICE
    assert sessions.owner_of(current) == _ALICE


def test_a_label_without_a_profile_row_is_not_otto(stores) -> None:
    conversations, permissions, profiles = stores
    forged = _session(conversations, permissions, owner=_ALICE, label=_ALICE)
    sessions = ProfileAssistantSessions(conversations, permissions, profiles)

    assert sessions.owner_of(forged) is None
    assert sessions.owner_of(forged, include_former=True) is None


def test_a_label_naming_someone_else_is_not_trusted(stores) -> None:
    conversations, permissions, profiles = stores
    current = _session(conversations, permissions, owner=_BOB, label=_BOB)
    _bind(profiles, _BOB, current)
    # Alice's own session, labelled as Bob's: the session's owner is Alice.
    impostor = _session(conversations, permissions, owner=_ALICE, label=_BOB)
    sessions = ProfileAssistantSessions(conversations, permissions, profiles)

    assert sessions.owner_of(impostor) is None
    assert sessions.owner_of(impostor, include_former=True) is None


def test_a_session_owned_by_someone_else_is_refused_even_when_bound(stores) -> None:
    conversations, permissions, profiles = stores
    shared_owner = _session(conversations, permissions, owner=_BOB, label=_ALICE)
    _bind(profiles, _ALICE, shared_owner)
    sessions = ProfileAssistantSessions(conversations, permissions, profiles)

    assert sessions.owner_of(shared_owner) is None


def test_a_session_nobody_owns_is_refused_on_a_signed_in_server(stores) -> None:
    conversations, permissions, profiles = stores
    unowned = _session(conversations, permissions, owner=None, label=_ALICE)
    _bind(profiles, _ALICE, unowned)
    sessions = ProfileAssistantSessions(conversations, permissions, profiles)

    assert sessions.owner_of(unowned) is None


def test_without_sign_in_the_local_owner_owns_the_unowned_session(stores) -> None:
    conversations, _permissions, profiles = stores
    local = _session(conversations, None, owner=None, label=RESERVED_USER_LOCAL)
    _bind(profiles, RESERVED_USER_LOCAL, local)
    sessions = ProfileAssistantSessions(conversations, None, profiles)

    assert sessions.owner_of(local) == RESERVED_USER_LOCAL


def test_the_label_is_refused_from_a_client_write(stores) -> None:
    conversations, permissions, _profiles = stores
    session_id = _session(conversations, permissions, owner=_ALICE)

    with pytest.raises(OmnigentError) as refused:
        conversations.set_labels(session_id, {ASSISTANT_LABEL_KEY: _ALICE})

    assert refused.value.code == ErrorCode.INVALID_INPUT


def test_no_assistant_sessions_answers_none_for_everything() -> None:
    sessions = NoAssistantSessions()

    assert sessions.session_for(_ALICE) is None
    assert sessions.owner_of("0" * 32) is None
    assert sessions.owner_of("0" * 32, include_former=True) is None
