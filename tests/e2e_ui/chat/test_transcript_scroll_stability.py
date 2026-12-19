"""Full-stack coverage reserved for pagination and live streaming."""

from __future__ import annotations

import time
from itertools import pairwise
from typing import Any
from unittest.mock import patch

from playwright.sync_api import Page, expect

from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import _server_state, configure_mock_llm

# Two items per turn: more than the initial window plus one older page, so
# scrolling back lands at least two pages.
_TURNS = 200
_NEWEST_REPLY = f"reply number {_TURNS - 1}"
_VIEWPORT = {"width": 1280, "height": 480}
_TAG_SCROLLER = """
() => {
  const log = document.querySelector('[role="log"]');
  let best = null;
  log.querySelectorAll('*').forEach((el) => {
    if (el.scrollHeight > el.clientHeight + 4) {
      if (!best || el.scrollHeight > best.scrollHeight) best = el;
    }
  });
  const el = best || log;
  el.setAttribute('data-pw-scroller', '1');
  el.scrollTop = el.scrollHeight;
  return el.scrollHeight > el.clientHeight + 4;
}
"""

_WATCH = """
() => {
  const el = document.querySelector('[data-pw-scroller]');
  const desc = Object.getOwnPropertyDescriptor(Element.prototype, 'scrollTop');
  window.__writes = [];
  window.__thumbHeights = [];
  const log = (from, to) => window.__writes.push([
    performance.now(), Math.round(from), Math.round(to), Math.round(desc.get.call(el))]);
  Object.defineProperty(el, 'scrollTop', {
    configurable: true,
    get() { return desc.get.call(this); },
    set(v) { const from = desc.get.call(this); desc.set.call(this, v); log(from, v); },
  });
  const origScrollTo = el.scrollTo.bind(el);
  el.scrollTo = (...args) => {
    const from = desc.get.call(el);
    const result = origScrollTo(...args);
    log(from, typeof args[0] === 'object' ? args[0].top : args[1]);
    return result;
  };
  const sample = () => {
    const thumb = document.querySelector('[data-testid="transcript-scrollbar-thumb"]');
    if (thumb) {
      const h = Math.round(thumb.getBoundingClientRect().height);
      if (window.__thumbHeights.at(-1) !== h) window.__thumbHeights.push(h);
    }
    requestAnimationFrame(sample);
  };
  requestAnimationFrame(sample);
}
"""

_TRACK_ROWS = """
() => {
  const el = document.querySelector('[data-pw-scroller]');
  window.__rowSamples = [];
  const sample = () => {
    const rows = {};
    for (const row of el.querySelectorAll('[data-index]'))
      rows[row.getAttribute('data-bubble-key')] = Math.round(row.getBoundingClientRect().top);
    window.__rowSamples.push([performance.now(), Math.round(el.scrollTop), rows]);
  };
  const tick = () => {
    const observer = new ResizeObserver(() => { sample(); observer.disconnect(); });
    observer.observe(el);
    requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
}
"""

_READING = """
() => {
  const el = document.querySelector('[data-pw-scroller]');
  return { writes: window.__writes, rowSamples: window.__rowSamples,
    thumbHeights: window.__thumbHeights,
    trackHeight: document.querySelector('[data-testid="transcript-scrollbar"]')
      .getBoundingClientRect().height,
    scrollHeight: el.scrollHeight, clientHeight: el.clientHeight };
}
"""


def _seed_turns(session_id: str) -> None:
    """Seed long settled history for the retained streaming integration test."""
    from omnigent.entities import MessageData, NewConversationItem
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )

    items: list[NewConversationItem] = []
    for turn in range(_TURNS):
        response_id = f"resp_scroll_{turn:03d}"
        items.extend(
            [
                NewConversationItem(
                    type="message",
                    response_id=response_id,
                    data=MessageData(
                        role="user",
                        content=[{"type": "input_text", "text": f"prompt number {turn}"}],
                    ),
                ),
                NewConversationItem(
                    type="message",
                    response_id=response_id,
                    data=MessageData(
                        role="assistant",
                        content=[
                            {
                                "type": "output_text",
                                "text": f"reply number {turn}\n\n"
                                + "\n\n".join(f"detail line {turn}.{line}" for line in range(6)),
                            }
                        ],
                        agent="hello_world",
                    ),
                ),
            ]
        )
    SqlAlchemyConversationStore(str(_server_state["database_uri"])).append(session_id, items)


def _row_moves(
    samples: list[list[Any]], writers: list[list[float]], since: float
) -> list[tuple[float, int]]:
    moves: list[tuple[float, int]] = []
    for (t0, st0, rows0), (t1, st1, rows1) in pairwise(samples):
        if t1 < since:
            continue
        common = [key for key in rows0 if key in rows1]
        if not common:
            continue
        programmatic = sum(
            int(write[3]) - int(write[1]) for write in writers if t0 < write[0] <= t1
        )
        reader = (st1 - st0) - programmatic
        leftovers = sorted((rows1[key] - rows0[key]) + reader for key in common)
        unexplained = leftovers[len(leftovers) // 2]
        if abs(unexplained) > 4:
            moves.append((t1, unexplained))
    return moves


def test_scrolling_back_through_history_never_moves_the_offset(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Paged history holds the reader and sizes the thumb to the loaded share."""
    base_url, session_id = seeded_session
    _seed_turns(session_id)
    page_fetches: list[str] = []
    page.on(
        "request",
        lambda request: page_fetches.append(request.url) if "after=" in request.url else None,
    )
    page.set_viewport_size(_VIEWPORT)
    page.goto(f"{base_url}/c/{session_id}")
    expect(page.get_by_text(_NEWEST_REPLY).first).to_be_visible(timeout=30_000)
    assert page.evaluate(_TAG_SCROLLER), "transcript did not overflow; seed more turns"
    page.wait_for_timeout(500)
    page.mouse.move(_VIEWPORT["width"] // 2, _VIEWPORT["height"] // 2)
    page.mouse.wheel(0, -400)
    page.wait_for_timeout(400)
    page.evaluate(_WATCH)
    page.evaluate(_TRACK_ROWS)
    started = page.evaluate("() => performance.now()")
    for _ in range(40):
        for _ in range(10):
            page.mouse.wheel(0, -240)
            page.wait_for_timeout(16)
        page.wait_for_timeout(250)
        if len(page_fetches) >= 2:
            break
    page.wait_for_timeout(1500)
    reading = page.evaluate(_READING)
    assert len(page_fetches) >= 2, page_fetches
    assert _row_moves(reading["rowSamples"], reading["writes"], started) == []
    heights = reading["thumbHeights"]
    assert heights == sorted(heights, reverse=True), reading
    expected = max(
        56, round(reading["trackHeight"] * reading["clientHeight"] / reading["scrollHeight"])
    )
    assert abs(heights[-1] - expected) <= 2, (heights[-1], expected, reading)


def test_thumb_dragged_past_the_end_waits_for_the_pointer_to_return(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Pointer travel past the track's end is owed back before the thumb moves again."""
    base_url, session_id = seeded_session
    _seed_turns(session_id)
    page.set_viewport_size(_VIEWPORT)
    page.goto(f"{base_url}/c/{session_id}")
    expect(page.get_by_text(_NEWEST_REPLY).first).to_be_visible(timeout=30_000)
    assert page.evaluate(_TAG_SCROLLER), "transcript did not overflow; seed more turns"
    page.wait_for_timeout(500)
    thumb = page.get_by_test_id("transcript-scrollbar-thumb")
    scroller = page.locator("[data-pw-scroller]")

    def scroll_top() -> float:
        return scroller.evaluate("(el) => el.scrollTop")

    def thumb_top() -> float:
        box = thumb.bounding_box()
        assert box is not None
        return box["y"]

    # Grab the thumb at the bottom and pull the pointer 120px below the track.
    box = thumb.bounding_box()
    assert box is not None
    x, grab_y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    resting_thumb = thumb_top()
    page.mouse.move(x, grab_y)
    page.mouse.down()
    page.mouse.move(x, grab_y + 120, steps=6)
    bottom = scroll_top()
    # Most of the way back, the thumb has not left the bottom.
    page.mouse.move(x, grab_y + 20, steps=5)
    assert scroll_top() == bottom
    assert abs(thumb_top() - resting_thumb) <= 1
    # Past the grab point the thumb follows again.
    page.mouse.move(x, grab_y - 10, steps=3)
    assert scroll_top() < bottom
    assert thumb_top() < resting_thumb
    page.mouse.up()


# --- Scrolling back and forth under a resting pointer frees the rows it unmounts ---

_RESCROLL_VIEWPORT = {"width": 1280, "height": 900}
_RESCROLL_CYCLES = 4
_RESCROLL_STEPS = 8
# Unmounted rows are about 100 nodes each and a re-scroll passes dozens of them; a
# leak-free transcript stays within a few hundred nodes across the measured cycles.
_MAX_NODE_GROWTH = 1_000

# Every painted frame: which rows are mounted and which bubble the pointer is over.
_TRACK_HOVER = """
() => {
  window.__seenRows = new Set();
  window.__hoveredBubbles = new Set();
  const tick = () => {
    for (const row of document.querySelectorAll('[data-index]'))
      window.__seenRows.add(row.getAttribute('data-bubble-key'));
    const hovered = document.querySelector('[data-testid="message-bubble"]:hover');
    const row = hovered && hovered.closest('[data-index]');
    if (row) window.__hoveredBubbles.add(row.getAttribute('data-bubble-key'));
    requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
}
"""

# Opacity of the fading action row that holds a bubble's Copy button.
_ACTIONS_OPACITY = """
(bubble) => {
  const copy = [...bubble.querySelectorAll('button')].find((b) => b.textContent.trim() === 'Copy');
  for (let el = copy; el && el !== bubble; el = el.parentElement) {
    const style = getComputedStyle(el);
    if (style.transitionProperty.split(', ').includes('opacity')) return style.opacity;
  }
  return null;
}
"""


def test_rescrolling_history_frees_unmounted_rows_and_keeps_hover_actions(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Rows that unmount under a resting pointer are freed; hovering still reveals actions."""
    base_url, session_id = seeded_session
    _seed_turns(session_id)
    page_fetches: list[str] = []
    page.on(
        "request",
        lambda request: page_fetches.append(request.url) if "after=" in request.url else None,
    )
    page.set_viewport_size(_RESCROLL_VIEWPORT)
    page.goto(f"{base_url}/c/{session_id}")
    expect(page.get_by_text(_NEWEST_REPLY).first).to_be_visible(timeout=30_000)
    assert page.evaluate(_TAG_SCROLLER), "transcript did not overflow; seed more turns"
    page.wait_for_timeout(500)

    # Hover reveals an older reply's actions, which rest hidden.
    older_reply = page.locator('[data-testid="message-bubble"][data-role="assistant"]').nth(-2)
    page.mouse.move(_RESCROLL_VIEWPORT["width"] - 5, _RESCROLL_VIEWPORT["height"] - 5)
    poll_until(lambda: older_reply.evaluate(_ACTIONS_OPACITY) == "0", timeout_s=10, interval_s=0.1)
    older_reply.hover()
    poll_until(lambda: older_reply.evaluate(_ACTIONS_OPACITY) == "1", timeout_s=10, interval_s=0.1)

    cdp = page.context.new_cdp_session(page)
    cdp.send("Performance.enable")

    def live_nodes() -> int:
        cdp.send("HeapProfiler.collectGarbage")
        metrics = cdp.send("Performance.getMetrics")["metrics"]
        return int(next(m["value"] for m in metrics if m["name"] == "Nodes"))

    # The pointer rests over the transcript while the wheel moves rows under it.
    page.mouse.move(_RESCROLL_VIEWPORT["width"] // 2, _RESCROLL_VIEWPORT["height"] // 2)
    page.evaluate(_TRACK_HOVER)
    nodes_after_cycle: list[int] = []
    for cycle in range(_RESCROLL_CYCLES):
        # The first pass also pages in older history; later passes revisit loaded rows.
        for _ in range(_RESCROLL_STEPS * (2 if cycle == 0 else 1)):
            for _ in range(6):
                page.mouse.wheel(0, -1500)
                page.wait_for_timeout(40)
            page.wait_for_timeout(350)
        for _ in range(40):
            page.mouse.wheel(0, 50_000)
            page.wait_for_timeout(40)
        page.wait_for_timeout(1500)
        nodes_after_cycle.append(live_nodes())

    seen_rows = page.evaluate("() => window.__seenRows.size")
    hovered = page.evaluate("() => window.__hoveredBubbles.size")
    mounted = page.locator("[data-index]").count()
    assert page_fetches, "scrolling back never paged in older history"
    assert seen_rows > 3 * mounted, (seen_rows, mounted)
    assert hovered >= 10, f"the pointer passed over only {hovered} bubbles"
    growth = nodes_after_cycle[-1] - nodes_after_cycle[1]
    assert growth <= _MAX_NODE_GROWTH, (
        f"{growth} DOM nodes still alive after re-scrolling loaded history: {nodes_after_cycle}"
    )


# --- Tool-heavy transcripts: the view holds while pages land and stops with the reader ---

# Earlier turns: a prompt, a folded tool run, a reply. The newest turn alone
# spans INITIAL_WINDOW_ITEMS (100), so the open shows one folded "Worked for"
# row plus the last reply, and the next several pages merge into that fold —
# the shape that renamed the top bubble on each page and made the transcript
# bounce, and that left a reader with nothing new to read per flick.
_TOOL_TURNS = 10
_TOOL_PAIRS = 8
# Well past what a fixed page budget would reach: the initial window of 100 items
# leaves 140 of this turn's tool items above, i.e. seven pages that all fold into
# the turn already on screen before the previous turn's reply can appear.
_NEWEST_TOOL_PAIRS = 120
_NEWEST_TOOL_REPLY = "newest reply after the long tool run"
# Long enough that the transcript overflows the viewport on open, like a real
# session: it starts pinned to the bottom and the first wheel-up is a real
# scroll. (A transcript shorter than its viewport cannot scroll to hold position
# while its first pages land — the browser clamps — so that regime is not
# what this test is about.)
_NEWEST_TOOL_REPLY_BODY = (
    _NEWEST_TOOL_REPLY + "\n\n" + "\n\n".join(f"newest detail line {line}" for line in range(24))
)

_TALL_VIEWPORT = {"width": 1280, "height": 900}

# The transcript starts shorter than the viewport here, so tag the scroll
# element by its class rather than by overflow.
_TAG_TRANSCRIPT_SCROLLER = """
() => {
  const el = document.querySelector('.transcript-hide-native-scrollbar');
  if (!el) return false;
  el.setAttribute('data-pw-scroller', '1');
  return true;
}
"""

# Once per painted frame: the newest reply's on-screen top, the height of the
# "Loading earlier messages…" row (if shown), and scrollTop. Every programmatic
# scroll write is logged with the offset it actually produced, so a frame's
# scroll delta can be split into the reader's part and the code's part.
_TRACK_LANDMARK = """
(landmark) => {
  const el = document.querySelector('[data-pw-scroller]');
  window.__samples = [];
  window.__writers = [];
  const desc = Object.getOwnPropertyDescriptor(Element.prototype, 'scrollTop');
  const log = (from, to, stack) => window.__writers.push([
    Math.round(performance.now()), Math.round(from), Math.round(to),
    Math.round(desc.get.call(el)), stack,
  ]);
  Object.defineProperty(el, 'scrollTop', {
    configurable: true,
    get() { return desc.get.call(this); },
    set(v) {
      const from = desc.get.call(this);
      desc.set.call(this, v);
      log(from, v, (new Error().stack || '').split('\\n').slice(2, 5).join(' < ').slice(0, 300));
    },
  });
  const origScrollTo = el.scrollTo.bind(el);
  el.scrollTo = (...args) => {
    const from = desc.get.call(el);
    const result = origScrollTo(...args);
    log(from, typeof args[0] === 'object' ? args[0].top : args[1], 'scrollTo');
    return result;
  };
  const find = () => {
    for (const p of el.querySelectorAll('p')) {
      if ((p.textContent || '').startsWith(landmark)) return p;
    }
    return null;
  };
  // ResizeObserver callbacks (the transcript's own compensation among them)
  // run after rAF and before paint; sampling from a timeout scheduled in rAF
  // reads what actually painted.
  const tick = () => {
    setTimeout(sample, 0);
    requestAnimationFrame(tick);
  };
  const sample = () => {
    const p = find();
    const indicator = el.querySelector('[role="status"]');
    const rows = [...el.querySelectorAll('[data-index]')].map((r) => {
      const rect = r.getBoundingClientRect();
      return (r.getAttribute('data-bubble-key') || '').slice(0, 24)
        + '@' + Math.round(rect.top) + 'x' + Math.round(rect.height);
    });
    window.__samples.push([
      Math.round(performance.now()),
      p ? Math.round(p.getBoundingClientRect().top) : null,
      indicator ? Math.round(indicator.getBoundingClientRect().height) : 0,
      Math.round(el.scrollTop),
      Math.round(el.getBoundingClientRect().top),
      el.scrollHeight,
      el.clientHeight,
      rows.join(' '),
    ]);
  };
  requestAnimationFrame(tick);
}
"""


def _seed_tool_heavy_turns(session_id: str) -> None:
    """Write committed tool-heavy exchanges straight into the store.

    :param session_id: Session to append to, e.g. ``"conv_abc123"``.
    """
    from omnigent.entities import (
        FunctionCallData,
        FunctionCallOutputData,
        MessageData,
        NewConversationItem,
    )
    from omnigent.stores.conversation_store import sqlalchemy_store

    items: list[NewConversationItem] = []
    for turn in range(_TOOL_TURNS + 1):
        response_id = f"resp_tools_{turn:03d}"
        newest = turn == _TOOL_TURNS
        items.append(
            NewConversationItem(
                type="message",
                response_id=response_id,
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": f"tool prompt {turn}"}],
                ),
            )
        )
        for n in range(_NEWEST_TOOL_PAIRS if newest else _TOOL_PAIRS):
            call_id = f"{response_id}_call_{n:03d}"
            items.append(
                NewConversationItem(
                    type="function_call",
                    response_id=response_id,
                    data=FunctionCallData(
                        agent="hello_world",
                        name="shell",
                        arguments='{"cmd": "ls"}',
                        call_id=call_id,
                    ),
                )
            )
            items.append(
                NewConversationItem(
                    type="function_call_output",
                    response_id=response_id,
                    data=FunctionCallOutputData(call_id=call_id, output=f"listing {n}"),
                )
            )
        items.append(
            NewConversationItem(
                type="message",
                response_id=response_id,
                data=MessageData(
                    role="assistant",
                    content=[
                        {
                            "type": "output_text",
                            "text": _NEWEST_TOOL_REPLY_BODY if newest else f"tool reply {turn}",
                        }
                    ],
                    agent="hello_world",
                ),
            )
        )
    store = sqlalchemy_store.SqlAlchemyConversationStore(str(_server_state["database_uri"]))
    # Seed settled history beyond the UI's 15s recent-activity window.
    # Only this local append uses the old timestamp; browser timers run normally.
    with patch.object(sqlalchemy_store, "now_epoch", return_value=int(time.time()) - 60):
        store.append(session_id, items)


def _wheel_gestures(page: Page, *, count: int, delta_y: int) -> None:
    """Trackpad-like flicks: bursts of small ticks with a pause between them."""
    for _ in range(count):
        for _ in range(6):
            page.mouse.wheel(0, delta_y)
            page.wait_for_timeout(16)
        page.wait_for_timeout(400)


def _landmark_moves(
    samples: list[list[int | None]],
    writers: list[list[int | str]],
    since: int,
) -> list[tuple[int, int]]:
    """On-screen moves of the landmark after *since* that the reader did not make.

    Per painted frame, the scroll delta minus the code's own writes is the
    reader's scrolling, which moves the landmark by the same amount the other
    way. Anything left over is content shifting under the reader — a history
    page landing unheld, a lock snapping to the bottom, a row snapping from its
    size estimate.
    """
    moves: list[tuple[int, int]] = []
    for (t0, top0, _ind0, st0, *_), (t1, top1, _ind1, st1, *_) in pairwise(samples):
        if t1 < since or top0 is None or top1 is None:
            continue
        programmatic = sum(int(w[3]) - int(w[1]) for w in writers if t0 < int(w[0]) <= t1)
        reader = (st1 - st0) - programmatic
        unexplained = (top1 - top0) + reader
        if abs(unexplained) <= 4:
            continue
        # A sample can land between a DOM change and the compensation that runs
        # before that frame paints; the next sample then shows the exact
        # reverse. Neither was ever on screen.
        if moves and moves[-1][1] == -unexplained and t1 - moves[-1][0] <= 20:
            moves.pop()
            continue
        moves.append((t1, unexplained))
    return moves


def test_paging_a_tool_heavy_transcript_holds_the_view_and_stops_with_the_reader(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Scrolling up pages older history without moving what the reader sees.

    Before the fix, each page renamed the folded top bubble, the virtualizer
    treated it as a new row and "corrected" the scroll for a shift that never
    painted, stick-to-bottom snapped the view back down, and the loader read
    every such move as another scroll-up — so the transcript bounced and then
    kept paging and drifting upward with the reader's hands off the trackpad.
    """
    base_url, session_id = seeded_session
    _seed_tool_heavy_turns(session_id)

    page_fetches: list[str] = []
    page.on("request", lambda r: page_fetches.append(r.url) if "/items?" in r.url else None)
    page.set_viewport_size(_TALL_VIEWPORT)
    page.goto(f"{base_url}/c/{session_id}")
    expect(page.get_by_text(_NEWEST_TOOL_REPLY).first).to_be_visible(timeout=30_000)
    expect(page.get_by_test_id("turn-worked-fold").first).to_have_attribute("data-state", "closed")
    assert page.evaluate(_TAG_TRANSCRIPT_SCROLLER), "transcript scroller not found"
    page.evaluate(_TRACK_LANDMARK, _NEWEST_TOOL_REPLY)
    page.mouse.move(_TALL_VIEWPORT["width"] // 2, _TALL_VIEWPORT["height"] // 2)

    t_up_start = page.evaluate("() => Math.round(performance.now())")
    # One flick must bring the previous turn's reply into scrollback even though
    # seven pages of tool items fold into the newest turn first — a fixed page
    # budget stopped short and showed nothing new until the next flick.
    _wheel_gestures(page, count=1, delta_y=-100)
    expect(page.get_by_text(f"tool reply {_TOOL_TURNS - 1}").first).to_be_attached(timeout=5_000)
    _wheel_gestures(page, count=7, delta_y=-100)
    t_up_end = page.evaluate("() => Math.round(performance.now())")
    # A gesture may chain a bounded number of follow-up pages; give them room
    # to land, then require the transcript to be still with nobody touching it.
    page.wait_for_timeout(1500)
    fetches_settled = len(page_fetches)
    page.wait_for_timeout(1500)
    fetches_hands_off = len(page_fetches)

    _wheel_gestures(page, count=6, delta_y=100)
    t_down_end = page.evaluate("() => Math.round(performance.now())")
    page.wait_for_timeout(3000)
    fetches_final = len(page_fetches)

    # Ask for older history again, then scroll back down before it lands: the
    # page in flight may still land, but nothing chains after it and the view
    # must not move when it does.
    _wheel_gestures(page, count=3, delta_y=-100)
    fetches_before_leaving = len(page_fetches)
    for _ in range(6):
        page.mouse.wheel(0, 100)
        page.wait_for_timeout(16)
    t_left = page.evaluate("() => Math.round(performance.now())")
    page.wait_for_timeout(3000)
    fetches_after_leaving = len(page_fetches)
    samples = page.evaluate("() => window.__samples")
    writers = page.evaluate("() => window.__writers")

    # The scroll must actually have paged in older history.
    assert fetches_settled >= 3, page_fetches

    # Nothing may load while the reader's hands are off — before, the loader
    # read the settle's own upward corrections as more scrolling.
    assert fetches_hands_off == fetches_settled, page_fetches
    # Scrolling down and resting there asks for nothing either.
    assert fetches_final == fetches_hands_off, page_fetches

    # While scrolling up, a page landing must not throw the view around: the
    # bottom lock's snap and the runaway correction cascade were several hundred
    # px each. Smaller shifts during ACTIVE scrolling are the virtualizer's own
    # doing (a row scrolled into the window paints at its size estimate and
    # snaps when measured) and are outside this test; the hands-off assertions
    # below are the strict ones.
    up_moves = [
        (t, d) for t, d in _landmark_moves(samples, writers, t_up_start) if t <= t_up_end + 1500
    ]
    shifted = [(t, d) for t, d in up_moves if abs(d) >= 300]
    assert shifted == [], (
        shifted,
        [s for s in samples if shifted[0][0] - 300 <= s[0] <= shifted[0][0] + 60],
        [w for w in writers if shifted[0][0] - 300 <= int(w[0]) <= shifted[0][0] + 60],
    )

    # With hands off, the transcript is still — after scrolling up (once the
    # chained pages have landed) and after scrolling back down.
    still_after_up = [
        move
        for move in _landmark_moves(samples, writers, t_up_end + 1500)
        if move[0] < t_up_end + 3000
    ]
    assert still_after_up == [], still_after_up
    # Reaching the bottom re-engages stick-to-bottom, whose settle animation
    # runs for a few frames; after that, still.
    still_after_down = [
        move for move in _landmark_moves(samples, writers, t_down_end + 500) if move[0] < t_left
    ]
    assert still_after_down == [], still_after_down

    # Scrolling back down withdrew the request: at most the page already in
    # flight landed, and it landed without moving what the reader sees.
    assert fetches_after_leaving - fetches_before_leaving <= 1, page_fetches
    still_after_leaving = _landmark_moves(samples, writers, t_left + 300)
    assert still_after_leaving == [], still_after_leaving


# --- Pinned at the bottom: a streaming reply keeps the view on the newest text ---

_STREAMED_REPLY_WORDS = 160
_STREAMED_REPLY_DONE = "streamed reply complete marker"
_STREAM_PROMPT = "Tell me a long story, streamed."
# Seconds between streamed words on the mock LLM, so the reply grows over a
# few seconds and the view has to keep up rather than jump once.
_STREAM_CHUNK_DELAY_S = 0.03

# Sample the newest text's visibility and the distance from the scroll end in each
# frame as it paints: after layout and the transcript's own observers.
_TRACK_NEWEST_TEXT = """
() => {
  const el = document.querySelector('[data-pw-scroller]');
  window.__newestTextSamples = [];
  const sample = () => {
    const section = [...el.querySelectorAll('[data-testid="assistant-text-section"]')].at(-1);
    if (!section?.textContent.startsWith('streamedword000')) return;
    const walker = document.createTreeWalker(section, NodeFilter.SHOW_TEXT);
    let tail = null;
    while (walker.nextNode()) {
      if (walker.currentNode.textContent.trim()) tail = walker.currentNode;
    }
    if (!tail) return;
    const range = document.createRange();
    const end = tail.textContent.trimEnd().length;
    range.setStart(tail, end - 1);
    range.setEnd(tail, end);
    const line = range.getBoundingClientRect();
    const viewport = el.getBoundingClientRect();
    window.__newestTextSamples.push([
      Math.round(performance.now()),
      Math.max(0, line.bottom - viewport.bottom, viewport.top - line.top),
      el.scrollHeight,
      section.textContent.length,
      Math.round(el.scrollHeight - el.clientHeight - el.scrollTop),
    ]);
  };
  const tick = () => {
    const observer = new ResizeObserver(() => { sample(); observer.disconnect(); });
    observer.observe(el);
    requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
}
"""


def test_streaming_reply_keeps_newest_text_visible(
    page: Page,
    seeded_session: tuple[str, str],
    mock_llm_server_url: str,
) -> None:
    """A reader parked at the bottom sees each new line of a streaming reply."""
    base_url, session_id = seeded_session
    _seed_turns(session_id)
    # Long words wrap into many lines, so the reply grows in many steps.
    reply = " ".join(f"streamedword{n:03d}" for n in range(_STREAMED_REPLY_WORDS))
    reply = f"{reply} {_STREAMED_REPLY_DONE}"
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": reply, "stream": True, "chunk_delay": _STREAM_CHUNK_DELAY_S}],
        key="scroll-pin",
        match=_STREAM_PROMPT,
    )

    page.set_viewport_size(_VIEWPORT)
    page.goto(f"{base_url}/c/{session_id}")
    expect(page.get_by_text(_NEWEST_REPLY).first).to_be_visible(timeout=30_000)
    assert page.evaluate(_TAG_SCROLLER), "transcript did not overflow; seed more turns"
    page.wait_for_timeout(500)
    page.evaluate(_TRACK_NEWEST_TEXT)
    height_before = page.evaluate(
        "() => document.querySelector('[data-pw-scroller]').scrollHeight"
    )

    composer = page.get_by_label("Message the agent")
    expect(composer).to_be_visible(timeout=30_000)
    composer.fill(_STREAM_PROMPT)
    page.get_by_role("button", name="Send", exact=True).click()
    expect(page.get_by_text(_STREAMED_REPLY_DONE).first).to_be_visible(timeout=60_000)
    page.wait_for_timeout(1000)

    samples = page.evaluate("() => window.__newestTextSamples")
    assert samples, "no streamed answer text was observed"
    lengths = {sample[3] for sample in samples}
    assert len(lengths) > 2, "the answer must render incrementally, not only at completion"
    assert samples[-1][3] == len(reply), "the complete answer must be rendered"
    height_after = samples[-1][2]
    # The reply must actually have lengthened the transcript, or this proves nothing.
    assert height_after > height_before + 200, (height_before, height_after)

    # The final line is visible even if footer spacing extends below the viewport.
    assert samples[-1][1] <= 2, samples[-1]
    # And followed the reply in every frame: growth never painted before the
    # scroll that follows it, which drops the transcript's end by a line.
    growing = [s for s in samples if s[2] > height_before]
    assert growing, samples[:3]
    behind = [s for s in growing if s[4] > 2]
    assert behind == [], (len(behind), len(growing), behind[:20])


# --- Pinned at the bottom: a reply's completion keeps the reader at the end ---

_CODE_PROMPT = "Explain the code, streamed."
_CODE_REPLY_DONE = "code reply complete marker"
_END_SLACK_PX = 24
# Resolves once the distance has held for 20 frames; fails if it never does within 600.
_SETTLED_DISTANCE_FROM_END_JS = """
() => new Promise((resolve, reject) => {
  const el = document.querySelector('[data-pw-scroller]');
  let last = null;
  let still = 0;
  let frames = 0;
  const tick = () => {
    const distance = el.scrollHeight - el.clientHeight - el.scrollTop;
    still = distance === last ? still + 1 : 0;
    last = distance;
    frames += 1;
    if (still >= 20) resolve(distance);
    else if (frames >= 600) reject(new Error(`distance never settled; last ${distance}px`));
    else requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
})
"""


def _code_reply() -> str:
    """A Python block and a TypeScript block, sized like a long code answer."""
    python = "\n".join(f"    value_{n} = compute({n}, factor={n * 3})" for n in range(33))
    typescript = "\n".join(f"  const v{n} = await fetchThing({n});" for n in range(14))
    return (
        "Here is the implementation and its client.\n\n"
        f"```python\ndef run():\n{python}\n    return value_0\n```\n\n"
        f"```ts\nexport async function load() {{\n{typescript}\n}}\n```\n\n{_CODE_REPLY_DONE}"
    )


def test_code_reply_completion_keeps_reader_at_bottom(
    page: Page,
    seeded_session: tuple[str, str],
    mock_llm_server_url: str,
) -> None:
    """The reader at the end of a streamed reply is still at the end after it completes."""
    base_url, session_id = seeded_session
    _seed_turns(session_id)
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": _code_reply(), "stream": True, "chunk_delay": 0.02}],
        key="turn-end-follow",
        match=_CODE_PROMPT,
    )

    page.set_viewport_size(_VIEWPORT)
    page.goto(f"{base_url}/c/{session_id}")
    expect(page.get_by_text(_NEWEST_REPLY).first).to_be_visible(timeout=30_000)
    assert page.evaluate(_TAG_SCROLLER), "transcript did not overflow; seed more turns"
    page.wait_for_timeout(500)

    composer = page.get_by_label("Message the agent")
    expect(composer).to_be_visible(timeout=30_000)
    composer.fill(_CODE_PROMPT)
    page.get_by_role("button", name="Send", exact=True).click()
    expect(page.get_by_text(_CODE_REPLY_DONE).first).to_be_visible(timeout=60_000)
    expect(page.get_by_test_id("working-indicator")).to_have_count(0, timeout=60_000)

    distance = page.evaluate(_SETTLED_DISTANCE_FROM_END_JS)
    assert distance <= _END_SLACK_PX, f"reader left {distance}px above the end"
