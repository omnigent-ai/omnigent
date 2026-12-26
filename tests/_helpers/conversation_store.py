"""Real conversation-store variants and probes shared by scenarios."""

import asyncio
from collections.abc import Coroutine, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import pytest

from omnigent.entities.conversation import Conversation
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


class FullRowsStore(SqlAlchemyConversationStore):
    """Decline optional direct tree reads through the subclass opt-in contract."""


class RequestState:
    """What one request's store calls need, e.g. a credential; open while anything holds it."""

    def __init__(self) -> None:
        #: The request itself, plus each task started for it that has not ended.
        self.holders = 1

    def release(self) -> None:
        """Drop one hold; the state closes when none are left."""
        self.holders -= 1


_request_state: ContextVar[RequestState | None] = ContextVar("request_state", default=None)


class RequestScopedStore(SqlAlchemyConversationStore):
    """
    Real store whose reads need the state of the request that made them.

    ``request()`` opens that state for the calls made inside it. Each task started
    through ``create_background_task`` meanwhile holds it until the task ends, even when
    the task is cancelled before its first step, so the task can still read after its
    request has ended. A read once the state has closed raises.
    """

    @contextmanager
    def request(self) -> Iterator[RequestState]:
        """
        Run the calls inside as one request.

        :returns: The request's state, closed once the request and its tasks have ended.
        """
        state = RequestState()
        token = _request_state.set(state)
        try:
            yield state
        finally:
            _request_state.reset(token)
            state.release()

    def create_background_task[T](
        self, coroutine: Coroutine[Any, Any, T], *, name: str | None = None
    ) -> asyncio.Task[T]:
        """Start the task holding the current request's state until the task ends."""
        state = _request_state.get()
        task = super().create_background_task(coroutine, name=name)
        if state is not None:
            state.holders += 1
            task.add_done_callback(lambda _task: state.release())
        return task

    def get_conversation(
        self, conversation_id: str, *, label_keys: tuple[str, ...] | None = None
    ) -> Conversation | None:
        """Read the conversation, refusing once the current request's state has closed."""
        state = _request_state.get()
        if state is not None and state.holders == 0:
            raise RuntimeError(f"read of {conversation_id} after its request's state closed")
        return super().get_conversation(conversation_id, label_keys=label_keys)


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
