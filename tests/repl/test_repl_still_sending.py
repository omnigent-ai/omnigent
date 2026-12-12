"""The REPL says a send is still going while the server holds its POST."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from omnigent_client import OmnigentClient

from omnigent.repl import _repl as repl_mod
from tests._helpers.polling import poll_until_async


def _adapter(
    monkeypatch: pytest.MonkeyPatch,
    post_event: Callable[[str, dict[str, object]], Awaitable[dict[str, object]]],
    shown: list[str],
) -> repl_mod._SessionsChatReplAdapter:
    """An adapter on an existing session whose host records what the REPL prints."""
    monkeypatch.setattr(repl_mod, "_STILL_SENDING_AFTER_S", 0.05)
    client = Mock(spec=OmnigentClient)
    client.sessions = SimpleNamespace(post_event=post_event)
    adapter = repl_mod._SessionsChatReplAdapter(
        client=client,
        agent_name="test-agent",
        host=SimpleNamespace(output=lambda item: shown.append(str(item).strip())),
        fmt=SimpleNamespace(muted="dim"),
    )
    monkeypatch.setattr(adapter, "_ensure_session", AsyncMock(return_value="conv_a"))
    for name in ("_recover_runner_if_needed", "_bind_runner_if_needed", "_wait_for_turn_done"):
        monkeypatch.setattr(adapter, name, AsyncMock())
    return adapter


async def _send(adapter: repl_mod._SessionsChatReplAdapter) -> None:
    async for _ in adapter.send("hi"):
        pass


async def _nothing_more_is_said() -> None:
    """Wait past the notice delay; nothing may print once the send has ended."""
    window = 2 * repl_mod._STILL_SENDING_AFTER_S
    await asyncio.sleep(window)  # custom-lint: disable=sleep-then-assert -- absence check


@pytest.mark.parametrize("held", [True, False], ids=["held", "answered-at-once"])
async def test_a_held_send_says_once_that_it_is_still_sending(
    monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    release = asyncio.Event()

    async def post_event(session_id: str, event: dict[str, object]) -> dict[str, object]:
        if held:
            # The server holds the message, e.g. until the session's runner reconnects.
            await release.wait()
        return {"queued": True, "item_id": "ci_1"}

    shown: list[str] = []
    sending = asyncio.create_task(_send(_adapter(monkeypatch, post_event, shown)))
    if held:
        await poll_until_async(lambda: shown, timeout_s=5)
        assert not sending.done()
        release.set()
    await sending
    await _nothing_more_is_said()

    assert shown == ([repl_mod._STILL_SENDING_MESSAGE] if held else [])


async def test_cancelling_a_held_send_cancels_its_post_and_says_nothing_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Esc while the server holds the message: the POST is cancelled and no notice follows."""
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def post_event(session_id: str, event: dict[str, object]) -> dict[str, object]:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("unreachable")

    shown: list[str] = []
    sending = asyncio.create_task(_send(_adapter(monkeypatch, post_event, shown)))
    await asyncio.wait_for(started.wait(), timeout=5)
    sending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sending
    await _nothing_more_is_said()

    assert cancelled.is_set()
    assert shown == []
