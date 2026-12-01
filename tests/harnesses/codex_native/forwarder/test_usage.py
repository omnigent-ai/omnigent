"""Usage tests for Codex forwarder."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.harnesses.codex_native import forwarder as fwd
from tests.harnesses.codex_native.forwarder._support import (
    _posted_cumulative_tokens,
    _RecordingClient,
    _Tokens,
    _usage_event,
)

# Frame sequences recorded from the official Codex app-server binaries against a
# mock Responses API. ``None`` marks where the child sessions are registered.
# Inherited frames carry the turn id of the source thread's turn.
_PARENT_TURN = "turn_thread_parent"
_PARENT_FRAMES = [
    _usage_event("thread_parent", (1000, 0, 100), (1000, 0, 100)),
    _usage_event("thread_parent", (2500, 1000, 110), (1500, 1000, 10)),
]
_PARENT_AFTER_FORK = _usage_event("thread_parent", (4500, 2000, 160), (2000, 1000, 50))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("events", "expected_child_posts"),
    [
        pytest.param(
            [
                None,
                *_PARENT_FRAMES,
                _PARENT_AFTER_FORK,
                _usage_event("thread_child", (2800, 1000, 140), (300, 0, 30)),
            ],
            {"conv_child": [(300, 0, 30)]},
            id="codex-0.149-fork-first-frame-adds-own-request",
        ),
        pytest.param(
            [
                None,
                *_PARENT_FRAMES,
                _usage_event("thread_child", (2500, 1000, 110), (1500, 1000, 10), _PARENT_TURN),
                _PARENT_AFTER_FORK,
                _usage_event("thread_child", (2800, 1000, 140), (300, 0, 30)),
            ],
            {"conv_child": [(0, 0, 0), (300, 0, 30)]},
            id="codex-0.149-resumed-fork-repeats-parent-totals",
        ),
        pytest.param(
            [
                _usage_event("thread_parent", (1000, 0, 100), (1000, 0, 100)),
                _usage_event("thread_parent", (6000, 4000, 110), (5000, 4000, 10)),
                _usage_event("thread_child", (6000, 4000, 110), (5000, 4000, 10), _PARENT_TURN),
                None,
                _usage_event("thread_child", (7000, 4000, 210), (1000, 0, 100)),
            ],
            {"conv_child": [(1000, 0, 100)]},
            id="thread-fork-seed-arrives-before-registration",
        ),
        pytest.param(
            [
                None,
                *_PARENT_FRAMES,
                _usage_event("thread_child", (300, 0, 30), (300, 0, 30)),
                _usage_event("thread_child", (700, 200, 60), (400, 200, 30)),
            ],
            {"conv_child": [(300, 0, 30), (700, 200, 60)]},
            id="codex-0.153-fresh-child",
        ),
        pytest.param(
            [
                None,
                *_PARENT_FRAMES,
                _usage_event("thread_child", (1000, 0, 100), (1000, 0, 100)),
                _usage_event("thread_sibling", (1000, 0, 100), (1000, 0, 100)),
                _usage_event("thread_sibling", (3000, 1000, 150), (2000, 1000, 50)),
            ],
            {
                "conv_child": [(1000, 0, 100)],
                "conv_sibling": [(1000, 0, 100), (3000, 1000, 150)],
            },
            id="codex-0.153-fresh-children-match-parent-and-sibling-totals",
        ),
    ],
)
async def test_child_usage_excludes_totals_inherited_from_forked_thread(
    tmp_path: Path, events: list[dict | None], expected_child_posts: dict[str, list[_Tokens]]
) -> None:
    """A forked Codex child posts only its own usage; the parent's stays unchanged.

    Forked threads start with the source thread's cumulative totals. Posting them
    as the child's usage double-counts the parent in the session's subtree cost.
    Fresh children whose usage equals another thread's must keep all of it.
    """
    client = _RecordingClient()
    state = fwd._CodexForwarderState(parent_session_id="conv_parent", mcp_startup_settled=True)
    parent_usage = fwd._SessionUsageCoalescer(client, "conv_parent")
    tracker = fwd._CodexElicitationTaskTracker()
    try:
        for event in events:
            if event is None:
                state.note_child_thread("thread_child", "conv_child")
                state.note_child_thread("thread_sibling", "conv_sibling")
                continue
            await fwd._handle_event(
                client,
                session_id="conv_parent",
                bridge_dir=tmp_path,
                event=event,
                usage_coalescer=parent_usage,
                elicitation_tracker=tracker,
                expected_thread_id="thread_parent",
                forwarder_state=state,
            )
    finally:
        await tracker.close()
        await state.close_child_streams()

    assert {
        child_session_id: _posted_cumulative_tokens(client.posts, child_session_id)
        for child_session_id in ("conv_child", "conv_sibling")
    } == {"conv_sibling": [], **expected_child_posts}
    parent_totals = [
        tuple(event["params"]["tokenUsage"]["total"].values())
        for event in events
        if event is not None and event["params"]["threadId"] == "thread_parent"
    ]
    assert _posted_cumulative_tokens(client.posts, "conv_parent") == parent_totals


def test_fresh_child_usage_decision_survives_forwarder_restart(tmp_path: Path) -> None:
    """A restarted forwarder keeps a fresh child's zero baseline instead of re-guessing it.

    After a restart the child's next frame no longer looks fresh, and its total
    minus its latest request can equal a parent total by coincidence.
    """
    parent_frame = _usage_event("thread_parent", (1000, 0, 100), (1000, 0, 100))["params"]
    first = fwd._CodexForwarderState(child_usage_baseline_dir=tmp_path)
    first.note_usage_frame(parent_frame, "thread_parent")
    first.note_usage_frame(
        _usage_event("thread_child", (700, 0, 70), (700, 0, 70))["params"], "thread_parent"
    )

    restarted = fwd._CodexForwarderState(child_usage_baseline_dir=tmp_path)
    restarted.note_usage_frame(parent_frame, "thread_parent")
    restarted.note_usage_frame(
        _usage_event("thread_child", (1700, 0, 170), (700, 0, 70))["params"], "thread_parent"
    )

    assert restarted.child_usage_baselines == {"thread_child": (0, 0, 0)}


# ── sub-agent usage pricing: seed the child coalescer's model ──────────


@pytest.mark.asyncio
async def test_usage_coalescer_seeded_model_rides_along_so_child_usage_prices() -> None:
    """A coalescer seeded with a model attaches it to its token post.

    Codex sub-agent (child-thread) usage is recorded on a coalescer created on
    the child-event path, where ``forwarder_state`` (the usual model source) is
    intentionally ``None`` — so ``record()`` receives no model. Without the
    constructor seed the token post carries no ``model``, the server leaves the
    child's ``total_cost_usd`` unpriced (``None``), and the sub-agent's spend
    drops out of the parent's subtree cost — letting it run past the budget.
    The seeded model must ride along on every token post so the server can
    price the cumulative tokens.
    """
    client = _RecordingClient()
    coalescer = fwd._SessionUsageCoalescer(client, "conv_child", model="gpt-5.5")
    # Mirror the child path exactly: a usage frame with NO model in record().
    coalescer.record({"tokenUsage": {"total": {"inputTokens": 46003, "outputTokens": 4141}}})
    await coalescer.flush()

    assert len(client.posts) == 1  # one external_session_usage post
    url, body = client.posts[0]
    assert url == "/v1/sessions/conv_child/events"
    assert body["type"] == "external_session_usage"
    data = body["data"]
    # The seeded model rides along — this is what lets the server price the
    # tokens into the child's total_cost_usd (the whole point of the fix).
    assert data["model"] == "gpt-5.5"
    # The cumulative token counts the server prices from are present.
    assert data["cumulative_input_tokens"] == 46003
    assert data["cumulative_output_tokens"] == 4141


@pytest.mark.asyncio
async def test_usage_coalescer_unseeded_omits_model() -> None:
    """Without a seed (and no model via record), the post carries no model.

    This is the pre-fix behavior that left a sub-agent's cost unpriced; the
    test pins the contrast so a regression dropping the seed is caught (the
    post would silently go back to model-less and the budget gap would return).
    """
    client = _RecordingClient()
    coalescer = fwd._SessionUsageCoalescer(client, "conv_child")  # no model seed
    coalescer.record({"tokenUsage": {"total": {"inputTokens": 100, "outputTokens": 5}}})
    await coalescer.flush()

    assert len(client.posts) == 1
    _url, body = client.posts[0]
    assert "model" not in body["data"]


@pytest.mark.asyncio
async def test_usage_posts_name_the_codex_thread_their_totals_belong_to() -> None:
    """Every token post carries its Codex thread, so the server credits each thread's growth.

    Codex's cumulative totals restart with a new thread (after a restart) or carry a
    predecessor's (a continuation); without the thread the server can only keep the
    session's highest total, and a long-lived session's later threads record nothing.
    """
    client = _RecordingClient()
    coalescer = fwd._SessionUsageCoalescer(client, "conv_main")
    coalescer.record(
        {
            "threadId": "thread_a",
            "tokenUsage": {"total": {"inputTokens": 900, "outputTokens": 90}},
        },
        model="gpt-5.6-luna",
    )
    await coalescer.flush()
    # A fresh thread after a restart reports lower totals; it still names itself.
    coalescer.record(
        {"threadId": "thread_b", "tokenUsage": {"total": {"inputTokens": 50, "outputTokens": 5}}}
    )
    await coalescer.flush()
    # A frame without a thread keeps the last one seen.
    coalescer.record({"tokenUsage": {"total": {"inputTokens": 80, "outputTokens": 8}}})
    await coalescer.flush()

    posted = [
        (body["data"]["usage_thread_id"], body["data"]["cumulative_input_tokens"])
        for _, body in client.posts
    ]
    assert posted == [("thread_a", 900), ("thread_b", 50), ("thread_b", 80)]
    assert all(body["data"]["model"] == "gpt-5.6-luna" for _, body in client.posts)


@pytest.mark.asyncio
async def test_a_usage_post_without_token_totals_names_no_thread() -> None:
    """Only token-bearing posts carry the thread; a context-only frame has nothing to price."""
    client = _RecordingClient()
    coalescer = fwd._SessionUsageCoalescer(client, "conv_main")
    coalescer.record(
        {"threadId": "thread_a", "tokenUsage": {"total": {"inputTokens": 900, "outputTokens": 90}}}
    )
    await coalescer.flush()
    coalescer.record(
        {
            "threadId": "thread_a",
            "tokenUsage": {
                "total": {"inputTokens": 900, "outputTokens": 90},
                "modelContextWindow": 400_000,
            },
        }
    )
    await coalescer.flush()
    assert "usage_thread_id" in client.posts[0][1]["data"]
    assert len(client.posts) == 2
    context_only = client.posts[1][1]["data"]
    assert "cumulative_input_tokens" not in context_only
    assert "usage_thread_id" not in context_only
