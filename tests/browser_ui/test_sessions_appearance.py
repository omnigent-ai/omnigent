"""Browser contracts for client-owned Sessions appearance preferences."""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Locator, Page, Request, expect

from tests.browser_ui.conftest import BrowserContract

_COMPOSER = "Send a message…"


@pytest.fixture
def appearance_features() -> dict[str, bool]:
    """Feature flags served by ``/v1/info``; a test may change them before reloading."""
    return {}


@pytest.fixture
def appearance_url(
    browser_contract: BrowserContract, appearance_features: dict[str, bool]
) -> Iterator[str]:
    empty_list = {
        "object": "list",
        "data": [],
        "first_id": None,
        "last_id": None,
        "has_more": False,
    }
    browser_contract.json(
        "/v1/info",
        {
            "accounts_enabled": False,
            "single_user": True,
            "login_url": None,
            "needs_setup": False,
            "databricks_features": False,
            "managed_sandboxes_enabled": False,
            "sandbox_provider": None,
            "sandbox_providers": [],
            "sandbox_provider_capabilities": {},
            "enabled_connections": [],
            "sharing_mode": "off",
            "public_sharing_enabled": False,
            "server_version": "browser-contract",
            "smart_routing_enabled": False,
            "smart_routing_sources": {"external": False, "oss": False},
            "features": appearance_features,
            "harness_install_enabled": False,
            "installable_harnesses": [],
            "dictation_available": False,
            "branding": {
                "app_name": None,
                "heading": None,
                "logos": {"main": None, "loading": None, "favicon": None},
                "powered_by": True,
            },
        },
    )
    browser_contract.json("/v1/me", {"user_id": "local", "is_admin": True})
    browser_contract.json("/v1/agents", empty_list)
    browser_contract.json("/v1/hosts", empty_list)
    browser_contract.json("/v1/projects", empty_list)
    browser_contract.json(
        "/v1/projects/order", {"ordered_project_ids": None, "sort_mode": "alphabetical"}
    )
    browser_contract.json(
        "/v1/scheduled-tasks/default-timezone",
        lambda request: request.post_data_json,
        method="PUT",
    )
    browser_contract.json("/v1/extensions", empty_list)
    browser_contract.json("/v1/harnesses", {"data": [], "setup_steps": {}})
    browser_contract.json("/v1/sessions/projects", [])
    browser_contract.json("/v1/sessions", empty_list)
    browser_contract.websocket(
        "**/v1/sessions/updates*", lambda ws: ws.on_message(lambda _message: None)
    )
    yield browser_contract.base_url


def test_custom_order_keeps_the_list_and_commits_on_drop(
    page: Page,
    appearance_url: str,
    appearance_features: dict[str, bool],
    browser_contract: BrowserContract,
) -> None:
    """Custom keeps the Updated list, moves a row only on drop, and adds new sessions above."""
    appearance_features["sidebar_grouping_ui"] = True
    sessions = [
        {
            "id": f"{index + 1:032x}",
            "object": "conversation",
            "title": title,
            "created_at": created_at,
            "updated_at": updated_at,
            "status": "idle",
            "labels": {},
            "permission_level": None,
        }
        for index, (title, created_at, updated_at) in enumerate(
            (("Busy session", 10, 300), ("Quiet session", 20, 100), ("Recent session", 30, 200))
        )
    ]

    def session_list(request: Request) -> dict:
        params = parse_qs(urlparse(request.url).query)
        sort_by = params.get("sort_by", ["updated_at"])[0]
        rows = [] if "pinned" in params else sorted(sessions, key=lambda row: -row[sort_by])
        return {
            "object": "list",
            "data": rows,
            "has_more": False,
            "first_id": rows[0]["id"] if rows else None,
            "last_id": rows[-1]["id"] if rows else None,
        }

    def choose(menu: str, option: str) -> None:
        page.get_by_test_id("session-filter").press("ArrowDown")
        page.get_by_test_id(menu).click()
        page.get_by_role("menuitemradio", name=option, exact=True).click()

    browser_contract.json("/v1/sessions", session_list)
    browser_contract.json(
        re.compile(r"/v1/sessions/[0-9a-f]{32}/items(?:\?.*)?$"), {"data": [], "has_more": False}
    )
    page.goto(appearance_url)
    rows = page.locator("li[data-sidebar-session-id]").get_by_role("link")

    def titles(*names: str) -> list[re.Pattern[str]]:
        # A bumped session also reads "(unread)" to screen readers.
        return [re.compile(rf"^{name}") for name in names]

    updated = titles("Busy session", "Recent session", "Quiet session")
    expect(rows).to_have_text(updated)
    choose("session-ordering-menu", "Custom")
    expect(rows).to_have_text(updated)
    sessions[1]["updated_at"] = 999
    page.reload()
    expect(rows).to_have_text(updated)

    # Updated would now be Quiet, Busy, Recent, so this drop leaves a distinct Custom order.
    source = rows.filter(has_text="Recent session").bounding_box()
    target = rows.filter(has_text="Busy session").bounding_box()
    assert source and target
    page.mouse.move(source["x"] + 30, source["y"] + source["height"] / 2)
    page.mouse.down()
    page.mouse.move(target["x"] + 30, target["y"] + target["height"] / 2, steps=10)
    # Like pins, a line marks the slot: above Busy, since Recent moves up.
    busy_row = page.locator("li[data-sidebar-session-id]", has_text="Busy session")
    line = busy_row.get_by_test_id("session-order-insertion")
    expect(line).to_have_css("top", "0px")
    expect(line).to_have_css("height", "2px")
    expect(rows).to_have_text(updated)
    page.mouse.up()
    custom = titles("Recent session", "Busy session", "Quiet session")
    expect(rows).to_have_text(custom)

    sessions.append(
        {
            **sessions[0],
            "id": f"{4:032x}",
            "title": "New session",
            "created_at": int(time.time()),
            "updated_at": int(time.time()),
        }
    )
    page.reload()
    expect(rows).to_have_text([*titles("New session"), *custom])

    # Each tab keeps its own selection until reload; this tab's next write wins.
    with page.expect_popup() as popup:
        page.evaluate("window.open('about:blank')")
    popup.value.evaluate("""() => {
        const key = 'omnigent:sidebar-view';
        const view = JSON.parse(localStorage.getItem(key));
        localStorage.setItem(key, JSON.stringify({ ...view, ordering: 'updated' }));
    }""")
    popup.value.close()
    choose("session-grouping-menu", "Status")
    choose("session-grouping-menu", "Default")
    page.reload()
    expect(rows).to_have_text([*titles("New session"), *custom])

    appearance_features["sidebar_grouping_ui"] = False
    page.reload()
    expect(rows).to_have_text(
        titles("New session", "Quiet session", "Busy session", "Recent session")
    )


@pytest.mark.parametrize(
    ("in_project", "show_harness", "phone"),
    [
        pytest.param(False, False, False, id="sessions-titles-only"),
        pytest.param(False, True, False, id="sessions-harness-icons"),
        pytest.param(True, False, False, id="project-titles-only"),
        pytest.param(True, True, False, id="project-harness-icons"),
        pytest.param(
            False,
            False,
            True,
            marks=pytest.mark.browser_context_args(
                viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True
            ),
            id="phone",
        ),
    ],
)
def test_family_chevron_keeps_top_level_rows_in_one_column(
    page: Page,
    appearance_url: str,
    appearance_features: dict[str, bool],
    browser_contract: BrowserContract,
    in_project: bool,
    show_harness: bool,
    phone: bool,
) -> None:
    """Top-level rows share one column; the in-row chevron aligns a parent with its members.

    On a phone, a tap in the parent's leading gutter, off the icon, toggles the family
    instead of opening the parent session.
    """
    project = "Example project"
    if show_harness:
        appearance_features["sidebar_grouping_ui"] = True
        page.add_init_script(
            "localStorage.setItem('omnigent:sidebar-view', JSON.stringify("
            "{grouping: 'default', ordering: 'updated', show: ['harness']}))"
        )

    def session(index: int, title: str, family: dict | None = None) -> dict:
        return {
            "id": f"{index:032x}",
            "object": "conversation",
            "title": title,
            "created_at": 100 - index,
            "updated_at": 100 - index,
            "status": "idle",
            "labels": {"omni_project": project} if in_project else {},
            "permission_level": None,
            "family": family,
        }

    family = {"id": "family", "representative_id": f"{2:032x}", "pinned": False}
    rows = [
        session(1, "Plain before"),
        session(2, "Lead", family),
        session(3, "Member", family),
        session(4, "Plain after"),
    ]

    def session_list(request: Request) -> dict:
        params = parse_qs(urlparse(request.url).query)
        listed = [] if "pinned" in params or ("project" in params) != in_project else rows
        return {
            "object": "list",
            "data": listed,
            "has_more": False,
            "first_id": listed[0]["id"] if listed else None,
            "last_id": listed[-1]["id"] if listed else None,
        }

    browser_contract.json("/v1/sessions", session_list)
    browser_contract.json("/v1/sessions/projects", [{"id": None, "name": project}])
    page.goto(appearance_url)
    if phone:
        page.get_by_role("button", name="Open sidebar").tap()
        page.wait_for_function(
            "document.querySelector('aside[aria-label=\"Conversations\"]')"
            ".getBoundingClientRect().x > -1"
        )
    if in_project:
        page.get_by_role("button", name=re.compile(rf"^{project}")).click()
    plain_before, lead, member, plain_after = (
        page.locator(f"li[data-sidebar-session-id='{row['id']}']") for row in rows
    )
    expect(member.get_by_role("link")).to_be_visible()

    def left(locator: Locator) -> float:
        box = locator.bounding_box()
        assert box
        return box["x"]

    def content_left(row: Locator, title: str) -> float:
        if show_harness:
            return left(row.get_by_test_id("session-row-harness"))
        return left(row.get_by_text(title, exact=True))

    row_column = left(plain_before.get_by_role("link"))
    column = content_left(plain_before, "Plain before")
    family_column = content_left(member, "Member")
    assert left(lead.get_by_role("link")) == row_column
    assert content_left(lead, "Lead") == family_column
    assert content_left(plain_after, "Plain after") == column
    assert left(member.get_by_role("link")) >= row_column + 16
    assert family_column >= column + 16

    chevron = lead.get_by_role("button", name="Collapse session family")
    chevron_box = chevron.bounding_box()
    assert chevron_box
    assert chevron_box["x"] >= row_column
    assert chevron_box["x"] + chevron_box["width"] <= family_column
    lead_box = lead.get_by_role("link").bounding_box()
    assert lead_box

    def toggle(button: Locator) -> None:
        if not phone:
            button.click()
            return
        # The row's leading edge: off the 14px icon, where a loose fingertip lands.
        page.touchscreen.tap(row_column + 3, lead_box["y"] + lead_box["height"] / 2)

    toggle(chevron)
    expect(member).to_have_count(0)
    expand = lead.get_by_role("button", name="Expand session family")
    expect(expand).to_be_visible()
    assert content_left(lead, "Lead") == family_column
    assert content_left(plain_after, "Plain after") == column

    toggle(expand)
    expect(member.get_by_role("link")).to_be_visible()
    # Neither tap opened the parent session.
    expect(page).not_to_have_url(re.compile(r"/c/"))
    assert content_left(lead, "Lead") == family_column
    assert content_left(member, "Member") == family_column


@pytest.fixture
def sessions_url(appearance_url: str, browser_contract: BrowserContract) -> tuple[str, str, str]:
    session_ids = ("appearance-session-a", "appearance-session-b")
    empty_list = {
        "object": "list",
        "data": [],
        "first_id": None,
        "last_id": None,
        "has_more": False,
    }
    sessions = [
        {
            "id": session_id,
            "object": "conversation",
            "title": f"Appearance session {index + 1}",
            "agent_id": "appearance-agent",
            "agent_name": "appearance-agent",
            "status": "idle",
            "created_at": index,
            "updated_at": index,
            "labels": {},
            "permission_level": None,
        }
        for index, session_id in enumerate(session_ids)
    ]
    browser_contract.json(
        "/v1/sessions",
        {**empty_list, "data": sessions, "first_id": session_ids[0], "last_id": session_ids[-1]},
    )
    # The sliding header can hover-open agent info while the workspace panel toggles.
    browser_contract.json("/v1/policy-registry", empty_list)
    for session in sessions:
        session_id = session["id"]
        browser_contract.json(f"/v1/sessions/{session_id}", session)
        browser_contract.json(f"/v1/sessions/{session_id}/items", empty_list)
        browser_contract.json(f"/v1/sessions/{session_id}/policies", empty_list)
        browser_contract.json(f"/v1/sessions/{session_id}/owner", {"owner": None})
        browser_contract.json(
            f"/v1/sessions/{session_id}/agent",
            {
                "id": "appearance-agent",
                "object": "agent",
                "name": "appearance-agent",
                "description": "Browser-contract fixture",
                "harness": "openai-agents",
                "mcp_servers": [],
                "policies": [],
                "terminals": [],
            },
        )
        browser_contract.json(f"/v1/sessions/{session_id}/child_sessions", empty_list)
        browser_contract.json(f"/v1/sessions/{session_id}/side_chats", empty_list)
        browser_contract.json(f"/v1/sessions/{session_id}/resources/terminals", empty_list)
        browser_contract.response(f"/v1/sessions/{session_id}/read-state", method="PUT")
        for resource in ("environments/default", "github"):
            browser_contract.json(
                f"/v1/sessions/{session_id}/resources/{resource}",
                {"error": {"message": "No browser-contract environment"}},
                status=404,
            )
        browser_contract.sse(f"/v1/sessions/{session_id}/stream")
    browser_contract.json(
        re.compile(r"/health(?:\?.*)?$"),
        {
            "sessions": {
                session_id: {"runner_online": True, "host_online": None}
                for session_id in session_ids
            }
        },
    )
    return appearance_url, *session_ids


def _open_appearance(page: Page, base_url: str) -> None:
    page.goto(f"{base_url}/settings/appearance")
    expect(page.get_by_role("heading", name="Appearance")).to_be_visible(timeout=20_000)


def test_reset_button_has_rendered_top_margin(page: Page, appearance_url: str) -> None:
    _open_appearance(page, appearance_url)
    gap = page.get_by_test_id("reset-appearance-button").evaluate(
        """button => {
            const group = button.closest('[data-testid="settings-group-data"]');
            const controls = group?.previousElementSibling;
            if (!group || !controls) throw new Error('appearance groups not found');
            return group.getBoundingClientRect().top - controls.getBoundingClientRect().bottom;
        }"""
    )
    assert gap >= 24, f"Reset button margin is only {gap:.0f}px; expected at least 24px"


def _wait_session_ready(page: Page) -> None:
    """Wait until the session chrome has settled enough to assert rail state.

    The Expand/Collapse toggle only mounts once the rail has content (Agents is
    always available), so its presence is the portable "shell is ready" signal
    whether the rail itself is open or collapsed.
    """
    expect(
        page.locator(
            'button[aria-label="Expand right panel"], button[aria-label="Collapse right panel"]'
        ).first
    ).to_be_visible(timeout=60_000)
    expect(page.get_by_placeholder(_COMPOSER)).to_be_visible(timeout=30_000)


def _stored_size(page: Page) -> str | None:
    return page.evaluate("() => localStorage.getItem('omnigent:ui-font-size')")


def _desktop_ui_font_size(page: Page) -> str:
    return page.evaluate(
        "() => getComputedStyle(document.documentElement)"
        ".getPropertyValue('--desktop-ui-font-size').trim()"
    )


def _stored_family(page: Page) -> str | None:
    return page.evaluate("() => localStorage.getItem('omnigent:ui-font-family')")


def _ui_font_family(page: Page) -> str:
    return page.evaluate(
        "() => getComputedStyle(document.documentElement)"
        ".getPropertyValue('--ui-font-family').trim()"
    )


def _stored_default(page: Page) -> str | None:
    return page.evaluate("() => localStorage.getItem('omnigent:default-workspace-panel')")


def _pick_workspace_panel_default(page: Page, value: str) -> None:
    card = page.get_by_test_id(f"workspace-panel-default-{value}")
    card.click()
    expect(card).to_have_attribute("aria-checked", "true")


def test_sidebar_font_size_card_is_removed(page: Page, appearance_url: str) -> None:
    """The dedicated Sidebar font size card is no longer rendered."""
    base_url = appearance_url
    _open_appearance(page, base_url)

    expect(page.get_by_role("group", name="Sidebar settings", exact=True)).to_have_count(0)
    expect(page.get_by_test_id("sidebar-font-size-input")).to_have_count(0)


def test_appearance_reset_restores_defaults(page: Page, appearance_url: str) -> None:
    """Clicking Reset → confirm resets UI font size and terminal theme back to defaults."""
    base_url = appearance_url
    _open_appearance(page, base_url)

    font_size_input = page.get_by_test_id("ui-font-size-input")
    font_size_inc = page.get_by_test_id("ui-font-size-inc")
    terminal_dark = page.get_by_test_id("terminal-theme-dark")

    # Fresh context: the defaults are applied and nothing is persisted yet.
    expect(font_size_input).to_have_value("14")
    expect(page.get_by_test_id("terminal-theme-auto")).to_have_attribute("aria-checked", "true")
    stored_font_size = page.evaluate("() => window.localStorage.getItem('omnigent:ui-font-size')")
    assert stored_font_size is None, "expected no persisted font size on a fresh load"

    # Change two unrelated appearance preferences away from their defaults.
    for _ in range(4):
        font_size_inc.click()
    expect(font_size_input).to_have_value("18")
    terminal_dark.click()
    expect(page.get_by_test_id("terminal-theme-dark")).to_have_attribute("aria-checked", "true")

    # Confirm both changes were persisted.
    assert page.evaluate("() => window.localStorage.getItem('omnigent:ui-font-size')") == "18"
    assert page.evaluate("() => window.localStorage.getItem('omnigent:terminal-theme')") == "dark"

    # Reset, confirming through the dialog.
    page.get_by_test_id("reset-appearance-button").click()
    expect(page.get_by_role("dialog", name="Reset appearance?")).to_be_visible(timeout=30_000)
    page.get_by_test_id("reset-appearance-confirm").click()

    # Both choices are back to the product defaults.
    expect(font_size_input).to_have_value("14")
    expect(page.get_by_test_id("terminal-theme-auto")).to_have_attribute("aria-checked", "true")
    assert page.evaluate("() => window.localStorage.getItem('omnigent:ui-font-size')") is None
    assert page.evaluate("() => window.localStorage.getItem('omnigent:terminal-theme')") is None


def test_ui_font_family_applies_and_persists(page: Page, appearance_url: str) -> None:
    """Typing a family updates the applied property + value live and survives reload.

    A fresh context has no stored preference → empty field, no ``--ui-font-family``
    override (the UI uses the system stack). Typing a name applies the property and
    persists the choice; a page reload restores it (no reset, no flash to default).
    """
    base_url = appearance_url
    _open_appearance(page, base_url)

    value = page.get_by_test_id("ui-font-family-input")

    # Fresh context → empty field, nothing stored, no override applied.
    expect(value).to_have_value("")
    assert _stored_family(page) is None, "expected no persisted family on a fresh load"
    assert _ui_font_family(page) == "", "fresh load should apply no family override"

    # → "Georgia": the field, the applied property, and storage all move together.
    # The applied value leads with the chosen family and appends the system stack
    # (so an uninstalled/partial name degrades to the default sans, not serif), so
    # the resolved custom property starts with — rather than equals — "Georgia".
    value.fill("Georgia")
    expect(value).to_have_value("Georgia")
    assert _stored_family(page) == '"Georgia"', "the typed family was not persisted"
    assert _ui_font_family(page).startswith("Georgia"), "root family did not track the typed name"

    # The choice survives a full reload (persisted + re-applied before paint).
    page.reload()
    expect(page.get_by_role("group", name="Font family", exact=True)).to_be_visible(timeout=30_000)
    expect(page.get_by_test_id("ui-font-family-input")).to_have_value("Georgia")
    assert _ui_font_family(page).startswith("Georgia"), "family was not restored after reload"


def test_ui_font_family_reset_restores_system_default(page: Page, appearance_url: str) -> None:
    """The Reset button clears the override and returns to the system default."""
    base_url = appearance_url

    # Seed a family before the app boots so the override is applied on load.
    page.goto(base_url)
    page.evaluate(
        f"() => window.localStorage.setItem('{'omnigent:ui-font-family'}', '\"Georgia\"')"
    )
    _open_appearance(page, base_url)

    value = page.get_by_test_id("ui-font-family-input")
    reset = page.get_by_test_id("ui-font-family-reset")

    # The seeded family renders and is applied to the root (leading the appended
    # system-stack fallback, so the resolved value starts with "Georgia").
    expect(value).to_have_value("Georgia")
    assert _ui_font_family(page).startswith("Georgia")

    # → Reset: the field clears, the override is removed, and the key is cleared.
    reset.click()
    expect(value).to_have_value("")
    assert _ui_font_family(page) == "", "the family override was not removed on reset"
    assert _stored_family(page) is None, "reset did not clear the persisted family"


def test_ui_font_family_applies_to_sidebar_section_headers(
    page: Page,
    sessions_url: tuple[str, str, str],
    browser_contract: BrowserContract,
) -> None:
    """Sidebar section headers render in the custom UI font, like the session rows."""
    base_url, pinned_id, session_id = sessions_url
    sessions = [
        {
            "id": sid,
            "object": "conversation",
            "title": title,
            "agent_id": "appearance-agent",
            "agent_name": "appearance-agent",
            "status": "idle",
            "created_at": index,
            "updated_at": index,
            "labels": labels,
            "permission_level": None,
        }
        for index, (sid, title, labels) in enumerate(
            [
                (pinned_id, "Pinned session", {"omnigent.pinned": "1"}),
                (session_id, "Unpinned session", {}),
            ]
        )
    ]
    browser_contract.json(
        "/v1/sessions",
        {
            "object": "list",
            "data": sessions,
            "first_id": pinned_id,
            "last_id": session_id,
            "has_more": False,
        },
    )

    page.goto(base_url)
    page.evaluate("() => window.localStorage.setItem('omnigent:ui-font-family', '\"Georgia\"')")
    page.goto(f"{base_url}/c/{session_id}")
    _wait_session_ready(page)

    sidebar = page.locator(".conversations-sidebar")
    row = sidebar.get_by_role("link", name="Unpinned session")
    expect(row).to_be_visible()
    row_family = row.evaluate("el => getComputedStyle(el).fontFamily")
    assert row_family.startswith("Georgia"), f"session row ignored the UI font: {row_family}"

    for title in ("Pinned", "Projects", "Sessions"):
        header = sidebar.locator("h2 button").filter(has_text=re.compile(rf"^{title}$"))
        expect(header).to_be_visible()
        label_family = header.locator("span", has_text=title).evaluate(
            "el => getComputedStyle(el).fontFamily"
        )
        assert label_family == row_family, (
            f"{title} header font {label_family!r} differs from session rows {row_family!r}"
        )


def test_ui_font_size_scales_and_persists(page: Page, appearance_url: str) -> None:
    """Stepping the size updates the token + value live and survives a reload.

    A fresh context has no stored preference and uses the 14px default. Increasing the
    size updates ``--desktop-ui-font-size`` and persists the px value; a page
    reload restores it (no reset, no flash back to the default).
    """
    base_url = appearance_url
    _open_appearance(page, base_url)

    value = page.get_by_test_id("ui-font-size-input")
    increase = page.get_by_test_id("ui-font-size-inc")

    # Fresh context uses the 14px token, with nothing stored.
    expect(value).to_have_value("14")
    assert _stored_size(page) is None, "expected no persisted size on a fresh load"
    assert _desktop_ui_font_size(page) == "14px", "fresh load should apply the default size"

    # Four steps reach 18px. The value, applied token, and storage all move.
    for _ in range(4):
        increase.click()
    expect(value).to_have_value("18")
    assert _stored_size(page) == "18"
    assert _desktop_ui_font_size(page) == "18px", "font token did not track the stepped size"

    # The choice survives a full reload (persisted + re-applied before paint).
    page.reload()
    expect(page.get_by_role("group", name="Interface font size", exact=True)).to_be_visible(
        timeout=30_000
    )
    expect(page.get_by_test_id("ui-font-size-input")).to_have_value("18")
    assert _desktop_ui_font_size(page) == "18px", "font size was not restored after reload"


def test_ui_font_size_steppers_clamp_at_bounds(page: Page, appearance_url: str) -> None:
    """The ``−``/``+`` buttons disable at the 11px min and 18px max."""
    base_url = appearance_url

    # Seed the max before the app boots so the "+" button renders disabled.
    page.goto(base_url)
    page.evaluate(f"() => window.localStorage.setItem('{'omnigent:ui-font-size'}', '18')")
    _open_appearance(page, base_url)

    value = page.get_by_test_id("ui-font-size-input")
    decrease = page.get_by_test_id("ui-font-size-dec")
    increase = page.get_by_test_id("ui-font-size-inc")

    # At the 18px max, only "+" is disabled.
    expect(value).to_have_value("18")
    expect(increase).to_be_disabled()
    expect(decrease).to_be_enabled()

    # Hold "−" down to the 11px min; there it flips to "−" disabled, "+" enabled.
    for _ in range(8):
        if decrease.is_disabled():
            break
        decrease.click()
    expect(value).to_have_value("11")
    expect(decrease).to_be_disabled()
    expect(increase).to_be_enabled()


def test_ui_font_size_input_allows_free_editing(page: Page, appearance_url: str) -> None:
    """Typing in the box doesn't clamp mid-edit; blur settles the final value.

    Regression guard: the box binds to a free-form draft, so backspacing "13"
    down to "1" (below the 11px min) must SHOW "1" without snapping to 11 or
    persisting the transient value. Retyping a valid size applies it live, and
    blurring a still-out-of-range draft clamps to the minimum.
    """
    base_url = appearance_url

    # Seed a two-digit size so deleting a digit lands on a below-min "1".
    page.goto(base_url)
    page.evaluate(f"() => window.localStorage.setItem('{'omnigent:ui-font-size'}', '13')")
    _open_appearance(page, base_url)

    value = page.get_by_test_id("ui-font-size-input")
    expect(value).to_have_value("13")

    # Backspace to "1": the box holds the partial value; nothing clamps or
    # re-persists while the draft is out of range.
    value.fill("13")
    value.press("Backspace")
    expect(value).to_have_value("1")
    assert _stored_size(page) == "13", "a mid-edit below-min draft must not persist"

    # Finish typing a valid size — it applies live and persists.
    value.press("8")
    expect(value).to_have_value("18")
    assert _stored_size(page) == "18"
    assert _desktop_ui_font_size(page) == "18px"

    # A still-out-of-range draft clamps to the minimum on blur.
    value.fill("1")
    value.blur()
    expect(value).to_have_value("11")
    assert _stored_size(page) == "11"


def test_code_font_size_steppers_clamp_at_bounds(page: Page, appearance_url: str) -> None:
    """The ``−`` / ``+`` buttons disable at the 10px min and 24px max."""
    base_url = appearance_url

    # Seed the max before the app boots so the "+" button renders disabled.
    page.goto(base_url)
    page.evaluate(f"() => window.localStorage.setItem('{'omnigent:code-font-size'}', '24')")
    _open_appearance(page, base_url)

    value = page.get_by_test_id("code-font-size-input")
    decrease = page.get_by_test_id("code-font-size-dec")
    increase = page.get_by_test_id("code-font-size-inc")

    # At the 24px max, only "+" is disabled.
    expect(value).to_have_value("24")
    expect(increase).to_be_disabled()
    expect(decrease).to_be_enabled()

    # Hold "−" down to the 10px min; there it flips to "−" disabled, "+" enabled.
    for _ in range(16):
        if decrease.is_disabled():
            break
        decrease.click()
    expect(value).to_have_value("10")
    expect(decrease).to_be_disabled()
    expect(increase).to_be_enabled()


def test_workspace_panel_default_control_defaults_and_persists(
    page: Page, appearance_url: str
) -> None:
    """Collapsed is the default; picking Open persists and survives a reload."""
    base_url = appearance_url
    _open_appearance(page, base_url)

    # Fresh context → Collapsed is selected and nothing is stored.
    expect(page.get_by_test_id("workspace-panel-default-collapsed")).to_have_attribute(
        "aria-checked", "true"
    )
    assert _stored_default(page) is None, "a fresh load should store no Workspace panel default"

    _pick_workspace_panel_default(page, "open")
    assert _stored_default(page) == "open"

    page.reload()
    expect(page.get_by_role("radiogroup", name="Workspace panel")).to_be_visible(timeout=30_000)
    expect(page.get_by_test_id("workspace-panel-default-open")).to_have_attribute(
        "aria-checked", "true"
    )
    assert _stored_default(page) == "open", "the Workspace panel default did not survive a reload"

    _pick_workspace_panel_default(page, "collapsed")
    assert _stored_default(page) is None, "the product default should clear the storage key"


def test_new_chat_follows_workspace_panel_default(
    page: Page, sessions_url: tuple[str, str, str]
) -> None:
    """Collapsed seeds a never-visited chat; Open seeds a different never-visited chat.

    Uses two fresh sessions so neither has a saved per-chat ``open`` state when
    first opened. Session A is visited only after Collapsed is selected; session
    B only after Open is restored — proving the Appearance default applies to
    brand-new chats without rewriting chats the user has not opened yet.
    """
    base_url, session_a, session_b = sessions_url

    # Session A has never been opened in this browser → the product default applies.
    page.goto(f"{base_url}/c/{session_a}")
    _wait_session_ready(page)
    expect(page.get_by_role("complementary", name="Workspace")).to_have_count(0)
    expect(page.get_by_role("button", name="Expand right panel")).to_be_visible()

    # Select Open and open a different never-visited session → rail starts open.
    _open_appearance(page, base_url)
    _pick_workspace_panel_default(page, "open")
    assert _stored_default(page) == "open"

    page.goto(f"{base_url}/c/{session_b}")
    _wait_session_ready(page)
    expect(page.get_by_role("complementary", name="Workspace")).to_be_visible()
    expect(page.get_by_role("button", name="Collapse right panel")).to_be_visible()


def test_collapsing_the_rail_sticks_across_reload_and_new_sessions(
    page: Page, sessions_url: tuple[str, str, str]
) -> None:
    """A collapsed rail stays collapsed on reload and in the next chat opened.

    Collapsing in session A must not be undone by a reload, and must carry into
    session B — a chat with no saved open-state of its own — instead of
    springing back open. Reopening in B flips the remembered state, so the
    next fresh chat starts open.
    """
    base_url, session_a, session_b = sessions_url

    page.goto(f"{base_url}/c/{session_a}")
    _wait_session_ready(page)
    expect(page.get_by_role("complementary", name="Workspace")).to_have_count(0)
    page.get_by_role("button", name="Expand right panel").click()
    expect(page.get_by_role("complementary", name="Workspace")).to_be_visible()
    assert _stored_default(page) == "open", "expanding did not record the rail state"

    page.get_by_role("button", name="Collapse right panel").click()
    expect(page.get_by_role("complementary", name="Workspace")).to_have_count(0)
    assert _stored_default(page) is None, "collapsing should restore the product default"

    # A reload of the same chat keeps it collapsed.
    page.reload()
    _wait_session_ready(page)
    expect(page.get_by_role("complementary", name="Workspace")).to_have_count(0)

    # Session B has never been opened in this browser: it follows the
    # remembered collapse rather than the open default.
    page.goto(f"{base_url}/c/{session_b}")
    _wait_session_ready(page)
    expect(page.get_by_role("complementary", name="Workspace")).to_have_count(0)

    # Reopening it there flips the remembered state back.
    page.get_by_role("button", name="Expand right panel").click()
    expect(page.get_by_role("complementary", name="Workspace")).to_be_visible()
    assert _stored_default(page) == "open", "reopening the rail did not record the open state"
