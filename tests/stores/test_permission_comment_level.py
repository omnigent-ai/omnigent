"""Stored comment grants (level 5) never pass edit-level checks or read as owner."""

from __future__ import annotations

from pathlib import Path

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
    RESERVED_USER_PUBLIC,
)
from omnigent.server.sharing_settings import PublicSharingMaxLevel, public_sharing_policy_scope
from omnigent.stores.conversation_store import PROJECT_LABEL_KEY, sqlalchemy_store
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


def test_store_checks_rank_a_public_comment_grant_under_an_edit_ceiling(db_uri: str) -> None:
    # An Edit ceiling keeps a public Comment grant (5), which a raw compare puts above
    # Edit (2): it would pass an Edit check and outrank the editor's own grant.
    _, conv_id = _session_with(
        db_uri, {RESERVED_USER_PUBLIC: LEVEL_COMMENT, "editor@example.com": LEVEL_EDIT}
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    with public_sharing_policy_scope(lambda: PublicSharingMaxLevel.EDIT):
        assert permissions.check_access("stranger@example.com", conv_id, LEVEL_COMMENT) is True
        assert permissions.check_access("stranger@example.com", conv_id, LEVEL_EDIT) is False
        assert permissions.get_permission_level("editor@example.com", conv_id) == LEVEL_EDIT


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


@pytest.mark.parametrize("binds", ["single", "split"])
def test_list_filters_never_count_a_commenter_as_the_owner(
    db_uri: str, tmp_path: Path, binds: str
) -> None:
    # Comment is stored as 5, above Owner's 4, so an ``>= LEVEL_OWNER`` filter would
    # count Carol's Comment grant as ownership. Split binds take the id-prefetch path.
    if binds == "single":
        conversations = SqlAlchemyConversationStore(db_uri)
        permissions = SqlAlchemyPermissionStore(db_uri)
    else:
        meta_uri = f"sqlite:///{tmp_path / 'omnigent.db'}"
        conversations = SqlAlchemyConversationStore(
            meta_uri, f"sqlite:///{tmp_path / 'conversations.db'}"
        )
        permissions = SqlAlchemyPermissionStore(meta_uri)
    conv_id = conversations.create_conversation().id
    conversations.set_labels(conv_id, {PROJECT_LABEL_KEY: "Commented"})
    for user_id, level in (
        ("alice@example.com", LEVEL_READ),
        ("carol@example.com", LEVEL_COMMENT),
    ):
        permissions.ensure_user(user_id)
        permissions.grant(user_id, conv_id, level)

    def ids(**filters: object) -> set[str]:
        return {c.id for c in conversations.list_conversations(**filters).data}  # type: ignore[arg-type]

    assert conversations.list_projects(owned_by="carol@example.com") == []
    assert ids(owned_by="carol@example.com") == set()
    assert ids(accessible_by="alice@example.com", owned_by="carol@example.com") == set()
    assert ids(
        accessible_by="alice@example.com", owned_by="carol@example.com", shared_only=True
    ) == {conv_id}
    assert ids(accessible_by="carol@example.com", shared_only=True) == {conv_id}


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
