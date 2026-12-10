"""The REPL says a send is still going while the server holds its POST."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from omnigent_client import OmnigentClient

from omnigent.repl import _repl as repl_mod
from tests._helpers.polling import poll_until_async


@pytest.mark.parametrize("held", [True, False], ids=["held", "answered-at-once"])
async def test_a_held_send_says_once_that_it_is_still_sending(
    monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    monkeypatch.setattr(repl_mod, "_STILL_SENDING_AFTER_S", 0.05)
    release = asyncio.Event()

    async def post_event(session_id: str, event: dict[str, object]) -> dict[str, object]:
        if held:
            # The server holds the message, e.g. until the session's runner reconnects.
            await release.wait()
        return {"queued": True, "item_id": "ci_1"}

    client = Mock(spec=OmnigentClient)
    client.sessions = SimpleNamespace(post_event=post_event)
    shown: list[str] = []
    adapter = repl_mod._SessionsChatReplAdapter(
        client=client,
        agent_name="test-agent",
        host=SimpleNamespace(output=lambda item: shown.append(str(item).strip())),
        fmt=SimpleNamespace(muted="dim"),
    )
    monkeypatch.setattr(adapter, "_ensure_session", AsyncMock(return_value="conv_a"))
    for name in ("_recover_runner_if_needed", "_bind_runner_if_needed", "_wait_for_turn_done"):
        monkeypatch.setattr(adapter, name, AsyncMock())

    async def send() -> None:
        async for _ in adapter.send("hi"):
            pass

    sending = asyncio.create_task(send())
    if held:
        await poll_until_async(lambda: shown, timeout_s=5)
        assert not sending.done()
        release.set()
    await sending
    # Nothing may print once the send has returned.
    window = 2 * repl_mod._STILL_SENDING_AFTER_S
    await asyncio.sleep(window)  # custom-lint: disable=sleep-then-assert -- absence check

    assert shown == ([repl_mod._STILL_SENDING_MESSAGE] if held else [])
