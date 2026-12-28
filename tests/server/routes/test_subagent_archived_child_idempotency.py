"""Archived sub-agent children are found by idempotent starts, not re-created.

Archiving a child keeps its row, and the ``(parent, title)`` uniqueness check still counts it.
The sub-agent lookups must therefore include archived rows. Otherwise a forwarder redelivery
for an archived child misses the idempotency fast path and the collision recovery, and the
POST fails with a 500 on every retry.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from omnigent.server.routes._sessions import helpers
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store import NameAlreadyExistsError
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_PARENT_AGENT_ID = "0123456789abcdef0123456789abcdef"


@pytest.fixture()
def store(tmp_path: Path) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'subagents.db'}")


@pytest.fixture()
def parent_id(store: SqlAlchemyConversationStore, tmp_path: Path) -> str:
    parent = store.create_conversation(
        kind="default", agent_id=_PARENT_AGENT_ID, workspace=str(tmp_path)
    )
    return parent.id


@pytest.fixture()
def no_side_effects(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """Stub the SSE publish and activity side effects; record publish calls."""
    published: list[Any] = []

    async def fake_publish(parent_id: str, child_id: str, *args: Any, **kwargs: Any) -> None:
        published.append(child_id)

    async def fake_activity(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(helpers, "_publish_session_created", fake_publish)
    monkeypatch.setattr(
        "omnigent.server.subagent_activity.record_subagent_activity", fake_activity
    )
    return {"published": published}


def _create_child(
    store: SqlAlchemyConversationStore,
    parent_id: str,
    title: str,
    labels: dict[str, str] | None = None,
    *,
    archived: bool,
) -> str:
    child = store.create_conversation(
        kind="sub_agent",
        title=title,
        parent_conversation_id=parent_id,
        agent_id=_PARENT_AGENT_ID,
    )
    if labels:
        store.set_labels(child.id, labels)
    if archived:
        store.update_conversation(child.id, archived=True)
    return child.id


@pytest.mark.parametrize(
    ("lookup", "label_key", "label_value"),
    [
        (
            helpers._find_claude_native_subagent_child,
            helpers._CLAUDE_NATIVE_SUBAGENT_ID_LABEL_KEY,
            "a5c7effac5a9a35ab",
        ),
        (helpers._find_acp_subagent_child, helpers._ACP_SUBAGENT_ID_LABEL_KEY, "a0ac9364"),
        (
            helpers._find_codex_native_subagent_child,
            helpers._CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY,
            "019e8720-98d7-7b23-ac0a-bfb0eb02e0c9",
        ),
        (
            helpers._find_devin_native_subagent_child,
            helpers._DEVIN_NATIVE_SUBAGENT_AGENT_ID_LABEL_KEY,
            "690d786b",
        ),
    ],
)
def test_label_lookup_finds_archived_child(
    store: SqlAlchemyConversationStore,
    parent_id: str,
    lookup: Any,
    label_key: str,
    label_value: str,
) -> None:
    """Each native label lookup returns an archived child instead of missing it."""
    child_id = _create_child(
        store, parent_id, "Explore:x", {label_key: label_value}, archived=True
    )

    found = lookup(store, parent_id, label_value)

    assert found is not None
    assert found.id == child_id
    assert found.archived is True


def test_title_lookup_is_exact_and_respects_include_archived(
    store: SqlAlchemyConversationStore, parent_id: str
) -> None:
    """Title lookup matches the exact title, and finds archived rows only when asked."""
    child_id = _create_child(store, parent_id, "Explore:abc", archived=True)
    _create_child(store, parent_id, "Explore:abcd", archived=False)

    assert helpers._find_subagent_child_by_title(store, parent_id, "Explore:abc") is None, (
        "default lookup must not see archived children"
    )
    found = helpers._find_subagent_child_by_title(
        store, parent_id, "Explore:abc", include_archived=True
    )
    assert found is not None and found.id == child_id
    assert (
        helpers._find_subagent_child_by_title(
            store, parent_id, "Explore:ab", include_archived=True
        )
        is None
    ), "title match must be exact, not substring"


def test_duplicate_title_collides_with_archived_child(
    store: SqlAlchemyConversationStore, parent_id: str
) -> None:
    """Root cause: an archived child still holds its title in the uniqueness check."""
    _create_child(store, parent_id, "Explore:sub1", archived=True)

    with pytest.raises(NameAlreadyExistsError):
        store.create_conversation(
            kind="sub_agent",
            title="Explore:sub1",
            parent_conversation_id=parent_id,
            agent_id=_PARENT_AGENT_ID,
        )


@pytest.mark.asyncio
async def test_claude_start_for_archived_labeled_child_is_idempotent(
    store: SqlAlchemyConversationStore,
    parent_id: str,
    no_side_effects: dict[str, list[Any]],
) -> None:
    """A redelivered start for an archived child returns its id and mints no new row."""
    subagent_id = "a5c7effac5a9a35ab"
    child_id = _create_child(
        store,
        parent_id,
        f"Explore:{subagent_id}",
        {helpers._CLAUDE_NATIVE_SUBAGENT_ID_LABEL_KEY: subagent_id},
        archived=True,
    )
    body = SessionEventInput(
        type="external_subagent_start",
        data={"subagent_id": subagent_id, "agent_type": "Explore", "description": "d"},
    )
    parent_conv = store.get_conversation(parent_id)
    assert parent_conv is not None

    result = await helpers._persist_external_subagent_start(parent_id, parent_conv, body, store)

    assert result == child_id
    child_row = store.get_conversation(child_id)
    assert child_row is not None and child_row.archived is True
    assert (
        len(
            store.list_conversations(
                kind="sub_agent", parent_conversation_id=parent_id, include_archived=True
            ).data
        )
        == 1
    )
    assert no_side_effects["published"] == []


@pytest.mark.asyncio
async def test_claude_start_recovers_archived_unlabeled_child_on_collision(
    store: SqlAlchemyConversationStore,
    parent_id: str,
    no_side_effects: dict[str, list[Any]],
) -> None:
    """An archived row without labels (crash before ``set_labels``) is adopted, not a 500."""
    subagent_id = "a5c7effac5a9a35ab"
    child_id = _create_child(store, parent_id, f"Explore:{subagent_id}", archived=True)
    body = SessionEventInput(
        type="external_subagent_start",
        data={"subagent_id": subagent_id, "agent_type": "Explore", "description": "d"},
    )
    parent_conv = store.get_conversation(parent_id)
    assert parent_conv is not None

    result = await helpers._persist_external_subagent_start(parent_id, parent_conv, body, store)

    assert result == child_id
    adopted = store.get_conversation(child_id)
    assert adopted is not None
    assert adopted.archived is True
    assert adopted.labels[helpers._CLAUDE_NATIVE_SUBAGENT_ID_LABEL_KEY] == subagent_id
    assert no_side_effects["published"] == [child_id]
