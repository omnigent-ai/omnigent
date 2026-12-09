r"""E2E: AskUserQuestion renders as a web form (mock, no real Claude Code).

A background thread POSTs directly to the server's
``POST /v1/sessions/{session_id}/hooks/permission-request`` endpoint with an
``AskUserQuestion`` payload. The server parks the elicitation (long-poll), the
SPA renders it as an ``AskUserQuestionForm`` inside an ``ApprovalCard`` — radio
inputs for a single-select question and a Submit button. The test selects an
answer and submits it, confirming the parked HTTP call drains and the verdict
flowed back through the PermissionRequest round-trip.

This approach replaces the original native Claude Code session (real LLM turn)
with a seeded session and a synthetic hook POST — no real Claude Code needed,
test completes in seconds rather than minutes.

This is the structured-form counterpart to the binary approval card
(``test_approval_card.py``): the binary card covers a policy ASK, this covers
Claude's own question tool. It is the sibling of ``test_exit_plan_mode.py``:
both cover a Claude built-in tool that surfaces a structured card rather than
the binary policy ASK.

``test_answered_question_stays_outside_the_worked_fold`` covers the second
half of the story: where the ANSWERED card lands in the transcript once the
turn moves on. ``test_answered_question_survives_a_reload`` covers the third:
the card is rebuilt from the persisted tool call, since the elicitation that
carried it live is never stored.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.polling import poll_until

_log = logging.getLogger(__name__)

_APPROVAL_CARD = '[data-testid="approval-card"]'
_FORM = '[data-testid="ask-user-question-form"]'
_SUBMIT = '[data-testid="ask-user-question-submit"]'
_WORKED_FOLD = '[data-testid="turn-worked-fold"]'
_COMPOSER = "Send a message…"

_MOCK_ELICITATION_TIMEOUT_MS = 15_000
# A mock-LLM turn is fast, but this one is paused mid-flight on the gate
# and only settles after the answer + release round-trip.
_TURN_TIMEOUT_MS = 60_000

# The exact option labels used in the hook payload and form assertions.
_OPTION_ONE = "Alpha"
_OPTION_TWO = "Bravo"


def _pending_elicitations(base_url: str, session_id: str) -> list[dict]:
    """Return the session snapshot's pending elicitation events (owner view)."""
    resp = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
    resp.raise_for_status()
    return resp.json().get("pending_elicitations") or []


def _post_ask_user_question(base_url: str, session_id: str, holder: dict) -> threading.Thread:
    """Park an ``AskUserQuestion`` permission request on *session_id*.

    The call blocks server-side until the web verdict lands, so it runs on
    its own thread; join it after answering the card.

    :param base_url: Server base URL.
    :param session_id: Session to raise the prompt on.
    :param holder: Dict the thread writes ``response`` / ``error`` into.
    :returns: The started thread.
    """

    def _post() -> None:
        try:
            resp = httpx.post(
                f"{base_url}/v1/sessions/{session_id}/hooks/permission-request",
                json={
                    "tool_name": "AskUserQuestion",
                    "tool_input": {
                        "questions": [
                            {
                                "question": "Which option do you prefer?",
                                "options": [_OPTION_ONE, _OPTION_TWO],
                            }
                        ]
                    },
                },
                timeout=60.0,
            )
            resp.raise_for_status()
            holder["response"] = resp.json()
        except Exception as exc:
            holder["error"] = exc

    thread = threading.Thread(target=_post, daemon=True)
    thread.start()
    return thread


@pytest.mark.timeout(90)
def test_ask_user_question_form_renders_and_submits(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Mock AskUserQuestion permission-request → web form renders → answer → prompt drains."""
    base_url, session_id = seeded_session
    _log.info("seeded session ready: base_url=%s session_id=%s", base_url, session_id)

    result_holder: dict = {}
    hook_thread = _post_ask_user_question(base_url, session_id, result_holder)

    # Let the server park the elicitation before the SPA tries to render it.
    page.wait_for_timeout(500)

    page.goto(f"{base_url}/c/{session_id}")

    card = (
        page.locator(f'{_APPROVAL_CARD}[data-state="pending"]')
        .filter(has=page.locator(_FORM))
        .first
    )
    expect(card).to_be_visible(timeout=_MOCK_ELICITATION_TIMEOUT_MS)
    form = card.locator(_FORM)
    expect(form).to_be_visible(timeout=_MOCK_ELICITATION_TIMEOUT_MS)
    expect(form.get_by_text(_OPTION_ONE, exact=True)).to_be_visible()
    expect(form.get_by_text(_OPTION_TWO, exact=True)).to_be_visible()
    assert _pending_elicitations(base_url, session_id), "server has no parked elicitation"

    form.get_by_role("radio", name=_OPTION_ONE).check()
    form.locator(_SUBMIT).click()

    responded = page.locator(f'{_APPROVAL_CARD}[data-state="responded"]').first
    expect(responded).to_be_visible(timeout=_MOCK_ELICITATION_TIMEOUT_MS)

    hook_thread.join(timeout=30)
    if "error" in result_holder:
        raise AssertionError(f"hook thread failed: {result_holder['error']}") from result_holder[
            "error"
        ]

    poll_until(lambda: not _pending_elicitations(base_url, session_id))


@pytest.mark.timeout(90)
@pytest.mark.parametrize("surface", ["chat", "inbox"])
def test_devin_question_hook_round_trip_survives_reload(
    page: Page,
    seeded_session: tuple[str, str],
    surface: str,
) -> None:
    """A native Devin hook collects a web answer and returns it in Devin's input shape."""
    base_url, session_id = seeded_session
    question = "Which color should the browser demo use?"
    tool_input = {
        "questions": [
            {
                "question": question,
                "header": "Color",
                "multi_select": False,
                "options": [
                    {"label": "Blue", "description": "A calm primary color"},
                    {"label": "Green", "description": "A fresh primary color"},
                ],
            }
        ]
    }
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "ask_user_question",
        "tool_input": tool_input,
        "tool_use_id": "question-web-round-trip",
        "prompt_id": "prompt-web-round-trip",
    }
    repo_root = Path(__file__).resolve().parents[3]
    hook = subprocess.Popen(
        [sys.executable, "-m", "omnigent.harnesses.devin_native.hook"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=repo_root,
        env={
            **os.environ,
            "PYTHONPATH": str(repo_root),
            "_OMNIGENT_SERVER_URL": base_url,
            "_OMNIGENT_SESSION_ID": session_id,
            "_OMNIGENT_AUTH_HEADERS": "{}",
        },
    )
    try:
        assert hook.stdin is not None
        hook.stdin.write(json.dumps(payload))
        hook.stdin.close()
        page.goto(f"{base_url}/c/{session_id}" if surface == "chat" else f"{base_url}/inbox")

        card = page.locator(f'{_APPROVAL_CARD}[data-state="pending"]').filter(has_text=question)
        expect(card.locator(_FORM)).to_be_visible(timeout=_MOCK_ELICITATION_TIMEOUT_MS)
        expect(card.get_by_text("Devin needs your input")).to_be_visible()
        expect(card.get_by_text(question, exact=True)).to_be_visible()
        row = page.locator("li").filter(has=page.locator(f'a[href="/c/{session_id}"]'))
        awaiting = row.locator('[data-testid="session-state-badge"][data-state="awaiting"]')
        expect(awaiting).to_be_visible()
        pending = _pending_elicitations(base_url, session_id)
        assert len(pending) == 1

        page.reload()
        expect(card.locator(_FORM)).to_be_visible(timeout=_MOCK_ELICITATION_TIMEOUT_MS)
        assert (
            _pending_elicitations(base_url, session_id)[0]["elicitation_id"]
            == pending[0]["elicitation_id"]
        )
        card.get_by_role("radio", name="Green", exact=False).check()
        card.locator(_SUBMIT).click()

        if surface == "chat":
            answered = page.locator(f'{_APPROVAL_CARD}[data-state="responded"]').first
            expect(answered).to_contain_text("Green")
        else:
            expect(card).to_have_count(0)
        hook.wait(timeout=20)
        assert hook.stdout is not None and hook.stderr is not None
        stdout, stderr = hook.stdout.read(), hook.stderr.read()
        assert hook.returncode == 0, stderr
        verdict = json.loads(stdout)["hookSpecificOutput"]
        assert verdict["hookEventName"] == "PreToolUse"
        assert verdict["permissionDecision"] == "allow"
        assert verdict["updatedInput"] == {
            **tool_input,
            "answers": {question: {"selected": ["Green"]}},
        }
        poll_until(lambda: not _pending_elicitations(base_url, session_id))
        expect(awaiting).to_have_count(0)
    finally:
        if hook.poll() is None:
            hook.kill()
            hook.wait(timeout=5)
        for pipe in (hook.stdin, hook.stdout, hook.stderr):
            if pipe is not None:
                pipe.close()


@pytest.mark.timeout(180)
def test_answered_question_stays_outside_the_worked_fold(
    page: Page,
    paused_mid_turn_session: tuple[str, str, str],
) -> None:
    """An answered question card is a turn boundary, not a step of the work.

    The turn pauses between its two tool calls (mock-LLM gate), an
    AskUserQuestion prompt is raised into that window, and the test answers
    it before releasing the turn to finish. The answer is the USER's
    contribution, so the settled transcript must read:

        [Worked for … ]   ← the work before the question
        [answered card]   ← visible, outside any fold
        [Worked for … ]   ← the work after the answer
        Workspace inspected.

    The card used to be grouped with the turn that asked, which folded it
    into the single "Worked for" row — hiding what the user answered behind
    a disclosure triangle, under a label claiming the agent did it.
    """
    base_url, session_id, mock_url = paused_mid_turn_session

    page.goto(f"{base_url}/c/{session_id}")
    composer = page.get_by_placeholder(_COMPOSER)
    expect(composer).to_be_visible(timeout=30_000)
    composer.fill("Inspect the workspace.")
    page.get_by_role("button", name="Send", exact=True).click()

    # The turn is now blocked on the mock gate, its first tool call already
    # rendered — the window the question lands in.
    poll_until(lambda: httpx.get(f"{mock_url}/gate/pending", timeout=5.0).json()["pending"])

    result_holder: dict = {}
    hook_thread = _post_ask_user_question(base_url, session_id, result_holder)

    form = page.locator(f'{_APPROVAL_CARD}[data-state="pending"]').locator(_FORM).first
    expect(form).to_be_visible(timeout=_MOCK_ELICITATION_TIMEOUT_MS)
    form.get_by_role("radio", name=_OPTION_ONE).check()
    form.locator(_SUBMIT).click()

    answered = page.locator(f'{_APPROVAL_CARD}[data-state="responded"]').first
    expect(answered).to_be_visible(timeout=_MOCK_ELICITATION_TIMEOUT_MS)

    hook_thread.join(timeout=30)
    if "error" in result_holder:
        raise AssertionError(f"hook thread failed: {result_holder['error']}") from result_holder[
            "error"
        ]

    # Let the same turn run its second tool call and wrap-up text.
    assert httpx.post(f"{mock_url}/gate/release", timeout=5.0).json()["released"]
    expect(page.get_by_text("Workspace inspected.")).to_be_visible(timeout=_TURN_TIMEOUT_MS)

    # Both stretches of work fold; the answer between them does not.
    expect(page.locator(_WORKED_FOLD)).to_have_count(2, timeout=_TURN_TIMEOUT_MS)
    expect(answered).to_be_visible()
    expect(page.locator(f"{_WORKED_FOLD} {_APPROVAL_CARD}")).to_have_count(0)

    # The card reads as a settled answer, not a still-open request: it shows
    # what was chosen, without the pending-tense "wants to call" ask.
    expect(answered).to_contain_text(_OPTION_ONE)
    expect(answered).not_to_contain_text("wants to call")


@pytest.mark.timeout(120)
def test_answered_question_survives_a_reload(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """The answered card comes back on refresh, rebuilt from the tool call.

    Elicitations are never persisted, so a reload sees only the
    ``AskUserQuestion`` call and the result naming what the user picked. The
    exchange used to vanish at that point — the question became a raw-JSON
    row inside the "Worked for" fold and the answer disappeared entirely.
    Hydration now rebuilds the card from that pair, landing it where the live
    stream put it: outside the fold, between the two stretches of work.

    Seeds the settled turn straight into the store rather than replaying a
    gated turn — a refresh reads history, so history is the whole input.
    """
    from omnigent.entities import (
        FunctionCallData,
        FunctionCallOutputData,
        MessageData,
        NewConversationItem,
    )
    from tests.e2e_ui.conftest import seed_committed_items

    base_url, session_id = seeded_session
    question = "Which option do you prefer?"
    response_id = "resp_answered"

    def _item(type_: str, data: object) -> object:
        return NewConversationItem(type=type_, response_id=response_id, data=data)

    seed_committed_items(
        session_id,
        [
            _item(
                "message",
                MessageData(role="user", content=[{"type": "input_text", "text": "Inspect it."}]),
            ),
            # Work before the question.
            _item(
                "function_call",
                FunctionCallData(
                    agent="claude-native-ui",
                    name="Bash",
                    arguments='{"command": "ls"}',
                    call_id="call_before",
                ),
            ),
            _item(
                "function_call_output", FunctionCallOutputData(call_id="call_before", output="a")
            ),
            _item(
                "function_call",
                FunctionCallData(
                    agent="claude-native-ui",
                    name="AskUserQuestion",
                    arguments=json.dumps(
                        {
                            "questions": [
                                {
                                    "question": question,
                                    "header": "Choice",
                                    "multiSelect": False,
                                    "options": [
                                        {"label": _OPTION_ONE, "description": "first"},
                                        {"label": _OPTION_TWO, "description": "second"},
                                    ],
                                }
                            ]
                        }
                    ),
                    call_id="call_ask",
                ),
            ),
            _item(
                "function_call_output",
                FunctionCallOutputData(
                    call_id="call_ask",
                    output=(
                        f'Your questions have been answered: "{question}"="{_OPTION_ONE}". '
                        "You can now continue with these answers in mind."
                    ),
                ),
            ),
            # Work after the answer.
            _item(
                "function_call",
                FunctionCallData(
                    agent="claude-native-ui",
                    name="Bash",
                    arguments='{"command": "pwd"}',
                    call_id="call_after",
                ),
            ),
            _item(
                "function_call_output", FunctionCallOutputData(call_id="call_after", output="/w")
            ),
            _item(
                "message",
                MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "Workspace inspected."}],
                    agent="claude-native-ui",
                ),
            ),
        ],
    )

    page.goto(f"{base_url}/c/{session_id}")
    expect(page.get_by_text("Workspace inspected.")).to_be_visible(timeout=30_000)

    # The card is back, showing the question and the answer, and naming the
    # product that asked.
    answered = page.locator(f'{_APPROVAL_CARD}[data-state="responded"]').first
    expect(answered).to_be_visible(timeout=_MOCK_ELICITATION_TIMEOUT_MS)
    expect(answered).to_contain_text(question)
    expect(answered).to_contain_text(_OPTION_ONE)
    expect(answered).to_contain_text("Claude Code")

    # Same layout the live answer produced: work folds on either side of it,
    # and the card itself is never inside a fold.
    expect(page.locator(_WORKED_FOLD)).to_have_count(2)
    expect(page.locator(f"{_WORKED_FOLD} {_APPROVAL_CARD}")).to_have_count(0)


@pytest.mark.timeout(90)
def test_page_keys_and_escape_in_the_custom_answer_do_not_answer_the_question(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Keys pressed on the page leave the question pending, and Escape keeps the typed answer."""
    base_url, session_id = seeded_session
    result_holder: dict = {}
    hook_thread = _post_ask_user_question(base_url, session_id, result_holder)
    # Let the server park the elicitation before the SPA renders it.
    page.wait_for_timeout(500)

    page.goto(f"{base_url}/c/{session_id}")
    card = (
        page.locator(f'{_APPROVAL_CARD}[data-state="pending"]')
        .filter(has=page.locator(_FORM))
        .first
    )
    expect(card).to_be_visible(timeout=_MOCK_ELICITATION_TIMEOUT_MS)
    form = card.locator(_FORM)
    # Move focus off anything the page focused on load, so the keys land on the page body.
    page.evaluate("() => document.activeElement && document.activeElement.blur()")

    page.keyboard.press("Enter")
    page.keyboard.press("Escape")
    page.keyboard.press("2")
    # A key that answered would reach the hook within milliseconds; the window lets it land first.
    page.wait_for_timeout(1000)  # custom-lint: disable=sleep-then-assert -- absence is checked
    assert "response" not in result_holder and "error" not in result_holder, (
        "a page key answered the question"
    )
    assert _pending_elicitations(base_url, session_id), "the server dropped the pending question"
    expect(form.get_by_role("radio", name=_OPTION_TWO)).not_to_be_checked()

    custom = form.locator('[data-testid="ask-user-question-custom-input"]')
    custom.click()
    page.keyboard.type("Charlie")
    page.keyboard.press("Escape")
    expect(custom).to_have_value("Charlie")

    # Submit sends the typed answer. Had Escape declined, the hook would have returned already.
    form.locator(_SUBMIT).click()
    hook_thread.join(timeout=30)
    if "error" in result_holder:
        raise AssertionError(f"hook thread failed: {result_holder['error']}") from result_holder[
            "error"
        ]
    answers = result_holder["response"]["hookSpecificOutput"]["decision"]["updatedInput"][
        "answers"
    ]
    assert answers == {"Which option do you prefer?": "Charlie"}, answers


@pytest.mark.timeout(90)
def test_offline_answer_says_not_sent_and_retry_delivers_it(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """An answer sent while offline reads "Not sent"; Retry after reconnecting delivers it."""
    base_url, session_id = seeded_session
    result_holder: dict = {}
    hook_thread = _post_ask_user_question(base_url, session_id, result_holder)
    # Let the server park the elicitation before the SPA renders it.
    page.wait_for_timeout(500)

    page.goto(f"{base_url}/c/{session_id}")
    card = (
        page.locator(f'{_APPROVAL_CARD}[data-state="pending"]')
        .filter(has=page.locator(_FORM))
        .first
    )
    expect(card).to_be_visible(timeout=_MOCK_ELICITATION_TIMEOUT_MS)
    form = card.locator(_FORM)
    form.get_by_role("radio", name=_OPTION_TWO).check()

    page.context.set_offline(True)
    form.locator(_SUBMIT).click()
    notice = card.locator('[data-testid="approval-send-failure"]')
    expect(notice).to_contain_text(
        "Not sent. You're offline.", timeout=_MOCK_ELICITATION_TIMEOUT_MS
    )
    # The selection stays, and the server still holds the question.
    expect(form.get_by_role("radio", name=_OPTION_TWO)).to_be_checked()
    assert hook_thread.is_alive(), "the answer reached the hook while offline"

    page.context.set_offline(False)
    card.get_by_role("button", name="Retry").click()
    hook_thread.join(timeout=30)
    if "error" in result_holder:
        raise AssertionError(f"hook thread failed: {result_holder['error']}") from result_holder[
            "error"
        ]
    answers = result_holder["response"]["hookSpecificOutput"]["decision"]["updatedInput"][
        "answers"
    ]
    assert answers == {"Which option do you prefer?": _OPTION_TWO}, answers
