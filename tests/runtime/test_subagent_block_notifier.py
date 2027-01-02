"""Guard parent notifications, answer claims and child-question handoffs."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from omnigent.entities.conversation import Conversation
from omnigent.runtime import pending_elicitations, subagent_block_notifier
from omnigent.runtime.subagent_block_notifier import (
    SubagentBlockNotifier,
    _block_reason,
    _child_label,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)

# Wall-clock ceiling for polling the recording dispatch. The notifier
# hops through ``run_coroutine_threadsafe`` and an escalation sleep, so
# on a loaded 8-worker xdist runner a 1s budget times out spuriously; a
# passing test returns as soon as the dispatch lands regardless.
_WAIT_TIMEOUT_S = 10.0


async def _instant_sleep(_seconds: float) -> None:
    """
    Drop-in for the notifier's ``_sleep`` retry backoff that returns at once.

    Patched in over :func:`omnigent.runtime.subagent_block_notifier._sleep`
    (the module's own helper, not the global ``asyncio.sleep``) so retry tests
    are fast and deterministic with no real wall-clock wait.

    :param _seconds: Ignored backoff duration.
    :returns: None.
    """
    return


def elicitation_armed(notifier: SubagentBlockNotifier, elicitation_id: str) -> bool:
    """
    Report whether ``elicitation_id``'s debounce arm is currently held.

    Read-only assertion accessor: tests drive state changes through the
    public ``observe`` / ``record_publish`` surface and use this only to
    *observe* the resulting arm, never to mutate it. The arm is the
    per-block dedupe slot — held after a confirmed wake, released after a
    resolve or an exhausted-failure.

    :param notifier: The notifier under test.
    :param elicitation_id: Correlation id whose arm to inspect.
    :returns: ``True`` if the id is currently armed (debounced), else
        ``False``.
    """
    with notifier._lock:
        return any(key[1] == elicitation_id for key in notifier._notified)


# Per-test @pytest.mark.asyncio rather than a module marker: the pure
# formatter-helper tests below are sync, and a blanket marker makes
# pytest-asyncio warn about non-async functions carrying it.


@dataclass
class _CapturedWake:
    """
    One captured ``wake_dispatch`` invocation from a notifier test.

    :param parent_id: Parent session id passed to the dispatch.
    :param child_id: ``child.id`` recorded at dispatch time so tests
        don't need to keep a separate handle to the conversation.
    :param notice: The pre-formatted ``[System: …]`` notice text.
    """

    parent_id: str
    child_id: str
    notice: str


class _RecordingDispatch:
    """
    ``WakeDispatch`` test double that records every call.

    Tests assert on :attr:`calls` to verify that the notifier woke the
    correct parent exactly once per block. Pure recording — no HTTP, no
    side effects, so the tests exercise the *observer* logic in
    isolation.

    The default call returns ``True`` (delivery confirmed), matching the
    production contract so the per-block debounce stays armed after a
    successful wake. Error-path behavior is configured per-instance.

    :param fail_with: Optional exception to raise on every call. ``None``
        records the call and returns ``True``. Used by error-path tests.
    """

    def __init__(self, fail_with: BaseException | None = None) -> None:
        self.calls: list[_CapturedWake] = []
        self._fail_with = fail_with

    async def __call__(self, parent_id: str, child: Conversation, notice: str) -> bool:
        """
        Record a wake dispatch (or raise the configured exception).

        :param parent_id: Parent session id.
        :param child: Blocked child conversation.
        :param notice: Notice text the notifier formatted.
        :returns: ``True`` (delivery confirmed) unless configured to raise.
        """
        self.calls.append(
            _CapturedWake(
                parent_id=parent_id,
                child_id=child.id,
                notice=notice,
            )
        )
        if self._fail_with is not None:
            raise self._fail_with
        return True


class _FailThenSucceedDispatch:
    """
    ``WakeDispatch`` stub that fails the first delivery, then succeeds.

    A real stub (not ``MagicMock``) so an unexpected extra call surfaces
    in :attr:`calls` rather than being silently absorbed. Returns ``False``
    (delivery not confirmed) on the first invocation — modelling the
    parent's runner being briefly unroutable during a reconnect — and
    ``True`` on every invocation thereafter.

    :ivar calls: Every recorded invocation, in order.
    """

    def __init__(self) -> None:
        self.calls: list[_CapturedWake] = []

    async def __call__(self, parent_id: str, child: Conversation, notice: str) -> bool:
        """
        Record the call; return ``False`` the first time, ``True`` after.

        :param parent_id: Parent session id.
        :param child: Blocked child conversation.
        :param notice: Notice text the notifier formatted.
        :returns: ``False`` on the first call, ``True`` on later calls.
        """
        self.calls.append(_CapturedWake(parent_id=parent_id, child_id=child.id, notice=notice))
        return len(self.calls) > 1


@pytest_asyncio.fixture
async def conv_store(tmp_path: Path) -> AsyncIterator[SqlAlchemyConversationStore]:
    """
    Per-test SQLite-backed conversation store.

    A real store is used (not a mock) so the notifier exercises the
    same ``get_conversation`` path the Omnigent server uses; a test-only
    in-memory shim could mask a regression in the parent-walk lookup.

    :param tmp_path: Pytest-provided unique temp directory.
    :returns: Configured store backed by a fresh SQLite file.
    """
    db_path = tmp_path / "test.db"
    store = SqlAlchemyConversationStore(f"sqlite:///{db_path}")
    yield store


@pytest.fixture(autouse=True)
def _reset_pending_elicitations() -> None:
    """Drain the pending-elicitations index between tests."""
    pending_elicitations.reset_for_tests()
    yield
    pending_elicitations.reset_for_tests()


@pytest.fixture(autouse=True)
def _instant_escalation(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Skip the escalation grace by default so wake tests stay fast.

    Tests that exercise the grace itself re-patch
    ``subagent_block_notifier._escalation_sleep`` with a gate they control.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    monkeypatch.setattr(subagent_block_notifier, "_escalation_sleep", _instant_sleep)


def _request_event(elicitation_id: str, message: str | None = None) -> dict[str, Any]:
    """
    Build a minimal ``response.elicitation_request`` event dict.

    :param elicitation_id: Correlation id, e.g. ``"elicit_abc"``.
    :param message: Optional human-readable prompt to embed in
        ``params.message`` so tests assert on reason propagation.
    """
    event: dict[str, Any] = {
        "type": "response.elicitation_request",
        "elicitation_id": elicitation_id,
    }
    if message is not None:
        event["params"] = {"mode": "form", "message": message}
    return event


def _resolved_event(
    elicitation_id: str, action: str | None = None, reason: str | None = None
) -> dict[str, Any]:
    """Build a ``response.elicitation_resolved`` event dict."""
    event: dict[str, Any] = {
        "type": "response.elicitation_resolved",
        "elicitation_id": elicitation_id,
    }
    if action is not None:
        event["action"] = action
    if reason is not None:
        event["reason"] = reason
    return event


async def _wait_for_calls(
    dispatch: _RecordingDispatch, expected: int, timeout_s: float = _WAIT_TIMEOUT_S
) -> None:
    """
    Spin until ``dispatch.calls`` has at least ``expected`` entries.

    The notifier hands work to the loop via
    ``asyncio.run_coroutine_threadsafe``, so the assertion can't be
    immediate after :meth:`observe`. ``asyncio.sleep(0)`` yields control
    once per iteration so scheduled coroutines run.

    :param dispatch: Recording dispatch to poll.
    :param expected: Minimum number of calls to wait for.
    :param timeout_s: Hard ceiling so a stuck test fails loudly rather
        than hanging forever; defaults to ``_WAIT_TIMEOUT_S``.
    """
    deadline = asyncio.get_event_loop().time() + timeout_s
    while len(dispatch.calls) < expected:
        if asyncio.get_event_loop().time() >= deadline:
            raise AssertionError(
                f"timed out waiting for {expected} wake dispatch(es); got {len(dispatch.calls)}"
            )
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_observe_wakes_immediate_parent_for_blocked_child(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    A child elicitation request triggers exactly one wake on its parent.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:auth-fix", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    notifier.observe(
        child.id,
        _request_event("elicit_first", message="Codex wants to run 'date'"),
    )
    await _wait_for_calls(dispatch, expected=1)

    # Exactly one dispatch — the immediate parent is the wake target,
    # and the notice carries the agent label + prompt reason so the
    # parent agent can decide what to do without re-fetching.
    assert len(dispatch.calls) == 1
    call = dispatch.calls[0]
    assert call.parent_id == parent.id
    assert call.child_id == child.id
    assert "codex/auth-fix" in call.notice
    assert "Codex wants to run 'date'" in call.notice
    assert call.notice.startswith("[System:")


@pytest.mark.asyncio
async def test_observe_no_op_for_top_level_session(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    A top-level session's elicitation does not fire a wake.
    """
    top = conv_store.create_conversation(kind="default", title="root")
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    notifier.observe(top.id, _request_event("elicit_top"))
    # Yield so any spurious scheduled wake can fire before we assert empty.
    # Without the parent_conversation_id gate this would record 1 call.
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert dispatch.calls == []


@pytest.mark.asyncio
async def test_observe_debounces_repeated_publishes_of_same_id(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    Re-publishing the same elicitation_id wakes the parent only once.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:dup", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    notifier.observe(child.id, _request_event("elicit_dup"))
    notifier.observe(child.id, _request_event("elicit_dup"))
    notifier.observe(child.id, _request_event("elicit_dup"))
    await _wait_for_calls(dispatch, expected=1)
    # Yield a couple more times to give any duplicate dispatch a chance
    # to fire — if the debounce is missing, this surfaces it.
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    # 1, not 3: the de-dupe is what stops a fan-out's worth of repeated
    # publishes (e.g. on a reconnect that re-emits the same id) from
    # spamming the parent's chat with identical wake notices.
    assert len(dispatch.calls) == 1


@pytest.mark.asyncio
async def test_observe_re_arms_after_resolved_event(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    Resolving the block lets a future block of the same id wake again.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:rearm", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    notifier.observe(child.id, _request_event("elicit_one"))
    await _wait_for_calls(dispatch, expected=1)
    notifier.observe(child.id, _resolved_event("elicit_one"))
    # A re-block supersedes the old resolution before its notice is delivered.
    notifier.observe(child.id, _request_event("elicit_one"))
    await _wait_for_calls(dispatch, expected=2)
    assert all("blocked awaiting human approval" in call.notice for call in dispatch.calls)

    notifier.observe(child.id, _resolved_event("elicit_one", "decline"))
    await _wait_for_calls(dispatch, expected=3)
    assert "action: decline" in dispatch.calls[-1].notice
    assert not elicitation_armed(notifier, "elicit_one")
    notifier.close()


@pytest.mark.asyncio
async def test_resolution_requires_the_arming_conversation(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(kind="sub_agent", parent_conversation_id=parent.id)
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_running_loop(),
    )
    try:
        notifier.observe(child.id, _request_event("elicit_one"))
        await _wait_for_calls(dispatch, expected=1)

        notifier.observe(parent.id, _resolved_event("elicit_one", "accept"))
        assert elicitation_armed(notifier, "elicit_one")
        assert not notifier._resolution_signals[(child.id, "elicit_one")].is_set()

        notifier.observe(child.id, _resolved_event("elicit_one", "decline"))
        await _wait_for_calls(dispatch, expected=2)
        assert not elicitation_armed(notifier, "elicit_one")
        assert "action: decline" in dispatch.calls[-1].notice
        assert dispatch.calls[-1].parent_id == parent.id
    finally:
        notifier.close()


@pytest.mark.asyncio
async def test_resolution_without_an_armed_request_is_ignored(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_running_loop(),
    )
    notifier.observe("conversation", _resolved_event("elicit_unarmed", "accept"))
    assert not elicitation_armed(notifier, "elicit_unarmed")
    assert dispatch.calls == []


@pytest.mark.asyncio
async def test_equal_elicitation_ids_keep_independent_parent_notifications(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    parents = [conv_store.create_conversation(title=title) for title in ("first", "second")]
    children = [
        conv_store.create_conversation(kind="sub_agent", parent_conversation_id=parent.id)
        for parent in parents
    ]
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(conv_store, dispatch, asyncio.get_running_loop())
    try:
        for child in children:
            notifier.observe(child.id, _request_event("shared_id"))
        await _wait_for_calls(dispatch, expected=2)
        assert {call.parent_id for call in dispatch.calls} == {parent.id for parent in parents}

        notifier.observe(children[0].id, _resolved_event("shared_id", "decline"))
        await _wait_for_calls(dispatch, expected=3)
        assert dispatch.calls[-1].parent_id == parents[0].id
        assert "action: decline" in dispatch.calls[-1].notice
        assert elicitation_armed(notifier, "shared_id")

        notifier.observe(children[1].id, _resolved_event("shared_id", "accept"))
        await _wait_for_calls(dispatch, expected=4)
        assert dispatch.calls[-1].parent_id == parents[1].id
        assert "action: accept" in dispatch.calls[-1].notice
        assert not elicitation_armed(notifier, "shared_id")
    finally:
        notifier.close()


class _GatedEscalation:
    """
    Escalation-sleep stand-in the test opens explicitly.

    Patched over ``subagent_block_notifier._escalation_sleep`` so the
    grace window is a deterministic gate instead of wall-clock time:
    handlers park on :meth:`__call__` until the test calls
    :meth:`release`.

    :ivar entered: Count of handlers that reached the grace, so tests
        can assert the handler is parked before acting.
    """

    def __init__(self) -> None:
        self._gate = asyncio.Event()
        self.entered = 0

    async def __call__(self, _seconds: float) -> None:
        """
        Park until the test releases the gate.

        :param _seconds: Ignored grace duration.
        :returns: None.
        """
        self.entered += 1
        await self._gate.wait()

    def release(self) -> None:
        """
        Open the gate for every parked (and future) handler.

        :returns: None.
        """
        self._gate.set()


@pytest.mark.asyncio
async def test_resolve_during_escalation_grace_suppresses_wake(
    conv_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A block answered within the escalation grace never wakes the parent.

    This is the attended-web case the grace exists for: the approval card
    is mirrored into the parent chat the moment the block publishes, so a
    human answering it promptly should leave the parent conversation
    untouched — no ``[System: …]`` block notice, no resolution notice.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="claude_code:quiz", parent_conversation_id=parent.id
    )
    gate = _GatedEscalation()
    monkeypatch.setattr(subagent_block_notifier, "_escalation_sleep", gate)
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    notifier.observe(child.id, _request_event("elicit_attended"))
    # Wait until the handler is parked in the grace, then resolve.
    deadline = asyncio.get_event_loop().time() + _WAIT_TIMEOUT_S
    while gate.entered < 1:
        assert asyncio.get_event_loop().time() < deadline, "handler never reached the grace"
        await asyncio.sleep(0)
    notifier.observe(child.id, _resolved_event("elicit_attended"))
    gate.release()
    # Drain so a wrongly-surviving wake would land before the assertion.
    for _ in range(10):
        await asyncio.sleep(0)

    # Zero dispatches: the post-grace arm re-check saw the resolve and
    # bailed. 1 here means the grace check regressed and attended users
    # get the redundant block notice again.
    assert dispatch.calls == []
    assert not elicitation_armed(notifier, "elicit_attended")


@pytest.mark.asyncio
async def test_wake_fires_only_after_escalation_grace(
    conv_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An unanswered block wakes the parent only once the grace elapses.

    Pins both halves of the escalation contract: no dispatch while the
    grace is pending (the mirrored card is the surface), and the wake —
    pointing at that mirrored prompt — once it expires unanswered.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="claude_code:idle", parent_conversation_id=parent.id
    )
    gate = _GatedEscalation()
    monkeypatch.setattr(subagent_block_notifier, "_escalation_sleep", gate)
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    notifier.observe(child.id, _request_event("elicit_idle", message="Run rm -rf?"))
    deadline = asyncio.get_event_loop().time() + _WAIT_TIMEOUT_S
    while gate.entered < 1:
        assert asyncio.get_event_loop().time() < deadline, "handler never reached the grace"
        await asyncio.sleep(0)
    # Parked in the grace: nothing may have been dispatched yet.
    assert dispatch.calls == []

    gate.release()
    await _wait_for_calls(dispatch, expected=1)

    assert len(dispatch.calls) == 1
    call = dispatch.calls[0]
    assert call.parent_id == parent.id
    # The notice tells the parent the human-facing prompt already exists
    # (mirrored card) so it doesn't direct the user somewhere else.
    assert "mirrored into this conversation" in call.notice
    assert "Run rm -rf?" in call.notice


@pytest.mark.asyncio
async def test_resolution_notice_follows_delivered_wake(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    Resolving a block the parent was woken for sends a resolution notice.

    This is the dangling-parent bug: the parent narrates the block notice
    (offering to relay answers), the human answers the mirrored card
    directly, and without the follow-up the parent waits forever on a
    conversation thread nobody will continue.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="claude_code:geo", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    notifier.observe(child.id, _request_event("elicit_geo"))
    await _wait_for_calls(dispatch, expected=1)
    notifier.observe(child.id, _resolved_event("elicit_geo"))
    await _wait_for_calls(dispatch, expected=2)

    # Second dispatch is the resolution notice, to the same parent. 1
    # call total means the resolve signal never reached the waiting
    # handler and the parent stays dangling on the block notice.
    assert len(dispatch.calls) == 2
    resolution = dispatch.calls[1]
    assert resolution.parent_id == parent.id
    assert "claude_code/geo" in resolution.notice
    assert "has been resolved" in resolution.notice
    assert "result will arrive in your inbox" in resolution.notice
    # Arm released: a later re-block of the same id can wake again.
    assert not elicitation_armed(notifier, "elicit_geo")


@pytest.mark.asyncio
async def test_resolution_notice_states_decline_verdict(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    A declined block's resolution notice names the decline verbatim.

    The fabricated-approval bug: the gate was DECLINED but a bare
    "resolved" notice let the parent agent narrate "Approved" into the
    durable transcript. The verdict must ride the notice itself, in
    words an agent cannot misread.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:gate", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    notifier.observe(child.id, _request_event("elicit_shell"))
    await _wait_for_calls(dispatch, expected=1)
    notifier.observe(child.id, _resolved_event("elicit_shell", action="decline"))
    await _wait_for_calls(dispatch, expected=2)

    resolution = dispatch.calls[1]
    assert "(action: decline — NOT approved)" in resolution.notice


@pytest.mark.asyncio
async def test_resolution_notice_states_accept_verdict(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    An accepted block's resolution notice records the acceptance.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:ok", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    notifier.observe(child.id, _request_event("elicit_ok"))
    await _wait_for_calls(dispatch, expected=1)
    notifier.observe(child.id, _resolved_event("elicit_ok", action="accept"))
    await _wait_for_calls(dispatch, expected=2)

    resolution = dispatch.calls[1]
    assert "(action: accept)" in resolution.notice
    assert "NOT approved" not in resolution.notice


@pytest.mark.asyncio
async def test_resolution_notice_without_verdict_says_not_approved(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    A resolution with no recorded verdict cannot be read as approval.

    Timeouts, severed waits, and older runners publish resolved events
    without ``action``; the notice must state the fail-closed reading
    instead of leaving the agent to guess — silence here is exactly how
    the fabricated narration happened. A malformed action value is
    treated the same way as a missing one.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:no-verdict", parent_conversation_id=parent.id
    )
    for action in (None, "maybe"):
        dispatch = _RecordingDispatch()
        notifier = SubagentBlockNotifier(
            conversation_store=conv_store,
            wake_dispatch=dispatch,
            loop=asyncio.get_event_loop(),
        )
        elicitation_id = "elicit_no_verdict" if action is None else "elicit_bad_verdict"

        notifier.observe(child.id, _request_event(elicitation_id))
        await _wait_for_calls(dispatch, expected=1)
        notifier.observe(child.id, _resolved_event(elicitation_id, action=action))
        await _wait_for_calls(dispatch, expected=2)

        resolution = dispatch.calls[1]
        assert "no human verdict recorded" in resolution.notice
        assert "NOT approved" in resolution.notice


@pytest.mark.asyncio
async def test_unanswered_resolution_does_not_claim_the_child_is_continuing(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    A wait that ended with nobody answering must not read as "still running".

    Stopping a claude-native child kills the harness holding its permission
    prompt, so the server clears the wait with ``reason="unanswered"`` and no
    verdict. The generic notice would then tell the parent the sub-agent "is
    continuing" and that its result is still coming, so an orchestrator waits
    on a process that is already gone.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="claude_code:stopped", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    notifier.observe(child.id, _request_event("elicit_stopped"))
    await _wait_for_calls(dispatch, expected=1)
    notifier.observe(child.id, _resolved_event("elicit_stopped", reason="unanswered"))
    await _wait_for_calls(dispatch, expected=2)

    resolution = dispatch.calls[1]
    assert resolution.parent_id == parent.id
    assert "claude_code/stopped" in resolution.notice
    # The three claims the generic notice makes, none of which hold here.
    assert "it is continuing" not in resolution.notice
    assert "result will arrive in your inbox" not in resolution.notice
    assert "nobody answered it" in resolution.notice
    assert "NOT approved" in resolution.notice
    assert "sys_session_get_info" in resolution.notice


@pytest.mark.asyncio
async def test_unanswered_reason_does_not_override_a_recorded_verdict(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """A verdict still wins: an answered prompt keeps the continuing wording.

    Guards the narrow branch from swallowing the common path, where a
    resolution can carry both a verdict and a bookkeeping reason.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:answered", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    notifier.observe(child.id, _request_event("elicit_answered"))
    await _wait_for_calls(dispatch, expected=1)
    notifier.observe(
        child.id, _resolved_event("elicit_answered", action="accept", reason="unanswered")
    )
    await _wait_for_calls(dispatch, expected=2)

    resolution = dispatch.calls[1]
    assert "action: accept" in resolution.notice
    assert "it is continuing" in resolution.notice


class _ResolveDuringDispatch:
    """
    Dispatch double that resolves the block while its wake is in flight.

    Models the human answering the mirrored card in the instant the block
    notice is being delivered — the tightest race against the resolution
    signal. Real stub (not MagicMock) so unexpected extra calls surface.

    :ivar calls: Every recorded invocation, in order.
    :ivar notifier: Set by the test after construction (the double needs
        the notifier to inject the resolve).
    :ivar child_session_id: Session id to publish the resolve on.
    :ivar elicitation_id: Correlation id to resolve.
    """

    def __init__(self) -> None:
        self.calls: list[_CapturedWake] = []
        self.notifier: SubagentBlockNotifier | None = None
        self.child_session_id: str | None = None
        self.elicitation_id: str | None = None

    async def __call__(self, parent_id: str, child: Conversation, notice: str) -> bool:
        """
        Record the call; on the first (block) delivery, inject the resolve.

        :param parent_id: Parent session id.
        :param child: Blocked child conversation.
        :param notice: Notice text the notifier formatted.
        :returns: ``True`` (delivery confirmed).
        """
        self.calls.append(_CapturedWake(parent_id=parent_id, child_id=child.id, notice=notice))
        if len(self.calls) == 1:
            assert self.notifier is not None
            assert self.child_session_id is not None
            assert self.elicitation_id is not None
            self.notifier.observe(self.child_session_id, _resolved_event(self.elicitation_id))
        return True


@pytest.mark.asyncio
async def test_resolve_racing_inflight_wake_still_sends_resolution_notice(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    A resolve landing while the block notice is mid-delivery is not lost.

    The handler registers its resolve signal BEFORE dispatching; if it
    registered after, a resolve arriving during the dispatch would find
    no signal and the delivered block notice would dangle forever.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:race-resolve", parent_conversation_id=parent.id
    )
    dispatch = _ResolveDuringDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )
    dispatch.notifier = notifier
    dispatch.child_session_id = child.id
    dispatch.elicitation_id = "elicit_midflight"

    notifier.observe(child.id, _request_event("elicit_midflight"))
    deadline = asyncio.get_event_loop().time() + _WAIT_TIMEOUT_S
    while len(dispatch.calls) < 2:
        assert asyncio.get_event_loop().time() < deadline, (
            f"expected the resolution notice to follow the raced block wake; "
            f"got {len(dispatch.calls)} call(s)"
        )
        await asyncio.sleep(0)

    # Block notice + resolution notice, despite the resolve landing
    # inside the block dispatch itself.
    assert len(dispatch.calls) == 2
    assert "blocked awaiting human approval" in dispatch.calls[0].notice
    assert "has been resolved" in dispatch.calls[1].notice


@pytest.mark.asyncio
async def test_no_resolution_notice_after_failed_wake(
    conv_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A block whose wake never delivered gets no resolution notice.

    The resolution notice exists to close the loop on a notice the parent
    actually received; sending one after an exhausted delivery failure
    would reference a block notice that never landed.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:fail", parent_conversation_id=parent.id
    )
    monkeypatch.setattr(subagent_block_notifier, "_sleep", _instant_sleep)
    dispatch = _RecordingDispatch(fail_with=RuntimeError("runner unroutable"))
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    notifier.observe(child.id, _request_event("elicit_fail"))
    # 3 = 1 attempt + 2 retries, all raising; then the arm is released.
    await _wait_for_calls(dispatch, expected=3)
    deadline = asyncio.get_event_loop().time() + _WAIT_TIMEOUT_S
    while elicitation_armed(notifier, "elicit_fail"):
        assert asyncio.get_event_loop().time() < deadline, "arm never released after failure"
        await asyncio.sleep(0)

    notifier.observe(child.id, _resolved_event("elicit_fail"))
    for _ in range(10):
        await asyncio.sleep(0)

    # Still exactly the 3 failed block attempts — no resolution notice
    # was dispatched for a wake that never reached the parent.
    assert len(dispatch.calls) == 3
    assert all("has been resolved" not in call.notice for call in dispatch.calls)


@pytest.mark.asyncio
async def test_observe_distinct_ids_each_fire_once(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    Two distinct blocks on the same child each wake the parent once.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:multi", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    notifier.observe(child.id, _request_event("elicit_a", message="approve A"))
    notifier.observe(child.id, _request_event("elicit_b", message="approve B"))
    await _wait_for_calls(dispatch, expected=2)

    # Per-id debounce: a multi-step approval chain surfaces each step.
    # 1 instead of 2 would mean both ids shared one slot. Differing reason
    # text proves each prompt came through with its own payload.
    assert len(dispatch.calls) == 2
    notices = {call.notice for call in dispatch.calls}
    assert any("approve A" in n for n in notices)
    assert any("approve B" in n for n in notices)


@pytest.mark.asyncio
async def test_observe_ignores_non_blocking_request(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    A child's non-blocking question does not wake the parent, since the child keeps working.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:async", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )
    question = _request_event("elicit_question", message="Codex needs input")
    question["params"]["is_blocking"] = False

    notifier.observe(child.id, question)
    assert not elicitation_armed(notifier, "elicit_question")
    notifier.observe(child.id, _request_event("elicit_approval", message="approve B"))
    await _wait_for_calls(dispatch, expected=1)

    assert len(dispatch.calls) == 1
    assert "approve B" in dispatch.calls[0].notice


@pytest.mark.asyncio
async def test_observe_wake_targets_only_recorded_parent_not_other_trees(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    Multi-user safety: a block wakes ONLY its own recorded parent.

    Sub-agents inherit their parent's owner, so resolving the wake
    target purely from ``parent_conversation_id`` keeps every wake
    inside one owner's tree. This builds two independent trees (standing
    in for two users) and proves a block in tree A dispatches solely to
    tree A's parent — never to tree B's parent or any other session. A
    regression that broadcast the prompt or mis-resolved the parent (the
    cross-user leak reviewers flagged on the stream-mirror
    approach) would surface here as an extra or wrong dispatch target.
    """
    parent_a = conv_store.create_conversation(kind="default", title="alice-root")
    child_a = conv_store.create_conversation(
        kind="sub_agent", title="codex:a", parent_conversation_id=parent_a.id
    )
    parent_b = conv_store.create_conversation(kind="default", title="bob-root")
    conv_store.create_conversation(
        kind="sub_agent", title="codex:b", parent_conversation_id=parent_b.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    notifier.observe(child_a.id, _request_event("elicit_tree_a"))
    await _wait_for_calls(dispatch, expected=1)
    # Yield so any stray second dispatch (e.g. a broadcast bug) surfaces
    # before we assert the single-target invariant.
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    # Exactly one dispatch, to tree A's parent only. parent_b must never
    # be a target: the wake follows the recorded parent link and cannot
    # cross into another owner's tree.
    assert len(dispatch.calls) == 1
    assert dispatch.calls[0].parent_id == parent_a.id
    assert all(call.parent_id != parent_b.id for call in dispatch.calls)


@pytest.mark.asyncio
async def test_observe_ignores_non_elicitation_events(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    Other event types on the publish path do not wake.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:noise", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    notifier.observe(child.id, {"type": "response.output_text.delta", "delta": "hi"})
    notifier.observe(child.id, {"type": "session.status", "status": "running"})
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    # No wake for non-elicitation events — the observer is on the hot
    # publish path and must filter cleanly. A stray wake here would
    # spam the parent on every text delta.
    assert dispatch.calls == []


@pytest.mark.asyncio
async def test_observe_retries_then_releases_arm_when_dispatch_raises(
    conv_store: SqlAlchemyConversationStore,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A dispatch that always raises is retried, logged, and releases the arm.

    The publish path must not crash (the exception is caught inside the
    handler, not propagated back into ``observe``). A raising dispatch is a
    failed delivery: it is retried up to the bounded ceiling, each failure is
    logged with its traceback, and after exhaustion the per-block arm is
    released so the block is not silenced forever.
    """
    # No-op the retry backoff so the test is fast and deterministic (rule 14:
    # patch the module's own _sleep helper, never the global asyncio.sleep).
    monkeypatch.setattr(subagent_block_notifier, "_sleep", _instant_sleep, raising=True)
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:fail", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch(fail_with=RuntimeError("transport down"))
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    expected_attempts = 1 + subagent_block_notifier._WAKE_RETRIES
    with caplog.at_level(logging.WARNING, logger="omnigent.runtime.subagent_block_notifier"):
        notifier.observe(child.id, _request_event("elicit_fail"))
        await _wait_for_calls(dispatch, expected=expected_attempts)
        # Yield so the handler unwinds (final release + summary log) after the
        # last failing attempt completes.
        for _ in range(5):
            await asyncio.sleep(0)

    # Every attempt ran (1 initial + the retries): the exception was caught and
    # retried, never propagated back through observe() — if it had, it would
    # break every other consumer on the record_publish publish path.
    assert len(dispatch.calls) == expected_attempts
    # Each raising attempt was logged with its traceback — a non-transport
    # failure (a bug, a store error) must be debuggable, not silently dropped.
    raise_logs = [r for r in caplog.records if "wake dispatch raised" in r.getMessage()]
    assert len(raise_logs) == expected_attempts
    assert all(r.exc_info is not None for r in raise_logs)
    assert isinstance(raise_logs[0].exc_info[1], RuntimeError)
    # Arm released after exhaustion: an always-failing delivery must NOT leave
    # the block permanently debounced — a non-empty set here means a later
    # re-publish would be silently dropped (the exact regression this guards against).
    assert elicitation_armed(notifier, "elicit_fail") is False


@pytest.mark.asyncio
async def test_failed_dispatch_releases_arm_so_republish_re_fires(
    conv_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A failed wake releases the arm; the next publish of that id re-dispatches.

    This is the regression guard. The parent's runner is briefly
    unroutable exactly when a child blocks (reconnect/relaunch), so the first
    wake dispatch returns ``False`` (not delivered). The notifier must then
    *release* the per-block debounce arm so that when the same elicitation is
    published again (the SSE chokepoint re-emits it, or the next poll re-fires
    it) the wake is re-attempted — and this time the runner is back, so the
    dispatch succeeds and the parent is finally told.

    Drives everything through the production publish vehicle
    (``record_publish`` → registered observer → notifier) and asserts only on
    observable state: the dispatch call log and the arm. With the fix reverted
    (arm armed before scheduling, never released on failure), the first failed
    dispatch leaves the arm stuck, the second ``record_publish`` is debounced
    away, ``dispatch.calls`` stays at length 1, and this test goes red.
    """
    # _WAKE_RETRIES = 0 isolates the *re-publish re-fire* path from the
    # in-handler retry (separately covered above): each publish makes exactly
    # one dispatch attempt, so call #1 is the failed block and call #2 is the
    # re-publish. _sleep is also stubbed defensively in case the ceiling moves.
    monkeypatch.setattr(subagent_block_notifier, "_WAKE_RETRIES", 0, raising=True)
    monkeypatch.setattr(subagent_block_notifier, "_sleep", _instant_sleep, raising=True)

    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:retry", parent_conversation_id=parent.id
    )
    dispatch = _FailThenSucceedDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )
    pending_elicitations.set_elicitation_observer(notifier.observe)

    event = _request_event("elicit_retry", message="Codex wants to run 'git fetch'")

    # First publish: runner unroutable → dispatch returns False.
    pending_elicitations.record_publish(child.id, event)
    await _wait_for_calls(dispatch, expected=1)
    # Yield so handle_request unwinds and releases the arm after the failure.
    for _ in range(5):
        await asyncio.sleep(0)

    # The failed delivery was attempted exactly once so far, against the parent.
    # A different count would mean the single-attempt assumption (_WAKE_RETRIES=0)
    # broke and the rest of the test no longer isolates the re-publish path.
    assert len(dispatch.calls) == 1
    assert dispatch.calls[0].parent_id == parent.id
    # THE FIX: the arm was released after the failed dispatch. If it were still
    # held (the bug), the re-publish below would be debounced and never re-fire.
    assert elicitation_armed(notifier, "elicit_retry") is False

    # Re-publish the SAME elicitation id (runner has since rebound). Because the
    # arm was released, this is NOT debounced — it schedules a fresh wake.
    pending_elicitations.record_publish(child.id, event)
    await _wait_for_calls(dispatch, expected=2)
    for _ in range(5):
        await asyncio.sleep(0)

    # Re-dispatched: 2, not 1. A stuck arm (reverted fix) would debounce the
    # re-publish and leave this at 1 — the parent never learns of the block.
    assert len(dispatch.calls) == 2
    assert dispatch.calls[1].parent_id == parent.id
    # The redelivered notice still names the child + carries the approval
    # reason — proving the re-fire carried the real payload, not an empty wake.
    assert "codex/retry" in dispatch.calls[1].notice
    assert "git fetch" in dispatch.calls[1].notice
    # Arm now HELD: the second dispatch confirmed delivery (returned True), so
    # the success debounce is intact — a third publish of this id would be
    # suppressed. This proves the release is failure-specific, not unconditional.
    assert elicitation_armed(notifier, "elicit_retry") is True


@pytest.mark.asyncio
async def test_handle_request_skips_stale_wake_when_block_resolved(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    The handler re-checks the debounce slot and skips a now-stale wake.

    Models the race where a block resolves while the (off-loop) parent
    lookup is in flight: ``observe`` arms the slot on the request and clears
    it on the resolve — both synchronously on the publish path — and only
    then does the scheduled handler run. ``handle_request`` is awaited
    directly here (it is the notifier's public entry point for one request)
    so the assertion does not depend on loop-scheduling timing: with the
    slot already cleared, the handler must not wake the parent for a block
    that no longer exists.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:race", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )
    event = _request_event("elicit_race")

    # Arm the slot as a real request would, then clear it as its resolve
    # would — both synchronous, with no await between, so the resolve
    # deterministically lands before the handler proceeds.
    notifier.observe(child.id, event)
    notifier.observe(child.id, _resolved_event("elicit_race"))

    # Drive the handler to completion directly — deterministic, no reliance
    # on how many loop turns the auto-scheduled handler's lookup takes.
    await notifier.handle_request(child.id, event)
    # Drain the handler observe() auto-scheduled; it sees the same cleared
    # slot and likewise skips (so it never adds a call either).
    for _ in range(5):
        await asyncio.sleep(0)

    # Zero wakes: the handler's re-check saw the cleared slot and skipped.
    # Without that re-check the stale wake would fire — 1, not 0. (Re-arm
    # after resolve is covered by test_observe_re_arms_after_resolved_event.)
    assert dispatch.calls == []


@pytest.mark.asyncio
async def test_observe_no_op_when_child_conversation_missing(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    A request for an unknown conversation id is silently ignored.
    """
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    notifier.observe("1d0b12236c77f69f5073a53583de1a3f", _request_event("elicit_ghost"))
    # Yield a few times to surface any dispatch that might fire from a
    # mis-handled missing-conv case.
    for _ in range(4):
        await asyncio.sleep(0)

    # Cleanly absorbed: no wake, no exception. A KeyError or AttributeError
    # here would be a regression in the get_conversation None-guard.
    assert dispatch.calls == []


@pytest.mark.asyncio
async def test_observe_ignores_invalid_elicitation_id(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """
    A malformed elicitation_id is dropped without a wake.
    """
    parent = conv_store.create_conversation(kind="default", title="parent")
    child = conv_store.create_conversation(
        kind="sub_agent", title="codex:badid", parent_conversation_id=parent.id
    )
    dispatch = _RecordingDispatch()
    notifier = SubagentBlockNotifier(
        conversation_store=conv_store,
        wake_dispatch=dispatch,
        loop=asyncio.get_event_loop(),
    )

    # Empty id and non-string id are both invalid.
    notifier.observe(child.id, {"type": "response.elicitation_request", "elicitation_id": ""})
    notifier.observe(child.id, {"type": "response.elicitation_request", "elicitation_id": None})
    for _ in range(4):
        await asyncio.sleep(0)

    # Without a usable id, the debounce can never be cleared by a
    # later resolved event — so the safe path is not to wake at all.
    assert dispatch.calls == []


def test_block_reason_truncates_long_messages() -> None:
    """
    The reason echoed into the notice is bounded so a verbose prompt
    cannot bloat the parent's wake message.
    """
    long_msg = "x" * 500
    event = {
        "type": "response.elicitation_request",
        "elicitation_id": "elicit_long",
        "params": {"message": long_msg},
    }
    reason = _block_reason(event)
    assert reason is not None
    # 200-char ceiling per ``_REASON_MAX_CHARS``; ellipsis sentinel
    # signals that the reason was truncated rather than complete.
    assert len(reason) <= 200
    assert reason.endswith("…")


def test_block_reason_returns_none_for_missing_message() -> None:
    """
    An event with no ``params.message`` projects to ``None`` so the
    notice falls back to its message-less form.
    """
    assert _block_reason({"type": "response.elicitation_request"}) is None
    assert _block_reason({"params": {}}) is None
    assert _block_reason({"params": {"message": "   "}}) is None


def _make_conv(*, id: str, title: str | None) -> Conversation:
    """
    Build a minimal :class:`Conversation` for the label projector tests.

    The ``Conversation`` dataclass requires ``created_at`` /
    ``updated_at`` / ``root_conversation_id`` so this helper supplies
    plausible values for the ones the projector doesn't read.

    :param id: Conversation id, e.g. ``"8af356d908005a65f872c246158c6293"``.
    :param title: Title to project, e.g. ``"codex:auth-refactor"`` or
        ``None``.
    :returns: A :class:`Conversation`.
    """
    return Conversation(
        id=id,
        created_at=0,
        updated_at=0,
        root_conversation_id=id,
        title=title,
        kind="sub_agent",
        agent_id="d7a89f58205a70539a16fa4b7bd06270",
        labels={},
    )


def test_child_label_handles_named_subagent_title() -> None:
    """
    A standard ``"<agent>:<title>"`` titles project to ``"<agent>/<title>"``.
    """
    conv = _make_conv(id="8af356d908005a65f872c246158c6293", title="codex:auth-refactor")
    assert _child_label(conv) == "codex/auth-refactor"


def test_child_label_strips_only_the_rows_own_closed_suffix() -> None:
    """
    The legacy ``:closed:<id>`` tombstone is dropped from the label, while
    ``:closed:`` inside a user-chosen title is kept as ordinary text.
    """
    closed_id = "8af356d908005a65f872c246158c6293"
    closed = _make_conv(id=closed_id, title=f"codex:auth-refactor:closed:{closed_id}")
    assert _child_label(closed) == "codex/auth-refactor"

    renamed = _make_conv(
        id="fd996830e1375c7af31f7164fdab4de0", title="codex:notes about a :closed: door"
    )
    assert _child_label(renamed) == "codex/notes about a :closed: door"


def test_child_label_falls_back_to_id_for_titleless_session() -> None:
    """
    A conversation with no title labels by id so the notice always
    names something the parent agent can act on.
    """
    conv = _make_conv(id="fd996830e1375c7af31f7164fdab4de0", title="")
    assert _child_label(conv) == "fd996830e1375c7af31f7164fdab4de0"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [
        "answer",
        "pass_up",
        "expired",
        "disabled",
        "human",
        "unanswered",
        "overlapping",
        "resolved_during_forward",
        "answering_cancelled",
        "answering_replaced",
        "legacy_parent",
        "ancestor_failure",
        "worker_unanswered",
        "replaced_during_cancel",
        "rejected_claim",
        "rejected_claim_during_release",
    ],
)
async def test_child_question_handoff_first_transition_wins(db_uri: str, outcome: str) -> None:
    import time

    from omnigent.server.child_questions import _handoffs, finish_child_question
    from omnigent.server.routes._sessions.orchestration import _resolve_elicitation
    from tests._helpers.child_questions import question_event, question_family

    answer_gate = (
        asyncio.Event() if outcome in ("overlapping", "resolved_during_forward") else None
    )
    delivery_gate = asyncio.Event() if outcome == "replaced_during_cancel" else None
    delivery_cancelled = asyncio.Event()
    delivery_cancel_gate = asyncio.Event()
    async with question_family(
        db_uri,
        "claude-native",
        answer_gate=answer_gate,
        parent_answerable_questions=outcome != "legacy_parent",
        delivery_gate=delivery_gate,
        delivery_cancelled=delivery_cancelled,
        delivery_cancel_gate=delivery_cancel_gate if delivery_gate is not None else None,
    ) as family:
        event = question_event("claude-native", "Color?", ["Blue"])
        hook_payload: dict[str, Any] | None = None
        if outcome == "rejected_claim_during_release":
            from tests.server.integration.test_sessions_elicitation_resolve_url import (
                _claude_ask_user_question_payload,
                _park_permission_hook_on,
            )

            hook_payload = _claude_ask_user_question_payload()
            hook_payload["_omnigent_elicitation_id"] = "elicit_claude_" + "1" * 32
            hook_payload["tool_input"]["questions"][0]["question"] = "Color?"
            hook, event = await _park_permission_hook_on(
                family.client, family.child_id, family.parent_id, payload=hook_payload
            )
            try:
                await asyncio.wait_for(family.delivered.wait(), 5)
            finally:
                hook.cancel()
                await asyncio.gather(hook, return_exceptions=True)
        elif delivery_gate is not None:
            from omnigent.runtime import session_stream
            from omnigent.server.child_questions import schedule_child_question

            session_stream.publish(family.child_id, event)
            registration = schedule_child_question(
                family.child_id, event, "claude-native", family.store, None
            )
            assert registration is not None
            await asyncio.wait_for(family.delivered.wait(), 5)
        else:
            await family.offer(event, "claude-native")
        elicitation_id = event["elicitation_id"]
        handoff = _handoffs[(family.child_id, elicitation_id)]
        if outcome != "rejected_claim_during_release":
            await family.offer(event, "claude-native")
        assert len(family.deliveries) == 1
        assert family.deliveries[-1]["parent_deadline"] == handoff.deadline
        verdict = {
            "elicitation_id": elicitation_id,
            "action": "accept",
            "content": {"Color?": "Green"},
        }
        if outcome in ("answering_cancelled", "answering_replaced"):
            from omnigent.runtime import session_stream
            from omnigent.server.child_questions import _transition, claim_question_resolution

            assert _transition(handoff, "answering") is None
            session_stream.publish(family.child_id, _resolved_event("question", "accept"))
            assert handoff.delivery_observed
            if outcome == "answering_cancelled":
                session_stream.publish(
                    family.child_id, {**_resolved_event("question"), "reason": "unanswered"}
                )
            else:
                await family.offer(
                    question_event("claude-native", "Shape?", ["Circle"]), "claude-native"
                )
            assert (
                claim_question_resolution(
                    family.child_id, "question", handoff.generation, verdict, commit=False
                )
                is False
            )
            return
        if outcome == "rejected_claim_during_release":
            import threading

            from omnigent.errors import OmnigentError
            from omnigent.runtime import session_stream
            from omnigent.server._elicitation_registry import (
                _harness_pre_resolved_elicitations,
                _PreResolvedHarnessElicitation,
            )
            from omnigent.server.child_questions import _transition
            from omnigent.server.schemas import ElicitationResult
            from tests._helpers.polling import poll_until_async

            entered, resume = threading.Event(), threading.Event()

            class HeldReleaseParams(dict[str, Any]):
                def pop(self, key: str, default: Any = None) -> Any:
                    if key == "assigned_parent":
                        entered.set()
                        assert resume.wait(10), "The test must release assignment publication"
                    return super().pop(key, default)

            pending = pending_elicitations.lookup(elicitation_id, conversation_id=family.child_id)
            assert pending is not None
            pending[1]["params"] = HeldReleaseParams(pending[1]["params"])
            session_stream.publish(family.child_id, pending[1])
            assert _transition(handoff, "answering") is None
            _harness_pre_resolved_elicitations[elicitation_id] = _PreResolvedHarnessElicitation(
                session_id=family.child_id,
                created_at=time.time(),
                result=ElicitationResult(action="accept", content={"Color?": "Blue"}),
                question_claim=handoff.generation,
            )
            rejecting = asyncio.create_task(
                _resolve_elicitation(
                    family.child_id,
                    {**verdict, "content": {"Color?": {"invalid": True}}},
                    None,
                    family.store,
                    question_claim=handoff.generation,
                )
            )
            human = None
            try:
                assert await asyncio.to_thread(entered.wait, 5), (
                    handoff.state,
                    rejecting.exception() if rejecting.done() else None,
                    _handoffs.get((family.child_id, elicitation_id)) is handoff,
                )
                human = asyncio.create_task(
                    family.client.post(
                        f"/v1/sessions/{family.child_id}/elicitations/{elicitation_id}/resolve",
                        json={"action": "accept", "content": {"Color?": "Green"}},
                    )
                )
                await poll_until_async(lambda: handoff.state == "human", timeout_s=5)
                assert not rejecting.done()
            finally:
                resume.set()
                await asyncio.gather(
                    rejecting, *([human] if human else []), return_exceptions=True
                )
            with pytest.raises(OmnigentError, match="claim was rejected"):
                await rejecting
            assert human is not None
            response = await human
            assert response.status_code == 202, response.text
            assert hook_payload is not None
            reparked = await asyncio.wait_for(
                family.client.post(
                    f"/v1/sessions/{family.child_id}/hooks/permission-request", json=hook_payload
                ),
                5,
            )
            assert reparked.status_code == 200, reparked.text
            decision = reparked.json()["hookSpecificOutput"]["decision"]
            assert decision["updatedInput"]["answers"] == {"Color?": "Green"}
            return
        if outcome == "rejected_claim":
            from omnigent.errors import OmnigentError
            from omnigent.server.child_questions import _transition

            assert _transition(handoff, "answering") is None
            with pytest.raises(OmnigentError, match="claim was rejected"):
                await _resolve_elicitation(
                    family.child_id,
                    {**verdict, "content": {"Color?": {"invalid": True}}},
                    None,
                    family.store,
                    question_claim=handoff.generation,
                )
            assert handoff.state == "unavailable"
            pending = pending_elicitations.lookup("question", conversation_id=family.child_id)
            assert pending is not None and "assigned_parent" not in pending[1]["params"]
            response = await family.client.post(
                f"/v1/sessions/{family.child_id}/elicitations/question/resolve",
                json={"action": "accept", "content": {"Color?": "Green"}},
            )
            assert response.status_code == 202, response.text
            assert family.answer_deliveries[-1]["data"] == verdict
            assert await family.answer() == {"error": "stale"}
            return
        if outcome == "replaced_during_cancel":
            from dataclasses import replace

            from omnigent.server._elicitation_registry import (
                _harness_elicitation_owners,
                _harness_elicitation_registry,
                _harness_parked_elicitations,
                _ParkedHarnessElicitation,
            )
            from omnigent.server.routes._sessions.helpers import (
                _publish_elicitation_request_to_ancestors,
            )
            from omnigent.server.routes._sessions.orchestration import (
                _harness_elicitation_request_fingerprint,
            )
            from omnigent.server.schemas import ElicitationRequestParams

            original_future = asyncio.get_running_loop().create_future()
            original_parked = _ParkedHarnessElicitation(
                session_id=family.child_id,
                tool_name="AskUserQuestion",
                tool_input=None,
                resolved_elsewhere=asyncio.Event(),
                request_fingerprint=_harness_elicitation_request_fingerprint(
                    ElicitationRequestParams.model_validate(event["params"])
                ),
            )
            _harness_elicitation_registry["question"] = original_future
            _harness_elicitation_owners["question"] = family.child_id
            _harness_parked_elicitations["question"] = original_parked
            resolving = asyncio.create_task(
                _resolve_elicitation(family.child_id, verdict, None, family.store)
            )
            try:
                await asyncio.wait_for(delivery_cancelled.wait(), 5)
                replacement = question_event("claude-native", "Shape?", ["Circle"])
                replacement_future = asyncio.get_running_loop().create_future()
                replacement_parked = replace(
                    original_parked,
                    resolved_elsewhere=asyncio.Event(),
                    request_fingerprint=_harness_elicitation_request_fingerprint(
                        ElicitationRequestParams.model_validate(replacement["params"])
                    ),
                )
                _harness_elicitation_registry["question"] = replacement_future
                _harness_parked_elicitations["question"] = replacement_parked
                session_stream.publish(family.child_id, replacement)
                await asyncio.to_thread(
                    _publish_elicitation_request_to_ancestors,
                    family.store,
                    family.child_id,
                    replacement,
                )
                delivery_cancel_gate.set()
                await asyncio.wait_for(asyncio.shield(resolving), 5)
                assert not replacement_future.done()
                assert not replacement_parked.resolved_elsewhere.is_set()
                for session_id in (family.child_id, family.parent_id):
                    pending = pending_elicitations.lookup("question", conversation_id=session_id)
                    assert pending is not None and pending[1]["params"]["message"] == "Shape?"
                await _resolve_elicitation(
                    family.child_id,
                    {"elicitation_id": "question", "action": "decline"},
                    None,
                    family.store,
                )
                assert replacement_future.result().action == "decline"
            finally:
                delivery_cancel_gate.set()
                if not resolving.done():
                    resolving.cancel()
                await asyncio.gather(resolving, registration, return_exceptions=True)
        if outcome == "expired":
            handoff.deadline = time.time() - 1
        if outcome == "disabled":
            family.flags[0] = False
        if outcome in ("unanswered", "worker_unanswered"):
            resolution = {
                "type": "response.elicitation_resolved",
                "elicitation_id": "question",
                "reason": "unanswered",
            }
            if outcome == "worker_unanswered":
                import threading

                from omnigent.runtime import session_stream
                from omnigent.server.routes._sessions.orchestration import (
                    configure_subagent_block_notifier,
                )

                reason_threads: list[int] = []

                class TracedResolution(dict[str, Any]):
                    def get(self, key: str, default: Any = None) -> Any:
                        if key == "reason":
                            reason_threads.append(threading.get_ident())
                        return super().get(key, default)

                uninstall = configure_subagent_block_notifier(family.store, None)
                try:
                    await asyncio.to_thread(
                        session_stream.publish, family.child_id, TracedResolution(resolution)
                    )
                    assert reason_threads == [threading.get_ident()]
                    assert handoff.state == "unanswered"
                finally:
                    uninstall()
            else:
                finish_child_question(family.child_id, resolution)
            await family.offer(event, "claude-native")
        if outcome == "ancestor_failure":
            from sqlite3 import OperationalError

            from sqlalchemy import event as sqlalchemy_event

            from omnigent.db.utils import get_or_create_engine

            engine = get_or_create_engine(db_uri)

            def unavailable(*args: Any) -> None:
                assert handoff.state == "human"
                raise OperationalError("Ancestor publish unavailable")

            sqlalchemy_event.listen(engine, "before_cursor_execute", unavailable)
            try:
                with pytest.raises(OperationalError, match="Ancestor publish unavailable"):
                    await _resolve_elicitation(family.child_id, verdict, None, family.store)
            finally:
                sqlalchemy_event.remove(engine, "before_cursor_execute", unavailable)
            assert family.answer_deliveries == []
        if outcome in ("human", "ancestor_failure"):
            await _resolve_elicitation(family.child_id, verdict, None, family.store)
            assert len(family.answer_deliveries) == 1
            assert family.answer_deliveries[0]["data"] == verdict
        if answer_gate is not None:
            from omnigent.runtime import session_stream

            republished_questions: list[dict[str, Any]] = []

            def observe_publication(session_id: str, event: dict[str, Any]) -> None:
                if event.get("type") == "response.elicitation_request":
                    republished_questions.append(event)
                if previous_observer is not None:
                    previous_observer(session_id, event)

            previous_observer = pending_elicitations.set_elicitation_observer(observe_publication)
            answering = asyncio.create_task(family.answer())
            try:
                await asyncio.wait_for(family.answer_started.wait(), 3)
                if outcome == "resolved_during_forward":
                    session_stream.publish(family.child_id, _resolved_event("question"))
                    assert (family.child_id, "question") not in _handoffs
                else:
                    from omnigent.errors import OmnigentError

                    with pytest.raises(OmnigentError) as conflict:
                        await _resolve_elicitation(family.child_id, verdict, None, family.store)
                    assert conflict.value.code == "parent_answer_in_flight"
                assert len(family.answer_deliveries) == 1
            finally:
                answer_gate.set()
                try:
                    result = await answering
                finally:
                    pending_elicitations.set_elicitation_observer(previous_observer)
            assert republished_questions == []
        else:
            result = await family.answer(
                action="pass_up" if outcome == "pass_up" else "answer",
                reason="Need the user's preference",
            )
        assert result == (
            {"status": "answered"}
            if outcome in ("answer", "overlapping", "resolved_during_forward")
            else {"status": "passed_up"}
            if outcome == "pass_up"
            else {
                "error": "stale"
                if outcome
                in (
                    "human",
                    "unanswered",
                    "worker_unanswered",
                    "legacy_parent",
                    "ancestor_failure",
                    "replaced_during_cancel",
                )
                else outcome
            }
        )
        if outcome not in (
            "answer",
            "human",
            "overlapping",
            "resolved_during_forward",
            "ancestor_failure",
            "replaced_during_cancel",
        ):
            pending = pending_elicitations.lookup("question", conversation_id=family.child_id)
            assert pending is not None and "assigned_parent" not in pending[1]["params"]
            if outcome == "pass_up":
                assert (
                    pending[1]["params"]["parent_pass_up_reason"] == "Need the user's preference"
                )
            family.flags[0] = True
            await _resolve_elicitation(family.child_id, verdict, None, family.store)
        assert pending_elicitations.lookup("question", conversation_id=family.child_id) is None
        assert await family.answer() == {"error": "stale"}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["replaced", "disabled"])
async def test_replaced_question_is_not_republished_by_assignment_worker(
    db_uri: str, change: str
) -> None:
    import threading

    from omnigent.runtime import session_stream
    from omnigent.server.child_questions import register_child_question
    from omnigent.server.routes._sessions.helpers import _publish_elicitation_request_to_ancestors
    from omnigent.server.routes._sessions.orchestration import _resolve_elicitation
    from tests._helpers.child_questions import question_event, question_family

    entered, release = threading.Event(), threading.Event()

    class HeldParams(dict[str, Any]):
        def pop(self, key: str, default: Any = None) -> Any:
            if key == "assigned_parent":
                entered.set()
                assert release.wait(5), "The test must release the assignment worker"
            return super().pop(key, default)

    async with question_family(db_uri, "claude-native") as family:
        original = question_event("claude-native", "Color?", ["Blue"])
        original["params"] = HeldParams(original["params"])
        session_stream.publish(family.child_id, original)
        registration = asyncio.create_task(
            register_child_question(family.child_id, original, "claude-native", family.store, None)
        )
        current = original
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            if change == "disabled":
                family.flags[0] = False
            else:
                current = question_event("claude-native", "Shape?", ["Circle"])
                session_stream.publish(family.child_id, current)
        finally:
            release.set()
            await asyncio.wait_for(registration, 5)
        if change == "replaced":
            await asyncio.to_thread(
                _publish_elicitation_request_to_ancestors,
                family.store,
                family.child_id,
                current,
            )
        assert family.deliveries == []
        for session_id in (family.child_id, family.parent_id):
            pending = pending_elicitations.lookup("question", conversation_id=session_id)
            assert pending is not None
            assert pending[1]["params"]["message"] == (
                "Color?" if change == "disabled" else "Shape?"
            )
            assert "assigned_parent" not in pending[1]["params"]
        if change == "disabled":
            await _resolve_elicitation(
                family.child_id,
                {"elicitation_id": "question", "action": "accept", "content": {"Color?": "Green"}},
                None,
                family.store,
            )
            assert family.answer_deliveries[-1]["data"]["content"] == {"Color?": "Green"}
            for session_id in (family.child_id, family.parent_id):
                assert pending_elicitations.lookup("question", conversation_id=session_id) is None


@pytest.mark.asyncio
async def test_child_question_registry_access_stays_off_loop(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from omnigent.runtime import session_stream
    from omnigent.server.child_questions import register_child_question
    from omnigent.server.routes._sessions.orchestration import _resolve_elicitation
    from tests._helpers.child_questions import question_event, question_family

    owner_thread = threading.get_ident()
    acquisitions: dict[str, list[int]] = {name: [] for name in ("register", "parent", "human")}
    phase: str | None = None
    original_lock = pending_elicitations._lock

    class ObservedLock:
        def __enter__(self) -> None:
            original_lock.acquire()
            if phase is not None:
                acquisitions[phase].append(threading.get_ident())

        def __exit__(self, *args: Any) -> None:
            original_lock.release()

    async with question_family(db_uri, "claude-native") as family:
        monkeypatch.setattr(pending_elicitations, "_lock", ObservedLock())
        event = question_event("claude-native", "Color?", ["Blue"])
        await asyncio.to_thread(session_stream.publish, family.child_id, event)
        phase = "register"
        await register_child_question(family.child_id, event, "claude-native", family.store, None)
        phase = "parent"
        assert await family.answer() == {"status": "answered"}
        phase = None
        await family.offer(event, "claude-native")
        phase = "human"
        await _resolve_elicitation(
            family.child_id,
            {"elicitation_id": "question", "action": "accept", "content": {"Color?": "Green"}},
            None,
            family.store,
        )
        phase = None
        assert all(acquisitions.values()), acquisitions
        assert all(owner_thread not in threads for threads in acquisitions.values()), acquisitions
        assert pending_elicitations.lookup("question", conversation_id=family.child_id) is None


@pytest.mark.asyncio
async def test_child_question_flag_off_adds_no_work(db_uri: str) -> None:
    from omnigent.runtime import session_stream
    from omnigent.server.child_questions import (
        pending_child_question,
        register_child_question,
        schedule_child_question,
    )
    from omnigent.server.feature_flags import Feature, resolve_feature_flags
    from tests._helpers.child_questions import question_event, question_family
    from tests._helpers.statements import recorded_statements

    assert not resolve_feature_flags({}).enabled(Feature.CHILD_QUESTIONS_TO_PARENT)
    assert resolve_feature_flags({"OMNIGENT_FEATURES": "child_questions_to_parent"}).enabled(
        Feature.CHILD_QUESTIONS_TO_PARENT
    )
    async with question_family(db_uri, "codex-native") as family:
        family.flags[0] = False
        event = question_event("codex-native", "Color?", ["Blue"])
        tasks = asyncio.all_tasks()
        with recorded_statements(db_uri) as statements:
            schedule_child_question(family.child_id, event, "codex-native", family.store, None)
            await register_child_question(
                family.child_id, event, "codex-native", family.store, None
            )
        assert statements == []
        assert family.deliveries == []
        assert asyncio.all_tasks() == tasks
        family.flags[0] = True
        await family.offer(event, "codex-native")
        family.flags[0] = False
        session_stream.publish(family.child_id, {**event, "elicitation_id": "other"})
        assert pending_child_question(family.child_id, "other") is None
        assert pending_child_question(family.child_id, "question") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["failure", "deadline"])
async def test_child_question_store_failure_leaves_human_card(
    db_uri: str, caplog: pytest.LogCaptureFixture, fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlite3 import OperationalError
    from threading import Event

    from sqlalchemy import event as sqlalchemy_event

    from omnigent.db.utils import get_or_create_engine
    from omnigent.runtime import session_stream
    from omnigent.server import child_questions
    from omnigent.server.child_questions import _handoffs, register_child_question
    from tests._helpers.child_questions import question_event, question_family

    async with question_family(db_uri, "claude-native") as family:
        question = question_event("claude-native", "Color?", ["Blue"])
        session_stream.publish(family.child_id, question)
        engine = get_or_create_engine(db_uri)
        entered, release, finished = Event(), Event(), Event()
        if fault == "deadline":
            monkeypatch.setattr(child_questions, "QUESTION_FAMILY_READ_TIMEOUT_S", 0.05)

        def unavailable(*args: Any) -> None:
            entered.set()
            try:
                if fault == "deadline":
                    assert release.wait(5), "The test must release its blocked SQL read"
                raise OperationalError("Store unavailable")
            finally:
                finished.set()

        sqlalchemy_event.listen(engine, "before_cursor_execute", unavailable)
        try:
            await register_child_question(
                family.child_id, question, "claude-native", family.store, None
            )
            if fault == "deadline":
                assert not finished.is_set()
                assert "TimeoutError" in caplog.text
            else:
                assert entered.is_set()
        finally:
            release.set()
            if entered.is_set():
                assert await asyncio.to_thread(finished.wait, 5)
            sqlalchemy_event.remove(engine, "before_cursor_execute", unavailable)
        assert family.deliveries == []
        assert (family.child_id, "question") not in _handoffs
        assert pending_elicitations.lookup("question", conversation_id=family.child_id)
        assert "Couldn't read child question family" in caplog.text


@pytest.mark.parametrize(
    "source,overrides",
    [
        ("claude-sdk", {"tool_name": "ExitPlanMode"}),
        ("codex-native", {"_meta": {"codex_approval_kind": "mcp_tool_call"}}),
        ("codex-native", {"phase": "codex_mcp_elicitation"}),
        ("claude-native", {"mode": "url"}),
        ("codex-native", {"target_session_id": "ancestor"}),
        ("unknown", {}),
    ],
)
def test_only_trusted_question_ingress_is_parent_answerable(
    source: str, overrides: dict[str, Any]
) -> None:
    from omnigent.server.child_questions import _question_schema
    from tests._helpers.child_questions import question_event

    params = question_event(source, "Color?", ["Blue"])["params"]
    params.update(overrides)
    assert _question_schema(params, source) is None


def test_parent_assignment_preserves_repark_fingerprint() -> None:
    from omnigent.server.child_questions import _fingerprint
    from omnigent.server.routes._sessions.orchestration import (
        _harness_elicitation_request_fingerprint,
    )
    from omnigent.server.schemas import ElicitationRequestParams

    original = ElicitationRequestParams(message="Color?")
    assigned = original.model_copy(
        update={
            "assigned_parent": "parent",
            "parent_deadline": 60.0,
            "parent_pass_up_reason": "Need a preference",
        }
    )
    assert _harness_elicitation_request_fingerprint(
        original
    ) == _harness_elicitation_request_fingerprint(assigned)
    params = {"message": "Preference?", "context": "x" * 15000}
    fingerprint = _fingerprint(params)
    assert fingerprint is not None
    assert (
        _fingerprint(
            {
                **params,
                "assigned_parent": "parent",
                "parent_deadline": 60.0,
                "parent_pass_up_reason": "x" * 2000,
            }
        )
        == fingerprint
    )


@asynccontextmanager
async def _held_claim_hop(*, exit_hop: bool = False):
    """Gate real executor work at the thread boundary, retaining cancellation and lock behavior."""
    entered, resume = threading.Event(), threading.Event()
    selection = threading.Lock()
    selected = False
    loop = asyncio.get_running_loop()
    previous_executor = loop._default_executor

    class HeldExecutor(ThreadPoolExecutor):
        def submit(self, fn, /, *args, **kwargs):
            def hold() -> None:
                nonlocal selected
                operation = fn.args[0] if isinstance(fn, partial) else fn
                eligible = (
                    getattr(operation, "__name__", "") == "__exit__"
                    if exit_hop
                    else bool(pending_elicitations._answer_claims)
                )
                with selection:
                    if selected or not eligible:
                        return
                    selected = True
                entered.set()
                assert resume.wait(15), "The test must release its executor job"

            def run():
                if exit_hop:
                    hold()
                result = fn(*args, **kwargs)
                if not exit_hop:
                    hold()
                return result

            return super().submit(run)

    executor = HeldExecutor(max_workers=4)
    loop.set_default_executor(executor)
    try:
        yield entered, resume
    finally:
        resume.set()
        loop.set_default_executor(previous_executor)
        executor.shutdown(wait=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["claude-native", "claude-sdk"])
async def test_parent_wins_when_ui_acquires_answer_claim_first(db_uri: str, source: str) -> None:
    from omnigent.server.child_questions import _handoffs
    from tests._helpers.child_questions import question_event, question_family
    from tests._helpers.polling import poll_until_async

    async with question_family(db_uri, source) as family:
        await family.offer(question_event(source, "Color?", ["Blue"]), source)
        handoff = _handoffs[(family.child_id, "question")]
        async with _held_claim_hop() as (entered, resume):
            human = asyncio.create_task(
                family.client.post(
                    f"/v1/sessions/{family.child_id}/elicitations/question/resolve",
                    json={"action": "accept", "content": {"Color?": "Green"}},
                )
            )
            parent = None
            try:
                await poll_until_async(entered.is_set)
                claim = pending_elicitations._answer_claims[(family.child_id, "question")]
                parent = asyncio.create_task(family.answer())
                # The real release-event wait proves the parent lost the first acquisition.
                await poll_until_async(lambda: bool(claim.released._cond._waiters))
                resume.set()
                response = await human
                assert response.status_code == 409, response.text
                assert response.json()["error"]["code"] == "parent_answer_in_flight"
                assert await parent == {"status": "answered"}
                assert handoff.state == "answered"
                assert len(family.answer_deliveries) == 1
                assert family.answer_deliveries[0]["data"]["content"] == {"Color?": "Blue"}
                assert (
                    pending_elicitations.lookup("question", conversation_id=family.child_id)
                    is None
                )
                assert not pending_elicitations._answer_claims
            finally:
                resume.set()
                await asyncio.gather(human, *([parent] if parent else []), return_exceptions=True)


@pytest.mark.asyncio
async def test_parent_claim_wait_is_bounded_and_releases_its_handoff(db_uri: str) -> None:
    from omnigent.server.child_questions import _handoffs
    from tests._helpers.child_questions import question_event, question_family
    from tests._helpers.polling import poll_until_async

    async with question_family(db_uri, "claude-native") as family:
        await family.offer(question_event("claude-native", "Color?", ["Blue"]), "claude-native")
        async with _held_claim_hop() as (entered, resume):
            human = asyncio.create_task(
                family.client.post(
                    f"/v1/sessions/{family.child_id}/elicitations/question/resolve",
                    json={"action": "accept", "content": {"Color?": "Green"}},
                )
            )
            try:
                await poll_until_async(entered.is_set)
                assert await asyncio.wait_for(family.answer(), 5) == {"error": "stale"}
                assert _handoffs[(family.child_id, "question")].state == "active"
                assert family.answer_deliveries == []
            finally:
                human.cancel()
                resume.set()
                await asyncio.gather(human, return_exceptions=True)
        assert not pending_elicitations._answer_claims
        assert await family.answer() == {"status": "answered"}
        assert len(family.answer_deliveries) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("hop", ["enter", "exit"])
async def test_cancelled_answer_claim_hop_is_joined(db_uri: str, hop: str) -> None:
    from omnigent.server.routes._sessions.orchestration import _resolve_elicitation
    from tests._helpers.child_questions import question_event, question_family
    from tests._helpers.polling import poll_until_async

    async with question_family(db_uri, "claude-native") as family:
        await family.offer(question_event("claude-native", "Color?", ["Blue"]), "claude-native")
        async with _held_claim_hop(exit_hop=hop == "exit") as (entered, resume):
            answering = asyncio.create_task(
                _resolve_elicitation(
                    family.child_id,
                    {
                        "elicitation_id": "question",
                        "action": "accept",
                        "content": {"Color?": "Blue"},
                    },
                    None,
                    family.store,
                )
            )
            try:
                await poll_until_async(entered.is_set)
                answering.cancel()
            finally:
                resume.set()
                result = await asyncio.gather(answering, return_exceptions=True)
            assert isinstance(result[0], asyncio.CancelledError)
        assert not pending_elicitations._answer_claims
        assert len(family.answer_deliveries) == (1 if hop == "exit" else 0)
        assert (
            pending_elicitations.lookup("question", conversation_id=family.child_id) is None
        ) == (hop == "exit")


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["accepted", "delivery_unknown", "exception", "stale"])
async def test_strict_answer_lookup_and_claim_cleanup(db_uri: str, outcome: str) -> None:
    import httpx

    from omnigent.server.routes._sessions.orchestration import _resolve_elicitation
    from tests._helpers.child_questions import question_event, question_family

    owner_thread = threading.get_ident()
    index_lock = pending_elicitations._lock

    class WorkerLock:
        def __enter__(self):
            assert threading.get_ident() != owner_thread, (
                "Index locking must not block the event loop"
            )
            return index_lock.__enter__()

        def __exit__(self, *args):
            return index_lock.__exit__(*args)

    received = []

    async def runner_peer(request):
        received.append(request)
        if outcome == "exception":
            raise RuntimeError("external peer failed")
        return httpx.Response(200, json={"outcome": outcome})

    async with question_family(db_uri, "claude-native") as family:
        await family.offer(question_event("claude-native", "Color?", ["Blue"]), "claude-native")
        generation = pending_elicitations.snapshot_for(family.child_id, include_generation=True)[
            0
        ]["generation"]
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(runner_peer), base_url="http://example.test"
        ) as runner:
            pending_elicitations._lock = WorkerLock()
            try:
                resolution = _resolve_elicitation(
                    family.child_id,
                    {
                        "elicitation_id": "question",
                        "action": "accept",
                        "content": {"Color?": "Blue"},
                    },
                    None,
                    family.store,
                    generation="unknown-opening" if outcome == "stale" else generation,
                    runner_client=runner,
                )
                if outcome == "exception":
                    with pytest.raises(RuntimeError, match="external peer failed"):
                        await resolution
                else:
                    assert await resolution == outcome
            finally:
                pending_elicitations._lock = index_lock
        assert not pending_elicitations._answer_claims
        assert len(received) == (0 if outcome == "stale" else 1)
        assert (
            pending_elicitations.lookup("question", conversation_id=family.child_id) is None
        ) == (outcome == "accepted")


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["accepted", "connect-error", "lost-response", "cancelled"])
async def test_double_ui_submit_delivers_only_the_winner(db_uri: str, delivery: str) -> None:
    """Only definite non-delivery lets a waiting human send a replacement verdict."""
    import json
    import tempfile

    import httpx

    from omnigent.runner import create_runner_app, pending_approvals
    from omnigent.runtime import _globals, session_stream
    from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
    from tests._helpers.async_tasks import format_await_chain
    from tests._helpers.child_questions import question_family
    from tests._helpers.polling import poll_until_async

    started, release = asyncio.Event(), asyncio.Event()
    request_received, finish_request = asyncio.Event(), asyncio.Event()
    received = []
    failures = []
    attempts = 0
    # Short paths avoid the Unix socket address limit under xdist's per-test directories.
    with tempfile.TemporaryDirectory(prefix="answer-") as network_dir:
        live_socket = Path(network_dir) / "runner.sock"
        async with question_family(db_uri, "claude-native") as family:
            manager = HarnessProcessManager()
            runner_app = create_runner_app(server_client=family.client, process_manager=manager)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=runner_app), base_url="http://runner"
            ) as runner:

                async def runner_connection(reader, writer):
                    try:
                        head = (await reader.readuntil(b"\r\n\r\n")).decode()
                        target = head.splitlines()[0].split()[1]
                        headers = httpx.Headers(
                            [line.split(": ", 1) for line in head.splitlines()[1:] if line]
                        )
                        raw = await reader.readexactly(int(headers["content-length"]))
                        received.append(json.loads(raw))
                        if delivery == "cancelled":
                            request_received.set()
                            await finish_request.wait()
                        response = await runner.post(target, content=raw)
                        if delivery not in ("lost-response", "cancelled"):
                            writer.write(
                                f"HTTP/1.1 {response.status_code} OK\r\nContent-Length: 0\r\n"
                                "Connection: close\r\n\r\n".encode()
                            )
                            await writer.drain()
                        # Closing after the real handler ran loses only its HTTP acknowledgement.
                    finally:
                        writer.close()
                        await writer.wait_closed()

                server = await asyncio.start_unix_server(runner_connection, path=live_socket)
                good = httpx.AsyncHTTPTransport(uds=str(live_socket))
                missing = httpx.AsyncHTTPTransport(uds=str(Path(network_dir) / "missing.sock"))

                class Network(httpx.AsyncBaseTransport):
                    async def handle_async_request(self, request):
                        nonlocal attempts
                        attempts += 1
                        if attempts == 1:
                            started.set()
                            await release.wait()
                        transport = (
                            missing if attempts == 1 and delivery == "connect-error" else good
                        )
                        try:
                            return await transport.handle_async_request(request)
                        except httpx.HTTPError as error:
                            failures.append(type(error).__name__)
                            raise

                    async def aclose(self):
                        await good.aclose()
                        await missing.aclose()

                async with (
                    server,
                    httpx.AsyncClient(transport=Network(), base_url="http://runner") as network,
                ):
                    previous = _globals._runner_client
                    _globals._runner_client = network
                    eid = "elicit_0123456789abcdef0123456789abcdef"
                    waiter = asyncio.create_task(
                        pending_approvals.wait_for_user_verdict(
                            elicitation_id=eid,
                            conversation_id=family.child_id,
                            publish_event=session_stream.publish,
                        )
                    )
                    await poll_until_async(lambda: pending_approvals.has_pending(family.child_id))
                    session_stream.publish(
                        family.child_id,
                        {
                            "type": "response.elicitation_request",
                            "elicitation_id": eid,
                            "params": {"mode": "form", "message": "Color?", "requestedSchema": {}},
                        },
                    )
                    path = f"/v1/sessions/{family.child_id}/elicitations/{eid}/resolve"
                    winner = asyncio.create_task(
                        family.client.post(
                            path, json={"action": "accept", "content": {"Color?": "Blue"}}
                        )
                    )
                    loser = None
                    try:
                        await asyncio.wait_for(started.wait(), 5)
                        loser = asyncio.create_task(
                            family.client.post(
                                path, json={"action": "accept", "content": {"Color?": "Green"}}
                            )
                        )
                        await poll_until_async(
                            lambda: any(
                                "tasks.py:" in frame and frame.endswith(":wait_for")
                                for frame in format_await_chain(loser.get_coro())
                            )
                        )
                        release.set()
                        if delivery == "cancelled":
                            await asyncio.wait_for(request_received.wait(), 5)
                            winner.cancel()
                            cancelled = await asyncio.gather(winner, return_exceptions=True)
                            assert isinstance(cancelled[0], asyncio.CancelledError)
                        else:
                            response = await winner
                        losing_response = await loser
                        if delivery == "cancelled":
                            # Request bytes reached the peer; cancellation cannot authorize B.
                            assert received[0]["data"]["content"] == {"Color?": "Blue"}
                            finish_request.set()
                            verdict = await asyncio.wait_for(asyncio.shield(waiter), 5)
                        else:
                            assert waiter.done(), (
                                "The real runner must receive the surviving verdict"
                            )
                            verdict = await waiter
                        expected = "Green" if delivery == "connect-error" else "Blue"
                        assert verdict.approved and verdict.content == {"Color?": expected}
                        assert [body["data"]["content"] for body in received] == [
                            {"Color?": expected}
                        ]
                        if delivery != "cancelled":
                            assert response.status_code == (
                                503 if delivery == "connect-error" else 202
                            )
                        assert losing_response.status_code == 202, losing_response.text
                        assert losing_response.json() == {"queued": False}
                        assert attempts == (2 if delivery == "connect-error" else 1)
                        assert (
                            failures
                            == {
                                "accepted": [],
                                "connect-error": ["ConnectError"],
                                "lost-response": ["RemoteProtocolError"],
                                "cancelled": [],
                            }[delivery]
                        )
                        assert (
                            pending_elicitations.lookup(eid, conversation_id=family.child_id)
                            is None
                        )
                        assert not pending_elicitations._answer_claims
                    finally:
                        release.set()
                        finish_request.set()
                        for task in (winner, loser, waiter):
                            if task is not None:
                                task.cancel()
                        await asyncio.gather(
                            *(task for task in (winner, loser, waiter) if task is not None),
                            return_exceptions=True,
                        )
                        _globals._runner_client = previous
                await manager.shutdown()
