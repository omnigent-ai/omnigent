"""A session hears when a message it sent another session never reached that agent."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.runtime import pending_inputs
from omnigent.server import undelivered_notice


class _Inputs:
    """Records what the server queues for each session, like ``startup_inputs``."""

    def __init__(self) -> None:
        self.queued: list[tuple[str, str, str | None]] = []
        self.delivered: list[str] = []

    async def enqueue(self, session_id: str, event: Any, **kwargs: Any) -> None:
        text = event.data["content"][0]["text"]
        self.queued.append((session_id, text, kwargs["user_id"]))

    async def deliver_pending(self, app: Any, session_id: str) -> None:
        self.delivered.append(session_id)


@pytest.mark.asyncio
async def test_a_lost_peer_message_sends_its_sender_one_system_notice() -> None:
    inputs = _Inputs()
    app = SimpleNamespace(state=SimpleNamespace(startup_inputs=inputs))
    pending_inputs.reset_for_tests()
    undelivered_notice.install(app)
    try:
        pending_inputs.note_sender("conv_target", "pending_a", "conv_sender", "owner@example.com")
        # Settlement can run on a worker thread; the notice still goes out on the loop.
        await asyncio.to_thread(
            pending_inputs.record_outcome,
            "conv_target",
            "pending_a",
            pending_inputs.NOT_DELIVERED,
            "reported_undelivered",
        )
        for _ in range(50):
            if inputs.delivered:
                break
            await asyncio.sleep(0.01)
    finally:
        undelivered_notice.uninstall()
        pending_inputs.reset_for_tests()

    [(session_id, text, user_id)] = inputs.queued
    assert (session_id, user_id) == ("conv_sender", "owner@example.com")
    assert text.startswith("[System: Message not delivered]\n")
    assert "`conv_target`" in text and "`pending_a`" in text
    assert inputs.delivered == ["conv_sender"]


def test_without_the_server_installed_a_loss_is_only_recorded() -> None:
    pending_inputs.reset_for_tests()
    pending_inputs.note_sender("conv_target", "pending_a", "conv_sender", None)
    pending_inputs.record_outcome("conv_target", "pending_a", pending_inputs.NOT_DELIVERED)
    assert pending_inputs.delivery_status("conv_target", "pending_a")["status"] == "not_delivered"
    pending_inputs.reset_for_tests()
