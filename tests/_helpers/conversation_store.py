"""Real conversation-store variants and probes shared by scenarios."""

import asyncio
from collections.abc import Coroutine
from typing import Any

import pytest

from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


class FullRowsStore(SqlAlchemyConversationStore):
    """Decline optional direct tree reads through the subclass opt-in contract."""


def record_background_tasks(
    store: ConversationStore, monkeypatch: pytest.MonkeyPatch
) -> list[asyncio.Task[Any]]:
    """
    Record each task the server starts through *store*'s ``create_background_task``.

    :param store: Store whose started tasks to record; it still starts them.
    :param monkeypatch: Fixture that restores the store's method afterwards.
    :returns: The started tasks, in start order, filled as the server starts them.
    """
    started: list[asyncio.Task[Any]] = []
    start = store.create_background_task

    def recording_start(
        coroutine: Coroutine[Any, Any, Any], *, name: str | None = None
    ) -> asyncio.Task[Any]:
        task = start(coroutine, name=name)
        started.append(task)
        return task

    monkeypatch.setattr(store, "create_background_task", recording_start)
    return started
