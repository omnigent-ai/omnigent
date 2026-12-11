"""Browser e2e for bulk session actions in the sidebar.

Selection is scoped: the ``data-testid="toggle-selection-mode"`` icon on the
**Sessions** header selects the flat session list, while the Projects header
kebab's "Select sessions" item (``data-testid="projects-select-sessions"``)
selects the sessions nested inside project folders. Once active, each row in
the targeted scope renders a leading checkbox (``SquareCheckIcon`` /
``SquareIcon``) and clicking the row toggles selection instead of navigating.

A single-pill ``BulkActionBar`` renders directly under the header of the
targeted section: an Exit (X) button, an "N selected" count, and icon-only
Archive + Delete actions (Archive shows by default but is disabled until an
archivable session is selected; Delete likewise).

These tests drive the full round-trip: enter selection mode → select
sessions → perform a bulk action → verify the server-side effect is
durable (not just a client-cache splice).
"""

from __future__ import annotations

import time
import uuid
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import Locator, Page, Request, expect

from tests._helpers.session import bind_session_runner
from tests.e2e_ui.sessions._sidebar_helpers import enable_grouping_ui

# Longer than the tooltip's 600 ms hover delay (TooltipProvider in
# web/src/components/ui/tooltip.tsx) and the 600 ms menu-close guard
# (web/src/hooks/useMenuGuardedTooltip.ts), so a late tooltip cannot slip past.
TOOLTIP_SETTLE_MS = 1000


def _row_link(page: Page, title: str) -> Locator:
    """Locate the sidebar row link by its unique accessible name.

    Keying on the accessible name (which is ``conversation.title`` and stays
    stable in both normal and selection mode) is required rather than the href:
    in selection mode every row's ``Link`` ``to`` becomes ``"#"``, which
    react-router resolves against the active ``/c/{id}`` route, so *all*
    rows collapse to the same href. An ``a[href="/c/{id}"]`` locator is
    therefore non-unique the moment the sidebar holds more than one
    session (e.g. leftover fork/clone sessions on the shared CI server),
    triggering a Playwright strict-mode violation. The per-test title remains
    the link's accessible name after the native ``title`` attribute was
    replaced by a styled tooltip, so it still identifies exactly one row.
    """
    return page.get_by_role("link", name=title, exact=True)


def _set_title(base_url: str, session_id: str, title: str) -> None:
    """Give a session a title via ``PATCH /v1/sessions/{id}``."""
    resp = httpx.patch(
        f"{base_url}/v1/sessions/{session_id}",
        json={"title": title},
        timeout=10.0,
    )
    resp.raise_for_status()


def test_session_header_action_visibility(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Filter stays visible while Select reveals on hover or keyboard focus."""
    base_url, session_id = seeded_session
    title = f"e2e-header-actions-{uuid.uuid4().hex[:8]}"
    # The Sessions-header filter button exists only with sidebar_grouping_ui off.
    enable_grouping_ui(page, enabled=False)
    _set_title(base_url, session_id, title)

    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(f"{base_url}/c/{session_id}")

    expect(_row_link(page, title)).to_be_visible()
    sessions_header = page.get_by_role("button", name="Sessions", exact=True)
    filter_sessions = page.get_by_role("button", name="Filter sessions")
    new_session = page.get_by_test_id("sessions-new-session")
    select_sessions = page.get_by_test_id("toggle-selection-mode")
    actions_wrapper = select_sessions.locator("..").locator("..")

    expect(filter_sessions).to_be_visible()
    expect(filter_sessions).to_have_css("opacity", "1")
    expect(actions_wrapper).to_have_css("opacity", "0")

    filter_sessions.hover()
    expect(page.get_by_role("tooltip")).to_have_text("Filter sessions")
    page.mouse.move(800, 700)
    expect(actions_wrapper).to_have_css("opacity", "0")

    sessions_header.hover()
    expect(actions_wrapper).to_have_css("opacity", "1")

    page.mouse.move(800, 700)
    expect(actions_wrapper).to_have_css("opacity", "0")
    sessions_header.focus()
    page.keyboard.press("Tab")
    expect(new_session).to_be_focused()
    expect(actions_wrapper).to_have_css("opacity", "1")
    page.keyboard.press("Tab")
    expect(select_sessions).to_be_focused()

    select_sessions.click()
    expect(page.get_by_role("button", name="Exit selection mode")).to_be_visible()
    expect(filter_sessions).to_be_visible()
    filter_sessions.click()
    expect(page.get_by_test_id("session-display-menu")).to_be_visible()


def test_filter_tooltip_stays_hidden_after_choosing_an_option(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Closing Owner after toggling a checkbox keeps the icon's tooltip hidden."""
    base_url, session_id = seeded_session
    title = f"e2e-filter-tooltip-{uuid.uuid4().hex[:8]}"
    # The Sessions-header filter button exists only with sidebar_grouping_ui off.
    enable_grouping_ui(page, enabled=False)
    _set_title(base_url, session_id, title)

    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(f"{base_url}/c/{session_id}")
    expect(_row_link(page, title)).to_be_visible()

    filter_sessions = page.get_by_role("button", name="Filter sessions")
    tooltip = page.get_by_role("tooltip")
    filter_sessions.click()
    page.get_by_test_id("session-display-menu").click()
    me = page.get_by_test_id("session-owner-mine")
    expect(me).to_be_visible()
    me.click()
    # Restore the original scope before dismissing the checkbox menu.
    me.click()
    page.keyboard.press("Escape")
    page.keyboard.press("Escape")
    expect(me).to_have_count(0)
    # Park the pointer on the transcript body, which has no tooltip triggers.
    page.mouse.move(800, 400)
    page.wait_for_timeout(TOOLTIP_SETTLE_MS)
    expect(tooltip).to_have_count(0)

    filter_sessions.hover()
    expect(tooltip).to_have_text("Filter sessions")


def test_bulk_archive_moves_session_to_archived(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Bulk-archiving a selected session flips its ``archived`` flag on the server.

    Verifies:
    - Selecting a session and clicking Archive removes it from the non-archived view.
    - The server-side ``archived`` flag is durably set (not just a cache splice).

    :param page: Playwright page fixture (fresh context per test).
    :param seeded_session: ``(base_url, session_id)`` for a pre-created
        runner-bound session.
    """
    base_url, session_id = seeded_session
    title = f"e2e-bulk-archive-{uuid.uuid4().hex[:8]}"
    _set_title(base_url, session_id, title)

    page.goto(f"{base_url}/c/{session_id}")

    row = _row_link(page, title)
    expect(row).to_be_visible()

    # Enter selection mode and select the row.
    page.get_by_test_id("toggle-selection-mode").click()
    row.click()
    expect(page.get_by_text("1 selected")).to_be_visible()

    # Click Archive.
    archive_btn = page.get_by_test_id("bulk-archive")
    expect(archive_btn).to_be_enabled()
    archive_btn.click()

    # Poll the server to verify the archived flag is durably true.
    deadline = time.monotonic() + 15.0
    archived = False
    while time.monotonic() < deadline:
        resp = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
        if resp.status_code == 200 and resp.json().get("archived") is True:
            archived = True
            break
        time.sleep(0.5)
    assert archived, "session should be archived on the server after bulk archive"

    # Clean up: unarchive the session so it doesn't interfere with other tests.
    httpx.patch(
        f"{base_url}/v1/sessions/{session_id}",
        json={"archived": False},
        timeout=10.0,
    ).raise_for_status()


def test_bulk_delete_removes_sessions(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Bulk-deleting a selected session removes it from the sidebar and the store.

    Verifies:
    - Selecting a session and clicking Delete opens a confirmation dialog.
    - Confirming the dialog fires the delete chain.
    - The row drops out of the sidebar.
    - The session is gone from the server (``GET /v1/sessions/{id}`` → 404).

    :param page: Playwright page fixture (fresh context per test).
    :param seeded_session: ``(base_url, session_id)`` for a pre-created
        runner-bound session.
    """
    base_url, session_id = seeded_session
    title = f"e2e-bulk-delete-{uuid.uuid4().hex[:8]}"
    _set_title(base_url, session_id, title)

    page.goto(f"{base_url}/c/{session_id}")

    row = _row_link(page, title)
    expect(row).to_be_visible()

    # Enter selection mode and select the row.
    page.get_by_test_id("toggle-selection-mode").click()
    row.click()
    expect(page.get_by_text("1 selected")).to_be_visible()

    # Click Delete — should open confirmation dialog.
    delete_btn = page.get_by_test_id("bulk-delete")
    expect(delete_btn).to_be_enabled()
    delete_btn.click()

    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text("Delete 1 session(s)?")

    # Confirm the delete.
    dialog.get_by_role("button", name="Delete 1 session(s)").click()

    # The row drops out of the sidebar.
    expect(_row_link(page, title)).to_have_count(0)

    # And the deletion is durable on the server.
    deadline = time.monotonic() + 15.0
    last_status = None
    while time.monotonic() < deadline:
        last_status = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0).status_code
        if last_status == 404:
            break
        time.sleep(0.25)
    assert last_status == 404, (
        f"deleted session should be gone from the store (404), got {last_status}"
    )


# More than the bulk-delete cap, and few enough to list on the sidebar's first page.
_BULK_DELETE_COUNT = 16
# The most sessions a bulk delete may be stopping or deleting at once.
_MAX_SESSIONS_IN_FLIGHT = 8


def test_bulk_delete_works_on_a_few_sessions_at_a_time(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Deleting many runner-bound sessions stops then deletes each, at most a few at once."""
    base_url, session_id = seeded_session
    seeded = httpx.get(
        f"{base_url}/v1/sessions/{session_id}", params={"include_usage": "false"}, timeout=10.0
    ).json()
    prefix = f"e2e-bulk-delete-many-{uuid.uuid4().hex[:6]}"
    member_ids: list[str] = []
    for index in range(_BULK_DELETE_COUNT):
        created = httpx.post(
            f"{base_url}/v1/sessions", json={"agent_id": seeded["agent_id"]}, timeout=30.0
        )
        created.raise_for_status()
        member_id = created.json()["id"]
        bind_session_runner(httpx.patch, base_url, member_id, seeded["runner_id"], timeout=10.0)
        _set_title(base_url, member_id, f"{prefix}-{index:02d}")
        member_ids.append(member_id)

    steps: list[tuple[str, str]] = []
    open_sessions: set[str] = set()
    peak = 0

    def step_of(request: Request) -> tuple[str, str] | None:
        path = urlsplit(request.url).path
        if "/v1/sessions/" not in path:
            return None
        member = path.split("/v1/sessions/", 1)[1].split("/", 1)[0]
        if member not in member_ids:
            return None
        if request.method == "POST" and path.endswith("/events"):
            return "stop", member
        if request.method == "DELETE":
            return "delete", member
        return None

    def started(request: Request) -> None:
        nonlocal peak
        step = step_of(request)
        if step:
            steps.append(step)
            open_sessions.add(step[1])
            peak = max(peak, len(open_sessions))

    def ended(request: Request) -> None:
        step = step_of(request)
        if step and step[0] == "delete":
            open_sessions.discard(step[1])

    # A delete is done for the page once its response arrives; the page never reads the body.
    page.on("request", started)
    page.on("response", lambda response: ended(response.request))
    page.on("requestfailed", ended)

    page.goto(f"{base_url}/c/{session_id}")
    newest = _row_link(page, f"{prefix}-{_BULK_DELETE_COUNT - 1:02d}")
    oldest = _row_link(page, f"{prefix}-00")
    expect(newest).to_be_visible(timeout=30_000)
    expect(oldest).to_be_visible()
    page.get_by_test_id("toggle-selection-mode").first.click()
    newest.click()
    expect(page.get_by_text("1 selected")).to_be_visible()
    oldest.click(modifiers=["Shift"])
    expect(page.get_by_text(f"{_BULK_DELETE_COUNT} selected")).to_be_visible()
    page.get_by_test_id("bulk-delete").click()
    page.get_by_role("dialog").get_by_role(
        "button", name=f"Delete {_BULK_DELETE_COUNT} session(s)"
    ).click()

    # Sync Playwright delivers events only inside its own calls, so wait with one.
    deadline = time.monotonic() + 60
    while sum(1 for kind, _ in steps if kind == "delete") < _BULK_DELETE_COUNT or open_sessions:
        assert time.monotonic() < deadline, (steps, open_sessions)
        page.wait_for_timeout(200)

    # The real path ran: each member was stopped, then deleted, and is gone.
    for member in member_ids:
        assert steps.index(("delete", member)) > steps.index(("stop", member)), member
        status = httpx.get(f"{base_url}/v1/sessions/{member}", timeout=10.0).status_code
        assert status == 404, (member, status)
    assert peak <= _MAX_SESSIONS_IN_FLIGHT, (
        f"{peak} sessions stopping or deleting at once (limit {_MAX_SESSIONS_IN_FLIGHT})"
    )
