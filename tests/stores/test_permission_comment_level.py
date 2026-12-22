"""Stored comment grants (level 5) never pass edit-level checks or read as owner."""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import SqlUser, current_workspace_id
from omnigent.db.utils import get_or_create_engine
from omnigent.server.auth import (
    LEVEL_COMMENT,
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
)
from omnigent.stores.conversation_store import sqlalchemy_store
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

_ALLOWED = (LEVEL_READ, LEVEL_COMMENT)
_DENIED = (LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER)


@pytest.mark.parametrize(
    "required,expected", [(lvl, True) for lvl in _ALLOWED] + [(lvl, False) for lvl in _DENIED]
)
def test_store_check_access_ranks_comment(db_uri: str, required: int, expected: bool) -> None:
    store = SqlAlchemyPermissionStore(db_uri)
    conv_id = SqlAlchemyConversationStore(db_uri).create_conversation().id
    store.ensure_user("commenter@example.com")
    store.grant("commenter@example.com", conv_id, LEVEL_COMMENT)
    assert store.check_access("commenter@example.com", conv_id, required) is expected


def _session_with(db_uri: str, grants: dict[str, int]) -> tuple[SqlAlchemyConversationStore, str]:
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    conv_id = conversations.create_conversation().id
    for user_id, level in grants.items():
        permissions.ensure_user(user_id)
        permissions.grant(user_id, conv_id, level)
    return conversations, conv_id


def test_commenter_is_never_reported_as_owner(db_uri: str) -> None:
    conversations, conv_id = _session_with(
        db_uri, {"owner@example.com": LEVEL_OWNER, "commenter@example.com": LEVEL_COMMENT}
    )
    assert conversations.get_session_owner(conv_id) == "owner@example.com"
    assert conversations.get_session_owner(conv_id, owner_only=True) == "owner@example.com"


def _delete_user(db_uri: str, user_id: str) -> None:
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlUser)
            .where(SqlUser.workspace_id == current_workspace_id(), SqlUser.id == user_id)
            .values(deleted_at=1)
        )


def test_owner_lookup_skips_deleted_users(db_uri: str) -> None:
    conversations, conv_id = _session_with(
        db_uri,
        {
            "a-commenter@example.com": LEVEL_COMMENT,
            "b-owner@example.com": LEVEL_OWNER,
            "c-owner@example.com": LEVEL_OWNER,
        },
    )
    _delete_user(db_uri, "b-owner@example.com")
    assert conversations.get_session_owner(conv_id) == "c-owner@example.com"
    assert conversations.get_session_owner(conv_id, owner_only=True) == "c-owner@example.com"

    # With no live owner, a commenter's stored level (5) never makes it the owner.
    _delete_user(db_uri, "c-owner@example.com")
    assert conversations.get_session_owner(conv_id, owner_only=True) is None
    assert conversations.get_session_owner(conv_id) == "a-commenter@example.com"


@pytest.mark.parametrize("owner_only", [False, True])
def test_owner_lookup_fails_past_the_grant_limit(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, owner_only: bool
) -> None:
    monkeypatch.setattr(sqlalchemy_store, "_SESSION_OWNER_GRANT_LIMIT", 2)
    conversations, conv_id = _session_with(
        db_uri, {"owner@example.com": LEVEL_OWNER, "reader@example.com": LEVEL_READ}
    )
    assert conversations.get_session_owner(conv_id, owner_only=owner_only) == "owner@example.com"

    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("z-reader@example.com")
    permissions.grant("z-reader@example.com", conv_id, LEVEL_READ)
    # The owner is among the first two grants read, but a truncated set is never ranked.
    with pytest.raises(ValueError, match="safety limit"):
        conversations.get_session_owner(conv_id, owner_only=owner_only)


def test_bounded_owner_lookup_skips_commenters(db_uri: str) -> None:
    # Grants are scanned in user-id order, so the commenter is seen first.
    conversations, conv_id = _session_with(
        db_uri, {"a-commenter@example.com": LEVEL_COMMENT, "owner@example.com": LEVEL_OWNER}
    )
    assert conversations.get_session_owner_bounded(conv_id).user_id == "owner@example.com"


@pytest.mark.parametrize("level", [LEVEL_READ, LEVEL_COMMENT, LEVEL_EDIT, LEVEL_OWNER])
def test_session_lists_split_shared_and_owned_by_rank(db_uri: str, level: int) -> None:
    conversations, conv_id = _session_with(
        db_uri, {"owner@example.com": LEVEL_OWNER, "grantee@example.com": level}
    )

    grantee = "grantee@example.com"
    shared = conversations.list_conversations(accessible_by=grantee, shared_only=True)
    owned = conversations.list_conversations(accessible_by=grantee, owned_by=grantee)

    assert (conv_id in {c.id for c in shared.data}) is (level != LEVEL_OWNER)
    assert (conv_id in {c.id for c in owned.data}) is (level == LEVEL_OWNER)


@pytest.mark.parametrize(
    "grants, expected_owner",
    [
        pytest.param(
            {"editor@example.com": LEVEL_EDIT, "commenter@example.com": LEVEL_COMMENT},
            "editor@example.com",
            id="editor-over-commenter",
        ),
        pytest.param(
            {"commenter@example.com": LEVEL_COMMENT, "reader@example.com": LEVEL_READ},
            "commenter@example.com",
            id="commenter-over-reader",
        ),
    ],
)
def test_ownerless_fallback_ranks_comment_between_read_and_edit(
    db_uri: str, grants: dict[str, int], expected_owner: str
) -> None:
    conversations, conv_id = _session_with(db_uri, grants)
    assert conversations.get_session_owner(conv_id) == expected_owner
    assert conversations.get_session_owner(conv_id, owner_only=True) is None


@pytest.mark.parametrize(
    "existing,requested,stored",
    [
        (LEVEL_EDIT, LEVEL_COMMENT, LEVEL_EDIT),
        (LEVEL_MANAGE, LEVEL_COMMENT, LEVEL_MANAGE),
        (LEVEL_COMMENT, LEVEL_EDIT, LEVEL_EDIT),
        (LEVEL_READ, LEVEL_COMMENT, LEVEL_COMMENT),
    ],
)
def test_ensure_minimum_keeps_the_higher_level_by_rank(
    db_uri: str, existing: int, requested: int, stored: int
) -> None:
    # A raw SQL compare would treat Comment (5) as above Edit and Manage.
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    conversation = conversations.create_conversation(workspace="/tmp")
    permissions.grant("owner@example.com", conversation.id, LEVEL_OWNER)
    permissions.grant("grantee@example.com", conversation.id, existing)

    permissions.grant("grantee@example.com", conversation.id, requested, ensure_minimum=True)

    granted = permissions.get("grantee@example.com", conversation.id)
    assert granted is not None and granted.level == stored
