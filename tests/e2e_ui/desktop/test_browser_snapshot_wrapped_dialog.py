"""Run the desktop's browser_snapshot script in Chromium on dialogs that UI libraries wrap."""

from __future__ import annotations

import html
import json
import re
import subprocess
from pathlib import Path

import pytest
from playwright.sync_api import Page

_REPO_ROOT = Path(__file__).resolve().parents[3]
_BUILD_SNAPSHOT = (
    "const { buildBrowserActionScript } = require('./web/electron/src/browserActionScript.mjs');"
    "process.stdout.write(buildBrowserActionScript('snapshot', {}));"
)
_DIALOG = (
    '<div role="dialog" aria-modal="true" aria-label="Confirm" '
    'style="position:fixed;top:80px;left:80px;width:300px;height:120px;'
    'background:white;visibility:visible">'
    "<button>Confirm change</button></div>"
)
_SHADOW_HOST = (
    '<div id="host" style="width:320px;height:24px"></div>'
    "<script>document.getElementById('host').attachShadow({mode: 'open'}).innerHTML = "
    f"{json.dumps(_DIALOG)};</script>"
)
_WRAPPED_DIALOGS = {
    "no-wrapper": _DIALOG,
    "display-contents": f'<div style="display:contents">{_DIALOG}</div>',
    "zero-height-div": f'<div id="portal">{_DIALOG}</div>',
    "absolute-zero-size": f'<div style="position:absolute;width:0;height:0">{_DIALOG}</div>',
    "visibility-hidden-parent": f'<div style="visibility:hidden">{_DIALOG}</div>',
    "open-shadow-root": _SHADOW_HOST,
    "same-origin-iframe": (
        f'<iframe srcdoc="{html.escape(_DIALOG)}" style="width:520px;height:260px"></iframe>'
    ),
}


@pytest.fixture(scope="module")
def snapshot_script() -> str:
    """The snapshot script the desktop main process injects for browser_snapshot."""
    return subprocess.run(
        ["node", "-e", _BUILD_SNAPSHOT],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    ).stdout


@pytest.mark.parametrize("wrapper", list(_WRAPPED_DIALOGS))
def test_snapshot_lists_visible_dialog_whatever_wraps_it(
    page: Page, snapshot_script: str, wrapper: str
) -> None:
    """An open dialog the user can see, and its button, are in the agent's snapshot."""
    page.set_viewport_size({"width": 900, "height": 520})
    body = f"<main><button>Open</button></main>{_WRAPPED_DIALOGS[wrapper]}"
    page.route(
        "http://snapshot-fixture.test/page",
        lambda route: route.fulfill(content_type="text/html", body=f"<body>{body}</body>"),
    )
    page.goto("http://snapshot-fixture.test/page")
    frame = page.frame_locator("iframe") if wrapper == "same-origin-iframe" else page
    frame.get_by_role("button", name="Confirm change").click(trial=True)

    tree = json.loads(page.evaluate(snapshot_script))["tree"]

    assert 'dialog "Confirm"' in tree and 'button "Confirm change"' in tree, tree


def _agent_scripts(*steps: tuple[str, dict[str, object]]) -> list[str]:
    """Page scripts the desktop's trusted input runs for agent actions.

    Built in one process, as one app run builds them, so the steps' slot keys match.
    """
    build = (
        "const { buildAgentActionScript } = require('./web/electron/src/agentActionScripts.mjs');"
        "const steps = JSON.parse(process.argv[1]);"
        "const scripts = steps.map(([action, args]) => buildAgentActionScript(action, args));"
        "process.stdout.write(JSON.stringify(scripts));"
    )
    return json.loads(
        subprocess.run(
            ["node", "-e", build, json.dumps(steps)],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        ).stdout
    )


def _run_on_listed(page: Page, snapshot: dict[str, str], line: str, script: str) -> object:
    """Run `script` on the element the snapshot lists as `line`, pinned as the desktop pins it."""
    ref = re.search(re.escape(line) + r" \[ref=(\d+)\]", snapshot["tree"])
    assert ref, snapshot["tree"]
    [pin] = _agent_scripts(("pin", {"ref": int(ref[1]), "snapshot_id": snapshot["snapshot_id"]}))
    cdp = page.context.new_cdp_session(page)
    node = cdp.send("Runtime.evaluate", {"expression": pin, "returnByValue": False})
    result = cdp.send(
        "Runtime.callFunctionOn",
        {
            "objectId": node["result"]["objectId"],
            "functionDeclaration": f"async function () {{ return {script}; }}",
            "awaitPromise": True,
            "returnByValue": True,
        },
    )
    assert "exceptionDetails" not in result, result
    return json.loads(result["result"]["value"])


def _open_fixture_page(page: Page, body: str) -> None:
    page.route(
        "http://snapshot-fixture.test/page",
        lambda route: route.fulfill(content_type="text/html", body=f"<body>{body}</body>"),
    )
    page.goto("http://snapshot-fixture.test/page")


_COUNTED_CLICK = 'onclick="top.clicks = (top.clicks || 0) + 1"'
_DIALOG_BOX = 'style="position:fixed;top:60px;left:60px;width:300px;height:140px;background:white"'
_LABELLED_DIALOG = (
    f'<div role="dialog" aria-labelledby="title" {_DIALOG_BOX}>'
    f'<h2 id="title">Confirm</h2><button {_COUNTED_CLICK}>Confirm change</button></div>'
)
_SLOTTED_SHADOW = f"<button style=padding:8px {_COUNTED_CLICK}><slot></slot></button>"
_FRAME_BOX = "border:6px solid;padding:10px;width:300px;height:220px"
_CLICK_TARGETS = {
    "open-shadow-root": (
        '<div id="host" style="width:320px;height:24px"></div>'
        "<script>document.getElementById('host').attachShadow({mode: 'open'}).innerHTML = "
        f"{json.dumps(_LABELLED_DIALOG)};</script>"
    ),
    "slotted-label": (
        f'<div role="dialog" aria-label="Confirm" {_DIALOG_BOX}>'
        "<confirm-button>Confirm change</confirm-button></div>"
        "<script>customElements.define('confirm-button', class extends HTMLElement {"
        " constructor() { super();"
        f" this.attachShadow({{mode: 'open'}}).innerHTML = {json.dumps(_SLOTTED_SHADOW)}; }}"
        " });</script>"
    ),
    "bordered-iframe": (
        f'<iframe srcdoc="{html.escape(_LABELLED_DIALOG)}" '
        'style="margin-left:40px;border:6px solid;padding:10px;width:420px;height:260px"></iframe>'
    ),
    "scaled-iframe": (
        f'<iframe srcdoc="{html.escape(_LABELLED_DIALOG)}" '
        f'style="transform:scale(1.5);transform-origin:0 0;{_FRAME_BOX}"></iframe>'
    ),
    "zoomed-iframe": (
        f'<iframe srcdoc="{html.escape(_LABELLED_DIALOG)}" style="zoom:1.5;{_FRAME_BOX}"></iframe>'
    ),
    "labelled-in-shadow-tree": (
        f'<div role="dialog" aria-label="Confirm" {_DIALOG_BOX}>'
        f'<confirm-control role="button" {_COUNTED_CLICK}>Unshown text</confirm-control></div>'
        "<script>document.querySelector('confirm-control').attachShadow({mode: 'open'})"
        ".innerHTML = '<span style=padding:8px>Confirm change</span>';</script>"
    ),
}


@pytest.mark.parametrize("target", list(_CLICK_TARGETS))
def test_trusted_click_presses_listed_button_inside_shadow_root_or_frame(
    page: Page, snapshot_script: str, target: str
) -> None:
    """A real mouse click at the point the desktop locates for a listed button presses it."""
    page.set_viewport_size({"width": 900, "height": 520})
    # An element elsewhere with the same id must not name a dialog in another tree.
    page_body = '<p id="title">Elsewhere</p><main><button>Open</button></main>'
    _open_fixture_page(page, page_body + _CLICK_TARGETS[target])
    frame = page.frame_locator("iframe") if target.endswith("iframe") else page
    # Not a trial click: Playwright's own aim misses in a zoomed frame.
    frame.get_by_role("button", name="Confirm change").wait_for()
    snapshot = json.loads(page.evaluate(snapshot_script))
    assert 'dialog "Confirm"' in snapshot["tree"], snapshot["tree"]

    [locate] = _agent_scripts(("locate", {"pinned": True, "scroll": "center"}))
    point = _run_on_listed(page, snapshot, 'button "Confirm change"', locate)
    assert point["inView"] and point["covered"] is None, point
    page.mouse.click(point["x"], point["y"])

    assert page.evaluate("window.clicks") == 1


def _in_shadow_root_and_frame(content: str) -> dict[str, str]:
    """Fixture bodies that show `content` in an open shadow root and in a bordered iframe."""
    return {
        "open-shadow-root": (
            '<div id="host"></div>'
            "<script>document.getElementById('host').attachShadow({mode: 'open'}).innerHTML = "
            f"{json.dumps(content)};</script>"
        ),
        "bordered-iframe": (
            f'<iframe srcdoc="{html.escape(content)}" style="{_FRAME_BOX}"></iframe>'
        ),
    }


_TYPE_TARGETS = {
    **_in_shadow_root_and_frame('<input aria-label="Name" value="Old">'),
    "editable-in-iframe": (
        '<iframe srcdoc="<div role=textbox aria-label=Name contenteditable>Old</div>"></iframe>'
    ),
}
_TYPE_LINES = {"editable-in-iframe": 'textbox "Name"'}


@pytest.mark.parametrize("target", list(_TYPE_TARGETS))
def test_trusted_typing_replaces_listed_field_inside_shadow_root_or_frame(
    page: Page, snapshot_script: str, target: str
) -> None:
    """Text the desktop types into a listed field in a shadow root or frame replaces its text."""
    _open_fixture_page(page, _TYPE_TARGETS[target])
    field = (page.frame_locator("iframe") if target.endswith("iframe") else page).get_by_role(
        "textbox", name="Name"
    )
    field.click(trial=True)
    prepare, confirm = _agent_scripts(
        ("type_prepare", {"pinned": True, "text": "Ada"}), ("type_confirm", {})
    )
    snapshot = json.loads(page.evaluate(snapshot_script))

    line = _TYPE_LINES.get(target, 'textbox "Name" [value="Old"]')
    assert _run_on_listed(page, snapshot, line, prepare) == {"mode": "insert"}
    assert json.loads(page.evaluate(confirm)) == {"ok": True}
    page.keyboard.insert_text("Ada")

    assert field.evaluate("node => node.value ?? node.textContent") == "Ada"


_CHECK_TARGETS = _in_shadow_root_and_frame('<input type="checkbox" aria-label="Agree">')


@pytest.mark.parametrize("target", list(_CHECK_TARGETS))
def test_trusted_click_checks_listed_box_inside_shadow_root_or_frame(
    page: Page, snapshot_script: str, target: str
) -> None:
    """A real mouse click where the desktop's check step aims checks a listed box."""
    _open_fixture_page(page, _CHECK_TARGETS[target])
    box = (page.frame_locator("iframe") if target.endswith("iframe") else page).get_by_role(
        "checkbox", name="Agree"
    )
    box.click(trial=True)
    snapshot = json.loads(page.evaluate(snapshot_script))

    [check] = _agent_scripts(("check_target", {"pinned": True, "checked": True}))
    point = _run_on_listed(page, snapshot, 'checkbox "Agree" [unchecked]', check)
    page.mouse.click(point["x"], point["y"])

    assert box.is_checked()


_HIDDEN_BUTTON = "<button>Hidden action</button>"
_UNSEEN_BUTTONS = {
    "collapsed-menu": f'<div style="height:0;overflow:hidden">{_HIDDEN_BUTTON}</div>',
    "closed-details": f"<details><summary>More</summary>{_HIDDEN_BUTTON}</details>",
    "visibility-hidden": f'<div style="visibility:hidden">{_HIDDEN_BUTTON}</div>',
    "transparent": f'<div style="opacity:0">{_HIDDEN_BUTTON}</div>',
    "unslotted-child": (
        f'<div id="host">{_HIDDEN_BUTTON}</div>'
        "<script>document.getElementById('host').attachShadow({mode: 'open'}).innerHTML = "
        "'<p>No slot</p>';</script>"
    ),
    "hidden-iframe": (
        f'<iframe style="visibility:hidden" srcdoc="{html.escape(_HIDDEN_BUTTON)}"></iframe>'
    ),
}


@pytest.mark.parametrize("wrapper", list(_UNSEEN_BUTTONS))
def test_snapshot_leaves_out_controls_the_user_cannot_see(
    page: Page, snapshot_script: str, wrapper: str
) -> None:
    """Looking inside zero-size, hidden, shadow and frame boxes still skips what isn't shown."""
    _open_fixture_page(page, f"<main><button>Open</button></main>{_UNSEEN_BUTTONS[wrapper]}")
    page.get_by_role("button", name="Open").click(trial=True)

    tree = json.loads(page.evaluate(snapshot_script))["tree"]

    assert 'button "Open"' in tree and "Hidden action" not in tree, tree
