"""UI journey: a native Claude Code reply never renders above the message that prompted it."""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.conftest import configure_mock_llm, reset_mock_llm, set_fallback_mock_llm

from .test_message_render_parity import (
    _ASSISTANT,
    _USER,
    _WORKING,
    _ensure_chat_view,
    _item_text,
    _ordered_message_items,
    _turn_prompt,
)
from .test_native_claude_render_parity import (
    _CLAUDE_MOCK_MODEL,
    _MOCK_TURN_TIMEOUT_MS,
    _open_terminal_view,
    _wait_terminal_connected,
)

_TURNS = 3
_SETTLE_MS = 2_000
_EVIDENCE_DIR = os.environ.get("OMNIGENT_TURN_ORDER_EVIDENCE_DIR")

# Records every committed bubble order, and how many animation frames each order was on screen.
_ORDER_SAMPLER = """
() => {
  if (window.__turnOrder) return;
  const state = { samples: [], last: null };
  window.__turnOrder = state;
  const record = () => {
    const bubbles = Array.from(document.querySelectorAll('[data-testid="message-bubble"]'))
      .map((el) => [el.getAttribute("data-role"), (el.innerText || "").slice(0, 2000)]);
    const sig = JSON.stringify(bubbles);
    if (state.last && state.last.sig === sig) return;
    state.last = { t: performance.now(), sig, bubbles, frames: 0 };
    state.samples.push(state.last);
  };
  new MutationObserver(record).observe(document, {
    childList: true, subtree: true, characterData: true,
  });
  const tick = () => { if (state.last) state.last.frames += 1; requestAnimationFrame(tick); };
  requestAnimationFrame(tick);
  record();
}
"""


def _inversions(
    samples: list[dict[str, Any]], user_marker: str, reply_token: str, sent_at: float
) -> list[dict[str, Any]]:
    """Return the sampled orders in which the reply sits above its prompt, or shows without it."""
    found: list[dict[str, Any]] = []
    for index, sample in enumerate(samples):
        if sample["t"] < sent_at:
            continue
        roles_texts = sample["bubbles"]
        prompt_at = next(
            (
                i
                for i, (role, text) in enumerate(roles_texts)
                if role == "user" and user_marker in text
            ),
            None,
        )
        reply_at = [
            i
            for i, (role, text) in enumerate(roles_texts)
            if role == "assistant" and reply_token in text
        ]
        if not reply_at or (prompt_at is not None and min(reply_at) > prompt_at):
            continue
        ends = samples[index + 1]["t"] if index + 1 < len(samples) else sample["t"]
        found.append(
            {
                "ms_after_send": round(sample["t"] - sent_at, 1),
                "duration_ms": round(ends - sample["t"], 1),
                "frames": sample["frames"],
                "order": [(role, text[:160]) for role, text in roles_texts],
            }
        )
    return found


def _send_with_enter(page: Page, text: str) -> float:
    composer = page.get_by_label("Message the agent")
    expect(composer).to_be_editable(timeout=30_000)
    composer.fill(text)
    sent_at = page.evaluate("() => performance.now()")
    composer.press("Enter")
    return sent_at


def _script_reply(mock_url: str, user_marker: str, reply_token: str, pacing: str) -> None:
    set_fallback_mock_llm(mock_url, "default", reply_token)
    set_fallback_mock_llm(mock_url, _CLAUDE_MOCK_MODEL, reply_token)
    if pacing == "paced":
        words = " ".join(f"word{i}" for i in range(30))
        configure_mock_llm(
            mock_url,
            [{"text": f"{reply_token} {words}", "stream": True, "chunk_delay": 0.08}],
            match=user_marker,
            required_tools=["Bash"],
        )


@pytest.mark.nightly
@pytest.mark.timeout(420)
@pytest.mark.browser_context_args(record_video_size={"width": 1280, "height": 720})
@pytest.mark.parametrize("pacing", ["instant", "paced"])
def test_native_claude_reply_stays_below_its_prompt(
    request: pytest.FixtureRequest,
    native_claude_mock_session: tuple[str, str],
    mock_llm_server_url: str,
    pacing: str,
) -> None:
    """Each sent message stays above its reply while the reply streams, settles, and reloads."""
    base_url, session_id = native_claude_mock_session
    reset_mock_llm(mock_llm_server_url)
    page: Page = request.getfixturevalue("page")
    page_created_epoch = time.time()
    page.add_init_script(f"({_ORDER_SAMPLER})()")
    page.goto(f"{base_url}/c/{session_id}")
    _open_terminal_view(page)
    _wait_terminal_connected(page)
    _ensure_chat_view(page)
    page.evaluate(_ORDER_SAMPLER)
    time_origin_ms = page.evaluate("() => performance.timeOrigin")

    turns: list[dict[str, Any]] = []
    for index in range(1, _TURNS + 1):
        nonce = uuid.uuid4().hex[:8]
        user_marker, reply_token = f"usr-{index}-{nonce}", f"ast-{index}-{nonce}"
        _script_reply(mock_llm_server_url, user_marker, reply_token, pacing)
        sent_at = _send_with_enter(page, _turn_prompt(index, user_marker, reply_token))
        expect(page.locator(_ASSISTANT, has_text=reply_token).first).to_be_visible(
            timeout=_MOCK_TURN_TIMEOUT_MS
        )
        expect(page.locator(_WORKING)).to_have_count(0, timeout=_MOCK_TURN_TIMEOUT_MS)
        page.wait_for_timeout(_SETTLE_MS)
        settled = page.evaluate(
            "() => Array.from(document.querySelectorAll('[data-testid=\"message-bubble\"]'))"
            ".map((el) => [el.getAttribute('data-role'), el.innerText.slice(0, 160)])"
        )
        turns.append(
            {
                "index": index,
                "user_marker": user_marker,
                "reply_token": reply_token,
                "sent_at": sent_at,
                "settled_order": settled,
            }
        )

    samples = page.evaluate("() => window.__turnOrder.samples")
    for turn in turns:
        turn["inversions"] = _inversions(
            samples, turn["user_marker"], turn["reply_token"], turn["sent_at"]
        )
        turn["sent_epoch_s"] = (time_origin_ms + turn["sent_at"]) / 1000

    page.reload()
    _ensure_chat_view(page)
    expect(page.locator(_USER)).to_have_count(_TURNS, timeout=60_000)
    expect(page.locator(_ASSISTANT, has_text=turns[-1]["reply_token"]).first).to_be_visible(
        timeout=60_000
    )
    reloaded = page.evaluate(
        "() => Array.from(document.querySelectorAll('[data-testid=\"message-bubble\"]'))"
        ".map((el) => [el.getAttribute('data-role'), el.innerText.slice(0, 160)])"
    )
    stored = [
        (str(item.get("role")), _item_text(item)[:160])
        for item in _ordered_message_items(base_url, session_id)
    ]

    if _EVIDENCE_DIR:
        out = Path(_EVIDENCE_DIR) / f"turn-order-{pacing}-{session_id}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(
                {
                    "session_id": session_id,
                    "pacing": pacing,
                    "page_created_epoch_s": page_created_epoch,
                    "turns": turns,
                    "reloaded_order": reloaded,
                    "stored_order": stored,
                    "sample_count": len(samples),
                },
                indent=1,
            )
        )

    expected = []
    for turn in turns:
        expected += [("user", turn["user_marker"]), ("assistant", turn["reply_token"])]
    for label, order in (
        ("settled", turns[-1]["settled_order"]),
        ("reloaded", reloaded),
        ("stored", stored),
    ):
        observed = [
            (role, next((m for _, m in expected if m in text), None)) for role, text in order
        ]
        assert [pair for pair in observed if pair[1]] == expected, f"{label} order: {order}"
    inverted = {turn["index"]: turn["inversions"] for turn in turns if turn["inversions"]}
    assert not inverted, f"reply rendered above its prompt: {json.dumps(inverted)[:4000]}"
