"""E2E: the panes view behind ``workspace_sidebar_v2``.

With the flag on, a desktop owner's Terminal view is the panes view: the agent's terminal is
one pane, ⌘D splits it with a shell, the pane keys move between panes, ⌘K lists the pane
commands, and a pane's title strip has a menu that closes it. With a split shown, Chat keeps
the panes on screen and the web chat is the agent's pane. A shell tab in the workspace sidebar
splits the same way, and its split shows as one strip entry that closes whole. With the flag
off, the same session keeps the classic Terminal view. A divider drag saves its size on
release, also when the macOS app drops the divider's pointer capture just before it. With
floating panes, each pane is a card whose title shows as its grip on hover and lifts it as it's
dragged.

The session is terminal-first (``omnigent.ui = terminal``), so the runner starts the agent's
own terminal, and its agent declares a ``zsh`` shell, running ``bash``, for splits. The flag is
turned on by answering ``/v1/info`` with it added, as ``sessions/test_workspace_sidebar_v2.py``
does, and the page reports a Mac, where the pane keys are bound. Input matrices and edge cases
are in the component tests (``useTerminalPaneHotkeys``, ``terminalPaneActions``,
``SplitPanesMainView``).
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Locator, Page, Route, expect

from tests._helpers.polling import poll_until
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests.e2e_ui._shell_states import wait_until_shells_read
from tests.e2e_ui.chat.test_tasks_preview import _PLAN, _publish_until
from tests.e2e_ui.conftest import _ensure_runner_online, _server_state, open_right_rail

_AGENT_NAME = "panes_demo"
_SHELL_OS_ENV = """
    os_env:
      type: caller_process
      cwd: .
      sandbox:
        type: none"""
_AGENT_YAML = f"""\
name: {_AGENT_NAME}
prompt: |
  You are a terminal panes test assistant. Reply with one short sentence.

executor:
  model: gpt-4o-mini
  harness: openai-agents

os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: none

terminals:
  zsh:
    command: bash
    args: ["--noprofile", "--norc"]{_SHELL_OS_ENV}
"""
# The agent's own terminal, which the runner starts for a terminal-first session.
_AGENT_PANE = '[data-terminal-pane^="terminal:terminal_tui"]'
_DESKTOP = {"width": 1440, "height": 900}
# The pane keys are the Mac's; elsewhere Ctrl+D and Ctrl+arrows are the shell's.
_REPORT_MAC = """
Object.defineProperty(navigator, "platform", { value: "MacIntel" });
Object.defineProperty(navigator, "userAgentData", { value: { platform: "macOS" } });
"""


@contextmanager
def _terminal_first_session(live_server: str) -> Iterator[str]:
    """A terminal-first session bound to the runner, deleted on exit."""
    bundle = bundle_files({f"{_AGENT_NAME}.yaml": _AGENT_YAML.encode()})
    created = post_session_bundle(httpx.post, f"{live_server}/v1/sessions", bundle, timeout=10.0)
    created.raise_for_status()
    session_id = created.json()["session_id"]
    try:
        bind_session_runner(
            httpx.patch, live_server, session_id, str(_server_state["runner_id"]), timeout=10.0
        )
        httpx.patch(
            f"{live_server}/v1/sessions/{session_id}",
            json={"labels": {"omnigent.ui": "terminal"}},
            timeout=10.0,
        ).raise_for_status()
        yield session_id
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)


@pytest.fixture
def panes_session(
    live_server: str, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[str, str]]:
    """A terminal-first session bound to the runner; the runner starts its agent terminal."""
    respawned_runner = _ensure_runner_online(live_server, tmp_path_factory)
    try:
        with _terminal_first_session(live_server) as session_id:
            yield live_server, session_id
    finally:
        if respawned_runner is not None:
            respawned_runner.terminate()
            respawned_runner.wait(timeout=10)


def _set_flag(
    page: Page, enabled: bool, *, floating: bool = False, header_splits: bool = False
) -> None:
    """Answer ``/v1/info`` with the server's own payload and the flag set to ``enabled``; with
    ``floating``, the ``floating_panes`` policy on too, and with ``header_splits`` the classic
    Terminal view's ``splittable_terminal_view_ui``."""

    def answer(route: Route) -> None:
        response = route.fetch()
        info = response.json()
        features = {**(info.get("features") or {}), "workspace_sidebar_v2": enabled}
        if floating:
            features["floating_panes"] = True
        if header_splits:
            features["splittable_terminal_view_ui"] = True
        info["features"] = features
        route.fulfill(response=response, json=info)

    page.route("**/v1/info", answer)


def _open(
    page: Page,
    base_url: str,
    session_id: str,
    *,
    flag: bool = True,
    floating: bool = False,
    header_splits: bool = False,
) -> None:
    page.add_init_script(_REPORT_MAC)
    _set_flag(page, flag, floating=floating, header_splits=header_splits)
    page.set_viewport_size(_DESKTOP)
    page.goto(f"{base_url}/c/{session_id}")


def _select_view(page: Page, view: str) -> None:
    """Pick Chat or Terminal from the header's switch, once the agent's terminal makes it live."""
    segment = page.get_by_test_id(f"view-mode-{view}")
    expect(segment).to_be_enabled(timeout=60_000)
    segment.click()
    expect(segment).to_have_attribute("aria-pressed", "true")
    # Move the pointer off the header so a header shift cannot hover-open AgentInfo over the panes.
    page.mouse.move(0, 0)
    expect(page.get_by_test_id("agent-info-panel")).to_have_count(0)


def _connected(terminal: Locator) -> Locator:
    expect(terminal).to_be_visible(timeout=60_000)
    expect(terminal).to_have_attribute("data-state", "connected", timeout=60_000)
    return terminal.locator("textarea.xterm-helper-textarea")


def _main_panes(page: Page) -> Locator:
    panes = page.get_by_test_id("split-panes-main-view")
    expect(panes).to_be_visible(timeout=60_000)
    return panes


def _split_from(page: Page, panes: Locator, keyboard: Locator) -> Locator:
    """Split with ⌘D from ``keyboard``, and return the new pane's terminal input once it has it."""
    before = panes.get_by_test_id("terminal-view").count()
    keyboard.focus()
    # ⌘D splits once the pane has the keyboard and its agent's shells have loaded; its row's
    # Split right shows then.
    expect(keyboard).to_be_focused()
    expect(panes.get_by_test_id("pane-strip-split-right").first).to_be_attached(timeout=60_000)
    page.keyboard.press("Meta+d")
    terminals = panes.get_by_test_id("terminal-view")
    expect(terminals).to_have_count(before + 1, timeout=60_000)
    return _connected(terminals.last)


def test_split_move_between_list_and_close_panes_in_the_terminal_view(
    page: Page, panes_session: tuple[str, str]
) -> None:
    """⌘D splits, ⌘⌥← and ⌘⌥→ move between panes, ⌘K lists Panes, and a strip's menu closes one.
    With the classic view's header splits on too, only the panes offer splits, not the header."""
    base_url, session_id = panes_session
    _open(page, base_url, session_id, header_splits=True)
    _select_view(page, "terminal")
    panes = _main_panes(page)
    agent = _connected(panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
    expect(page.get_by_test_id("pane-strip-split-right")).to_have_count(1, timeout=60_000)
    expect(_header_splits(page)).to_have_count(0)

    shell = _split_from(page, panes, agent)
    expect(shell).to_be_focused(timeout=30_000)
    page.keyboard.press("Meta+Alt+ArrowLeft")
    expect(agent).to_be_focused()

    page.keyboard.press("Meta+k")
    palette = page.get_by_test_id("command-palette-input")
    expect(palette).to_be_focused(timeout=10_000)
    # Stands in for "Move pane…", which a real split doesn't list yet; check for it once it does.
    palette.fill("Swap with pane right")
    # Escape waits for the search to settle on the row, as a person reading it would.
    swap = page.get_by_role("option", name=re.compile("Swap with pane right"))
    expect(swap).to_have_attribute("aria-selected", "true")
    page.keyboard.press("Escape")
    expect(palette).to_have_count(0)
    agent.focus()

    page.keyboard.press("Meta+Alt+ArrowRight")
    expect(shell).to_be_focused()
    shell_strip = panes.get_by_role("toolbar", name=re.compile(r"^zsh · .* pane$"))
    shell_strip.click(button="right")
    # Once the runner reads the shell idle at its prompt, Close pane ends it without asking.
    wait_until_shells_read(base_url, session_id, ["idle"])
    page.get_by_role("menuitem", name="Close pane").click()
    expect(panes.get_by_test_id("terminal-view")).to_have_count(1, timeout=30_000)
    expect(panes.locator(_AGENT_PANE)).to_be_visible()


# A desktop shell that hands the page its menu commands, so the journey can press Close as the
# Mac app's ⌘W and File > Close do.
_DESKTOP_COMMANDS = """
window.omnigentDesktop = {
  kind: "electron",
  setBadgeCount: function () {},
  notify: function () { return Promise.resolve(false); },
  onNotificationActivated: function () { return function () {}; },
  getServerPicker: function () { return Promise.resolve(null); },
  switchServer: function () { return Promise.resolve(); },
  openServerSetup: function () {},
  onDesktopCommand: function (callback) {
    window.__sendDesktopCommand = callback;
    return function () {};
  },
  setDesktopCommandState: function () {},
};
"""

_CLOSE = (
    "() => window.__sendDesktopCommand({command: 'close', browserViewId: null,"
    " closingQuits: false, quitDetail: null})"
)


def test_close_shuts_the_focused_split_pane_before_leaving_the_session(
    page: Page, panes_session: tuple[str, str]
) -> None:
    """Close (⌘W) in a split's shell closes that pane and keeps the session; once the agent's
    pane is alone, Close leaves the session."""
    base_url, session_id = panes_session
    page.add_init_script(_DESKTOP_COMMANDS)
    _open(page, base_url, session_id, floating=True)
    _select_view(page, "terminal")
    panes = _main_panes(page)
    agent = _connected(panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
    shell = _split_from(page, panes, agent)
    expect(shell).to_be_focused(timeout=30_000)

    # Once the runner reads the shell idle at its prompt, closing its pane ends it without asking.
    wait_until_shells_read(base_url, session_id, ["idle"])
    page.evaluate(_CLOSE)
    expect(panes.get_by_test_id("terminal-view")).to_have_count(1, timeout=30_000)
    expect(page).to_have_url(re.compile(f"/c/{session_id}"))

    agent.focus()
    page.evaluate(_CLOSE)
    expect(page).not_to_have_url(re.compile(f"/c/{session_id}"), timeout=30_000)


def test_chat_keeps_a_split_on_screen_and_splits_from_its_composer(
    page: Page, panes_session: tuple[str, str]
) -> None:
    """In Chat, a split stays on screen with the chat as the agent's pane, and ⌘D splits."""
    base_url, session_id = panes_session
    _open(page, base_url, session_id)
    _select_view(page, "terminal")
    panes = _main_panes(page)
    agent = _connected(panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
    _split_from(page, panes, agent)

    _select_view(page, "chat")
    composer = page.get_by_placeholder("Send a message…")
    expect(composer).to_be_visible(timeout=30_000)
    # The chat renders in the agent's pane, beside the split's shell.
    in_pane = panes.locator("[data-chat-pane-body]").get_by_placeholder("Send a message…")
    expect(in_pane).to_be_visible(timeout=30_000)
    expect(panes.get_by_role("toolbar", name=re.compile(r"^zsh · .* pane$"))).to_have_count(1)

    composer.focus()
    page.keyboard.press("Meta+d")
    expect(panes.get_by_role("toolbar", name=re.compile(r"^zsh · .* pane$"))).to_have_count(
        2, timeout=60_000
    )


@pytest.mark.parametrize("keyboard", ["composer", "transcript"])
@pytest.mark.parametrize("chord", ["Meta+d", "Meta+Shift+d"])
def test_a_lone_chat_splits_with_cmd_d(
    page: Page, panes_session: tuple[str, str], chord: str, keyboard: str
) -> None:
    """In Chat, before any split, ⌘D and ⇧⌘D open a shell beside the chat: from the composer, and
    after a click on the chat's transcript leaves no element with the keyboard."""
    base_url, session_id = panes_session
    _open(page, base_url, session_id, floating=True)
    _select_view(page, "chat")
    composer = page.get_by_placeholder("Send a message…")
    expect(composer).to_be_visible(timeout=30_000)
    # The agent's terminal, hidden under the chat, is the pane a first split divides.
    agent = page.get_by_test_id("split-panes-main-view").locator(_AGENT_PANE)
    expect(agent.get_by_test_id("terminal-view")).to_have_attribute(
        "data-state", "connected", timeout=60_000
    )
    if keyboard == "composer":
        composer.focus()
    else:
        transcript = page.locator("[data-main-view] main[data-session-id]")
        transcript.click(position={"x": 200, "y": 200})
        expect(page.locator("body")).to_be_focused()
    page.keyboard.press(chord)
    panes = _main_panes(page)
    expect(panes.locator("[data-chat-pane-body]")).to_be_visible(timeout=60_000)
    expect(panes.get_by_role("toolbar", name=re.compile(r"^zsh · .* pane$"))).to_have_count(
        1, timeout=60_000
    )


_CHAT_SURFACE_JS = """(selector) => {
  const style = getComputedStyle(document.querySelector(selector));
  return {
    color: style.backgroundColor,
    image: style.backgroundImage,
    background: style.getPropertyValue("--background").trim(),
    foreground: style.getPropertyValue("--foreground").trim(),
  };
}"""


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_a_chat_in_a_split_paints_the_lone_chat_cards_colors(
    page: Page, panes_session: tuple[str, str], scheme: str
) -> None:
    """Floating, a split's chat pane shows the lone chat card's surface and theme, not the
    terminal's."""
    page.emulate_media(color_scheme=scheme)
    base_url, session_id = panes_session
    _open(page, base_url, session_id, floating=True)
    _select_view(page, "chat")
    expect(page.get_by_placeholder("Send a message…")).to_be_visible(timeout=30_000)
    lone = page.evaluate(_CHAT_SURFACE_JS, "[data-main-view] > main[data-session-id]")

    _select_view(page, "terminal")
    panes = _main_panes(page)
    agent = _connected(panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
    _split_from(page, panes, agent)
    _select_view(page, "chat")
    expect(panes.locator("[data-chat-pane-body]")).to_be_visible(timeout=30_000)
    assert page.evaluate(_CHAT_SURFACE_JS, "[data-chat-pane-body-host]") == lone


# The floating cards' border colors: the sidebar body's, each shown main-view pane's beside the
# plain card's from a probe inside it (so it reads that card's own --border), and the active
# border's, read from a probe painted with it.
_CARD_BORDERS_JS = """() => {
  const probe = document.createElement("div");
  probe.style.border = "1px solid var(--pane-active-border, var(--ring))";
  document.body.append(probe);
  const active = getComputedStyle(probe).borderTopColor;
  probe.remove();
  const sidebar = document.querySelector(
    'aside[aria-label="Workspace"] [data-workspace-panel-content]'
  );
  const panes = [
    ...document.querySelectorAll(
      '[data-testid="split-panes-main-view"] [data-terminal-pane]:not([data-pane-hidden]) > div'
    ),
  ];
  return {
    active,
    sidebar: getComputedStyle(sidebar).borderTopColor,
    panes: panes.map((pane) => {
      const plain = document.createElement("div");
      plain.className = "border border-border/60";
      pane.append(plain);
      const plainColor = getComputedStyle(plain).borderTopColor;
      plain.remove();
      return { color: getComputedStyle(pane).borderTopColor, plain: plainColor };
    }),
  };
}"""


def _expect_active_cards(page: Page, *, sidebar: bool, panes: int) -> None:
    """Wait until the sidebar card shows the active border or not, and ``panes`` main panes do.
    While the sidebar shows it, the split's panes show plain cards."""
    expected = {"sidebar": sidebar, "panes": panes}
    last: dict[str, object] = {}

    def settled() -> bool:
        borders = page.evaluate(_CARD_BORDERS_JS)
        seen = {
            "sidebar": borders["sidebar"] == borders["active"],
            "panes": sum(pane["color"] == borders["active"] for pane in borders["panes"]),
        }
        last.update(seen=seen, borders=borders)
        # A pane that steps back shows exactly a plain card's border, in its own colors.
        plain = not sidebar or all(pane["color"] == pane["plain"] for pane in borders["panes"])
        return seen == expected and plain

    try:
        poll_until(settled, timeout_s=5.0, interval_s=0.1)
    except AssertionError:
        raise AssertionError(
            f"active card borders {last['seen']}, expected {expected}: {last['borders']}"
        ) from None


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_active_card_border_follows_the_keyboard_into_the_workspace_sidebar(
    page: Page, panes_session: tuple[str, str], scheme: str
) -> None:
    """Floating beside a split, the workspace sidebar's card shows the active border while it has
    the keyboard, and the split's focused pane takes it back once the keyboard returns. Beside a
    lone pane, as before, no card shows it."""
    page.emulate_media(color_scheme=scheme)
    base_url, session_id = panes_session
    _open(page, base_url, session_id, floating=True)
    _select_view(page, "terminal")
    panes = _main_panes(page)
    agent = _connected(panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
    open_right_rail(page)
    sidebar_body = page.get_by_role("complementary", name="Workspace").locator(
        "[data-workspace-panel-content]"
    )
    sidebar_body.click(position={"x": 40, "y": 200})
    _expect_active_cards(page, sidebar=False, panes=0)

    shell = _split_from(page, panes, agent)
    expect(shell).to_be_focused(timeout=30_000)
    _expect_active_cards(page, sidebar=False, panes=1)

    sidebar_body.click(position={"x": 40, "y": 200})
    _expect_active_cards(page, sidebar=True, panes=0)

    shell.focus()
    _expect_active_cards(page, sidebar=False, panes=1)


def test_a_tabs_sidebar_shell_splits_keeps_both_shells_through_a_reload_and_closes_whole(
    page: Page, panes_session: tuple[str, str]
) -> None:
    """A sidebar shell tab splits with ⌘D, keeps both shells over a reload, and closes as one."""
    base_url, session_id = panes_session
    _open(page, base_url, session_id)
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    sidebar.get_by_role("button", name="New tab", exact=True).click()
    expect(sidebar.get_by_role("combobox", name="Open an app in this tab")).to_be_focused(
        timeout=10_000
    )
    sidebar.get_by_role("option", name=re.compile(r"^Terminal", re.IGNORECASE)).click()
    first = _connected(sidebar.get_by_test_id("terminal-view").last)

    second = _split_from(page, sidebar, first)
    page.keyboard.type("echo second")
    page.keyboard.press("Enter")
    # The split shows as one strip entry, named for its focused shell.
    entry = sidebar.get_by_role("tab", name=re.compile(r"^zsh · .* \+1"))
    expect(entry).to_have_count(1, timeout=30_000)
    expect(second).to_be_focused()

    page.reload()
    open_right_rail(page)
    expect(sidebar.get_by_test_id("terminal-view")).to_have_count(2, timeout=60_000)
    for index in range(2):
        expect(sidebar.get_by_test_id("terminal-view").nth(index)).to_have_attribute(
            "data-state", "connected", timeout=60_000
        )

    # Once the runner reads both shells idle at their prompts, the split closes without asking.
    wait_until_shells_read(base_url, session_id, ["idle", "idle"])
    sidebar.get_by_role("button", name=re.compile(r"^Close zsh · .* \+1$")).click()
    expect(sidebar.get_by_test_id("terminal-view")).to_have_count(0, timeout=30_000)
    expect(sidebar.get_by_role("tab", name=re.compile(r"^zsh · "))).to_have_count(0)


def _header_splits(page: Page) -> Locator:
    """The session header's Split right and Split down, from the classic view's header splits."""
    return page.get_by_test_id("terminal-split-controls").get_by_role(
        "button", name=re.compile(r"^Split (right|down)$")
    )


def test_flag_off_keeps_the_classic_terminal_view(
    page: Page, panes_session: tuple[str, str]
) -> None:
    """With ``-workspace_sidebar_v2`` the same session shows the classic Terminal view, whose
    header keeps Split right and Split down."""
    base_url, session_id = panes_session
    _open(page, base_url, session_id, flag=False, header_splits=True)
    _select_view(page, "terminal")
    _connected(page.locator(".main-terminal-view").get_by_test_id("terminal-view").first)
    expect(page.get_by_test_id("split-panes-main-view")).to_have_count(0)
    expect(page.locator("[data-pane-strip]")).to_have_count(0)
    expect(_header_splits(page)).to_have_count(2, timeout=30_000)


def test_a_floating_pane_shows_its_title_grip_on_hover_and_lifts_when_pressed(
    page: Page, panes_session: tuple[str, str]
) -> None:
    """Between floating panes the gap draws no resize line, only the cursor. A pane's title is its
    grip: over it, it shows as a pill with the move icon; pressing it lifts the pane, through the
    drag, and the drop sets it down on the other side."""
    base_url, session_id = panes_session
    _open(page, base_url, session_id, floating=True)
    expect(page.locator(".app-shell[data-floating-panes]")).to_have_count(1)
    _select_view(page, "terminal")
    panes = _main_panes(page)
    agent = _connected(panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
    # Alone, the agent's pane row is the card's one toolbar: its split buttons and the switch.
    lone_row = panes.locator("[data-pane-strip]")
    expect(lone_row.get_by_role("button", name=re.compile("^Split right"))).to_be_visible()
    expect(lone_row.get_by_role("group", name="Switch between chat and terminal")).to_be_visible()
    expect(page.get_by_role("group", name="Chat pane")).to_be_hidden()
    _split_from(page, panes, agent)
    # The panes are the cards: the session's column draws no card of its own around them.
    expect(page.locator('[data-main-view="terminal"]')).to_have_count(1)
    shell_pane = panes.locator(f"[data-terminal-pane]:not({_AGENT_PANE})").first
    agent_pane = panes.locator(_AGENT_PANE).first
    strip = shell_pane.locator("[data-pane-strip]")
    grip = strip.locator("[data-pane-strip-grip]")
    move_icon = grip.locator("[data-pane-strip-grip-icon]")
    held = panes.locator("[data-pane-held]")
    page.mouse.move(5, 5)
    expect(move_icon).to_be_hidden()
    expect(strip.locator("[data-pane-strip-drag-handle]")).to_have_count(0)

    # The gap between the cards resizes by its cursor alone, as the sidebars' edges do.
    divider = page.get_by_test_id("terminal-split-divider")
    divider.hover()
    expect(divider).to_have_css("cursor", "col-resize")
    expect(divider.locator("> div")).to_have_css("background-color", "rgba(0, 0, 0, 0)")

    # Over the title, its grip, the title shows as a pill with the move icon.
    box = grip.bounding_box()
    assert box is not None
    page.mouse.move(box["x"] + 10, box["y"] + box["height"] / 2)
    expect(move_icon).to_be_visible()
    expect(grip).not_to_have_css("background-color", "rgba(0, 0, 0, 0)")
    expect(strip).to_have_css("cursor", "grab")
    expect(held).to_have_count(0)

    # Pressed, not yet moved: the pane lifts.
    page.mouse.down()
    expect(held).to_have_count(1)
    expect(held).not_to_have_css("box-shadow", "none")
    agent_box = agent_pane.bounding_box()
    assert agent_box is not None
    page.mouse.move(box["x"] + 30, box["y"] + box["height"] / 2, steps=4)
    page.mouse.move(agent_box["x"] + 20, agent_box["y"] + agent_box["height"] / 2, steps=8)
    expect(page.locator("[data-pane-drop]")).to_have_count(1)
    expect(held).to_have_count(1)
    page.mouse.up()
    expect(held).to_have_count(0)
    # The shell now takes the left half.
    page.wait_for_function(
        "el => parseFloat(el.style.left) === 0", arg=shell_pane.element_handle(), timeout=15_000
    )


def test_a_lone_floating_pane_keeps_one_toolbar_row_once_its_split_closes(
    page: Page, panes_session: tuple[str, str]
) -> None:
    """Split in Terminal and close the shell: the agent's pane row keeps the split buttons and
    the Chat/Terminal switch, and the chat card's own row stays hidden."""
    base_url, session_id = panes_session
    _open(page, base_url, session_id, floating=True)
    _select_view(page, "terminal")
    panes = _main_panes(page)
    agent = _connected(panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
    _split_from(page, panes, agent)
    shell_strip = panes.get_by_role("toolbar", name=re.compile(r"^zsh · .* pane$"))
    shell_strip.click(button="right")
    # Once the runner reads the shell idle at its prompt, Close pane ends it without asking.
    wait_until_shells_read(base_url, session_id, ["idle"])
    page.get_by_role("menuitem", name="Close pane").click()
    expect(panes.get_by_test_id("terminal-view")).to_have_count(1, timeout=30_000)

    lone_row = panes.locator("[data-pane-strip]")
    expect(lone_row).to_have_count(1)
    expect(lone_row.get_by_role("button", name=re.compile("^Split right"))).to_be_visible()
    expect(lone_row.get_by_role("group", name="Switch between chat and terminal")).to_be_visible()
    expect(page.get_by_role("group", name="Chat pane")).to_be_hidden()


def _hover_grip(page: Page, row: Locator) -> Locator:
    """Hover `row`'s title, its grip; return the grip."""
    grip = row.locator("[data-pane-strip-grip]")
    box = grip.bounding_box()
    assert box is not None
    page.mouse.move(box["x"] + 8, box["y"] + box["height"] / 2)
    return grip


def _narrow_to_its_stop(page: Page, panes: Locator, pane: Locator) -> None:
    """Step the split's divider toward `pane` with the arrow keys until it stops narrowing."""
    divider = panes.get_by_test_id("terminal-split-divider")
    divider_box, pane_box = divider.bounding_box(), pane.bounding_box()
    assert divider_box is not None and pane_box is not None
    key = "ArrowRight" if pane_box["x"] > divider_box["x"] else "ArrowLeft"
    divider.focus()

    def width() -> float:
        page.evaluate(_TWO_FRAMES)
        box = pane.bounding_box()
        assert box is not None
        return box["width"]

    widths = [width()]
    for _ in range(60):
        page.keyboard.press(key)
        widths.append(width())
        if len(widths) > 3 and widths[-1] == widths[-2] == widths[-3]:
            return
    raise AssertionError(f"the pane kept narrowing: {widths[-5:]}")


@pytest.mark.parametrize("floating", [True, False], ids=["floating", "flush"])
def test_a_split_panes_title_is_its_drag_grip_clear_of_its_tasks(
    page: Page, panes_session: tuple[str, str], floating: bool
) -> None:
    """A lone pane's title is no grip. In a split, hovering a pane's title shows it as the grip,
    a pill with the move icon, with no placeholder over the rest of the row: the chat pane's task
    preview stays clear. Dragged by its title, the pane moves. At the divider's stop the row hides
    its name, and its icon stays the grip, with the switch still inside the row."""
    base_url, session_id = panes_session
    layout = "floating" if floating else "flush"
    _open(page, base_url, session_id, floating=floating)
    _select_view(page, "terminal")
    panes = _main_panes(page)
    agent = _connected(panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
    # Alone, the pane can't move: its title is plain.
    lone_row = panes.locator("[data-pane-strip]")
    lone_row.hover()
    expect(lone_row.locator("[data-pane-strip-grip]")).to_have_count(0)
    _capture_both_schemes(page, f"title-grip-lone-{layout}")

    _split_from(page, panes, agent)
    _select_view(page, "chat")
    expect(panes.locator("[data-chat-pane-body]")).to_be_visible(timeout=30_000)
    preview = page.get_by_test_id("tasks-preview")
    _publish_until(base_url, session_id, _PLAN, lambda: expect(preview).to_be_visible())
    chat_row = panes.get_by_role("toolbar", name="Chat pane", exact=True)
    expect(chat_row.get_by_test_id("tasks-preview")).to_be_visible()

    grip = _hover_grip(page, chat_row)
    move_icon = grip.locator("[data-pane-strip-grip-icon]")
    expect(move_icon).to_be_visible()
    expect(grip).not_to_have_css("background-color", "rgba(0, 0, 0, 0)")
    expect(chat_row).to_have_css("cursor", "grab")
    expect(chat_row.locator("[data-pane-strip-drag-handle]")).to_have_count(0)
    # The grip is the title alone, clear of the task preview after it.
    grip_box, preview_box = grip.bounding_box(), preview.bounding_box()
    assert grip_box is not None and preview_box is not None
    assert grip_box["x"] + grip_box["width"] <= preview_box["x"], (grip_box, preview_box)
    _capture_both_schemes(page, f"title-grip-split-chat-{layout}")
    # Off the title, the pill and the move icon go.
    preview_middle_y = preview_box["y"] + preview_box["height"] / 2
    page.mouse.move(preview_box["x"] + preview_box["width"] + 30, preview_middle_y)
    expect(move_icon).to_be_hidden()
    expect(chat_row).not_to_have_css("cursor", "grab")

    # Dragged by its title onto the shell's right half, the chat pane moves there.
    shell_pane = panes.locator(f"[data-terminal-pane]:not({_AGENT_PANE})").first
    grip = _hover_grip(page, chat_row)
    page.mouse.down()
    held = panes.locator("[data-pane-held]")
    expect(held).to_have_count(1)
    expect(move_icon).to_be_visible()
    shell_box = shell_pane.bounding_box()
    assert shell_box is not None
    grip_box = grip.bounding_box()
    assert grip_box is not None
    page.mouse.move(grip_box["x"] + 40, grip_box["y"] + grip_box["height"] / 2, steps=4)
    page.mouse.move(
        shell_box["x"] + shell_box["width"] - 20,
        shell_box["y"] + shell_box["height"] / 2,
        steps=8,
    )
    expect(page.locator("[data-pane-drop]")).to_have_count(1)
    _capture_both_schemes(page, f"title-grip-dragging-{layout}")
    page.mouse.up()
    expect(held).to_have_count(0)
    page.wait_for_function(
        "el => parseFloat(el.style.left) === 0", arg=shell_pane.element_handle(), timeout=15_000
    )

    # At its least width the chat pane's row hides its name, but its icon stays its grip, clear
    # of the task preview and the switch.
    agent_pane = panes.locator(_AGENT_PANE)
    _narrow_to_its_stop(page, panes, agent_pane)
    expect(chat_row).to_have_attribute("data-pane-strip-compact", "")
    expect(chat_row.get_by_test_id("tasks-preview")).to_be_visible()
    switch = chat_row.get_by_role("group", name="Switch between chat and terminal")
    expect(switch).to_be_visible()
    # The icon grip takes its room from the row without pushing the switch out of it.
    switch_box, narrow_row = switch.bounding_box(), chat_row.bounding_box()
    assert switch_box is not None and narrow_row is not None
    assert switch_box["x"] + switch_box["width"] <= narrow_row["x"] + narrow_row["width"], (
        switch_box,
        narrow_row,
    )
    grip = _hover_grip(page, chat_row)
    expect(move_icon).to_be_visible()
    grip_box, narrow_preview = grip.bounding_box(), preview.bounding_box()
    assert grip_box is not None and narrow_preview is not None
    assert grip_box["x"] + grip_box["width"] <= narrow_preview["x"], (grip_box, narrow_preview)
    _capture_both_schemes(page, f"title-grip-narrowest-{layout}")
    page.mouse.down()
    expect(held).to_have_count(1)
    page.mouse.up()
    expect(held).to_have_count(0)


def _expect_tasks_before_the_switch(row: Locator) -> None:
    """The row's task preview sits before its Chat/Terminal switch, level with it."""
    preview = row.get_by_test_id("tasks-preview")
    switch = row.get_by_role("group", name="Switch between chat and terminal")
    preview_box, switch_box = preview.bounding_box(), switch.bounding_box()
    assert preview_box is not None and switch_box is not None
    assert preview_box["x"] + preview_box["width"] <= switch_box["x"], (preview_box, switch_box)
    preview_middle = preview_box["y"] + preview_box["height"] / 2
    switch_middle = switch_box["y"] + switch_box["height"] / 2
    assert abs(preview_middle - switch_middle) <= 2, (preview_box, switch_box)


def test_a_lone_chat_card_shows_its_tasks_in_its_own_toolbar_row(
    page: Page, panes_session: tuple[str, str]
) -> None:
    """With tasks, the lone chat card's row stops floating over the chat and shows the task
    preview at its start, level with the Chat/Terminal switch at its end; without them it
    floats again."""
    base_url, session_id = panes_session
    _open(page, base_url, session_id, floating=True)
    # The agent's terminal is up, so the Chat/Terminal switch is live.
    _select_view(page, "terminal")
    _connected(_main_panes(page).locator(_AGENT_PANE).get_by_test_id("terminal-view"))
    _select_view(page, "chat")
    chat_row = page.get_by_role("group", name="Chat pane")
    expect(chat_row).to_be_visible(timeout=30_000)
    expect(chat_row).to_have_css("position", "absolute")

    preview = page.get_by_test_id("tasks-preview")
    _publish_until(base_url, session_id, _PLAN, lambda: expect(preview).to_be_visible())
    # One preview, in the row, not a second bar above the thread.
    expect(preview).to_have_count(1)
    expect(chat_row.get_by_test_id("tasks-preview")).to_have_text(re.compile(r"^Tasks1/3·"))
    expect(chat_row).to_have_css("position", "relative")
    _expect_tasks_before_the_switch(chat_row)
    _capture_both_schemes(page, "tasks-in-chat-row")

    preview.click()
    expect(page.get_by_test_id("tasks-panel")).to_be_visible(timeout=30_000)

    _publish_until(base_url, session_id, [], lambda: expect(preview).to_have_count(0))
    expect(chat_row).to_have_css("position", "absolute")


@pytest.mark.parametrize("floating", [True, False], ids=["floating", "flush"])
def test_a_chat_pane_in_a_split_shows_its_tasks_in_its_row(
    page: Page, panes_session: tuple[str, str], floating: bool
) -> None:
    """With the chat in a split, its pane's row holds the task preview after its name and
    before the Chat/Terminal switch, rather than a bar above the thread; in Terminal, where
    the pane shows the agent's terminal, the row holds no preview."""
    base_url, session_id = panes_session
    _open(page, base_url, session_id, floating=floating)
    _select_view(page, "terminal")
    panes = _main_panes(page)
    agent = _connected(panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
    _split_from(page, panes, agent)
    _select_view(page, "chat")
    expect(panes.locator("[data-chat-pane-body]")).to_be_visible(timeout=30_000)
    chat_row = panes.get_by_role("toolbar", name="Chat pane", exact=True)
    expect(chat_row).to_be_visible()

    preview = page.get_by_test_id("tasks-preview")
    _publish_until(base_url, session_id, _PLAN, lambda: expect(preview).to_be_visible())
    expect(preview).to_have_count(1)
    expect(chat_row.get_by_test_id("tasks-preview")).to_have_text(re.compile(r"^Tasks1/3·"))
    _expect_tasks_before_the_switch(chat_row)
    name_box = chat_row.get_by_test_id("pane-strip-name").bounding_box()
    preview_box = preview.bounding_box()
    assert name_box is not None and preview_box is not None
    assert name_box["x"] + name_box["width"] <= preview_box["x"], (name_box, preview_box)
    layout = "floating" if floating else "flush"
    # A narrow pane keeps the icon and count; a wider one has room for the task in progress.
    status = chat_row.get_by_text(re.compile("Write the tracker"))
    expect(status).to_be_hidden()
    _capture_both_schemes(page, f"tasks-in-split-chat-pane-{layout}")
    page.set_viewport_size({"width": 2200, "height": _DESKTOP["height"]})
    expect(status).to_be_visible()
    _expect_tasks_before_the_switch(chat_row)
    _capture_both_schemes(page, f"tasks-in-wide-split-chat-pane-{layout}")
    page.set_viewport_size(_DESKTOP)

    # At the least width the divider leaves the chat pane, the count still shows whole.
    divider = panes.get_by_test_id("terminal-split-divider")
    chat_pane = panes.locator(_AGENT_PANE)

    def drag_divider_to_the_left_edge() -> float:
        box = divider.bounding_box()
        assert box is not None
        middle_y = box["y"] + box["height"] / 2
        page.mouse.move(box["x"] + box["width"] / 2, middle_y)
        page.mouse.down()
        page.mouse.move(box["x"] - 40, middle_y, steps=4)
        page.mouse.move(0, middle_y, steps=16)
        page.mouse.up()
        page.evaluate(_TWO_FRAMES)
        pane_box = chat_pane.bounding_box()
        assert pane_box is not None
        return pane_box["width"]

    # Drag until the pane stops narrowing: it's at its stop.
    widths = [drag_divider_to_the_left_edge()]
    while len(widths) < 8:
        widths.append(drag_divider_to_the_left_edge())
        if abs(widths[-1] - widths[-2]) <= 1:
            break
    assert abs(widths[-1] - widths[-2]) <= 1, widths
    count = preview.get_by_text("1/3")
    expect(count).to_be_visible()
    count_box, preview_box = count.bounding_box(), preview.bounding_box()
    assert count_box is not None and preview_box is not None
    assert count_box["x"] + count_box["width"] <= preview_box["x"] + preview_box["width"], (
        count_box,
        preview_box,
    )
    _expect_tasks_before_the_switch(chat_row)
    _capture_both_schemes(page, f"tasks-in-narrowest-split-chat-pane-{layout}")

    _select_view(page, "terminal")
    expect(panes.locator("[data-pane-strip-tasks-host]")).to_have_count(0)
    _select_view(page, "chat")
    expect(chat_row.get_by_test_id("tasks-preview")).to_be_visible()
    preview.click()
    expect(page.get_by_test_id("tasks-panel")).to_be_visible(timeout=30_000)


# Records the page's pointer releases and each pointer capture it loses, in order.
_WATCH_CAPTURE = """
window.__pointerEnds = [];
for (const type of ["lostpointercapture", "pointerup", "pointercancel"]) {
  document.addEventListener(type, (event) => {
    const target = event.target;
    const name = target instanceof Element ? target.getAttribute("aria-label") : null;
    window.__pointerEnds.push(`${type}:${name ?? "other"}`);
  }, true);
}
"""


@pytest.mark.parametrize("view", ["chat", "terminal"])
@pytest.mark.parametrize("capture", ["kept", "dropped"])
def test_a_split_resizes_through_a_whole_drag(
    page: Page, panes_session: tuple[str, str], view: str, capture: str
) -> None:
    """Dragging the divider beside a shell that has the keyboard saves the new size on release.
    That holds when the macOS app drops the divider's pointer capture just before the release,
    which then lands on the pane under the pointer."""
    base_url, session_id = panes_session
    page.add_init_script(_WATCH_CAPTURE)
    unsaved: list[str] = []
    page.on(
        "console",
        lambda message: (
            unsaved.append(message.text) if "drag ended unsaved" in message.text else None
        ),
    )
    _open(page, base_url, session_id)
    _select_view(page, "terminal")
    panes = _main_panes(page)
    agent = _connected(panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
    _split_from(page, panes, agent)
    if view == "chat":
        _select_view(page, "chat")
        expect(panes.locator("[data-chat-pane-body]")).to_be_visible(timeout=30_000)
    shell = _connected(panes.get_by_test_id("terminal-view").last)
    shell.focus()
    expect(shell).to_be_focused()

    divider = panes.get_by_test_id("terminal-split-divider")
    expect(divider).to_have_attribute("aria-valuenow", "50")
    box = divider.bounding_box()
    assert box is not None
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(x, y)
    page.evaluate("window.__pointerEnds = []")
    page.mouse.down()
    # A person's drag: small moves across most of a second, past the panes' resize settling.
    for step in range(1, 21):
        page.mouse.move(x - step * 8, y)
        page.wait_for_timeout(40)  # custom-lint: disable=sleep-then-assert -- paces the drag
    if capture == "dropped":
        # As the macOS app does: the capture ends as the release comes, not before.
        divider.evaluate("el => el.releasePointerCapture(1)")
    page.mouse.up()

    page.wait_for_function("window.__pointerEnds.some(end => end.startsWith('lost'))")
    ends = page.evaluate("window.__pointerEnds")
    if capture == "kept":
        # The divider keeps the pointer until its release, which then lets it go.
        assert ends[0] == "pointerup:Resize terminal panes", ends
    else:
        assert ends[0] == "lostpointercapture:Resize terminal panes", ends
        assert ends[1] != "pointerup:Resize terminal panes", ends
    expect(divider).not_to_have_attribute("aria-valuenow", "50")
    assert unsaved == []
    # The release saved the size, rather than leaving a preview: the session's stored split
    # holds the ratio the divider shows.
    saved = page.wait_for_function(
        """id => {
            const stored = JSON.parse(localStorage.getItem("omnigent:pane-splits") ?? "{}");
            const ratio = stored.sessions?.[id]?.layout?.ratio;
            return typeof ratio === "number" && ratio !== 0.5 ? ratio : null;
        }""",
        arg=session_id,
    ).json_value()
    # As the divider rounds it: Math.round, halves up.
    expect(divider).to_have_attribute("aria-valuenow", str(math.floor(saved * 100 + 0.5)))


# Floating panes: an exiting shell and a pane row's title grip.

_WIDE_DESKTOP = {"width": 2200, "height": 900}


def _capture(page: Page, name: str) -> None:
    """Save what the page shows as `name`.png under OMNIGENT_E2E_CAPTURES, when it's set."""
    if target := os.environ.get("OMNIGENT_E2E_CAPTURES"):
        page.screenshot(path=str(Path(target, f"{name}.png")))


# Resolves once two frames have painted, so a pointer move's re-render has landed.
_TWO_FRAMES = "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"


def test_a_split_pane_closes_as_soon_as_its_shell_exits(
    page: Page, panes_session: tuple[str, str]
) -> None:
    """``exit`` in a split pane removes it within two seconds, before the runner reports the
    exit, and the agent pane beside it takes the keyboard."""
    base_url, session_id = panes_session
    _open(page, base_url, session_id, floating=True)
    _select_view(page, "terminal")
    panes = _main_panes(page)
    agent = _connected(panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
    shell = _split_from(page, panes, agent)
    expect(shell).to_be_focused(timeout=30_000)

    page.keyboard.type("exit")
    page.keyboard.press("Enter")
    # The runner lists an exited shell for about 3 s more; the pane goes on the attach's end.
    expect(panes.get_by_test_id("terminal-view")).to_have_count(1, timeout=2_000)
    expect(agent).to_be_focused()


def _capture_both_schemes(page: Page, name: str) -> None:
    """Save `name` in the light and the dark theme, leaving the page light."""
    for scheme in ("light", "dark"):
        page.emulate_media(color_scheme=scheme)
        page.evaluate(_TWO_FRAMES)
        _capture(page, f"{name}-{scheme}")
    page.emulate_media(color_scheme="light")


def test_a_floating_pane_maximizes_on_a_double_click_away_from_its_title(
    page: Page, panes_session: tuple[str, str]
) -> None:
    """A double-click on a pane's toolbar away from its title maximizes the pane without lifting
    it; a double-click on the title, the grip that moves the pane, maximizes nothing."""
    page.emulate_media(color_scheme="light")
    base_url, session_id = panes_session
    _open(page, base_url, session_id, floating=True)
    page.set_viewport_size(_WIDE_DESKTOP)
    _select_view(page, "terminal")
    panes = _main_panes(page)
    agent = _connected(panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
    _split_from(page, panes, agent)
    shell_pane = panes.locator(f"[data-terminal-pane]:not({_AGENT_PANE})").first
    strip = shell_pane.locator("[data-pane-strip]")
    box = strip.bounding_box()
    assert box is not None
    middle_x, middle_y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    grip_box = strip.locator("[data-pane-strip-grip]").bounding_box()
    assert grip_box is not None
    grip_x = grip_box["x"] + 8
    # Any press that lifts the pane, however brief, stays in the record.
    page.evaluate(
        """() => {
      window.__lifted = false;
      new MutationObserver(() => {
        if (document.querySelector("[data-pane-held]")) window.__lifted = true;
      }).observe(document.body, {
        subtree: true,
        attributes: true,
        attributeFilter: ["data-pane-held"],
      });
    }"""
    )
    page.mouse.move(grip_x, middle_y)
    _capture_both_schemes(page, "pane-title-grip")

    page.mouse.dblclick(grip_x, middle_y)
    page.evaluate(_TWO_FRAMES)
    expect(panes.locator("[data-pane-zoomed]")).to_have_count(0)
    page.evaluate("window.__lifted = false")

    page.mouse.dblclick(middle_x, middle_y)
    expect(panes.locator("[data-pane-zoomed]")).to_have_count(1, timeout=10_000)
    assert page.evaluate("window.__lifted") is False
    _capture_both_schemes(page, "pane-maximized")


# Every frame: the column's session and layout ("terminal" when its panes draw their own cards,
# "chat" for a lone chat card), the visible panes' sessions, and whether the view switch shows.
_RECORD_PANE_SESSIONS = """() => {
  window.__frames = [];
  window.__recording = true;
  const owner = (element) =>
    element.closest("[data-terminal-focus-surface]")?.getAttribute("data-terminal-focus-surface")
      .split(":").pop();
  const sample = () => {
    if (!window.__recording) return;
    const main = document.querySelector("main[data-session-id]");
    const panes = [...document.querySelectorAll("[data-terminal-pane]")].filter((pane) =>
      pane.checkVisibility({ opacityProperty: true, visibilityProperty: true }),
    );
    window.__frames.push({
      column: main?.dataset.sessionId,
      layout: main?.closest("[data-main-view]")?.dataset.mainView,
      panes: panes.map(owner),
      toggle: [...document.querySelectorAll('[data-testid="view-mode-toggle"]')].some((toggle) =>
        toggle.checkVisibility({ opacityProperty: true, visibilityProperty: true }),
      ),
    });
    requestAnimationFrame(sample);
  };
  requestAnimationFrame(sample);
}"""


def test_a_warm_switch_paints_each_split_in_its_own_sessions_column(
    page: Page, panes_session: tuple[str, str]
) -> None:
    """Clicking between a split session in Chat and a lone one, and back, shows each session's
    panes only in its own column, on every frame, even on a slow machine."""
    base_url, split_id = panes_session
    with _terminal_first_session(base_url) as lone_id:
        _open(page, base_url, split_id, floating=True)
        _select_view(page, "terminal")
        panes = _main_panes(page)
        agent = _connected(panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
        _split_from(page, panes, agent)
        _select_view(page, "chat")
        expect(panes.locator("[data-chat-pane-body]")).to_be_visible(timeout=30_000)
        page.locator(f'a[href$="/c/{lone_id}"]').first.click()
        _select_view(page, "chat")
        page.locator(f'a[href$="/c/{split_id}"]').first.click()
        expect(panes.locator("[data-chat-pane-body]")).to_be_visible(timeout=30_000)

        # A slower CPU stretches the switch, so a frame that pairs them wrongly lasts long enough
        # to be seen.
        cdp = page.context.new_cdp_session(page)
        cdp.send("Emulation.setCPUThrottlingRate", {"rate": 4})
        # The switch waits for the route, so once it shows, the setup's own switch has committed.
        expect(page.get_by_test_id("view-mode-toggle")).to_be_visible(timeout=30_000)
        page.evaluate(_RECORD_PANE_SESSIONS)
        for session_id in (lone_id, split_id):
            page.locator(f'a[href$="/c/{session_id}"]').first.click()
            expect(page).to_have_url(re.compile(f"/c/{session_id}"), timeout=30_000)
            expect(page.locator(f'main[data-session-id="{session_id}"]')).to_have_count(
                1, timeout=30_000
            )
            page.wait_for_timeout(1_500)
        page.evaluate("window.__recording = false")
        cdp.send("Emulation.setCPUThrottlingRate", {"rate": 1})
        frames = page.evaluate("window.__frames")
        # A split draws its own cards and a lone chat one card, whichever session's panes show.
        layouts = {split_id: "terminal", lone_id: "chat"}
        mismatched = [
            frame
            for frame in frames
            if frame["layout"] != layouts.get(frame["column"])
            or any(layouts.get(pane) != frame["layout"] for pane in frame["panes"])
            or any(pane != frame["column"] for pane in frame["panes"])
        ]
        assert mismatched == [], mismatched[:3]
        # Back to the split, its panes show while its switch waits for the route: those frames
        # are the pending switch, so the checks above saw it.
        back = next(i for i, frame in enumerate(frames) if frame["column"] == lone_id)
        pending = [
            frame
            for frame in frames[back:]
            if frame["column"] == split_id and split_id in frame["panes"] and not frame["toggle"]
        ]
        assert len(pending) >= 3, f"only {len(pending)} frames sampled the pending switch"
        expect(panes.locator("[data-chat-pane-body]")).to_be_visible()


def test_a_sessions_number_key_returns_to_its_terminal_without_reconnecting(
    page: Page, panes_session: tuple[str, str]
) -> None:
    """A row's number key switches as its click does: going back to a session in Terminal view
    shows its agent's terminal still attached, with no new socket and no Connecting."""
    base_url, first_id = panes_session
    # The session shown: another session's panes stay mounted, hidden, once visited.
    shown_panes = page.locator('[data-testid="split-panes-main-view"][data-visible="true"]')
    with _terminal_first_session(base_url) as second_id:
        _open(page, base_url, first_id)
        _select_view(page, "terminal")
        _connected(shown_panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
        page.locator(f'a[href$="/c/{second_id}"]').first.click()
        expect(page.locator(f'main[data-session-id="{second_id}"]')).to_have_count(
            1, timeout=30_000
        )
        _select_view(page, "terminal")
        _connected(shown_panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
        # Both sessions are live now; a click back and forth leaves both terminals warm.
        for session_id in (first_id, second_id):
            page.locator(f'a[href$="/c/{session_id}"]').first.click()
            expect(page.locator(f'main[data-session-id="{session_id}"]')).to_have_count(
                1, timeout=30_000
            )
            _connected(shown_panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))

        attaches: list[str] = []
        page.on(
            "websocket",
            lambda socket: attaches.append(socket.url) if "/attach" in socket.url else None,
        )
        first_row = page.locator(f'a[href$="/c/{first_id}"]').first
        chord = first_row.get_attribute("aria-keyshortcuts", timeout=10_000)
        assert chord, "the session's row has no number key"
        page.keyboard.press(chord)
        expect(page).to_have_url(re.compile(f"/c/{first_id}"), timeout=30_000)
        agent = shown_panes.locator(_AGENT_PANE).get_by_test_id("terminal-view")
        expect(agent).to_have_attribute("data-state", "connected", timeout=30_000)
        page.wait_for_timeout(1_500)
        assert [url for url in attaches if first_id in url] == [], attaches
        expect(page.get_by_text("Connecting…")).to_have_count(0)
