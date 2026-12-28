"""Usage tests for Codex forwarder."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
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
        pytest.param(
            [
                None,
                _usage_event("thread_parent", (500_000, 280_000, 200), (500_000, 280_000, 200)),
                _usage_event("thread_child", (800_000, 560_000, 300), (300_000, 280_000, 100)),
                _usage_event(
                    "thread_child", (300_000, 280_000, 100), (300_000, 280_000, 100), "reset"
                ),
                _usage_event(
                    "thread_child", (600_000, 560_000, 200), (300_000, 280_000, 100), "next"
                ),
                _usage_event(
                    "thread_child", (300_000, 280_000, 100), (300_000, 280_000, 100), "reset"
                ),
                _usage_event(
                    "thread_child", (900_000, 840_000, 300), (300_000, 280_000, 100), "last"
                ),
            ],
            {
                "conv_child": [
                    (300_000, 280_000, 100),
                    (300_000, 280_000, 100),
                    (600_000, 560_000, 200),
                    (900_000, 840_000, 300),
                ]
            },
            id="child-reset-keeps-epoch-through-real-routing",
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
async def test_overlapping_flushes_preserve_request_recorded_during_post(monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()
    posted = []

    async def post(client, session_id, *, event_type, data):
        posted.append(data)
        entered.set()
        await release.wait()
        return httpx.Response(200)

    monkeypatch.setattr(fwd, "_post_session_event", post)
    coalescer = fwd._SessionUsageCoalescer(_RecordingClient(), "conv", model="gpt-6-sol")
    coalescer.record(_usage_event("thread", (200_000, 0, 100), (200_000, 0, 100))["params"])
    first = asyncio.create_task(coalescer.flush())
    await entered.wait()
    second = asyncio.create_task(coalescer.flush())
    await asyncio.sleep(0)
    coalescer.record(_usage_event("thread", (500_000, 0, 200), (300_000, 0, 100))["params"])
    release.set()
    await asyncio.gather(first, second)
    assert [[item["sequence"] for item in data["codex_pricing_updates"]] for data in posted] == [
        [1],
        [2],
    ]
    assert posted[-1]["cumulative_input_tokens"] == 500_000


def test_old_child_replay_does_not_replace_reset_checkpoint(tmp_path: Path) -> None:
    state = fwd._CodexForwarderState(child_usage_baseline_dir=tmp_path)
    parent = _usage_event("parent", (1000, 0, 100), (1000, 0, 100))["params"]
    first = _usage_event("child", (1300, 0, 130), (300, 0, 30))["params"]
    second = _usage_event("child", (1600, 0, 160), (300, 0, 30))["params"]
    for frame in (parent, first, second, first):
        state.note_usage_frame(frame, "parent")
    restarted = fwd._CodexForwarderState(child_usage_baseline_dir=tmp_path)
    assert restarted.child_usage_baselines["child"] == (1000, 0, 100)
    state.note_usage_frame(
        _usage_event("child", (1400, 0, 140), (1400, 0, 140), "reset")["params"], "parent"
    )
    restarted = fwd._CodexForwarderState(child_usage_baseline_dir=tmp_path)
    assert restarted.child_usage_baselines["child"] == (0, 0, 0)


class _StatusClient(_RecordingClient):
    """Recording client whose responses use a status the test can change."""

    def __init__(self, status_code: int) -> None:
        super().__init__()
        self.status_code = status_code

    async def post(self, url: str, *, json: dict, timeout: float | None = None) -> httpx.Response:
        self.posts.append((url, json))
        return httpx.Response(self.status_code, request=httpx.Request("POST", url))


@pytest.mark.asyncio
async def test_rejected_usage_posts_keep_a_bounded_snapshot_backlog() -> None:
    from omnigent.llms.codex_usage import MAX_PRICING_UPDATES

    client = _StatusClient(403)
    coalescer = fwd._SessionUsageCoalescer(client, "conv", model="gpt-6-sol")
    request = (1_000, 0, 10)
    for index in range(1, 3 * MAX_PRICING_UPDATES + 1):
        total = (1_000 * index, 0, 10 * index)
        coalescer.record(_usage_event("thread", total, request, f"turn-{index}")["params"])
        await coalescer.flush()
    batch_sizes = [len(body["data"]["codex_pricing_updates"]) for _url, body in client.posts]
    assert max(batch_sizes) == MAX_PRICING_UPDATES

    client.status_code = 200
    await coalescer.flush()
    recovered = client.posts[-1][1]["data"]["codex_pricing_updates"]
    assert [item["sequence"] for item in recovered] == list(
        range(2 * MAX_PRICING_UPDATES + 1, 3 * MAX_PRICING_UPDATES + 1)
    )
    posts = len(client.posts)
    await coalescer.flush()
    assert len(client.posts) == posts


@pytest.mark.asyncio
async def test_dropped_reset_snapshot_still_marks_the_reset_boundary() -> None:
    from omnigent.llms.codex_usage import MAX_PRICING_UPDATES

    client = _StatusClient(403)
    coalescer = fwd._SessionUsageCoalescer(client, "conv", model="gpt-6-sol")
    coalescer.record(_usage_event("thread", (9_000, 0, 90), (9_000, 0, 90), "before")["params"])
    # The first new frame resets the counters; one more frame pushes it past the cap.
    for index in range(1, MAX_PRICING_UPDATES + 2):
        total = (1_000 * index, 0, 10 * index)
        coalescer.record(_usage_event("thread", total, (1_000, 0, 10), f"turn-{index}")["params"])
    client.status_code = 200
    await coalescer.flush()
    updates = client.posts[-1][1]["data"]["codex_pricing_updates"]
    assert len(updates) == MAX_PRICING_UPDATES
    assert updates[0]["sequence"] == 3
    assert updates[0]["counter_reset"] is True
