"""Unit tests for the production Huddle turn executor's dispatch and turn-end detection."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.entities import MessageData, NewConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime import session_stream
from omnigent.server.huddles.executor import (
    HuddleTurnInterruptedError,
    ServerHuddleTurnExecutor,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.polling import poll_until_async


def _assistant(text: str) -> NewConversationItem:
    return NewConversationItem(
        type="message",
        response_id="resp_child",
        data=MessageData(
            role="assistant", agent="child", content=[{"type": "output_text", "text": text}]
        ),
    )


class _Harness:
    """A child session whose dispatched turns play back a scripted event sequence."""

    def __init__(
        self,
        tmp_path: Path,
        script: Callable[[_Harness], Any],
        *,
        harness: str | None = None,
    ) -> None:
        self.store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'executor.db'}")
        self.child_id = self.store.create_conversation(title="child", harness_override=harness).id
        self.dispatched: list[tuple[str, str, str | None]] = []
        self._script = script
        self._tasks: set[asyncio.Task[Any]] = set()
        app = SimpleNamespace(state=SimpleNamespace(session_event_dispatch=self._dispatch))
        self.executor = ServerHuddleTurnExecutor(
            app_getter=lambda: app, conversation_store=self.store, idle_timeout_s=5.0
        )

    async def _dispatch(
        self, request: Any, session_id: str, body: Any, *, acting_user_id: str | None = None
    ) -> dict[str, bool]:
        assert not request.headers  # identity is the argument, never a forged credential
        self.dispatched.append((session_id, body.type, acting_user_id))
        if body.type == "message":
            task = asyncio.ensure_future(self._script(self))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return {"queued": True}

    def emit(self, event_type: str, **fields: Any) -> None:
        session_stream.publish(self.child_id, {"type": event_type, **fields})

    def commit(self, text: str) -> str:
        return self.store.append(self.child_id, [_assistant(text)])[0].id


@pytest.mark.asyncio
async def test_turn_runs_as_the_acting_user_and_returns_the_message_it_committed(
    tmp_path: Path,
) -> None:
    final_ids: list[str] = []

    async def script(harness: _Harness) -> None:
        # The runner starting is not the turn ending.
        harness.emit("session.status", status="launching")
        harness.emit("session.status", status="idle")
        harness.emit("session.status", status="running")
        harness.emit("response.output_text.delta", delta="Thinking… ")
        harness.commit("Let me check the code first.")
        harness.emit("response.elicitation_request")
        harness.emit("response.elicitation_resolved")
        harness.emit("response.output_text.delta", delta="Done.")
        final_ids.append(harness.commit("The fix is in place."))
        harness.emit("response.completed")

    harness = _Harness(tmp_path, script)
    # History longer than one page: the turn's result must not depend on it.
    harness.store.append(harness.child_id, [_assistant(f"old {i}") for i in range(230)])
    deltas: list[str] = []
    waiting: list[bool] = []

    outcome = await harness.executor.execute_turn(
        harness.child_id,
        "Round 1: your turn",
        on_delta=deltas.append,
        on_awaiting_input=waiting.append,
        acting_user_id="alice@example.com",
    )

    assert harness.dispatched == [(harness.child_id, "message", "alice@example.com")]
    assert deltas == ["Thinking… ", "Done."]
    assert waiting == [True, False]
    assert outcome.text == "The fix is in place."
    assert outcome.child_item_id == final_ids[0]


@pytest.mark.asyncio
async def test_failed_and_interrupted_turns_are_told_apart(tmp_path: Path) -> None:
    async def failing(harness: _Harness) -> None:
        harness.emit("session.status", status="running")
        # A tool's exhausted retry is not the end of the turn.
        harness.emit("response.error", source="tool", error={"message": "tool retry"})
        harness.emit("response.failed", error={"message": "rate limited"})

    harness = _Harness(tmp_path, failing)
    with pytest.raises(OmnigentError) as failed:
        await harness.executor.execute_turn(harness.child_id, "go", on_delta=lambda _: None)
    assert "rate limited" in str(failed.value)

    async def interrupted(harness: _Harness) -> None:
        harness.emit("session.status", status="running")
        harness.emit("session.interrupted")

    harness._script = interrupted
    with pytest.raises(HuddleTurnInterruptedError):
        await harness.executor.execute_turn(harness.child_id, "go", on_delta=lambda _: None)


@pytest.mark.asyncio
async def test_silent_turn_is_stopped_and_directories_never_land_on_the_server(
    tmp_path: Path,
) -> None:
    async def silent(harness: _Harness) -> None:
        harness.emit("session.status", status="running")

    harness = _Harness(tmp_path, silent)
    harness.executor._idle_timeout_s = 0.05
    with pytest.raises(OmnigentError) as hung:
        await harness.executor.execute_turn(
            harness.child_id, "go", on_delta=lambda _: None, acting_user_id="alice@example.com"
        )
    assert "No activity" in str(hung.value)
    assert harness.dispatched[-1] == (harness.child_id, "interrupt", "alice@example.com")

    target = tmp_path / "workspace" / ".huddles" / "abc" / "alpha"
    for host_id in (None, "host_offline"):
        with pytest.raises(OmnigentError) as refused:
            await harness.executor.prepare_directory(host_id, str(target))
        assert refused.value.code in {ErrorCode.INVALID_INPUT, ErrorCode.CONFLICT}
    assert not target.exists()


@pytest.mark.asyncio
async def test_terminal_harness_turn_ends_only_on_its_confirmed_turn_end(tmp_path: Path) -> None:
    released = asyncio.Event()

    async def script(harness: _Harness) -> None:
        # The previous, interrupted turn reports late: not this turn's end.
        harness.executor.turn_ended(harness.child_id, "completed", "stale")
        harness.emit("session.status", status="running")
        harness.emit("response.output_text.delta", delta="First part.", message_id="m1")
        harness.emit("response.completed")  # the prompt's injection, not the turn
        harness.emit("session.status", status="idle")  # a lull, e.g. a permission prompt
        await released.wait()
        harness.emit("response.output_text.delta", delta="Second part.", message_id="m2")
        harness.commit("First part.")
        harness.commit("Second part.")
        await asyncio.sleep(0.01)  # the turn end arrives as its own request
        harness.executor.turn_ended(harness.child_id, "completed", "Second part.")

    harness = _Harness(tmp_path, script, harness="claude-native")
    deltas: list[str] = []
    turn = asyncio.ensure_future(
        harness.executor.execute_turn(harness.child_id, "Round 1", on_delta=deltas.append)
    )
    await poll_until_async(lambda: deltas == ["First part."], timeout_s=5)
    assert not turn.done()

    released.set()
    outcome = await asyncio.wait_for(turn, timeout=5)
    assert outcome.text == "Second part."
    # Each message of the turn is streamed, separated like paragraphs.
    assert "".join(deltas) == "First part.\n\nSecond part."

    async def failing(harness: _Harness) -> None:
        harness.emit("session.status", status="running")
        harness.executor.turn_ended(harness.child_id, "failed", "model refused the request")

    harness._script = failing
    with pytest.raises(OmnigentError) as failed:
        await harness.executor.execute_turn(harness.child_id, "go", on_delta=lambda _: None)
    assert "model refused" in str(failed.value)


@pytest.mark.asyncio
async def test_harness_without_deltas_streams_each_committed_message(tmp_path: Path) -> None:
    def message(text: str) -> dict[str, Any]:
        content = [{"type": "output_text", "text": text}]
        return {"type": "message", "role": "assistant", "content": content}

    async def script(harness: _Harness) -> None:
        harness.emit("session.status", status="running")
        harness.emit("response.output_item.done", item=message("Reading the code."))
        harness.emit("response.output_item.done", item={"type": "function_call"})
        harness.commit("Here is my argument.")
        harness.emit("response.output_item.done", item=message("Here is my argument."))
        harness.emit("response.completed")

    harness = _Harness(tmp_path, script)
    deltas: list[str] = []
    outcome = await harness.executor.execute_turn(
        harness.child_id, "Round 1", on_delta=deltas.append
    )
    assert "".join(deltas) == "Reading the code.\n\nHere is my argument."
    assert outcome.text == "Here is my argument."
