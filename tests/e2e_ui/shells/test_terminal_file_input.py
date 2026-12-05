"""Files pasted or dropped on a real shell: taken by the page, never typed into the shell."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

from playwright.sync_api import Locator, Page, Route, expect

from tests.e2e_ui.conftest import open_right_rail

# Fires a paste or a file drag at the terminal; returns which events the page claimed.
_GESTURE = """
([kind, selector, text]) => {
  const nodes = document.querySelectorAll(selector);
  const node = nodes[nodes.length - 1];
  const transfer = new DataTransfer();
  if (kind !== "text") {
    const png = new Uint8Array([137, 80, 78, 71]);
    transfer.items.add(new File([png], "shot one.png", { type: "image/png" }));
  }
  if (text) transfer.setData("text/plain", text);
  const types = {
    paste: ["paste"],
    text: ["paste"],
    drag: ["dragenter", "dragover"],
    drop: ["dragenter", "dragover", "drop"],
  }[kind];
  const claimed = {};
  for (const type of types) {
    const event = type === "paste"
      ? new ClipboardEvent(type, { bubbles: true, cancelable: true, clipboardData: transfer })
      : new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer: transfer });
    node.dispatchEvent(event);
    claimed[type] = event.defaultPrevented;
  }
  return claimed;
}
"""
_INPUT = "textarea.xterm-helper-textarea"
_SCREEN = "[data-testid=terminal-view] .xterm-screen"
_NOTICE = "Files can't be added to a terminal yet"


def _route_flag(page: Page, enabled: bool) -> None:
    """Answer ``/v1/info`` with the server's payload and ``terminal_file_upload`` set."""

    def answer(route: Route) -> None:
        response = route.fetch()
        info = response.json()
        info["features"] = {**(info.get("features") or {}), "terminal_file_upload": enabled}
        route.fulfill(response=response, json=info)

    page.route("**/v1/info", answer)


def _open_shell(page: Page, base_url: str, session_id: str, workdir: Path) -> Locator:
    page.goto(f"{base_url}/c/{session_id}")
    open_right_rail(page)
    rail = page.get_by_role("complementary", name="Workspace")
    rail.get_by_role("button", name="Open new").click()
    page.get_by_role("menuitem", name=re.compile("Shell")).click()
    terminal = rail.get_by_test_id("terminal-view").last
    expect(terminal).to_have_attribute("data-state", "connected", timeout=60_000)
    # Work in the test's own folder so the captures name files, not this machine's paths.
    terminal.locator(_INPUT).focus()
    page.keyboard.insert_text(f"cd {workdir} && clear")
    page.keyboard.press("Enter")
    return terminal


def _shell_receives(
    page: Page, terminal: Locator, capture: Path, kind: str, selector: str, text: str = ""
) -> tuple[dict[str, bool], str]:
    """Run ``cat`` into ``capture``, fire the gesture, end the line; return claims and bytes."""
    textarea = terminal.locator(_INPUT)
    textarea.focus()
    page.keyboard.insert_text(f"cat -v > {capture.name}")
    page.keyboard.press("Enter")
    page.wait_for_timeout(300)
    claimed = page.evaluate(_GESTURE, [kind, selector, text])
    textarea.focus()
    page.keyboard.insert_text("|END")
    page.keyboard.press("Enter")
    page.keyboard.press("Control+D")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and "END" not in (
        capture.read_text() if capture.exists() else ""
    ):
        page.wait_for_timeout(50)
    return claimed, capture.read_text()


def _evidence_dir() -> Path | None:
    folder = os.environ.get("TERMINAL_FILE_INPUT_EVIDENCE")
    return Path(folder) if folder else None


def test_terminal_takes_file_pastes_and_drops(
    page: Page, terminal_session: tuple[str, str], tmp_path: Path
) -> None:
    """With the feature on, files never reach the shell as text, and a text paste still does."""
    base_url, session_id = terminal_session
    _route_flag(page, True)
    terminal = _open_shell(page, base_url, session_id, tmp_path)
    notice = page.get_by_text(_NOTICE)
    evidence = _evidence_dir()

    claimed, received = _shell_receives(page, terminal, tmp_path / "image.cap", "paste", _INPUT)
    assert claimed == {"paste": True}
    assert received == "|END\n"
    expect(notice).to_be_visible()

    # A browser's Finder copy carries the file and its bare name; the name must not be typed.
    claimed, received = _shell_receives(
        page, terminal, tmp_path / "finder.cap", "paste", _INPUT, "shot one.png"
    )
    assert claimed == {"paste": True}
    assert received == "|END\n"

    page.evaluate(_GESTURE, ["drag", _SCREEN, ""])
    expect(terminal.get_by_test_id("file-drop-overlay")).to_contain_text(_NOTICE)
    if evidence is not None:
        terminal.screenshot(path=str(evidence / "after-drag.png"))
    claimed, received = _shell_receives(page, terminal, tmp_path / "drop.cap", "drop", _SCREEN)
    # dragover and drop are claimed; dragenter needs no cancel for the drop to reach the page.
    assert claimed == {"dragenter": False, "dragover": True, "drop": True}
    assert received == "|END\n"
    expect(terminal.get_by_test_id("file-drop-overlay")).to_have_count(0)
    expect(
        page.get_by_text("shot one.png wasn't added. Attach it in the chat instead.")
    ).to_be_visible()
    if evidence is not None:
        page.screenshot(path=str(evidence / "after-drop.png"))

    # A spreadsheet's copy carries its cells beside an image of them; the cells are the paste.
    claimed, received = _shell_receives(
        page, terminal, tmp_path / "cells.cap", "paste", _INPUT, "cell one\tcell two"
    )
    assert claimed == {"paste": False}
    assert received == "cell one\tcell two|END\n"

    claimed, received = _shell_receives(
        page, terminal, tmp_path / "text.cap", "text", _INPUT, "hello-text"
    )
    assert claimed == {"paste": False}
    assert received == "hello-text|END\n"
    expect(terminal).to_have_attribute("data-state", "connected")


def test_terminal_leaves_file_gestures_alone_with_the_feature_off(
    page: Page, terminal_session: tuple[str, str], tmp_path: Path
) -> None:
    """With the feature off, every gesture behaves exactly as it did before the feature."""
    base_url, session_id = terminal_session
    _route_flag(page, False)
    terminal = _open_shell(page, base_url, session_id, tmp_path)
    evidence = _evidence_dir()

    assert _shell_receives(page, terminal, tmp_path / "image.cap", "paste", _INPUT) == (
        {"paste": False},
        "|END\n",
    )
    assert _shell_receives(
        page, terminal, tmp_path / "finder.cap", "paste", _INPUT, "shot one.png"
    ) == ({"paste": False}, "shot one.png|END\n")
    assert _shell_receives(page, terminal, tmp_path / "drop.cap", "drop", _SCREEN) == (
        {"dragenter": False, "dragover": False, "drop": False},
        "|END\n",
    )
    expect(terminal.get_by_test_id("file-drop-overlay")).to_have_count(0)
    expect(page.get_by_text(_NOTICE)).to_have_count(0)
    if evidence is not None:
        page.screenshot(path=str(evidence / "before-drop.png"))
