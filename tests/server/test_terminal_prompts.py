"""A prompt only an agent's terminal shows becomes a pending elicitation, and clears with it."""

from __future__ import annotations

import contextvars
import threading
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.harnesses.opencode_native.forwarder import provider_retry_label
from omnigent.runtime import pending_elicitations
from omnigent.server.routes._sessions import helpers
from omnigent.server.routes._sessions.common import _HOOK_ELICITATION_ID_RE
from omnigent.server.routes.sessions import _publish_status
from omnigent.server.terminal_prompts import (
    TERMINAL_PROMPT_MESSAGE,
    TerminalPromptTracker,
    is_terminal_prompt_id,
    terminal_prompts,
)
from tests._helpers.polling import poll_until

_SID = "conv_terminal_prompt"
_PROMPT = "Hook PreToolUse:Bash requires confirmation for this command: ls /tmp"


class _Timers:
    """Captures scheduled publishes so a test fires them when it chooses."""

    def __init__(self) -> None:
        self.pending: list[Callable[[], None]] = []
        self.cancelled = 0

    def start(self, _delay: float, action: Callable[[], None]) -> Any:
        self.pending.append(action)
        timers = self

        class Handle:
            def cancel(self) -> None:
                timers.cancelled += 1

        return Handle()

    def fire_all(self) -> None:
        actions, self.pending = self.pending, []
        for action in actions:
            action()


@pytest.fixture
def timers(monkeypatch: pytest.MonkeyPatch) -> _Timers:
    captured = _Timers()
    monkeypatch.setattr(terminal_prompts, "timer_factory", captured.start)
    return captured


def _prompts(session_id: str) -> list[dict[str, Any]]:
    return [event["params"] for event in pending_elicitations.snapshot_for(session_id)]


def test_a_status_edge_that_stays_blocked_shows_the_prompt_until_it_clears(
    timers: _Timers,
) -> None:
    _publish_status(_SID, "running", blocked_on=_PROMPT)
    # Nothing shows during the grace, and a repeated edge doesn't restart it.
    _publish_status(_SID, "running", blocked_on=_PROMPT)
    assert _prompts(_SID) == [] and len(timers.pending) == 1
    timers.fire_all()
    [prompt] = _prompts(_SID)
    assert prompt["terminal_prompt"] is True
    assert prompt["message"] == TERMINAL_PROMPT_MESSAGE
    assert prompt["content_preview"] == _PROMPT
    # The terminal answered: the next edge carries no reason.
    _publish_status(_SID, "running")
    assert _prompts(_SID) == []


def test_a_new_prompt_replaces_the_old_one_and_a_quick_answer_never_shows(
    timers: _Timers,
) -> None:
    _publish_status(_SID, "running", blocked_on="first prompt")
    timers.fire_all()
    _publish_status(_SID, "running", blocked_on="second prompt")
    assert _prompts(_SID) == []
    timers.fire_all()
    assert [prompt["content_preview"] for prompt in _prompts(_SID)] == ["second prompt"]
    _publish_status(_SID, "idle")
    # Answered inside the grace: the publish is cancelled and never shows.
    _publish_status(_SID, "running", blocked_on="third prompt")
    _publish_status(_SID, "running")
    assert timers.cancelled >= 1
    timers.fire_all()
    assert _prompts(_SID) == []


@pytest.mark.parametrize(
    "reason",
    [
        "dialog open",
        "terminal prompt",
        provider_retry_label(2, "rate limited"),
        provider_retry_label(None, None),
    ],
)
def test_a_dialog_the_user_opened_a_guessed_prompt_or_a_retry_shows_nothing(
    timers: _Timers, reason: str
) -> None:
    _publish_status(_SID, "running", blocked_on=reason)
    timers.fire_all()
    assert _prompts(_SID) == []


def test_a_card_from_the_harness_itself_is_not_doubled_and_the_prompt_follows_it(
    timers: _Timers,
) -> None:
    harness_card = {
        "type": "response.elicitation_request",
        "elicitation_id": "elicit_claude_harness",
        "params": {"mode": "form", "message": "Claude wants to call **Bash**"},
    }
    pending_elicitations.record_publish(_SID, harness_card)
    _publish_status(_SID, "running", blocked_on=_PROMPT)
    timers.fire_all()
    assert [event["elicitation_id"] for event in pending_elicitations.snapshot_for(_SID)] == [
        "elicit_claude_harness"
    ]
    # The harness card stops waiting while the terminal still shows the dialog.
    pending_elicitations.resolve(_SID, "elicit_claude_harness")
    timers.fire_all()
    [shown] = pending_elicitations.snapshot_for(_SID)
    assert shown["params"]["content_preview"] == _PROMPT

    # A harness card arriving after the prompt shows replaces it, as the server wires it.
    pending_elicitations.set_elicitation_observer(terminal_prompts.observe)
    pending_elicitations.record_publish(_SID, harness_card)
    assert [event["elicitation_id"] for event in pending_elicitations.snapshot_for(_SID)] == [
        "elicit_claude_harness"
    ]
    pending_elicitations.resolve(_SID, "elicit_claude_harness")
    timers.fire_all()
    [returned] = pending_elicitations.snapshot_for(_SID)
    assert returned["params"]["content_preview"] == _PROMPT
    assert returned["elicitation_id"] != shown["elicitation_id"]


def test_a_replica_that_loses_the_session_neither_publishes_nor_keeps_its_prompt(
    timers: _Timers, monkeypatch: pytest.MonkeyPatch
) -> None:
    _publish_status(_SID, "running", blocked_on="first prompt")
    terminal_prompts.relinquish(_SID)
    timers.fire_all()
    assert _prompts(_SID) == []
    _publish_status(_SID, "running", blocked_on="second prompt")
    timers.fire_all()
    [shown] = pending_elicitations.snapshot_for(_SID)
    mirror = {**shown, "params": {**shown["params"], "target_session_id": _SID}}
    pending_elicitations.record_publish("conv_parent", mirror)
    # The new owner may already have stored its counts: this replica writes none over them.
    writes: list[tuple[str, int]] = []
    heard: list[str] = []
    monkeypatch.setattr(
        pending_elicitations, "_count_persist_hook", lambda sid, count: writes.append((sid, count))
    )
    monkeypatch.setattr(pending_elicitations, "_observer", lambda sid, _event: heard.append(sid))

    terminal_prompts.relinquish(_SID)

    assert _prompts(_SID) == []
    assert _prompts("conv_parent") == []
    assert writes == []
    assert sorted(heard) == sorted([_SID, "conv_parent"])


def test_a_mirror_in_flight_when_the_session_is_lost_leaves_nothing_in_the_parent(
    timers: _Timers, monkeypatch: pytest.MonkeyPatch
) -> None:
    _publish_status(_SID, "running", blocked_on=_PROMPT)
    timers.fire_all()
    [shown] = pending_elicitations.snapshot_for(_SID)
    conversations = {
        _SID: SimpleNamespace(
            parent_conversation_id="conv_parent", root_conversation_id="conv_parent"
        ),
        "conv_parent": SimpleNamespace(
            parent_conversation_id=None, root_conversation_id="conv_parent"
        ),
    }
    store = SimpleNamespace(get_conversation=conversations.get)
    looked_up = threading.Event()
    resume = threading.Event()
    targeted = helpers._targeted_elicitation_event

    def pause_after_lookup(event: dict[str, Any], *, target_session_id: str) -> dict[str, Any]:
        # The mirror has read the child's prompt and is about to copy it into the parent.
        looked_up.set()
        resume.wait(timeout=5)
        return targeted(event, target_session_id=target_session_id)

    monkeypatch.setattr(helpers, "_targeted_elicitation_event", pause_after_lookup)
    mirror = threading.Thread(
        target=context_run(helpers._publish_elicitation_request_to_ancestors),
        args=(store, _SID, shown),
    )
    mirror.start()
    assert looked_up.wait(timeout=5)
    handoff = threading.Thread(target=context_run(terminal_prompts.relinquish), args=(_SID,))
    handoff.start()
    # Without a shared fence the eviction finishes here, before the mirror resumes.
    handoff.join(timeout=0.5)
    resume.set()
    mirror.join(timeout=5)
    handoff.join(timeout=5)
    assert not mirror.is_alive() and not handoff.is_alive()

    assert _prompts(_SID) == []
    assert _prompts("conv_parent") == []


def context_run(fn: Callable[..., None]) -> Callable[..., None]:
    """Run *fn* on another thread in this test's context, as the live-state worker does."""
    context = contextvars.copy_context()
    return lambda *args: context.run(fn, *args)


def test_a_hook_request_id_with_the_same_prefix_still_takes_a_verdict(timers: _Timers) -> None:
    _publish_status(_SID, "running", blocked_on=_PROMPT)
    timers.fire_all()
    [shown] = pending_elicitations.snapshot_for(_SID)
    hook_id = "elicit_terminal_" + "0" * 32
    assert _HOOK_ELICITATION_ID_RE.fullmatch(hook_id)
    assert not is_terminal_prompt_id(hook_id)
    assert is_terminal_prompt_id(shown["elicitation_id"])
    assert not _HOOK_ELICITATION_ID_RE.fullmatch(shown["elicitation_id"])


def test_a_publish_off_the_event_loop_lands_in_the_sessions_workspace() -> None:
    tracker = TerminalPromptTracker(grace_s=0.01)
    try:
        with workspace_scope(424242):
            tracker.track(_SID, _PROMPT)

        def published_in_workspace() -> int:
            with workspace_scope(424242):
                return pending_elicitations.count_for(_SID)

        poll_until(published_in_workspace, timeout_s=5, interval_s=0.01)
        with workspace_scope(424242):
            assert pending_elicitations.count_for(_SID) == 1
        assert pending_elicitations.count_for(_SID) == 0
    finally:
        tracker.reset_for_tests()
