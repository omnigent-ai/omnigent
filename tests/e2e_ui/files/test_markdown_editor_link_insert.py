"""E2E: the Markdown file editor inserts, edits and removes links.

Text becomes a link from the toolbar's Link button or Ctrl/⌘+Shift+U, a link
can be inserted at the caret with its own text, and an existing link can be
edited or removed. Seeded and checked via the filesystem endpoint (no agent
run); each change must reach the saved Markdown through autosave.
"""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from tests._helpers.polling import poll_until

_VIEWPORT = {"width": 1280, "height": 800}
# Record at the viewport size so a demo of the side-panel editor stays legible.
pytestmark = pytest.mark.browser_context_args(viewport=_VIEWPORT, record_video_size=_VIEWPORT)

_MARKDOWN_FILE_PATH = "editor_link_insert.md"

_MARKDOWN_CONTENT = """\
# Release notes

Read the rollout guide before Friday.

See the [design doc](https://docs.example.com/design) for details.
"""


def _file_url(base_url: str, session_id: str) -> str:
    return (
        f"{base_url}/v1/sessions/{session_id}/resources/environments/default"
        f"/filesystem/{_MARKDOWN_FILE_PATH}"
    )


def _wait_for_saved(base_url: str, session_id: str, needle: str, absent: str = "") -> str:
    """Poll the saved file until autosave writes ``needle`` (and drops ``absent``)."""
    saved = {"content": ""}

    def autosaved() -> bool:
        response = httpx.get(_file_url(base_url, session_id), timeout=10.0)
        response.raise_for_status()
        saved["content"] = response.json()["content"]
        return needle in saved["content"] and not (absent and absent in saved["content"])

    try:
        poll_until(autosaved, timeout_s=15.0)
    except AssertionError as error:
        raise AssertionError(
            f"autosave never saved {needle!r}; saved content:\n{saved['content']}"
        ) from error
    return saved["content"]


@pytest.fixture
def seeded_link_file_session(
    seeded_session: tuple[str, str],
) -> Iterator[tuple[str, str]]:
    base_url, session_id = seeded_session
    response = httpx.put(
        _file_url(base_url, session_id),
        json={"content": _MARKDOWN_CONTENT, "encoding": "utf-8"},
        timeout=10.0,
    )
    response.raise_for_status()
    try:
        yield (base_url, session_id)
    finally:
        # Deleting the session keeps its workspace files, so remove the seed here.
        httpx.delete(_file_url(base_url, session_id), timeout=10.0)


def _open_editor(request: pytest.FixtureRequest, base_url: str, session_id: str) -> Page:
    # Request the page only after seeding so a recording starts at the journey.
    page: Page = request.getfixturevalue("page")
    page.goto(f"{base_url}/c/{session_id}?file={_MARKDOWN_FILE_PATH}")
    expect(_editor(page)).to_be_visible(timeout=10_000)
    return page


def _file_viewer(page: Page) -> Locator:
    return page.locator('[data-testid="file-viewer"]:visible')


def _editor(page: Page) -> Locator:
    return _file_viewer(page).locator("[contenteditable='true']")


def _link_form(page: Page) -> Locator:
    return page.locator("[data-markdown-link-form]")


def _select(page: Page, word: str) -> None:
    """Select ``word`` in the rollout paragraph by double-clicking it."""
    paragraph = _editor(page).locator("p", has_text="Read the rollout guide")
    expect(paragraph).to_be_visible()
    box = paragraph.evaluate(
        """(p, word) => {
          const text = p.firstChild;
          const start = text.textContent.indexOf(word);
          const range = document.createRange();
          range.setStart(text, start);
          range.setEnd(text, start + word.length);
          const rect = range.getBoundingClientRect();
          return { x: rect.x + rect.width / 2, y: rect.y + rect.height / 2 };
        }""",
        word,
    )
    page.mouse.dblclick(box["x"], box["y"])
    assert page.evaluate("window.getSelection().toString()") == word


def test_toolbar_link_turns_selected_text_into_a_link(
    request: pytest.FixtureRequest,
    seeded_link_file_session: tuple[str, str],
) -> None:
    """CUJ-1: select text, press Link in the toolbar, type a URL, press Enter."""
    base_url, session_id = seeded_link_file_session
    page = _open_editor(request, base_url, session_id)

    _select(page, "guide")
    _file_viewer(page).get_by_role("button", name="Link", exact=True).click()
    form = _link_form(page)
    url_field = form.get_by_label("URL")
    expect(url_field).to_be_focused()
    url_field.type("https://docs.example.com/guide", delay=40)
    url_field.press("Enter")

    expect(form).to_be_hidden()
    link = _editor(page).get_by_role("link", name="guide", exact=True)
    expect(link).to_have_attribute("href", "https://docs.example.com/guide")
    _wait_for_saved(
        base_url, session_id, "Read the rollout [guide](https://docs.example.com/guide)"
    )


def test_shortcut_links_selected_text_and_completes_a_bare_host(
    request: pytest.FixtureRequest,
    seeded_link_file_session: tuple[str, str],
) -> None:
    """CUJ-2: select text, press Ctrl/⌘+Shift+U, type a bare host, press Enter."""
    base_url, session_id = seeded_link_file_session
    page = _open_editor(request, base_url, session_id)

    _select(page, "Friday")
    page.keyboard.press("ControlOrMeta+Shift+KeyU")
    form = _link_form(page)
    url_field = form.get_by_label("URL")
    expect(url_field).to_be_focused()
    url_field.type("calendar.example.com/friday", delay=40)
    url_field.press("Enter")

    expect(form).to_be_hidden()
    link = _editor(page).get_by_role("link", name="Friday", exact=True)
    expect(link).to_have_attribute("href", "https://calendar.example.com/friday")
    # The shortcut must not also apply underline (Ctrl/⌘+U).
    expect(_editor(page).locator("u")).to_have_count(0)
    _wait_for_saved(base_url, session_id, "before [Friday](https://calendar.example.com/friday).")


def test_link_inserted_at_caret_uses_its_own_text(
    request: pytest.FixtureRequest,
    seeded_link_file_session: tuple[str, str],
) -> None:
    """CUJ-3: with no selection, Link inserts new linked text at the caret."""
    base_url, session_id = seeded_link_file_session
    page = _open_editor(request, base_url, session_id)

    _editor(page).get_by_text("Read the rollout guide").click()
    page.keyboard.press("End")
    page.keyboard.type(" Track it in ", delay=40)
    _file_viewer(page).get_by_role("button", name="Link", exact=True).click()
    form = _link_form(page)
    form.get_by_label("URL").type("docs/rollout plan.md", delay=40)
    form.get_by_label("Text").type("the rollout plan", delay=40)
    form.get_by_role("button", name="Apply").click()

    expect(form).to_be_hidden()
    expect(_editor(page)).to_be_focused()
    # Typing right after the new link continues as plain text.
    page.keyboard.type(".", delay=40)
    link = _editor(page).get_by_role("link", name="the rollout plan", exact=True)
    expect(link).to_have_attribute("href", "docs/rollout plan.md")
    _wait_for_saved(
        base_url,
        session_id,
        "Friday. Track it in [the rollout plan](<docs/rollout plan.md>).",
    )


def test_existing_link_can_be_edited_then_removed(
    request: pytest.FixtureRequest,
    seeded_link_file_session: tuple[str, str],
) -> None:
    """CUJ-4: Edit link shows the current URL, saves a new one, then removes it."""
    base_url, session_id = seeded_link_file_session
    page = _open_editor(request, base_url, session_id)
    toolbar_edit = _file_viewer(page).get_by_role("button", name="Edit link", exact=True)

    # Alt-click places the caret in the link instead of following it.
    _editor(page).get_by_role("link", name="design doc").click(modifiers=["Alt"])
    toolbar_edit.click()
    form = _link_form(page)
    url_field = form.get_by_label("URL")
    expect(url_field).to_have_value("https://docs.example.com/design")
    url_field.fill("")
    url_field.type("https://docs.example.com/design-v2", delay=40)
    url_field.press("Enter")

    expect(form).to_be_hidden()
    link = _editor(page).get_by_role("link", name="design doc")
    expect(link).to_have_attribute("href", "https://docs.example.com/design-v2")
    _wait_for_saved(base_url, session_id, "[design doc](https://docs.example.com/design-v2)")

    link.click(modifiers=["Alt"])
    toolbar_edit.click()
    expect(url_field).to_have_value("https://docs.example.com/design-v2")
    form.get_by_role("button", name="Remove link").click()

    expect(form).to_be_hidden()
    expect(_editor(page).get_by_role("link", name="design doc")).to_have_count(0)
    expect(_editor(page)).to_contain_text("See the design doc for details.")
    _wait_for_saved(
        base_url,
        session_id,
        "See the design doc for details.",
        absent="docs.example.com/design",
    )


_TRACE = """() => {
  window.__trace = [];
  const note = (what) => {
    const at = window.getSelection();
    window.__trace.push(`${performance.now().toFixed(1)} ${what} @${at.focusOffset}`);
  };
  for (const name of ['collapse', 'extend', 'addRange', 'removeAllRanges', 'setBaseAndExtent']) {
    const original = Selection.prototype[name];
    Selection.prototype[name] = function (...args) {
      const stack = new Error().stack.split(String.fromCharCode(10)).slice(2, 14)
        .map((line) => line.trim().replace(/^at /, '').replace(/https?:.*assets./, '')).join('<');
      const result = original.apply(this, args);
      note(`${name} ${stack}`);
      return result;
    };
  }
  document.addEventListener('selectionchange', () => note('selectionchange'), true);
  for (const type of ['mousedown', 'mouseup', 'click', 'keydown', 'keyup', 'focusin'])
    document.addEventListener(type, (event) => note(`${type} ${event.key || ''}`), true);
}"""


@pytest.mark.parametrize("settle", [False, True])
@pytest.mark.parametrize("fresh", [True])
def test_diagnose_end_after_click(
    request: pytest.FixtureRequest,
    seeded_link_file_session: tuple[str, str],
    settle: bool,
    fresh: bool,
) -> None:
    """Presses End right after a click, and traces the caret where it didn't stay at the end."""
    base_url, session_id = seeded_link_file_session
    page = _open_editor(request, base_url, session_id)
    page.evaluate(_TRACE)
    lost = []
    tries = 50 if fresh else 80
    for attempt in range(tries):
        if fresh:
            page.reload()
            expect(_editor(page)).to_be_visible(timeout=30_000)
            page.evaluate(_TRACE)
        page.evaluate("window.__trace.length = 0")
        _editor(page).get_by_text("Read the rollout guide").click()
        if settle:
            page.evaluate("() => new Promise((done) => setTimeout(done, 20))")
        page.keyboard.press("End")
        page.wait_for_timeout(250)
        offset = page.evaluate("window.getSelection().focusOffset")
        if offset != len("Read the rollout guide before Friday."):
            lost.append((attempt, offset, page.evaluate("window.__trace")))
        page.keyboard.press("ControlOrMeta+Home")
        page.wait_for_timeout(50)
    lines = [f"{n} @{offset}: " + " | ".join(trace) for n, offset, trace in lost]
    assert not lost, f"LOST {len(lost)} of {tries}\n" + "\n".join(lines[:4])
