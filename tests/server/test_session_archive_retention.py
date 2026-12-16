"""Inactive-session archive retention: enable, protect, and idempotent archive."""

from __future__ import annotations

import pytest

from omnigent.entities import NewConversationItem
from omnigent.entities.conversation import MessageData
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ
from omnigent.server.session_archive_retention import (
    RETAIN_LABEL_KEY,
    SessionArchiveRetentionPolicy,
    SessionArchiveRetentionService,
)
from omnigent.stores.conversation_store import (
    ARCHIVED_AT_LABEL_KEY,
    ARCHIVED_BY_LABEL_KEY,
    ARCHIVED_BY_RETENTION_VALUE,
    PROJECT_LABEL_KEY,
    pinned_label_key,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

_DAY = 24 * 60 * 60


@pytest.fixture()
def stores(db_uri: str) -> tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore]:
    """Conversation and permission stores on one migrated database."""
    return SqlAlchemyConversationStore(db_uri), SqlAlchemyPermissionStore(db_uri)


@pytest.fixture()
def service(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore],
) -> SessionArchiveRetentionService:
    """Retention service that only archives sessions the caller owns."""
    conversation_store, _permissions = stores
    return SessionArchiveRetentionService(conversation_store, enforce_ownership=True)


def test_archives_idle_sessions_and_skips_protected(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore],
    service: SessionArchiveRetentionService,
) -> None:
    """Enabled retention archives idle sessions once and leaves protected ones alone."""
    conversation_store, permissions = stores
    idle = conversation_store.create_conversation(title="idle")
    pinned = conversation_store.create_conversation(title="pinned")
    shared = conversation_store.create_conversation(title="shared")
    filed = conversation_store.create_conversation(title="filed")
    retained = conversation_store.create_conversation(title="retained")
    running = conversation_store.create_conversation(title="running")
    for conv in (idle, pinned, shared, filed, retained, running):
        permissions.grant("alice", conv.id, LEVEL_OWNER)
    conversation_store.set_labels(idle.id, {"team": "ml"})
    conversation_store.append(
        idle.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_keep",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "keep me"}],
                ),
            )
        ],
    )
    conversation_store.set_labels(pinned.id, {pinned_label_key("alice"): "10"})
    permissions.grant("bob", shared.id, LEVEL_READ)
    conversation_store.set_labels(filed.id, {PROJECT_LABEL_KEY: "launch"})
    conversation_store.set_labels(retained.id, {RETAIN_LABEL_KEY: "1"})
    conversation_store.set_session_live_status(running.id, "running")

    assert service.get_policy("alice").enabled is False
    assert service.apply("alice") == 0

    service.save_policy(
        "alice",
        SessionArchiveRetentionPolicy(enabled=True, inactive_days=30),
    )
    later = idle.updated_at + 40 * _DAY
    assert service.apply("alice", now=later) == 1

    idle_row = conversation_store.get_conversation(idle.id)
    assert idle_row is not None
    assert idle_row.archived is True
    assert idle_row.labels["team"] == "ml"
    assert idle_row.labels[ARCHIVED_BY_LABEL_KEY] == ARCHIVED_BY_RETENTION_VALUE
    archived_at = idle_row.labels[ARCHIVED_AT_LABEL_KEY]
    assert conversation_store.list_items(idle.id).data
    assert permissions.get("alice", idle.id) is not None

    for conv_id in (pinned.id, shared.id, filed.id, retained.id, running.id):
        row = conversation_store.get_conversation(conv_id)
        assert row is not None
        assert row.archived is False

    assert service.apply("alice", now=later + _DAY) == 0
    reread = conversation_store.get_conversation(idle.id)
    assert reread is not None
    assert reread.labels[ARCHIVED_AT_LABEL_KEY] == archived_at

    restored = conversation_store.update_conversation(idle.id, archived=False)
    assert restored is not None
    assert restored.archived is False
    assert ARCHIVED_AT_LABEL_KEY not in restored.labels
    assert ARCHIVED_BY_LABEL_KEY not in restored.labels
    assert restored.labels["team"] == "ml"
