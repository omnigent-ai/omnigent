"""Dragging a pinned session into a project must not flash through Sessions.

Dropping a pinned sidebar row onto a project folder
runs two optimistic mutations — file into the project and unpin. The unpin
commits to the query cache immediately, but ``useMoveToProject`` only
overlays the new membership optimistically when the target folder has a
cached first-class project id. Dropping onto a legacy label-only folder
skips the overlay, so until the on-demand project creation + PATCH round
trip lands the row is unpinned with no project — and visibly regroups into
the flat "Sessions" (My sessions) section before settling in the folder.

A row dragged from Sessions into a project must likewise never render in
both sections while the post-drop list refetches land at different times.

The tests detect transits with an in-page MutationObserver +
requestAnimationFrame tracer recording which sidebar section holds the
row's link at every DOM change / rendered frame.
"""

from __future__ import annotations

import contextlib
import re
import uuid
from collections.abc import Callable

import httpx
import pytest
from playwright.sync_api import Error, Locator, Page, Request, Route, expect

from tests.e2e_ui.sessions._sidebar_helpers import patch_session
from tests.e2e_ui.sessions.test_sidebar_projects import _create_project

# Records, for the given session link, the set of sidebar sections containing
# it on every DOM mutation and every rendered frame. Consecutive identical
# states are deduped; `sawInSessions` flips if the flat "Sessions" section
# ever holds the link, and `sessionsFrames` counts rendered frames where it
# did (states a user could actually see).
_SECTION_TRACE_SCRIPT = """
(arg) => {
  const { href, projectName } = arg;
  const classify = (text) => {
    if (text.startsWith("Pinned")) return "Pinned";
    if (text.startsWith("Sessions")) return "Sessions";
    if (text.includes(projectName)) return "Project";
    return text.slice(0, 40);
  };
  const state = {
    trace: [],
    sawInSessions: false,
    sessionsFrames: 0,
    rafId: 0,
    observer: null,
  };
  const record = (source) => {
    const sections = new Set();
    for (const a of document.querySelectorAll(`a[href="${href}"]`)) {
      const section = a.closest("section");
      if (!section) continue;
      const button = section.querySelector("h2 button");
      if (button) sections.add(classify(button.textContent || ""));
    }
    const now = [...sections].sort().join("+") || "(absent)";
    const last = state.trace[state.trace.length - 1];
    if (!last || last.state !== now) {
      state.trace.push({ state: now, t: Math.round(performance.now()), source });
    }
    if (sections.has("Sessions")) {
      state.sawInSessions = true;
      if (source === "frame") state.sessionsFrames += 1;
    }
  };
  state.observer = new MutationObserver(() => record("mutation"));
  state.observer.observe(document.body, {
    subtree: true,
    childList: true,
    attributes: true,
    characterData: true,
  });
  const loop = () => {
    record("frame");
    state.rafId = requestAnimationFrame(loop);
  };
  state.rafId = requestAnimationFrame(loop);
  record("init");
  window.__sectionTraces = { ...window.__sectionTraces, [href]: state };
}
"""

_STOP_TRACE_SCRIPT = """
(href) => {
  const state = window.__sectionTraces[href];
  cancelAnimationFrame(state.rafId);
  state.observer.disconnect();
  return {
    trace: state.trace,
    sawInSessions: state.sawInSessions,
    sessionsFrames: state.sessionsFrames,
  };
}
"""


def _section(page: Page, title: str) -> Locator:
    """Locate the sidebar ``<section>`` whose header button reads *title*."""
    return page.locator("section").filter(has=page.get_by_role("button", name=title, exact=True))


def _pin_session(page: Page, session_id: str) -> Locator:
    """Pin *session_id* via its row's quick action; return its Pinned link."""
    row = page.locator("li").filter(has=page.locator(f'a[href="/c/{session_id}"]'))
    expect(row).to_be_visible()
    row.hover()
    pin_button = row.get_by_test_id("quick-pin-conversation")
    expect(pin_button).to_have_attribute("aria-label", "Pin conversation")
    pin_button.click()
    link_in_pinned = _section(page, "Pinned").locator(f'a[href="/c/{session_id}"]')
    expect(link_in_pinned).to_be_visible()
    return link_in_pinned


def _reveal_project_folder(page: Page, project_name: str) -> Locator:
    """Expand the Projects group and return *project_name*'s folder header."""
    projects_group = page.get_by_role("button", name="Projects", exact=True)
    if projects_group.get_attribute("aria-expanded") == "false":
        projects_group.click()
    folder_header = page.locator(f'button[data-project-order-name="{project_name}"]')
    expect(folder_header).to_be_visible()
    return folder_header


def _drag_row_onto_folder(
    page: Page, session_id: str, row_link: Locator, folder_header: Locator
) -> None:
    """Drag the row onto the folder and wait for the filing PATCH."""
    source_box = row_link.bounding_box()
    target_box = folder_header.bounding_box()
    assert source_box and target_box
    x = source_box["x"] + source_box["width"] / 2
    y = source_box["y"] + source_box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 10, y, steps=3)
    page.mouse.move(
        target_box["x"] + target_box["width"] / 2,
        target_box["y"] + target_box["height"] / 2,
        steps=10,
    )
    with page.expect_response(
        lambda r: f"/v1/sessions/{session_id}" in r.url and r.request.method == "PATCH"
    ) as filed:
        page.mouse.up()
    assert filed.value.ok


def _assert_settled_without_sessions_transit(
    page: Page, session_id: str, project_name: str
) -> None:
    """Assert the row settled in the folder and never transited Sessions."""
    expect(_section(page, project_name).locator(f'a[href="/c/{session_id}"]')).to_be_visible()
    expect(_section(page, "Pinned").locator(f'a[href="/c/{session_id}"]')).to_have_count(0)
    # Keep observing across the post-drop reconcile refetches: a lagging list
    # read racing the PATCH can reintroduce the flicker after the drop settles.
    page.wait_for_timeout(1500)
    # Filing unpins as a side effect, so it offers no unpin Undo.
    expect(page.get_by_test_id("unpin-undo-toast-item")).to_have_count(0)

    result = page.evaluate(_STOP_TRACE_SCRIPT, f"/c/{session_id}")
    assert not result["sawInSessions"], (
        "pinned session transited the flat Sessions section on its way into "
        f"the project ({result['sessionsFrames']} rendered frame(s)); "
        f"section trace: {result['trace']}"
    )


def test_pinned_session_drag_to_label_only_project_never_passes_through_sessions(
    page: Page,
    seeded_session_pair: tuple[str, str, str],
) -> None:
    """A pinned row dropped on a legacy label-only folder moves there directly.

    The target folder exists only through another session's ``omni_project``
    label (no first-class project row), so the move has no cached project id
    to overlay optimistically — the window where the bug shows.

    :param page: Playwright page fixture (fresh context per test).
    :param seeded_session_pair: ``(base_url, session_a, session_b)`` — two
        runner-bound sessions in the same server.
    """
    base_url, session_a, session_b = seeded_session_pair
    httpx.patch(
        f"{base_url}/v1/sessions/{session_a}",
        json={"title": f"e2e-pin-move-{uuid.uuid4().hex[:8]}"},
        timeout=10.0,
    ).raise_for_status()
    project_name = f"Legacy-{uuid.uuid4().hex[:6]}"
    httpx.patch(
        f"{base_url}/v1/sessions/{session_b}",
        json={"labels": {"omni_project": project_name}},
        timeout=10.0,
    ).raise_for_status()

    try:
        page.goto(f"{base_url}/c/{session_a}")
        link_in_pinned = _pin_session(page, session_a)
        folder_header = _reveal_project_folder(page, project_name)
        page.evaluate(
            _SECTION_TRACE_SCRIPT,
            {"href": f"/c/{session_a}", "projectName": project_name},
        )
        _drag_row_onto_folder(page, session_a, link_in_pinned, folder_header)
        _assert_settled_without_sessions_transit(page, session_a, project_name)
    finally:
        # Filing promotes the label-only folder to a first-class project row;
        # delete it so the shared server doesn't accumulate folders.
        resp = httpx.get(f"{base_url}/v1/sessions/projects", timeout=10.0)
        if resp.status_code == 200:
            for proj in resp.json():
                if proj["name"] == project_name and proj.get("id"):
                    httpx.delete(f"{base_url}/v1/projects/{proj['id']}", timeout=10.0)
        httpx.patch(
            f"{base_url}/v1/sessions/{session_b}",
            json={"labels": {"omni_project": ""}},
            timeout=10.0,
        )


def test_pinned_session_drag_to_first_class_project_never_passes_through_sessions(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Same journey onto a first-class project (cached id → optimistic overlay).

    :param page: Playwright page fixture (fresh context per test).
    :param seeded_session: ``(base_url, session_id)`` for a pre-created
        runner-bound session.
    """
    base_url, session_id = seeded_session
    httpx.patch(
        f"{base_url}/v1/sessions/{session_id}",
        json={"title": f"e2e-pin-move-{uuid.uuid4().hex[:8]}"},
        timeout=10.0,
    ).raise_for_status()
    project_name = f"Proj-{uuid.uuid4().hex[:6]}"
    created = httpx.post(f"{base_url}/v1/projects", json={"name": project_name}, timeout=10.0)
    created.raise_for_status()
    project_id = created.json()["id"]

    try:
        page.goto(f"{base_url}/c/{session_id}")
        link_in_pinned = _pin_session(page, session_id)
        folder_header = _reveal_project_folder(page, project_name)
        page.evaluate(
            _SECTION_TRACE_SCRIPT,
            {"href": f"/c/{session_id}", "projectName": project_name},
        )
        _drag_row_onto_folder(page, session_id, link_in_pinned, folder_header)
        _assert_settled_without_sessions_transit(page, session_id, project_name)
    finally:
        httpx.delete(f"{base_url}/v1/projects/{project_id}", timeout=10.0)


_SESSION_LIST_READS = re.compile(r"/v1/sessions\?")


def _is_flat_list_read(request: Request) -> bool:
    return (
        request.method == "GET"
        and _SESSION_LIST_READS.search(request.url) is not None
        and "project=" not in request.url
    )


def _hold_flat_list_reads(page: Page) -> tuple[list[Route], Callable[[Route], None]]:
    """Hold flat-list ``GET /v1/sessions`` reads; project-folder reads pass through."""
    held: list[Route] = []

    def _hold(route: Route) -> None:
        if _is_flat_list_read(route.request):
            held.append(route)
            return
        route.continue_()

    page.route(_SESSION_LIST_READS, _hold)
    return held, _hold


def _release_flat_list_reads(
    page: Page, held: list[Route], handler: Callable[[Route], None]
) -> None:
    page.unroute(_SESSION_LIST_READS, handler)
    for route in held:
        # The SPA may have aborted this read while it was held.
        with contextlib.suppress(Error):
            route.continue_()


@pytest.mark.parametrize("nested", [False, True], ids=["standalone", "nested_family"])
def test_session_drag_to_new_project_never_shows_in_both_sections(
    page: Page,
    seeded_session_pair: tuple[str, str, str],
    nested: bool,
) -> None:
    """A row dropped on a newly created project leaves Sessions as it enters the folder.

    Holding the flat-list refetch for a few seconds stands in for a slow server
    whose larger list response lands after the folder's own page.
    """
    base_url, session_id, nested_id = seeded_session_pair
    patch_session(base_url, session_id, title=f"e2e-drag-move-{uuid.uuid4().hex[:8]}")
    if nested:
        patch_session(base_url, nested_id, nest_source_id=session_id)
    project_name = f"Proj-{uuid.uuid4().hex[:6]}"
    href = f"/c/{session_id}"
    traced_hrefs = [href, f"/c/{nested_id}"] if nested else [href]

    try:
        page.goto(f"{base_url}{href}")
        link_in_sessions = _section(page, "Sessions").locator(f'a[href="{href}"]')
        expect(link_in_sessions).to_be_visible()
        _create_project(page, project_name)
        folder_header = _reveal_project_folder(page, project_name)
        for traced in traced_hrefs:
            page.evaluate(_SECTION_TRACE_SCRIPT, {"href": traced, "projectName": project_name})

        held, handler = _hold_flat_list_reads(page)
        with page.expect_request(_is_flat_list_read):
            _drag_row_onto_folder(page, session_id, link_in_sessions, folder_header)
        link_in_project = _section(page, project_name).locator(f'a[href="{href}"]')
        expect(link_in_project).to_be_visible()
        if nested:
            nested_link = f'a[href="{traced_hrefs[1]}"]'
            expect(_section(page, project_name).locator(nested_link)).to_be_visible()
            expect(_section(page, "Sessions").locator(nested_link)).to_have_count(0)
        page.wait_for_timeout(3000)
        _release_flat_list_reads(page, held, handler)

        expect(link_in_project).to_be_visible()
        expect(link_in_sessions).to_have_count(0)
        page.wait_for_timeout(1500)
        traces = {
            traced: page.evaluate(_STOP_TRACE_SCRIPT, traced)["trace"] for traced in traced_hrefs
        }
        in_both = [
            traced
            for traced, trace in traces.items()
            if any({"Project", "Sessions"} <= set(entry["state"].split("+")) for entry in trace)
        ]
        assert not in_both, (
            f"dropped session rows {in_both} rendered in both Sessions and the project; "
            f"section traces: {traces}"
        )
    finally:
        for project in httpx.get(f"{base_url}/v1/projects", timeout=10.0).json()["data"]:
            if project["name"] == project_name:
                httpx.delete(f"{base_url}/v1/projects/{project['id']}", timeout=10.0)
