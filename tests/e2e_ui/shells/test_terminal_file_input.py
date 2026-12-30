"""Files pasted or dropped on a real shell: taken by the page, never typed into the shell."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

import pytest
from playwright.sync_api import Locator, Page, Route, expect

from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import open_right_rail

# Fires a paste or a file drag at the terminal; returns which events the page claimed.
_GESTURE = """
([kind, selector, text]) => {
  const nodes = document.querySelectorAll(selector);
  const node = nodes[nodes.length - 1];
  const transfer = new DataTransfer();
  const png = new Uint8Array([137, 80, 78, 71]);
  transfer.items.add(new File([png], "shot one.png", { type: "image/png" }));
  if (text) transfer.setData("text/plain", text);
  const types = {
    paste: ["paste"],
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
    # The shell creates the capture when it starts ``cat``; keystrokes after that reach it.
    poll_until(capture.exists, timeout_s=10, interval_s=0.05)
    claimed = page.evaluate(_GESTURE, [kind, selector, text])
    textarea.focus()
    page.keyboard.insert_text("|END")
    page.keyboard.press("Enter")
    page.keyboard.press("Control+D")
    poll_until(lambda: "END" in capture.read_text(), timeout_s=10, interval_s=0.05)
    # A paste can land before the shell turns bracketed paste off for ``cat``; the markers are
    # xterm's own framing, not part of what was pasted.
    received = capture.read_text().replace("^[[200~", "").replace("^[[201~", "")
    return claimed, received


def _evidence_dir() -> Path | None:
    folder = os.environ.get("TERMINAL_FILE_INPUT_EVIDENCE")
    return Path(folder) if folder else None


def _wait_for_words(capture: Path, expected: re.Pattern[str], *, timeout_s: float = 30) -> str:
    """Wait for complete shell words, with optional bracketed-paste framing."""

    def words() -> str:
        received = capture.read_text()
        if received.startswith("^[[200~") and received.endswith("^[[201~"):
            return received.removeprefix("^[[200~").removesuffix("^[[201~")
        return received

    try:
        poll_until(lambda: expected.fullmatch(words()), timeout_s=timeout_s, interval_s=0.05)
    except AssertionError as error:
        raise AssertionError(f"{error}; terminal capture: {capture.read_text()!r}") from error
    return words()


def _staged_words(page: Page, terminal: Locator, capture: Path, kind: str, text: str) -> str:
    """Fire a file gesture at a non-canonical ``cat`` and return the one paste it received."""
    textarea = terminal.locator(_INPUT)
    textarea.focus()
    # The browser may not yet have applied the shell's bracketed-paste mode when the path arrives.
    page.keyboard.insert_text(
        f"stty -icanon min 1 -echo; printf '\\033[?2004h'; cat -v > {capture.name}"
    )
    page.keyboard.press("Enter")
    poll_until(capture.exists, timeout_s=10, interval_s=0.05)
    selector = _INPUT if kind == "paste" else _SCREEN
    page.evaluate(_GESTURE, [kind, selector, text])
    words = _wait_for_words(capture, _STAGED_WORD)
    textarea.focus()
    page.keyboard.press("Control+C")
    page.keyboard.insert_text("stty sane; clear")
    page.keyboard.press("Enter")
    return words


# A staged path as typed: one shell word, the space in its name escaped, then a space.
_STAGED_WORD = re.compile(
    r"^(/\S+/omnigent-terminal-files/[^/]+/[0-9a-f]{32}/shot)\\ (one\.png) $"
)


def _staged_file(words: str) -> Path:
    match = _STAGED_WORD.fullmatch(words)
    assert match is not None, words
    return Path(f"{match.group(1)} {match.group(2)}")


# The upload route is new in 0.25.0; an older server refuses the file, as it should.
@pytest.mark.min_server_version("0.25.0")
def test_terminal_takes_file_pastes_and_drops(
    page: Page, terminal_session: tuple[str, str], tmp_path: Path
) -> None:
    """With the feature on, a file goes to the shell's host and its staged path is typed."""
    base_url, session_id = terminal_session
    _route_flag(page, True)
    terminal = _open_shell(page, base_url, session_id, tmp_path)
    evidence = _evidence_dir()

    # A browser's Finder copy carries the file and its bare name; the file goes, not the name.
    pasted = _staged_file(
        _staged_words(page, terminal, tmp_path / "finder.cap", "paste", "shot one.png")
    )
    assert pasted.read_bytes() == bytes([137, 80, 78, 71])
    assert stat.S_IMODE(pasted.stat().st_mode) == 0o600
    assert stat.S_IMODE(pasted.parent.stat().st_mode) == 0o700

    page.evaluate(_GESTURE, ["drag", _SCREEN, ""])
    expect(terminal.get_by_test_id("file-drop-overlay")).to_contain_text("Drop to add the file")
    if evidence is not None:
        terminal.screenshot(path=str(evidence / "after-drag.png"))
    dropped = _staged_file(_staged_words(page, terminal, tmp_path / "drop.cap", "drop", ""))
    expect(terminal.get_by_test_id("file-drop-overlay")).to_have_count(0)
    # Every gesture gets its own drop dir; nothing is reused.
    assert dropped.parent != pasted.parent
    assert dropped.parent.parent == pasted.parent.parent

    # The bytes went to the shell's host only: the session has no file of its own for them.
    listed = page.request.get(f"{base_url}/v1/sessions/{session_id}/resources/files")
    assert listed.ok, listed.text()
    assert listed.json()["data"] == []

    # A spreadsheet's copy carries its cells beside an image of them; the cells are the paste.
    claimed, received = _shell_receives(
        page, terminal, tmp_path / "cells.cap", "paste", _INPUT, "cell one\tcell two"
    )
    assert claimed == {"paste": False}
    assert received == "cell one\tcell two|END\n"
    if evidence is not None:
        # Evidence only: a drop at a live prompt, its staged path typed after "file ".
        page.keyboard.insert_text("clear; file ")
        page.evaluate(_GESTURE, ["drop", _SCREEN, ""])
        page.wait_for_timeout(1_000)
        page.screenshot(path=str(evidence / "after-drop.png"))
        page.keyboard.press("Enter")

    # Closing the shell removes what was staged for it.
    rail = page.get_by_role("complementary", name="Workspace")
    rail.get_by_role("button", name=re.compile(r"^Close (?!right panel$)")).last.click()
    poll_until(lambda: not pasted.exists() and not dropped.exists(), timeout_s=30)
    assert not pasted.parent.parent.exists()


def test_terminal_leaves_file_gestures_alone_with_the_feature_off(
    page: Page, terminal_session: tuple[str, str], tmp_path: Path
) -> None:
    """With the feature off, every gesture behaves exactly as it did before the feature."""
    base_url, session_id = terminal_session
    _route_flag(page, False)
    terminal = _open_shell(page, base_url, session_id, tmp_path)
    evidence = _evidence_dir()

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


# A desktop shell that answers dropped items' own paths, as main does for a session on this
# machine; it records what the page asked. The names carry spaces, quotes and shell syntax.
_LOCAL_PATHS_SHELL = """
window.terminalLocalPathRequests = [];
window.omnigentDesktop = {
  kind: "electron",
  setBadgeCount() {},
  notify() { return Promise.resolve(false); },
  onNotificationActivated() { return () => {}; },
  getServerPicker() { return Promise.resolve(null); },
  switchServer() { return Promise.resolve(); },
  openServerSetup() {},
  getHostIdentity() {
    return Promise.resolve({ cliInstalled: true, hostId: "host_this_machine" });
  },
  onHostStatusChanged() { return () => {}; },
  getDesktopFeatures() { return Promise.resolve({ terminalLocalPaths: { version: 1 } }); },
  terminalLocalPaths(request) {
    window.terminalLocalPathRequests.push({
      sessionHostId: request.sessionHostId,
      names: request.files.map((file) => file.name),
    });
    return Promise.resolve({
      ok: true,
      paths: request.files.map(() => "/tmp/drops/it's $HOME;(x) shot.png"),
    });
  },
  cancelTerminalLocalPaths() {},
};
"""


_THIS_MACHINE = "host_this_machine"


def _route_session_host(page: Page, session_id: str, host_id: str) -> None:
    """Report the session as running on ``host_id``, as a host-bound session's record does."""

    def answer(route: Route) -> None:
        response = route.fetch()
        session = response.json()
        session["host_id"] = host_id
        route.fulfill(response=response, json=session)

    page.route(re.compile(rf".*/v1/sessions/{re.escape(session_id)}(\?.*)?$"), answer)


def test_terminal_types_the_own_paths_of_items_dropped_on_this_machine(
    page: Page, terminal_session: tuple[str, str], tmp_path: Path
) -> None:
    """A capable desktop shell's paths reach a real shell as words it reads back unchanged."""
    base_url, session_id = terminal_session
    page.add_init_script(_LOCAL_PATHS_SHELL)
    _route_flag(page, True)
    _route_session_host(page, session_id, _THIS_MACHINE)
    terminal = _open_shell(page, base_url, session_id, tmp_path)

    textarea = terminal.locator(_INPUT)
    typed = tmp_path / "typed.txt"
    # The browser may not yet have applied the shell's bracketed-paste mode when the path arrives.
    textarea.focus()
    page.keyboard.insert_text(
        f"stty -icanon min 1 -echo; printf '\\033[?2004h'; cat -v > {typed.name}"
    )
    page.keyboard.press("Enter")
    poll_until(typed.exists, timeout_s=10, interval_s=0.05)
    claimed = page.evaluate(_GESTURE, ["drop", _SCREEN, ""])
    assert claimed == {"dragenter": False, "dragover": True, "drop": True}

    expected = "/tmp/drops/it\\'s\\ \\$HOME\\;\\(x\\)\\ shot.png "
    words = _wait_for_words(typed, re.compile(re.escape(expected)), timeout_s=10)
    textarea.focus()
    page.keyboard.press("Control+C")
    page.keyboard.insert_text("stty sane")
    page.keyboard.press("Enter")

    # The shell reads each typed word back as exactly the path the desktop shell answered.
    word = tmp_path / "word.txt"
    word.write_text(words)
    printed = tmp_path / "printed.txt"
    page.keyboard.insert_text(f"eval \"printf '[%s]\\\\n' $(cat {word.name})\" > {printed.name}")
    page.keyboard.press("Enter")
    poll_until(lambda: printed.exists() and printed.read_text().endswith("\n"), timeout_s=10)
    assert printed.read_text() == "[/tmp/drops/it's $HOME;(x) shot.png]\n"
    requests = page.evaluate("window.terminalLocalPathRequests")
    assert requests == [{"sessionHostId": _THIS_MACHINE, "names": ["shot one.png"]}]
    expect(page.get_by_text(_NOTICE)).to_have_count(0)

    evidence = _evidence_dir()
    if evidence is not None:
        # Evidence only: the drop cue, then the path typed at a live prompt.
        page.keyboard.insert_text("clear")
        page.keyboard.press("Enter")
        page.evaluate(_GESTURE, ["drag", _SCREEN, ""])
        expect(terminal.get_by_test_id("file-drop-overlay")).to_contain_text(
            "Drop to add the path"
        )
        terminal.screenshot(path=str(evidence / "local-drag.png"))
        page.evaluate(_GESTURE, ["drop", _SCREEN, ""])
        page.wait_for_function("window.terminalLocalPathRequests.length === 2")
        page.wait_for_timeout(500)
        page.screenshot(path=str(evidence / "local-drop.png"))
