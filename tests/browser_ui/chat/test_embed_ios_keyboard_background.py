"""The managed-workspace embed on iOS keeps the area behind the keyboard in the app theme."""

from __future__ import annotations

import io
import json
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from playwright.sync_api import Page, Route, expect

from tests.browser_ui.chat.session_contract import ChatSessionContract

_REPO_ROOT = Path(__file__).resolve().parents[3]
_WEB_DIR = _REPO_ROOT / "web"
_VITE = _WEB_DIR / "node_modules" / ".bin" / "vite"
_HOST_BASE = "/embed-host"
_VIEWPORT = {"width": 375, "height": 812}
_KEYBOARD_HEIGHT = 297
_VISIBLE_HEIGHT = _VIEWPORT["height"] - _KEYBOARD_HEIGHT

_HOST_ENTRY = f"""
import {{ createElement }} from "react";
import {{ createRoot }} from "react-dom/client";
import {{ BrowserRouter }} from "react-router-dom";
import {{ OmnigentApp }} from "./embed/omnigent-embed.js";

createRoot(document.getElementById("host-root")).render(
  createElement(
    BrowserRouter,
    null,
    createElement(OmnigentApp, {{ basename: "{_HOST_BASE}", isDarkMode: true }}),
  ),
);
"""

_HOST_HTML = f"""<!doctype html>
<html>
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
    <link rel="stylesheet" href="{_HOST_BASE}/embed/omnigent-embed.css" />
  </head>
  <body style="margin: 0">
    <div id="host-root"></div>
    <script type="module" src="{_HOST_BASE}/host.js"></script>
  </body>
</html>
"""

_IOS_SHELL_INIT_SCRIPT = """
(() => {
  const listeners = new Set();
  let keyboardHeight = 0;
  window.omnigentNative = {
    kind: "ios",
    setBadgeCount: function () {},
    notify: function () { return Promise.resolve(false); },
    onNotificationActivated: function () { return function () {}; },
    onOpenPath: function () { return function () {}; },
    onSidebarDrag: function () { return function () {}; },
    setServerSwitcherHidden: function () {},
    setViewMode: function () {},
    onViewModeChanged: function () { return function () {}; },
    setColorScheme: function () {},
    setDocumentScrollEnabled: function () {},
    getKeyboardViewport: function () {
      return { width: window.innerWidth, height: window.innerHeight - keyboardHeight };
    },
    onKeyboardViewportChanged: function (callback) {
      listeners.add(callback);
      return function () { listeners.delete(callback); };
    },
  };
  window.__setKeyboardHeight = (height) => {
    keyboardHeight = height;
    for (const callback of [...listeners]) callback();
  };
})();
"""


def _workspace_chrome_script() -> str:
    swift = (_WEB_DIR / "ios" / "Omnigent" / "WorkspaceChromeScript.swift").read_text()
    match = re.search(r'static let css = """\n(.*?)\n\s*"""', swift, re.DOTALL)
    assert match, "WorkspaceChromeScript.css not found"
    return f"""
    document.addEventListener("DOMContentLoaded", () => {{
      const style = document.createElement("style");
      style.dataset.omnigentWorkspaceChrome = "true";
      style.textContent = {json.dumps(match.group(1))};
      document.documentElement.appendChild(style);
    }});
    """


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args):
    return {
        **browser_context_args,
        "viewport": _VIEWPORT,
        "has_touch": True,
        "is_mobile": True,
        "user_agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
            "(KHTML, like Gecko) Mobile/15E148"
        ),
    }


@pytest.fixture(scope="module")
def embed_host_bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the shipped embed, then a host page bundle that imports it as a workspace does."""
    root = tmp_path_factory.mktemp("embed-host")
    source = root / "source"
    embed = source / "embed"
    subprocess.run(
        [str(_VITE), "build", "--config", "vite.embed.config.ts", "--outDir", str(embed)],
        cwd=_WEB_DIR,
        check=True,
        timeout=600,
    )
    modules = source / "node_modules"
    modules.mkdir()
    for name in ("react", "react-dom", "react-router-dom"):
        (modules / name).symlink_to(_WEB_DIR / "node_modules" / name)
    react_router_dom = (_WEB_DIR / "node_modules" / "react-router-dom").resolve()
    (modules / "react-router").symlink_to(react_router_dom.parent / "react-router")
    (source / "host-entry.js").write_text(_HOST_ENTRY)
    (root / "index.html").write_text(_HOST_HTML)
    config = {
        "root": str(source),
        "base": f"{_HOST_BASE}/",
        "logLevel": "warn",
        "resolve": {"dedupe": ["react", "react-dom", "react-router", "react-router-dom"]},
        "build": {
            "outDir": str(root / "dist"),
            "emptyOutDir": True,
            "chunkSizeWarningLimit": 100000,
            "rollupOptions": {
                "input": str(source / "host-entry.js"),
                "output": {"entryFileNames": "host.js"},
            },
        },
    }
    config_path = root / "vite.host.config.mjs"
    config_path.write_text(f"export default {json.dumps(config)};\n")
    subprocess.run(
        [str(_VITE), "build", "--config", str(config_path)],
        cwd=source,
        check=True,
        timeout=600,
    )
    return root


@pytest.fixture
def embedded_chat(
    page: Page, chat_session_contract: ChatSessionContract, embed_host_bundle: Path
) -> Iterator[ChatSessionContract]:
    chat = chat_session_contract
    prefix = f"{chat.base_url}{_HOST_BASE}/"

    def serve_host(route: Route) -> None:
        path = route.request.url.removeprefix(prefix).split("?", 1)[0]
        if path.startswith("embed/"):
            route.fulfill(path=embed_host_bundle / "source" / path)
        elif path == "host.js" or path.startswith("assets/"):
            route.fulfill(path=embed_host_bundle / "dist" / path)
        else:
            route.fulfill(path=embed_host_bundle / "index.html")

    chat.contract.route(re.compile(rf"^{re.escape(prefix)}.*$"), serve_host)
    page.add_init_script(_IOS_SHELL_INIT_SCRIPT)
    page.add_init_script(_workspace_chrome_script())
    yield chat


def _bright_pixels(page: Page, points: list[tuple[int, int]]) -> dict[tuple[int, int], tuple]:
    from PIL import Image

    image = Image.open(io.BytesIO(page.screenshot(animations="disabled"))).convert("RGB")
    scale = image.width / _VIEWPORT["width"]
    samples = {(x, y): image.getpixel((x * scale, y * scale)) for x, y in points}
    return {
        point: pixel
        for point, pixel in samples.items()
        if 0.2126 * pixel[0] + 0.7152 * pixel[1] + 0.0722 * pixel[2] > 64
    }


_KEYBOARD_AREA = [
    (x, y)
    for x in (4, _VIEWPORT["width"] // 2, _VIEWPORT["width"] - 5)
    for y in range(_VISIBLE_HEIGHT + 4, _VIEWPORT["height"], 48)
]


def _set_keyboard_height(page: Page, height: int) -> None:
    page.evaluate(
        """(height) => new Promise((resolve) => {
          window.__setKeyboardHeight(height);
          requestAnimationFrame(() => requestAnimationFrame(resolve));
        })""",
        height,
    )


@pytest.mark.parametrize("os_color_scheme", ["dark", "light"])
def test_dark_embed_keeps_area_behind_ios_keyboard_dark(
    page: Page, embedded_chat: ChatSessionContract, os_color_scheme: str
) -> None:
    chat = embedded_chat
    page.emulate_media(color_scheme=os_color_scheme)
    page.goto(f"{chat.base_url}{_HOST_BASE}/c/{chat.session_id}")
    composer = page.get_by_label("Message the agent")
    expect(composer).to_be_visible(timeout=20_000)
    transcript_gutters = [(4, 300), (_VIEWPORT["width"] - 5, 300)]
    assert _bright_pixels(page, transcript_gutters) == {}, "the embed did not render dark"

    composer.tap()
    _set_keyboard_height(page, _KEYBOARD_HEIGHT)
    page.wait_for_function(
        """(visible) => {
          const box = document.querySelector('[aria-label="Message the agent"]')
            ?.getBoundingClientRect();
          return box !== undefined && box.bottom <= visible;
        }""",
        arg=_VISIBLE_HEIGHT,
    )
    assert _bright_pixels(page, _KEYBOARD_AREA) == {}, "light surface behind the open keyboard"

    composer.fill("hello")
    with page.expect_request(
        lambda request: (
            request.method == "POST" and request.url.endswith(f"/{chat.session_id}/events")
        )
    ):
        page.get_by_role("button", name="Send", exact=True).tap()
    expect(composer).to_have_value("")
    # The keyboard frame is still published while UIKit animates the keyboard away.
    assert _bright_pixels(page, _KEYBOARD_AREA) == {}, (
        "light surface behind the keyboard as it closes after sending"
    )
