"""Journeys through a Markdown file's rich diff in the tabs sidebar's Diffs review.

The rich diff lays out long documents in groups the browser skips while they're off screen,
and keeps the reader's place as they lay out and as the review's width changes. These read
what's on screen in a real browser, on a real host's repository, with the review full screen;
its width changes through its own container.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import Locator, Page, expect

from tests.e2e_ui.files._diffs_review import (
    choose_in_tree,
    commit_then_edit,
    longest_block_ms,
    open_diffs,
    open_find,
    start_heartbeat,
)
from tests.e2e_ui.sessions.test_workspace_sidebar_v2 import (
    git_session,  # noqa: F401 — shared real-host fixture
)

_WINDOW = {"width": 1280, "height": 800}
# Widths change through the review's own container, with the window fixed: the rich diff caps
# its text at 72rem, so only a review narrower than that re-wraps it.
_NARROWER = 640
_WIDER = 960

# Marks the element that scrolls the review's files, inside its scroll area.
_MARK_REVIEW_SCROLLER = """() => {
  const area = document.querySelector(".diff-review-scroll");
  const candidates = [area, ...area.querySelectorAll("*")];
  const scroller = candidates.find((element) => {
    const overflow = getComputedStyle(element).overflowY;
    return overflow === "auto" || overflow === "scroll";
  });
  scroller.setAttribute("data-perf-scroller", "");
}"""

# Resolves once `read()` has returned the same value for five frames in a row.
_HOLDS_STILL = """async (read) => {
  const value = new Function(`return (${read})`)();
  const frame = () => new Promise(requestAnimationFrame);
  let last = JSON.stringify(value());
  for (let still = 0, frames = 0; still < 5; frames++) {
    if (frames > 900) throw new Error(`still changing: ${last}`);
    await frame();
    const now = JSON.stringify(value());
    still = now === last ? still + 1 : 0;
    last = now;
  }
}"""
_SCROLLER_SIZE = """() => {
  const scroller = document.querySelector("[data-perf-scroller]");
  return [scroller.clientWidth, scroller.clientHeight];
}"""
_SCROLL_TOP = "() => document.querySelector('[data-perf-scroller]').scrollTop"


def _hold_still(page: Page, read: str) -> None:
    page.evaluate(_HOLDS_STILL, read)


_REVIEW = "document.querySelector('[data-testid=\"diff-review\"]')"


def _set_review_width(page: Page, width: int | None, *, settle: bool = True) -> None:
    """Narrow the review's container to ``width`` px, or let it fill the window with None, and
    wait until the review has taken its new size unless ``settle`` is false."""
    before = page.evaluate(_SCROLLER_SIZE)
    page.evaluate(
        f"(width) => {{ {_REVIEW}.style.maxWidth = width === null ? '' : `${{width}}px`; }}",
        width,
    )
    if not settle:
        return
    page.wait_for_function(
        f"(before) => JSON.stringify(({_SCROLLER_SIZE})()) !== JSON.stringify(before)",
        arg=before,
        timeout=10_000,
    )
    _hold_still(page, _SCROLLER_SIZE)


def _resize(page: Page, width: int, height: int = 800) -> None:
    """Resize the window, and wait until the review has taken its new size."""
    before = page.evaluate(_SCROLLER_SIZE)
    current = page.viewport_size
    page.set_viewport_size({"width": width, "height": height})
    if current != {"width": width, "height": height}:
        page.wait_for_function(
            f"(before) => JSON.stringify(({_SCROLLER_SIZE})()) !== JSON.stringify(before)",
            arg=before,
            timeout=10_000,
        )
    _hold_still(page, _SCROLLER_SIZE)


def _open_review(
    page: Page,
    session: tuple[str, str],
    tmp_path: Path,
    files: dict[str, tuple[str, str]],
    reveal: str | None = None,
) -> Locator:
    """Diffs on ``files``' uncommitted edits, full screen, at ``reveal`` when given, with the
    changed-files tree hidden so width changes don't dock or undock it, and its scroller marked."""
    base_url, session_id = session
    commit_then_edit(tmp_path / "repository", files)
    sidebar, review = open_diffs(page, base_url, session_id, _WINDOW)
    sidebar.get_by_role("button", name="Full screen", exact=True).click()
    expect(page.locator("[data-maximized]")).to_have_count(1)
    # The review's count of files, as the viewed count of a review that keeps marks.
    expect(review.get_by_test_id("diff-review-file-count")).to_have_text(
        f"0 / {len(files)} viewed", timeout=60_000
    )
    if reveal is not None:
        choose_in_tree(page, sidebar, reveal)
    hide = sidebar.get_by_role("button", name="Hide changed files")
    if hide.count():
        hide.click()
    expect(sidebar.get_by_role("button", name="Show changed files")).to_be_visible()
    page.evaluate(_MARK_REVIEW_SCROLLER)
    return review


def _show_rich_diff(review: Locator, path: str) -> Locator:
    """Switch ``path`` to its rich diff and wait until it's rendered to the end."""
    review.get_by_role("button", name=f"Rich diff of {path}").click()
    preview = review.get_by_test_id("markdown-diff-preview")
    expect(preview.locator("[data-markdown-diff-complete]")).to_have_count(1, timeout=60_000)
    return preview


def _open_long_rich_diff(
    page: Page,
    session: tuple[str, str],
    tmp_path: Path,
    path: str,
    before: str,
    after: str,
) -> Locator:
    """A long document's rich diff, rendered to the end."""
    review = _open_review(page, session, tmp_path, {path: (before, after)})
    return _show_rich_diff(review, path)


# --- A file switched in place -------------------------------------------------------------

_MARKDOWN_BEFORE = "# Guide\n\nThe quick brown fox.\n\nThis paragraph stays.\n"
_MARKDOWN_AFTER = (
    "# Guide\n\nThe slow brown fox.\n\nThis paragraph stays.\n\nA new closing section.\n"
)
# Long code files around it, so the Markdown file sits mid-review with room above and below.
_AROUND_THE_GUIDE = "".join(f"line_{index} = {index}\n" for index in range(400))
_GUIDE_SWITCH = """[...document.querySelectorAll("button")].find(
    (button) => button.getAttribute("aria-label") === "Rich diff of docs/guide.md",
  )"""
# The guide's own file element, not its header, which sticks to the top while it scrolls past.
_GUIDE_TOP = f"""() => {{
  const scroller = document.querySelector("[data-perf-scroller]");
  const file = {_GUIDE_SWITCH}.closest("diffs-container");
  return file.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
}}"""
# Switches the guide twice in one task: the second click comes before the first switch can show,
# which no pointer can do.
_SWITCH_GUIDE_TWICE = f"""() => {{
  const toggle = {_GUIDE_SWITCH};
  toggle.click();
  toggle.click();
}}"""
# The review stops taking pointer events for a moment after each scroll, so a press then
# lands on the review behind the switch.
_GUIDE_TAKES_POINTER = f"() => getComputedStyle({_GUIDE_SWITCH}).pointerEvents !== 'none'"


def _wait_until_the_guide_takes_the_pointer(page: Page) -> None:
    page.evaluate(
        """() => new Promise((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(resolve)))"""
    )
    page.wait_for_function(_GUIDE_TAKES_POINTER, timeout=10_000)


def _watch_guide_top(page: Page) -> None:
    """Record the guide's top now and at every frame after."""
    page.evaluate(
        """(read) => {
          const top = new Function(`return (${read})`)();
          window.__guideTops = [top()];
          window.__guideWatching = true;
          const watch = () => {
            if (!window.__guideWatching) return;
            window.__guideTops.push(top());
            requestAnimationFrame(watch);
          };
          requestAnimationFrame(watch);
        }""",
        _GUIDE_TOP,
    )


def _press_guide_switch_watching_its_top(page: Page, review: Locator) -> None:
    """Press the guide's switch with the pointer, recording the guide's top from before it."""
    _wait_until_the_guide_takes_the_pointer(page)
    _watch_guide_top(page)
    review.get_by_role("button", name="Rich diff of docs/guide.md").click()


def _guide_tops_since_the_press(page: Page) -> list[float]:
    return page.evaluate("() => { window.__guideWatching = false; return window.__guideTops; }")


def _wait_for_guide_at(page: Page, top: float) -> None:
    page.wait_for_function(
        f"(top) => Math.abs(({_GUIDE_TOP})() - top) <= 2", arg=top, timeout=15_000
    )


def test_switching_a_file_to_its_rich_diff_keeps_it_in_place(
    page: Page,
    git_session: tuple[str, str],  # noqa: F811 — pytest injects the imported fixture
    tmp_path: Path,
) -> None:
    """Switching a mid-review Markdown file keeps it where it was, also when switched twice
    before the first switch shows."""
    review = _open_review(
        page,
        git_session,
        tmp_path,
        {
            "app/above.py": ("", _AROUND_THE_GUIDE),
            "docs/guide.md": (_MARKDOWN_BEFORE, _MARKDOWN_AFTER),
            "tools/below.py": ("", _AROUND_THE_GUIDE),
        },
        reveal="docs/guide.md",
    )
    toggle = review.get_by_role("button", name="Rich diff of docs/guide.md")
    expect(toggle).to_have_attribute("aria-pressed", "false", timeout=30_000)
    # The guide's file element 300 px down the view.
    page.evaluate(
        f"""(top) => {{
          const scroller = document.querySelector("[data-perf-scroller]");
          scroller.scrollTop += ({_GUIDE_TOP})() - top;
        }}""",
        300,
    )
    page.wait_for_function(f"() => Math.abs(({_GUIDE_TOP})() - 300) <= 2", timeout=10_000)
    preview = review.get_by_test_id("markdown-diff-preview")
    top = page.evaluate(_GUIDE_TOP)

    # From before the press until the rich diff shows, the guide never moves; nor going back.
    _press_guide_switch_watching_its_top(page, review)
    expect(preview.locator("[data-markdown-diff-complete]")).to_have_count(1, timeout=30_000)
    expect(toggle).to_have_attribute("aria-pressed", "true")
    _wait_for_guide_at(page, top)
    seen = _guide_tops_since_the_press(page)
    assert all(abs(each - top) <= 2 for each in seen), (top, seen)

    _press_guide_switch_watching_its_top(page, review)
    expect(preview).to_have_count(0, timeout=15_000)
    expect(toggle).to_have_attribute("aria-pressed", "false")
    _wait_for_guide_at(page, top)
    seen = _guide_tops_since_the_press(page)
    assert all(abs(each - top) <= 2 for each in seen), (top, seen)

    # On a slow machine a second click comes before the first switch shows: two clicks still
    # end on the source diff, and the guide never moves on the way.
    cdp = page.context.new_cdp_session(page)
    cdp.send("Emulation.setCPUThrottlingRate", {"rate": 6})
    try:
        _watch_guide_top(page)
        page.evaluate(_SWITCH_GUIDE_TWICE)
        # custom-lint: disable=sleep-then-assert -- lets any late switch show before the checks
        page.wait_for_timeout(1_500)
        expect(preview).to_have_count(0)
        expect(toggle).to_have_attribute("aria-pressed", "false")
        _wait_for_guide_at(page, top)
        seen = _guide_tops_since_the_press(page)
        assert all(abs(each - top) <= 2 for each in seen), (top, seen)
    finally:
        cdp.send("Emulation.setCPUThrottlingRate", {"rate": 1})


# --- Find ------------------------------------------------------------------------------------

_CURRENT_MATCH = """() => {
  const highlight = CSS.highlights.get("diff-review-find-current");
  const range = highlight && [...highlight][0];
  if (!range) return null;
  const bounds = range.getBoundingClientRect();
  const view = document.querySelector("[data-perf-scroller]").getBoundingClientRect();
  const element = range.startContainer.parentElement;
  return {
    section: element
      ?.closest("[data-markdown-diff-section]")
      ?.getAttribute("data-markdown-diff-section"),
    visible: bounds.height > 0 && bounds.top >= view.top && bounds.bottom <= view.bottom,
  };
}"""


def _wait_for_match_shown_in(page: Page, section: str | None) -> None:
    """Wait until find's current match is drawn inside the review's scroller, in ``section``
    when given."""
    page.wait_for_function(
        f"""(section) => {{
          const match = ({_CURRENT_MATCH})();
          return !!match && match.visible && (section === null || match.section === section);
        }}""",
        arg=section,
        timeout=15_000,
    )


def test_find_shows_a_late_match_in_one_tall_paragraph(
    page: Page,
    git_session: tuple[str, str],  # noqa: F811 — pytest injects the imported fixture
    tmp_path: Path,
) -> None:
    """Find brings a match near the end of one tall paragraph into view, not just its top."""
    tall = " ".join(f"word{index}" for index in range(6_000)) + " latesttarget."
    preview = _open_long_rich_diff(
        page,
        git_session,
        tmp_path,
        "docs/tall.md",
        "# Notes\n\nShort.\n",
        f"# Notes\n\nShort.\n\n{tall}\n",
    )
    query = open_find(page, page.get_by_test_id("diff-review"))
    query.fill("latesttarget")
    expect(page.get_by_test_id("diff-review-find-status")).to_have_text("1 of 1", timeout=15_000)
    paragraph = preview.get_by_role("group", name="Added")
    assert paragraph.bounding_box()["height"] > 2 * _WINDOW["height"]  # type: ignore[index]
    _wait_for_match_shown_in(page, None)


# Many short paragraphs, so the rich diff spans many groups; a few carry markers. The edited
# first paragraph is two sections, removed and added, so paragraph N is section N + 2.
_MARKERS = {1_700: "uniquetarget", 300: "pairmark", 1_500: "pairmark"}
# The section the many-paragraph widths hold, with paragraphs that wrap just above it in its own
# group: paragraph N is section N + 2, and a group starts at section 599.
_HELD = 640
_WRAPPING_ABOVE_HELD = range(620, 638)
# Long enough to wrap onto a different number of lines at the two widths.
_WRAPPING_TAIL = " " + " ".join(f"filler{index}" for index in range(90))


def _many_paragraphs(wrapping: range) -> str:
    """The many paragraphs; those in ``wrapping`` also carry a tail that wraps."""
    return "".join(
        f"Paragraph {index} says hello there {_MARKERS.get(index, '')}"
        + (_WRAPPING_TAIL if index in wrapping else "")
        + ".\n\n"
        for index in range(2_000)
    )


_MANY_PARAGRAPHS = _many_paragraphs(range(0))


def _open_many_groups(
    page: Page, session: tuple[str, str], tmp_path: Path, wrapping: range = range(0)
) -> Locator:
    """The many-paragraph document's rich diff, whose groups skip layout while off screen."""
    before = _many_paragraphs(wrapping) if wrapping else _MANY_PARAGRAPHS
    after = before.replace("Paragraph 0 says", "Paragraph 0 now says")
    preview = _open_long_rich_diff(page, session, tmp_path, "docs/many.md", before, after)
    shape = page.evaluate(
        """() => {
          const groups = document.querySelectorAll(".markdown-diff-group");
          const section = document.querySelector("[data-markdown-diff-section]");
          return {
            groups: groups.length,
            group: groups.length > 0 ? getComputedStyle(groups[0]).contentVisibility : null,
            section: getComputedStyle(section).contentVisibility,
          };
        }"""
    )
    assert shape["groups"] > 10, shape
    assert shape["group"] == "auto" and shape["section"] == "visible", shape
    return preview


def test_find_shows_matches_in_groups_never_laid_out(
    page: Page,
    git_session: tuple[str, str],  # noqa: F811 — pytest injects the imported fixture
    tmp_path: Path,
) -> None:
    """Find shows a match in a far group the reader never scrolled to, then steps between
    matches in groups far apart."""
    preview = _open_many_groups(page, git_session, tmp_path)
    target = preview.locator('[data-markdown-diff-section="1702"]')
    assert target.evaluate(
        "(section) => !section.checkVisibility({ contentVisibilityAuto: true })"
    )

    query = open_find(page, page.get_by_test_id("diff-review"))
    status = page.get_by_test_id("diff-review-find-status")
    query.fill("uniquetarget")
    expect(status).to_have_text("1 of 1", timeout=15_000)
    _wait_for_match_shown_in(page, "1702")

    query.fill("pairmark")
    expect(status).to_have_text("1 of 2", timeout=15_000)
    for key, count, section in [
        ("Enter", "2 of 2", "1502"),
        ("Shift+Enter", "1 of 2", "302"),
        ("Shift+Enter", "2 of 2", "1502"),
    ]:
        query.press(key)
        expect(status).to_have_text(count)
        _wait_for_match_shown_in(page, section)


_HEIGHT_ABOVE = """([index, count]) => {
  let total = 0;
  for (let above = index - count; above < index; above += 1) {
    const section = document.querySelector(`[data-markdown-diff-section="${above}"]`);
    total += section.getBoundingClientRect().height;
  }
  return total;
}"""


def _section_height(page: Page, index: int) -> float:
    return page.evaluate(_HEIGHT_ABOVE, [index + 1, 1])


def _height_above(page: Page, index: int, count: int = 10) -> float:
    """The laid-out height of the ``count`` sections just above section ``index``."""
    return page.evaluate(_HEIGHT_ABOVE, [index, count])


def test_find_shows_a_match_in_a_group_laid_out_at_another_width(
    page: Page,
    git_session: tuple[str, str],  # noqa: F811 — pytest injects the imported fixture
    tmp_path: Path,
) -> None:
    """Find reveals a match in a group last laid out before the review got narrower."""
    # Paragraphs that wrap sit just before the match, so the narrower width makes them taller.
    _open_many_groups(page, git_session, tmp_path, wrapping=range(1_600, 1_700))
    _set_review_width(page, _WIDER)
    # The target's group and its neighbours lay out at the wider width, then the reader leaves.
    wide = 0.0
    for index in (1500, 1702, 1900, 300):
        page.evaluate(_PUT_SECTION_AT, [index, 0])
        _settled_offset(page, index)
        if index == 1702:
            wide = _height_above(page, 1702)
    _set_review_width(page, _NARROWER)
    query = open_find(page, page.get_by_test_id("diff-review"))
    query.fill("uniquetarget")
    expect(page.get_by_test_id("diff-review-find-status")).to_have_text("1 of 1", timeout=15_000)
    _wait_for_match_shown_in(page, "1702")
    # The heights the group was laid out with went stale: what's above the match is taller now.
    narrow = _height_above(page, 1702)
    assert narrow > wide + 10, (wide, narrow)


# --- The reader's place as groups lay out and widths change ---------------------------------

_SECTION_OFFSET = """(index) => {
  const scroller = document.querySelector("[data-perf-scroller]");
  const section = document.querySelector(`[data-markdown-diff-section="${index}"]`);
  return section.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
}"""
_PUT_SECTION_AT = """([index, offset]) => {
  const scroller = document.querySelector("[data-perf-scroller]");
  const section = document.querySelector(`[data-markdown-diff-section="${index}"]`);
  const top = section.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
  scroller.scrollTop += top - offset;
}"""
# Where the first line the reader sees starts: below the file's sticky header.
_BELOW_THE_STICKY_HEADER = 48


def _settled_offset(page: Page, index: int, frames: int = 20) -> list[float]:
    """The section's offset from the scroller's top over the next ``frames`` frames."""
    return page.evaluate(
        """async ([index, frames, offsetOf]) => {
          const offset = new Function(`return (${offsetOf})`)();
          const seen = [];
          for (let frame = 0; frame < frames; frame += 1) {
            await new Promise((resolve) => requestAnimationFrame(resolve));
            seen.push(offset(index));
          }
          return seen;
        }""",
        [index, frames, _SECTION_OFFSET],
    )


def _wait_for_offset(page: Page, index: int, offset: float, tolerance: float = 2) -> None:
    page.wait_for_function(
        """([index, offset, tolerance, offsetOf]) =>
          Math.abs(new Function(`return (${offsetOf})`)()(index) - offset) <= tolerance""",
        arg=[index, offset, tolerance, _SECTION_OFFSET],
        timeout=10_000,
    )


def _hold_at_the_top(page: Page, index: int) -> float:
    """Put section ``index`` just below the sticky header and return its settled offset. The
    first put lays its group out at its real height; the second lands on it."""
    for _ in range(2):
        page.evaluate(_PUT_SECTION_AT, [index, _BELOW_THE_STICKY_HEADER])
        before = _settled_offset(page, index)[-1]
    assert abs(before - _BELOW_THE_STICKY_HEADER) <= 2, before
    page.evaluate(_LET_THE_PLACE_BE_READ)
    return before


_WATCH = """([index, count]) => {
  const near = (at) => document.querySelector(`[data-markdown-diff-section="${at}"]`);
  const scroller = document.querySelector("[data-perf-scroller]");
  const started = performance.now();
  window.__seen = [];
  const look = () => {
    const above = near(index - 1);
    const group = above.closest(".markdown-diff-group");
    const own = near(index).closest(".markdown-diff-group");
    let code = own;
    while (code && code.tagName !== "CODE")
      code = code.assignedSlot || code.parentElement || code.getRootNode().host;
    const row = JSON.stringify([
      scroller.clientWidth, scroller.clientHeight, Math.round(scroller.scrollTop),
      group === own,
      group.getBoundingClientRect().width, group.getBoundingClientRect().height,
      above.checkVisibility({ contentVisibilityAuto: true }), group.getAttribute("style"),
      own.getBoundingClientRect().top,
      code && code.getAttribute("style"), code && code.getBoundingClientRect().width,
    ]);
    const last = window.__seen[window.__seen.length - 1];
    const at = Math.round(performance.now() - started);
    if (!last || last[1] !== row) window.__seen.push([at, row]);
    if (performance.now() - started < 60000) requestAnimationFrame(look);
  };
  look();
}"""


def _assert_place_kept_across_widths(page: Page, index: int) -> None:
    """Narrower then wider: what's above section ``index`` re-wraps each time, and the section
    stays where it was from the view's top."""
    before = _hold_at_the_top(page, index)
    previous = _height_above(page, index)
    print("DIAG start", previous)
    page.evaluate(_WATCH, [index, 10])
    for width in (_NARROWER, _WIDER):
        _set_review_width(page, width)
        offsets = _settled_offset(page, index)
        height = _height_above(page, index)
        print("DIAG", width, previous, height, "SAME" if abs(height - previous) <= 10 else "ok")
        for row in page.evaluate("window.__seen.splice(0)"):
            print("DIAG  ", *row)
        if abs(height - previous) <= 10:
            page.wait_for_timeout(3_000)
            print("DIAG first row", page.evaluate("window.__seen[0]"))
            print("DIAG later", _height_above(page, index), page.evaluate("window.__seen"))
        assert abs(height - previous) > 10, ("no re-layout", width, previous, height)
        previous = height
        assert all(abs(offset - before) <= 2 for offset in offsets[-5:]), (width, offsets, before)


def _assert_jumps_land_and_widths_hold(page: Page, forward: int, backward: int, held: int) -> None:
    """Jumps into groups never laid out land on their section, and width changes keep it."""
    scroller = page.locator("[data-perf-scroller]")
    # The browser can't anchor on groups it hasn't laid out, so a jump into them settles by how
    # well their reserved height matched: within one rendered line here, not a group.
    settling = 24

    def jump_to(index: int) -> float:
        page.evaluate(_PUT_SECTION_AT, [index, 0])
        offsets = _settled_offset(page, index)
        assert all(abs(offset) <= settling for offset in offsets), f"section {index}: {offsets}"
        last = offsets[-5:]
        assert max(last) - min(last) <= 1, f"section {index} still moving: {offsets}"
        return offsets[-1]

    # Forward from the top, and back up from the end, twice each. Coming back is never further
    # off than the first visit: groups once laid out keep their real height.
    visits = []
    for _ in range(2):
        scroller.evaluate("(element) => { element.scrollTop = 0; }")
        visits.append(jump_to(forward))
        scroller.evaluate("(element) => { element.scrollTop = element.scrollHeight; }")
        _hold_still(page, _SCROLL_TOP)
        visits.append(jump_to(backward))
    assert abs(visits[2]) <= abs(visits[0]) + 1 and abs(visits[3]) <= abs(visits[1]) + 1, visits

    # Narrower then wider re-wraps every group; the section at the top of what the reader sees
    # stays where it was, and a jump at the new width still lands.
    _assert_place_kept_across_widths(page, held)
    _set_review_width(page, _NARROWER)
    scroller.evaluate("(element) => { element.scrollTop = 0; }")
    jump_to(forward)


def test_a_section_stays_in_place_as_groups_lay_out(
    page: Page,
    git_session: tuple[str, str],  # noqa: F811 — pytest injects the imported fixture
    tmp_path: Path,
) -> None:
    """A section put at the top of the view stays there as groups lay out and widths change."""
    # The widths hold a section near the end, with paragraphs that wrap just above it: the visit
    # to the end lays them out before the jump back, so they don't move what that jump reads.
    _open_many_groups(page, git_session, tmp_path, wrapping=range(1_880, 1_898))
    _assert_jumps_land_and_widths_hold(page, forward=1200, backward=600, held=1_900)


# A document that opens with a tall table, so the first groups laid out are nothing like the
# prose, code and lists after them; one tall paragraph splits its text across inline elements.
_TALL_WORDS = " ".join(
    f"**word{index}**"
    if index % 7 == 0
    else f"*word{index}*"
    if index % 5 == 0
    else f"word{index}"
    for index in range(4_000)
)


def _mixed(wrapping: range) -> str:
    """The mixed document; paragraphs in ``wrapping`` also carry a tail that wraps."""
    return (
        "| Row | Name | Value |\n| --- | --- | --- |\n"
        + "".join(f"| {index} | name {index} | value {index} |\n" for index in range(150))
        + "\n"
        + "".join(
            f"Paragraph {index} says hello there{_WRAPPING_TAIL if index in wrapping else ''}.\n\n"
            + (f"```\ncode {index}\nmore {index}\nend\n```\n\n" if index % 40 == 0 else "")
            + (f"- item {index}\n- another {index}\n\n" if index % 25 == 0 else "")
            + ("---\n\n" if index == 900 else "")
            + (_TALL_WORDS + "\n\n" if index == 1_100 else "")
            for index in range(1_500)
        )
    )


_MIXED = _mixed(range(0))


def _open_mixed(
    page: Page, session: tuple[str, str], tmp_path: Path, wrapping: range = range(0)
) -> Locator:
    before = _mixed(wrapping) if wrapping else _MIXED
    after = before.replace("Paragraph 3 says", "Paragraph 3 now says")
    preview = _open_long_rich_diff(page, session, tmp_path, "docs/mixed.md", before, after)
    # The table renders as a table, not as a block too large for the rich diff.
    expect(preview.locator("[data-markdown-diff-section='1'] table tr")).to_have_count(151)
    return preview


# A word deep inside the mixed document's tall paragraph.
_TALL_PARAGRAPH = (
    '[...document.querySelectorAll("strong")].find((bold) => bold.textContent === "word2100")'
)


def _section_index(page: Page, find: str) -> int:
    """The index of the section holding the element the script ``find`` returns."""
    return int(
        page.evaluate(
            f"""() => ({find})
              .closest("[data-markdown-diff-section]")
              .getAttribute("data-markdown-diff-section")"""
        )
    )


def test_a_leading_table_does_not_set_the_height_reserved_for_what_follows(
    page: Page,
    git_session: tuple[str, str],  # noqa: F811 — pytest injects the imported fixture
    tmp_path: Path,
) -> None:
    """After a tall table, jumps into prose and code never laid out still land."""
    _open_mixed(page, git_session, tmp_path)
    sections = page.locator("[data-markdown-diff-section]").count()
    # The widths hold the section just after the tall paragraph, which re-wraps above it.
    held = _section_index(page, _TALL_PARAGRAPH) + 1
    _assert_jumps_land_and_widths_hold(
        page, forward=sections - 200, backward=sections - 900, held=held
    )


# Saves a Range over the character the reader is at: the first of their line at the view's
# top, below any sticky header, as the browser places a caret there.
_SAVE_READING_CHARACTER = """() => {
  const scroller = document.querySelector("[data-perf-scroller]");
  const view = scroller.getBoundingClientRect();
  for (const below of [1, 48, 96]) {
    const hit = document.elementFromPoint(view.left + view.width / 2, view.top + below);
    const section = hit && hit.closest("[data-markdown-diff-section]");
    if (!section) continue;
    const left = (section.firstElementChild ?? section).getBoundingClientRect().left + 1;
    const position = document.caretPositionFromPoint(left, view.top + below);
    const node = position && position.offsetNode;
    if (!node || node.nodeType !== Node.TEXT_NODE || !section.contains(node)) return null;
    const start = Math.min(position.offset, node.length - 1);
    const range = document.createRange();
    range.setStart(node, start);
    range.setEnd(node, start + 1);
    window.__readingCharacter = range;
    const walker = document.createTreeWalker(section, NodeFilter.SHOW_TEXT);
    return { first: walker.nextNode() === node, text: range.toString() };
  }
  return null;
}"""
_READING_CHARACTER_OFFSET = """() => {
  const scroller = document.querySelector("[data-perf-scroller]");
  return window.__readingCharacter.getBoundingClientRect().top
    - scroller.getBoundingClientRect().top;
}"""
# The review reads the reader's place a moment after the view is still.
_LET_THE_PLACE_BE_READ = "() => new Promise((resolve) => setTimeout(resolve, 200))"


def test_a_width_change_keeps_the_readers_line_deep_in_a_tall_paragraph(
    page: Page,
    git_session: tuple[str, str],  # noqa: F811 — pytest injects the imported fixture
    tmp_path: Path,
) -> None:
    """Deep in a tall paragraph, a width change keeps the line the reader was at, not its top."""
    _open_mixed(page, git_session, tmp_path)
    tall = _section_index(page, _TALL_PARAGRAPH)
    page.evaluate(_PUT_SECTION_AT, [tall, -3_000])
    _settled_offset(page, tall)
    page.mouse.move(10, 10)
    page.evaluate(_LET_THE_PLACE_BE_READ)
    saved = page.evaluate(_SAVE_READING_CHARACTER)
    assert saved is not None, "no text at the view's top"
    # Its text is split across inline elements, and the reader isn't at the first piece.
    assert not saved["first"] and saved["text"].strip(), saved
    previous = _section_height(page, tall)
    for width in (_NARROWER, 800, _WIDER):
        # The review reads the reader's place again at each width: the character at the top now.
        if width != _NARROWER:
            page.evaluate(_LET_THE_PLACE_BE_READ)
            assert page.evaluate(_SAVE_READING_CHARACTER) is not None, ("no text", width)
        before = page.evaluate(_READING_CHARACTER_OFFSET)
        _set_review_width(page, width)
        _settled_offset(page, tall)
        # The tall paragraph re-wrapped, so the line above the reader's moved within it.
        height = _section_height(page, tall)
        assert abs(height - previous) > 10, ("no re-layout", width, previous, height)
        previous = height
        after = page.evaluate(_READING_CHARACTER_OFFSET)
        assert abs(after - before) <= 2, (width, before, after)


@pytest.mark.parametrize("repeat", range(24))
@pytest.mark.parametrize("slowdown", [1])
def test_a_width_change_keeps_a_section_without_text_in_place(
    slowdown: int,
    repeat: int,
    page: Page,
    git_session: tuple[str, str],  # noqa: F811 — pytest injects the imported fixture
    tmp_path: Path,
) -> None:
    """Where no character is at the view's top, a width change keeps the section there."""
    # Paragraphs that wrap sit just before the rule, so what's above it changes height.
    _open_mixed(page, git_session, tmp_path, wrapping=range(850, 901))
    rule = _section_index(page, 'document.querySelector("[data-markdown-diff-section] > hr")')
    page.context.new_cdp_session(page).send("Emulation.setCPUThrottlingRate", {"rate": slowdown})
    _assert_place_kept_across_widths(page, rule)


def test_width_changes_restore_once_and_yield_to_the_reader(
    page: Page,
    git_session: tuple[str, str],  # noqa: F811 — pytest injects the imported fixture
    tmp_path: Path,
) -> None:
    """Quick widths restore once to where the reader was; the reader's wheel afterwards wins."""
    _open_many_groups(page, git_session, tmp_path, wrapping=_WRAPPING_ABOVE_HELD)
    before = _hold_at_the_top(page, _HELD)
    full = _height_above(page, _HELD)

    # Several widths in a row, faster than layout settles: back to the place before the first.
    for width in (_WIDER, 800, _NARROWER):
        _set_review_width(page, width, settle=False)
    _hold_still(page, _SCROLLER_SIZE)
    assert _height_above(page, _HELD) > full + 10, ("no re-layout", full)
    _wait_for_offset(page, _HELD, before)
    offsets = _settled_offset(page, _HELD)
    assert all(abs(offset - before) <= 2 for offset in offsets[-5:]), (offsets, before)
    _set_review_width(page, None)

    # A wheel right after a width change is the reader's: nothing pulls the view back afterwards.
    _set_review_width(page, _NARROWER)
    _set_review_width(page, None, settle=False)
    page.locator("[data-perf-scroller]").hover()
    top = page.evaluate(_SCROLL_TOP)
    page.mouse.wheel(0, 2_400)
    page.wait_for_function(
        "(top) => document.querySelector('[data-perf-scroller]').scrollTop > top + 1000",
        arg=top,
        timeout=10_000,
    )
    settled = _settled_offset(page, _HELD)
    assert max(settled) - min(settled) <= 1, settled
    assert settled[-1] < before - 1_000, (settled, before)

    # A scroll with no input, as find in page or assistive technology makes, in the same task as
    # the width change, is the reader's new place: the restore doesn't put the old one back.
    _hold_at_the_top(page, _HELD)
    page.evaluate(
        f"""([width, put, held, offset]) => {{
          {_REVIEW}.style.maxWidth = width;
          new Function(`return (${{put}})`)()([held, offset]);
        }}""",
        [f"{_NARROWER}px", _PUT_SECTION_AT, _HELD, _JUMPED_TO],
    )
    offsets = _settled_offset(page, _HELD, frames=40)
    assert all(abs(offset - _JUMPED_TO) <= 100 for offset in offsets[-5:]), offsets


# Where a jump with no input puts the held section: a short step down from the top.
_JUMPED_TO = 248


# Records each group that passes through `content-visibility: hidden`, the style pass that makes
# the browser forget a skipped group's remembered height; and saves, in a skipped group and in
# the view, a section, a Range and the selection, to compare after.
_WATCH_GROUP_RESETS = """() => {
  window.__groupResets = [];
  const groups = [...document.querySelectorAll(".markdown-diff-group")];
  const startOf = (group) => group.firstElementChild.getAttribute("data-markdown-diff-section");
  new MutationObserver((records) => {
    for (const record of records) {
      if ((record.oldValue || "").includes("content-visibility: hidden")) {
        window.__groupResets.push(startOf(record.target));
      }
    }
  }).observe(document.querySelector("[data-markdown-diff-version]"), {
    attributes: true, attributeFilter: ["style"], attributeOldValue: true, subtree: true,
  });
  const laidOut = (group) =>
    group.firstElementChild.checkVisibility({ contentVisibilityAuto: true });
  const skipped = groups.filter((group) => !laidOut(group));
  const shown = groups.filter(laidOut);
  const rangeIn = (section) => {
    const text = section.querySelector("p").firstChild;
    const range = document.createRange();
    range.setStart(text, 0);
    range.setEnd(text, 9);
    return range;
  };
  const far = skipped.at(-1).firstElementChild;
  const near = shown.at(-1).lastElementChild;
  window.__kept = { far, near, farRange: rangeIn(far), nearRange: rangeIn(near) };
  document.getSelection().removeAllRanges();
  document.getSelection().addRange(rangeIn(near));
  return { skipped: skipped.map(startOf), shown: shown.map(startOf) };
}"""
_KEPT = """() => {
  const kept = window.__kept;
  const selection = document.getSelection();
  return {
    resets: window.__groupResets,
    sameNodes: kept.far.isConnected && kept.near.isConnected
      && document.querySelector(
        `[data-markdown-diff-section="${kept.far.getAttribute("data-markdown-diff-section")}"]`,
      ) === kept.far,
    ranges: [kept.farRange.toString(), kept.nearRange.toString()],
    selection: selection.rangeCount === 1 ? selection.toString() : null,
    hidden: [...document.querySelectorAll(".markdown-diff-group")].filter(
      (group) => getComputedStyle(group).contentVisibility !== "auto",
    ).length,
  };
}"""


def test_a_width_change_forgets_only_skipped_groups_heights(
    page: Page,
    git_session: tuple[str, str],  # noqa: F811 — pytest injects the imported fixture
    tmp_path: Path,
) -> None:
    """A real width change resets skipped groups' remembered heights, and nothing else."""
    _open_many_groups(page, git_session, tmp_path, wrapping=_WRAPPING_ABOVE_HELD)
    _hold_at_the_top(page, _HELD)
    groups = page.evaluate(_WATCH_GROUP_RESETS)
    assert groups["skipped"] and groups["shown"], groups

    # A height-only change, and the same width again, reset nothing.
    _resize(page, 1280, 700)
    _resize(page, 1280, 800)
    assert page.evaluate(_KEPT)["resets"] == []

    # A narrower width resets the groups the browser skips, never the ones on screen, and keeps
    # every node, Range and the selection; all groups are back to `auto`.
    full = _height_above(page, _HELD)
    _set_review_width(page, _NARROWER)
    page.wait_for_function("() => window.__groupResets.length > 0", timeout=10_000)
    assert _height_above(page, _HELD) > full + 10, ("no re-layout", full)
    kept = page.evaluate(_KEPT)
    assert kept["resets"], kept
    assert not set(kept["resets"]) & set(groups["shown"]), (kept["resets"], groups["shown"])
    assert kept["sameNodes"], kept
    assert kept["ranges"] == ["Paragraph", "Paragraph"], kept
    assert kept["selection"] == "Paragraph", kept
    assert kept["hidden"] == 0, kept


def test_the_end_of_the_scroll_shows_the_real_last_section(
    page: Page,
    git_session: tuple[str, str],  # noqa: F811 — pytest injects the imported fixture
    tmp_path: Path,
) -> None:
    """Wheeling to the end shows the document's last section, not an estimated height."""
    _open_many_groups(page, git_session, tmp_path)
    page.locator("[data-perf-scroller]").hover()
    at_end = """() => {
      const scroller = document.querySelector("[data-perf-scroller]");
      return scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 1;
    }"""
    for _ in range(400):
        if page.evaluate(at_end):
            break
        page.mouse.wheel(0, 5_000)
        page.wait_for_timeout(30)
    page.wait_for_function(at_end, timeout=10_000)
    last = page.evaluate(
        """() => {
          const scroller = document.querySelector("[data-perf-scroller]");
          const sections = document.querySelectorAll("[data-markdown-diff-section]");
          const section = sections[sections.length - 1];
          const view = scroller.getBoundingClientRect();
          const bounds = section.getBoundingClientRect();
          return {
            index: section.getAttribute("data-markdown-diff-section"),
            text: section.textContent.trim(),
            inView:
              bounds.height > 0 && bounds.top >= view.top && bounds.bottom <= view.bottom + 1,
          };
        }"""
    )
    # The edited first paragraph is two sections, removed and added: 2,001 in all.
    assert last["index"] == "2001" and last["text"].startswith("Paragraph 1999 says"), last
    assert last["inView"], last


# --- Near the rich diff's limits --------------------------------------------------------------

_FILLER = "words " * 30
# Each case is near or past the rich diff's limits for one document or one block.
_LARGE_MARKDOWN: dict[str, str] = {
    # About 1 MB of paragraphs, near the document limit.
    "paragraphs": "".join(f"Paragraph {index} says {_FILLER}old.\n\n" for index in range(4_800)),
    # One 8,000-row table, past the document's node limit.
    "table": "| Row | Name | Value |\n| --- | --- | --- |\n"
    + "".join(f"| {index} | name {index} | value {index} old |\n" for index in range(8_000)),
    # One paragraph of about 170 KB, heavy with inline formatting.
    "inline_paragraph": " ".join(
        f"**bold {index}** _em {index}_ `code {index}` [link](https://example.com/{index})"
        for index in range(2_400)
    )
    + " old.\n",
}
# The longest stall the page may show while a large rich diff is prepared or scrolled, generous
# for a slow CI machine. It bounds the stall only; it says nothing about how the work is split.
_LONGEST_BLOCK_MS = 2_000
# What each case shows: the whole rich diff, the whole file too large, or the rich diff with a
# notice in place of one block too large to show.
_EXPECTED_OUTCOME = {
    "paragraphs": "complete",
    "table": "too large",
    "inline_paragraph": "a block too large",
}


@pytest.mark.parametrize("case", list(_LARGE_MARKDOWN))
def test_a_large_rich_diff_near_its_limits_shows_and_scrolls_without_a_long_stall(
    page: Page,
    git_session: tuple[str, str],  # noqa: F811 — pytest injects the imported fixture
    tmp_path: Path,
    case: str,
) -> None:
    """A Markdown file near or past the rich diff's limits shows what its case expects, and the
    review wheels to its end; neither preparing nor wheeling stalls the page's main thread for
    more than two seconds at a time."""
    before = _LARGE_MARKDOWN[case]
    after = before.replace(" old", " new")
    review = _open_review(page, git_session, tmp_path, {"docs/large.md": (before, after)})
    toggle = review.get_by_role("button", name="Rich diff of docs/large.md")
    expect(toggle).to_be_visible(timeout=60_000)
    start_heartbeat(page)
    toggle.click()

    preview = review.get_by_test_id("markdown-diff-preview")
    complete = preview.locator("[data-markdown-diff-complete]")
    # Matched within the status alone: a text match over the whole diff re-reads every node.
    too_large = preview.locator(
        "[role=status]", has_text="This file is too large for a rich diff."
    )
    expect(complete.or_(too_large)).to_have_count(1, timeout=60_000)
    oversized = preview.locator(".markdown-diff-oversized").count()
    outcome = (
        "too large" if too_large.count() else "a block too large" if oversized else "complete"
    )
    assert outcome == _EXPECTED_OUTCOME[case], f"{case}: got {outcome}"
    # No stall from the click to the outcome lasted longer than the bound.
    blocked = longest_block_ms(page)
    assert blocked < _LONGEST_BLOCK_MS, f"{case}: preparing blocked the page for {blocked:.0f} ms"

    # The wheel reaches the review's end, with the heartbeat sampling the page on the way.
    page.locator("[data-perf-scroller]").hover()
    at_end = """() => {
      const scroller = document.querySelector("[data-perf-scroller]");
      return scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 1;
    }"""
    start_heartbeat(page)
    for _ in range(2_000):
        if page.evaluate(at_end):
            break
        page.mouse.wheel(0, 5_000)
        page.wait_for_timeout(30)
    page.wait_for_function(at_end, timeout=10_000)
    # No stall while wheeling lasted longer than the bound.
    blocked = longest_block_ms(page)
    assert blocked < _LONGEST_BLOCK_MS, f"{case}: scrolling blocked the page for {blocked:.0f} ms"
