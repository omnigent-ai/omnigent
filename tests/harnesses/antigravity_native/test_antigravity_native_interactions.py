"""Tests for the agy interaction bridge (detect → elicit → deliver loop).

These exercise :func:`omnigent.harnesses.antigravity_native.interactions.bridge_interaction`
with fakes for its three injectable seams (``get_steps``,
``request_elicitation``, ``deliver``) so the timeout/re-read logic is unit-tested
WITHOUT a live agy server.

The load-bearing behaviour under test is the agy WAITING-interaction timeout
gotcha (design §2.1, memory ``agy-rpc-interaction-bridge``): a WAITING step times
out server-side and agy re-issues a FRESH WAITING step at a HIGHER ``stepIndex``.
So the bridge must:

* re-read the freshest WAITING step at delivery time (never trust the captured
  detection-time ids), and
* on the overloaded ``HTTP 500 "input not registered for step N"`` (a step that
  timed out before delivery), re-read for a new higher-index WAITING step and
  re-surface the elicitation against it.

Scenarios (from the plan's Step-1):
- (a) happy path: question → result selects "2" → one ``deliver`` with the
  freshest step's ids and ``askQuestion.responses[0].selectedOptionIds == ["2"]``.
- (b) timeout/re-read: first ``deliver`` raises ``"input not registered"`` and a
  NEW higher-index WAITING step is now present → second ``deliver`` targets the
  NEW ``step_index``.
- (c) permission accept → ``deliver`` called with ``{"permission": {"allow": True}}``.
- (d) staleness-before-first-delivery: captured ``step_index=N`` but the freshest
  WAITING at delivery time is ``N+1`` → delivery targets ``N+1``.
- (e) elicitation returns ``None`` (timeout/cancel) → no ``deliver``, no crash.
"""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.harnesses.antigravity_native.interactions import (
    _freshest_waiting,
    agy_elicitation_id,
    bridge_interaction,
)
from omnigent.harnesses.antigravity_native.rpc import AntigravityRpcError
from omnigent.harnesses.antigravity_native.steps import PendingInteraction, pending_interaction
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult

_CASCADE = "test-cascade-id"
_TRAJ = "test-trajectory-id"


# ---------------------------------------------------------------------------
# Fixture / fake helpers
# ---------------------------------------------------------------------------


def _question_step(
    *,
    step_index: int,
    status: str = "CORTEX_STEP_STATUS_WAITING",
    options: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """
    Build a WAITING ask_question step dict at a given trajectory index.

    Mirrors the live RPC shape consumed by
    :func:`omnigent.harnesses.antigravity_native.steps.pending_interaction`:
    ``status``, ``requestedInteraction.askQuestion``, and the
    ``metadata.sourceTrajectoryStepInfo`` ids.

    :param step_index: Trajectory ``stepIndex`` for this step.
    :param status: Step status; defaults to WAITING.
    :param options: Option id/text dicts; defaults to First=1, Second=2. A
        fallback gate can supply a different id/text map to prove the keys and
        the RPC payload stay bound to the same spec.
    :returns: A step dict suitable for ``pending_interaction``.
    """
    return {
        "type": "CORTEX_STEP_TYPE_ASK_QUESTION",
        "status": status,
        "requestedInteraction": {
            "askQuestion": {
                "questions": [
                    {
                        "question": "Pick one",
                        "options": options
                        or [
                            {"id": "1", "text": "First"},
                            {"id": "2", "text": "Second"},
                        ],
                    }
                ]
            }
        },
        "metadata": {
            "sourceTrajectoryStepInfo": {
                "trajectoryId": _TRAJ,
                "stepIndex": step_index,
                "cascadeId": _CASCADE,
            }
        },
    }


def _permission_step(*, step_index: int, persist_pattern: str | None = None) -> dict[str, Any]:
    """
    Build a WAITING command-permission step dict at a given trajectory index.

    :param step_index: Trajectory ``stepIndex`` for this step.
    :param persist_pattern: When set, the spec advertises agy's always-allow
        persist choice for this pattern.
    :returns: A step dict carrying ``requestedInteraction.permission``.
    """
    permission: dict[str, Any] = {
        "resource": {"action": "command", "target": "ls -la"},
        "actionDescription": "List files",
    }
    if persist_pattern is not None:
        permission["persistSuggestionType"] = "PERSIST_SUGGESTION_TYPE_SUGGESTED"
        permission["suggestedPersistPattern"] = persist_pattern
    return {
        "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
        "status": "CORTEX_STEP_STATUS_WAITING",
        "requestedInteraction": {"permission": permission},
        "metadata": {
            "sourceTrajectoryStepInfo": {
                "trajectoryId": _TRAJ,
                "stepIndex": step_index,
                "cascadeId": _CASCADE,
            }
        },
    }


def _pending_question(*, step_index: int) -> PendingInteraction:
    """
    Build a captured ask_question :class:`PendingInteraction` at an index.

    :param step_index: The captured ``step_index`` (may be stale by delivery).
    :returns: A ``PendingInteraction`` of kind ``"ask_question"``.
    """
    pending = pending_interaction(_question_step(step_index=step_index))
    assert pending is not None
    return pending


def _pending_permission(
    *, step_index: int, persist_pattern: str | None = None
) -> PendingInteraction:
    """
    Build a captured permission :class:`PendingInteraction` at an index.

    :param step_index: The captured ``step_index``.
    :param persist_pattern: When set, the captured spec advertises agy's
        always-allow persist choice for this pattern.
    :returns: A ``PendingInteraction`` of kind ``"permission"``.
    """
    pending = pending_interaction(
        _permission_step(step_index=step_index, persist_pattern=persist_pattern)
    )
    assert pending is not None
    return pending


class _DeliverRecorder:
    """
    Records every ``deliver`` call and optionally raises a scripted error.

    Used in place of :func:`handle_user_interaction` so a test can assert the
    exact ``trajectory_id`` / ``step_index`` / ``payload`` each call received and
    drive the timeout branch by raising on the first call.
    """

    def __init__(self, *, errors: list[Exception | None] | None = None) -> None:
        """
        :param errors: Per-call outcomes; entry ``i`` (when not ``None``) is
            raised on call ``i``. ``None`` (or a short list) means success.
        """
        self.calls: list[dict[str, Any]] = []
        self._errors = errors or []

    async def __call__(
        self,
        port: int,
        cascade_id: str,
        *,
        trajectory_id: str,
        step_index: int,
        payload: dict[str, object],
    ) -> None:
        """Record one delivery, raising the scripted error for this call index."""
        idx = len(self.calls)
        self.calls.append(
            {
                "port": port,
                "cascade_id": cascade_id,
                "trajectory_id": trajectory_id,
                "step_index": step_index,
                "payload": payload,
            }
        )
        if idx < len(self._errors):
            err = self._errors[idx]
            if err is not None:
                raise err


class _InjectTuiRecorder:
    """
    Records every ``inject_tui`` call's key sequence (and optionally raises).

    Stands in for :func:`_inject_via_tui` so a test can assert the EXACT tmux key
    sequence the bridge types into the agy TUI pane after a successful RPC
    delivery (#1200), without a live pane. Mirrors :class:`_DeliverRecorder`.
    """

    def __init__(self, *, error: Exception | None = None) -> None:
        """
        :param error: When not ``None``, raised on every call so a test can drive
            the best-effort "TUI dismissal failed but the verdict still landed"
            branch.
        """
        self.calls: list[list[str]] = []
        self._error = error

    async def __call__(self, keys: list[str]) -> None:
        """Record one TUI key sequence, raising the scripted error if set."""
        self.calls.append(list(keys))
        if self._error is not None:
            raise self._error


def _steps_returner(*frames: list[dict[str, Any]]) -> Any:
    """
    Build a ``get_steps`` fake that returns successive snapshots per call.

    The last frame is repeated for any further calls so a re-read never runs off
    the end.

    :param frames: One steps-list per expected ``get_steps`` call.
    :returns: An async callable matching the ``get_steps`` seam.
    """
    state = {"i": 0}

    async def _get_steps() -> list[dict[str, Any]]:
        i = min(state["i"], len(frames) - 1)
        state["i"] += 1
        return list(frames[i])

    return _get_steps


def _elicitation_returner(
    *results: ElicitationResult | None,
) -> tuple[Any, list[tuple[str, ElicitationRequestParams]]]:
    """
    Build a ``request_elicitation`` fake plus a log of its calls.

    :param results: One result per expected ``request_elicitation`` call; the
        last is repeated for any further calls.
    :returns: ``(callable, calls)`` where ``calls`` accumulates
        ``(elicitation_id, params)`` tuples in call order.
    """
    calls: list[tuple[str, ElicitationRequestParams]] = []
    state = {"i": 0}

    async def _request(eid: str, params: ElicitationRequestParams) -> ElicitationResult | None:
        i = min(state["i"], len(results) - 1)
        state["i"] += 1
        calls.append((eid, params))
        return results[i]

    return _request, calls


# ---------------------------------------------------------------------------
# (a) happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_happy_path_delivers_selected_option_to_fresh_step() -> None:
    """Question resolved with option "2" → one delivery with that step's ids."""
    pending = _pending_question(step_index=3)
    waiting = _question_step(step_index=3)
    request, elicit_calls = _elicitation_returner(
        ElicitationResult(action="accept", content={"0": "Second"})
    )
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert len(deliver.calls) == 1
    call = deliver.calls[0]
    assert call["cascade_id"] == _CASCADE
    assert call["trajectory_id"] == _TRAJ
    assert call["step_index"] == 3
    ask = call["payload"]["askQuestion"]
    assert ask["responses"][0]["selectedOptionIds"] == ["2"]
    # The elicitation was published under the deterministic id for these ids.
    assert len(elicit_calls) == 1
    assert elicit_calls[0][0] == agy_elicitation_id(_CASCADE, _TRAJ, 3)
    # The TUI prompt was dismissed by typing the selected option id + Enter.
    assert inject_tui.calls == [["2", "Enter"]]


@pytest.mark.asyncio
async def test_changed_fallback_question_requires_a_new_answer() -> None:
    """Do not reuse an answer when the question's option meanings change."""
    pending = _pending_question(step_index=3)
    fallback = _question_step(
        step_index=4,
        options=[{"id": "1", "text": "Second"}, {"id": "2", "text": "Third"}],
    )
    request, elicit_calls = _elicitation_returner(
        ElicitationResult(action="accept", content={"0": "Second"}),
        ElicitationResult(action="accept", content={"0": "Second"}),
    )
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([fallback]),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert [call[0] for call in elicit_calls] == [
        agy_elicitation_id(_CASCADE, _TRAJ, 3),
        agy_elicitation_id(_CASCADE, _TRAJ, 4),
    ]
    assert len(deliver.calls) == 1
    assert deliver.calls[0]["step_index"] == 4
    assert deliver.calls[0]["payload"]["askQuestion"]["responses"][0]["selectedOptionIds"] == ["1"]
    assert inject_tui.calls == [["1", "Enter"]]


# ---------------------------------------------------------------------------
# (b) timeout / re-read path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_input_not_registered_reads_new_step_and_redelivers() -> None:
    """First delivery 500s ('input not registered'); re-deliver targets N+1."""
    pending = _pending_question(step_index=3)
    stale = _question_step(step_index=3)
    retry = _question_step(step_index=4)
    # request_elicitation is called once per surfaced step (original + retry).
    request, elicit_calls = _elicitation_returner(
        ElicitationResult(action="accept", content={"0": "Second"}),
        ElicitationResult(action="accept", content={"0": "Second"}),
    )
    deliver = _DeliverRecorder(
        errors=[AntigravityRpcError("input not registered for step 3"), None]
    )
    # First get_steps (before first delivery) still shows the stale step;
    # after the 500, get_steps shows the NEW higher-index WAITING step.
    get_steps = _steps_returner([stale], [retry], [retry])

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=get_steps,
        request_elicitation=request,
        deliver=deliver,
    )

    assert len(deliver.calls) == 2
    assert deliver.calls[0]["step_index"] == 3
    assert deliver.calls[1]["step_index"] == 4
    # A fresh elicitation was surfaced for the retry step (new deterministic id).
    assert len(elicit_calls) == 2
    assert elicit_calls[0][0] == agy_elicitation_id(_CASCADE, _TRAJ, 3)
    assert elicit_calls[1][0] == agy_elicitation_id(_CASCADE, _TRAJ, 4)


@pytest.mark.asyncio
async def test_input_not_registered_match_is_case_insensitive() -> None:
    """A mixed-case 'Input Not Registered' is the retryable race, not a fatal error.

    Regression for Fix G: the race discriminator is matched case-INSENSITIVELY
    against agy's raw 500 body. A capitalized variant ('Input Not Registered for
    step 3') must still be treated as the timed-out-step race (re-read for a NEW
    higher-index WAITING step and re-deliver), NOT misclassified as fatal — which
    would silently drop the human's verdict.
    """
    pending = _pending_question(step_index=3)
    stale = _question_step(step_index=3)
    retry = _question_step(step_index=4)
    request, _ = _elicitation_returner(
        ElicitationResult(action="accept", content={"0": "Second"}),
        ElicitationResult(action="accept", content={"0": "Second"}),
    )
    # Mixed-case message (note the capitalization) — must still match the race.
    deliver = _DeliverRecorder(
        errors=[AntigravityRpcError("Input Not Registered for step 3"), None]
    )
    get_steps = _steps_returner([stale], [retry], [retry])

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=get_steps,
        request_elicitation=request,
        deliver=deliver,
    )

    # Treated as the retryable race: a second delivery was attempted at N+1.
    assert len(deliver.calls) == 2
    assert deliver.calls[1]["step_index"] == 4


# ---------------------------------------------------------------------------
# (c) permission accept
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_permission_accept_delivers_allow_true() -> None:
    """Permission accepted → deliver payload ``{"permission": {"allow": True}}``."""
    pending = _pending_permission(step_index=2)
    waiting = _permission_step(step_index=2)
    request, _ = _elicitation_returner(ElicitationResult(action="accept", content=None))
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert len(deliver.calls) == 1
    assert deliver.calls[0]["payload"] == {"permission": {"allow": True}}
    assert deliver.calls[0]["step_index"] == 2
    # #1200: Approve drives agy's TUI prompt to option 1 ("Yes") + Enter, so the
    # attended terminal advances (the RPC alone leaves the TUI prompt open).
    assert inject_tui.calls == [["1", "Enter"]]


@pytest.mark.asyncio
async def test_permission_reject_delivers_allow_false_and_types_no() -> None:
    """Permission rejected → deliver ``allow: False`` AND type option 4 ("No")."""
    pending = _pending_permission(step_index=2)
    waiting = _permission_step(step_index=2)
    request, _ = _elicitation_returner(ElicitationResult(action="decline", content=None))
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert deliver.calls[0]["payload"] == {"permission": {"allow": False}}
    # #1200: Reject drives agy's TUI prompt to option 4 ("No") + Enter.
    assert inject_tui.calls == [["4", "Enter"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("persist,digit", [("session", "2"), ("always", "3")])
@pytest.mark.parametrize("tui_fails", [False, True])
async def test_persist_accept_uses_only_the_native_menu(
    persist: str, digit: str, tui_fails: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """RPC must not close the menu before saving, even as a delivery fallback."""
    pending = _pending_permission(step_index=2, persist_pattern="ls")
    waiting = _permission_step(step_index=2, persist_pattern="ls")
    result = ElicitationResult.model_validate({"action": "accept", "_meta": {"persist": persist}})
    request, _ = _elicitation_returner(result)
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder(error=RuntimeError("pane exited") if tui_fails else None)

    async def inject(keys: list[str]) -> None:
        assert deliver.calls == [], "RPC would close the native permission menu"
        await inject_tui(keys)

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject,
    )

    assert deliver.calls == []
    assert inject_tui.calls == [[digit, "Enter"]]
    if tui_fails:
        assert "not falling back to RPC" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("persist", [None, "session", "always"])
@pytest.mark.parametrize("changed", ["command", "pattern", "no_persist"])
async def test_changed_permission_requires_fresh_consent(
    persist: str | None, changed: str
) -> None:
    """An old approval must never authorize a changed prompt, even once."""
    pending = _pending_permission(step_index=2, persist_pattern="ls")
    fallback = _permission_step(
        step_index=3,
        persist_pattern=None
        if changed == "no_persist"
        else "rm"
        if changed == "pattern"
        else "ls",
    )
    if changed == "command":
        fallback["requestedInteraction"]["permission"]["resource"]["target"] = "ls /private"
    result = ElicitationResult.model_validate(
        {"action": "accept", **({"_meta": {"persist": persist}} if persist else {})}
    )
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder()
    elicit_calls: list[str] = []

    async def request(eid: str, params: ElicitationRequestParams) -> ElicitationResult:
        elicit_calls.append(eid)
        # Neither channel may consume the old approval before the new answer.
        assert deliver.calls == []
        assert inject_tui.calls == []
        if len(elicit_calls) == 1:
            return result
        assert params.model_extra is not None
        assert (
            params.model_extra["command"]
            == fallback["requestedInteraction"]["permission"]["resource"]["target"]
        )
        return ElicitationResult(action="decline")

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([fallback]),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert elicit_calls == [
        agy_elicitation_id(_CASCADE, _TRAJ, 2),
        agy_elicitation_id(_CASCADE, _TRAJ, 3),
    ]
    assert len(deliver.calls) == 1
    assert deliver.calls[0]["step_index"] == 3
    assert deliver.calls[0]["payload"] == {"permission": {"allow": False}}
    assert inject_tui.calls == [["4", "Enter"]]


@pytest.mark.asyncio
async def test_changed_prompt_reusing_step_ids_does_not_deliver() -> None:
    """A changed prompt cannot inherit the verdict cached under the same ids."""
    pending = _pending_permission(step_index=2, persist_pattern="ls")
    changed = _permission_step(step_index=2, persist_pattern="rm")
    request, calls = _elicitation_returner(ElicitationResult(action="accept"))
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([changed]),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert len(calls) == 1
    assert deliver.calls == []
    assert inject_tui.calls == []


@pytest.mark.asyncio
async def test_fallback_gate_with_matching_pattern_still_types_persist_entry() -> None:
    """agy's own same-gate timeout-retry still honors the persist choice.

    The surfaced gate timed out and agy re-asked the SAME command with the SAME
    persist pattern at a new index. The on-screen menu offers the pattern the
    user consented to, so a persist accept must still type the always-allow
    entry rather than being needlessly downgraded.
    """
    pending = _pending_permission(step_index=2, persist_pattern="ls")
    fallback = _permission_step(step_index=3, persist_pattern="ls")
    result = ElicitationResult.model_validate(
        {"action": "accept", "_meta": {"persist": "session"}}
    )
    request, _ = _elicitation_returner(result)
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([fallback]),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert deliver.calls == []
    assert inject_tui.calls == [["2", "Enter"]]


@pytest.mark.asyncio
async def test_tui_dismissal_failure_does_not_undo_delivered_verdict() -> None:
    """A TUI send-keys failure is best-effort: the RPC verdict still stands.

    The backend step is already answered by the time the keystroke is typed, so a
    flaky/exited pane must NOT raise out of ``bridge_interaction`` (which would
    look like the verdict failed). The delivery is recorded; the TUI error is
    swallowed (logged).
    """
    pending = _pending_permission(step_index=2)
    waiting = _permission_step(step_index=2)
    request, _ = _elicitation_returner(ElicitationResult(action="accept", content=None))
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder(error=RuntimeError("the agy terminal exited"))

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    # The RPC verdict was delivered exactly once and the bridge returned cleanly
    # despite the TUI keystroke raising.
    assert len(deliver.calls) == 1
    assert deliver.calls[0]["payload"] == {"permission": {"allow": True}}
    assert inject_tui.calls == [["1", "Enter"]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "after_delivery",
    [
        [],
        [{**_permission_step(step_index=2), "status": "CORTEX_STEP_STATUS_DONE"}],
        [_permission_step(step_index=3)],
        [_question_step(step_index=2)],
        [_permission_step(step_index=2, persist_pattern="different-command")],
    ],
    ids=["closed", "done", "different-step", "different-kind", "changed-options"],
)
async def test_no_tui_keystroke_when_rpc_already_closed_the_menu(
    after_delivery: list[dict[str, Any]],
) -> None:
    """RPC delivery closes agy's menu, so typing the selection would become a chat prompt."""
    pending = _pending_permission(step_index=2)
    waiting = _permission_step(step_index=2)
    request, _ = _elicitation_returner(ElicitationResult(action="accept", content=None))
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        # A different or changed menu cannot consume this verdict's keys.
        get_steps=_steps_returner([waiting], after_delivery),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert len(deliver.calls) == 1
    assert inject_tui.calls == []


@pytest.mark.asyncio
async def test_no_tui_keystroke_when_post_delivery_reread_fails() -> None:
    """With the menu state unknown, typing risks a stray prompt, so nothing is sent."""
    pending = _pending_permission(step_index=2)
    waiting = _permission_step(step_index=2)
    request, _ = _elicitation_returner(ElicitationResult(action="accept", content=None))
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder()
    reads = {"n": 0}

    async def _get_steps() -> list[dict[str, Any]]:
        reads["n"] += 1
        if reads["n"] > 1:
            raise AntigravityRpcError("agy went away")
        return [waiting]

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_get_steps,
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert len(deliver.calls) == 1
    assert inject_tui.calls == []


@pytest.mark.asyncio
async def test_no_tui_keystroke_when_nothing_delivered() -> None:
    """When the elicitation returns None (timeout/cancel), no TUI key is typed."""
    pending = _pending_permission(step_index=2)
    waiting = _permission_step(step_index=2)
    request, _ = _elicitation_returner(None)
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert deliver.calls == []
    assert inject_tui.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verdict", "allow"),
    [
        ({"action": "accept"}, True),
        ({"action": "accept", "_meta": {"persist": "session"}}, True),
        ({"action": "decline"}, False),
        ({"action": "cancel"}, False),
    ],
    ids=["approve", "persist-approve", "deny", "cancel"],
)
async def test_a_cascade_without_a_pane_settles_every_verdict_over_rpc(
    verdict: dict[str, Any], allow: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """A sub-agent cascade has no menu to save a rule in, so its card offers none."""
    pending = _pending_permission(step_index=2, persist_pattern="ls")
    waiting = _permission_step(step_index=2, persist_pattern="ls")
    request, calls = _elicitation_returner(ElicitationResult.model_validate(verdict))
    deliver = _DeliverRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=None,
    )

    assert "always_allow_pattern" not in calls[0][1].model_dump()
    assert [(call["step_index"], call["payload"]) for call in deliver.calls] == [
        (2, {"permission": {"allow": allow}})
    ]
    assert "TUI" not in caplog.text


# ---------------------------------------------------------------------------
# (d) staleness before first delivery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_freshest_waiting_overrides_stale_captured_index() -> None:
    """Captured index N but freshest WAITING is N+1 → delivery targets N+1."""
    pending = _pending_question(step_index=5)  # captured at detection time
    fresher = _question_step(step_index=6)  # agy retried before the human answered
    request, _ = _elicitation_returner(ElicitationResult(action="accept", content={"0": "First"}))
    deliver = _DeliverRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([fresher]),
        request_elicitation=request,
        deliver=deliver,
    )

    assert len(deliver.calls) == 1
    assert deliver.calls[0]["step_index"] == 6  # NOT the stale 5


@pytest.mark.asyncio
async def test_delivery_pins_to_captured_step_over_distinct_higher_gate() -> None:
    """Captured step STILL WAITING + a DISTINCT higher-index same-kind WAITING gate
    in the snapshot → deliver to the CAPTURED step, never the higher one.

    Guards the mis-delivery the #1472 review flagged: ``_freshest_waiting`` alone
    picks the highest index, so verdict-A could land on gate-B if agy ever exposes
    two same-kind gates at once. The pin (``_waiting_step_at``) keeps the verdict on
    the gate it was surfaced for. The complementary timeout-retry case — captured
    gone, deliver to the fresher index — is covered by
    ``test_freshest_waiting_overrides_stale_captured_index``.
    """
    pending = _pending_question(step_index=5)  # the gate we surfaced
    captured = _question_step(step_index=5)  # still WAITING at verdict time
    distinct = _question_step(step_index=6)  # a DIFFERENT same-kind gate, higher index
    request, _ = _elicitation_returner(ElicitationResult(action="accept", content={"0": "First"}))
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([captured, distinct]),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert len(deliver.calls) == 1
    assert deliver.calls[0]["step_index"] == 5  # pinned to captured, NOT the higher 6


# ---------------------------------------------------------------------------
# (e) elicitation returns None (timeout / cancel)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_elicitation_none_does_not_deliver() -> None:
    """A None elicitation result (timeout/cancel) → no delivery, no crash."""
    pending = _pending_question(step_index=3)
    waiting = _question_step(step_index=3)
    request, _ = _elicitation_returner(None)
    deliver = _DeliverRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
    )

    assert deliver.calls == []


# ---------------------------------------------------------------------------
# Bounded retry + non-retryable error guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_fresh_waiting_step_skips_delivery() -> None:
    """No WAITING step at delivery time (all timed out) → no delivery, no crash."""
    pending = _pending_question(step_index=3)
    done = _question_step(step_index=3, status="CORTEX_STEP_STATUS_DONE")
    request, _ = _elicitation_returner(ElicitationResult(action="accept", content={"0": "Second"}))
    deliver = _DeliverRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([done]),
        request_elicitation=request,
        deliver=deliver,
    )

    assert deliver.calls == []


# ---------------------------------------------------------------------------
# _freshest_waiting: strict same-kind selection (Fix E)
# ---------------------------------------------------------------------------


def test_freshest_waiting_returns_none_for_only_different_kind() -> None:
    """A snapshot with ONLY a different-kind WAITING step yields ``None``.

    Regression for Fix E: the cross-kind ``any_kind`` fallback was dropped. agy
    keys delivery on ``trajectoryId``+``stepIndex`` with no kind check, so
    pairing an ask_question payload with a WAITING permission step would
    mis-deliver. With no same-kind WAITING step present, the function must return
    ``None`` (the caller then stops cleanly) rather than the other kind.
    """
    steps = [_permission_step(step_index=5)]
    assert _freshest_waiting(steps, kind="ask_question") is None


def test_freshest_waiting_returns_highest_same_kind() -> None:
    """Among same-kind WAITING steps the highest ``step_index`` is returned.

    Confirms the strict-same-kind change did not regress the freshest-wins
    selection, and that a higher-index DIFFERENT-kind step does not shadow it.
    """
    steps = [
        _question_step(step_index=2),
        _permission_step(step_index=9),  # higher index, wrong kind → ignored
        _question_step(step_index=4),
    ]
    fresh = _freshest_waiting(steps, kind="ask_question")
    assert fresh is not None
    assert fresh["kind"] == "ask_question"
    assert fresh["step_index"] == 4


@pytest.mark.asyncio
async def test_other_rpc_error_does_not_loop() -> None:
    """A non-'input not registered' RPC error stops the loop after one attempt."""
    pending = _pending_question(step_index=3)
    waiting = _question_step(step_index=3)
    request, _ = _elicitation_returner(ElicitationResult(action="accept", content={"0": "Second"}))
    deliver = _DeliverRecorder(errors=[AntigravityRpcError("trajectory not found")])

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
    )

    assert len(deliver.calls) == 1  # tried once, did not retry on an unrelated error


@pytest.mark.asyncio
async def test_retry_storm_is_bounded_by_max_retries() -> None:
    """Every delivery 500s with a fresh retry step → loop stops at max_retries."""
    pending = _pending_question(step_index=0)

    # get_steps always returns a fresh higher-index WAITING step; deliver always
    # raises 'input not registered'. Without a bound this would spin forever.
    counter = {"n": 0}

    async def _get_steps() -> list[dict[str, Any]]:
        counter["n"] += 1
        return [_question_step(step_index=counter["n"])]

    request, _ = _elicitation_returner(ElicitationResult(action="accept", content={"0": "Second"}))
    deliver = _DeliverRecorder(
        errors=[AntigravityRpcError("input not registered for step N")] * 50
    )

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_get_steps,
        request_elicitation=request,
        deliver=deliver,
        max_retries=3,
    )

    # Exactly max_retries delivery attempts, then it gives up.
    assert len(deliver.calls) == 3


# ---------------------------------------------------------------------------
# Deterministic id
# ---------------------------------------------------------------------------


def test_elicitation_id_is_deterministic_and_index_sensitive() -> None:
    """Same ids → same elicitation id; a different step_index → a different id."""
    a = agy_elicitation_id(_CASCADE, _TRAJ, 3)
    b = agy_elicitation_id(_CASCADE, _TRAJ, 3)
    c = agy_elicitation_id(_CASCADE, _TRAJ, 4)
    assert a == b
    assert a != c
    assert a.startswith("elicit_agy_")


# ---------------------------------------------------------------------------
# TUI injector binding (runner-hosted reader)
# ---------------------------------------------------------------------------


def test_tui_injector_for_binds_an_explicit_bridge_dir(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The injector takes its bridge dir as an argument, not from the spawn env.

    The reader runs INSIDE the runner process, which never carries
    ``HARNESS_ANTIGRAVITY_NATIVE_BRIDGE_DIR`` — that variable is set only for the
    harness subprocess. Resolving it from the env therefore failed every single
    web approval with "... is required", leaving agy's own permission prompt open
    in the pane while the backend step had already been answered.
    """
    import asyncio

    import omnigent.harnesses.antigravity_native.bridge as bridge_mod
    from omnigent.harnesses.antigravity_native.interactions import tui_injector_for

    monkeypatch.delenv("HARNESS_ANTIGRAVITY_NATIVE_BRIDGE_DIR", raising=False)
    calls: list[tuple[Any, tuple[str, ...]]] = []
    monkeypatch.setattr(
        bridge_mod,
        "send_interaction_keys_via_tui",
        lambda bridge_dir, *keys: calls.append((bridge_dir, keys)),
    )

    bridge_dir = tmp_path / "bridge"
    asyncio.run(tui_injector_for(bridge_dir)(["1", "Enter"]))

    assert calls == [(bridge_dir, ("1", "Enter"))]
