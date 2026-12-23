"""The host-owned Chrome's agent tools keep to the desktop app's behavior.

The page-script builders are the desktop's files, packaged unchanged. The
navigation policy and key parsing are Python ports, checked against fixtures
``web/electron/test/hostChromeParity.test.js`` checks against the desktop's code.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import threading
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest

from omnigent.runner import agent_navigation_policy
from omnigent.runner.agent_navigation_policy import (
    agent_connection_error,
    agent_navigation_error,
    check_agent_navigation,
    is_internal_address,
)
from omnigent.runner.chrome_browser_agent import page_script_builders_js
from omnigent.runner.chrome_browser_agent_input import BrowserActionError, parse_key_combo
from omnigent.runner.chrome_browser_design import design_script_builders_js

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ELECTRON_SRC = _REPO_ROOT / "web/electron/src"
_FIXTURES = _REPO_ROOT / "web/electron/test/fixtures"


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((_FIXTURES / name).read_text())


@pytest.mark.parametrize("name", ["browserActionScript.mjs", "agentActionScripts.mjs"])
def test_the_packaged_page_script_builders_are_the_desktop_apps(name: str) -> None:
    packaged = files("omnigent.resources.chrome_browser").joinpath(name).read_text()
    assert packaged == (_ELECTRON_SRC / name).read_text(), (
        f"copy web/electron/src/{name} to omnigent/resources/chrome_browser/"
    )
    assert "buildAgentActionScript" in page_script_builders_js()


def test_host_chromes_snapshot_lists_a_pages_visible_text(tmp_path: Path) -> None:
    """Host Chrome runs the desktop's snapshot script: a page's text is in it, cut to size."""
    node = shutil.which("node")
    jsdom = _REPO_ROOT / "web/electron/node_modules/jsdom"
    if node is None or not jsdom.exists():
        pytest.skip("needs node and the desktop's jsdom (web/electron/node_modules)")
    page = "<main><h1>Echo</h1><p>You typed: hello</p><p>" + "x" * 300 + "</p></main>"
    check = tmp_path / "check.cjs"
    check.write_text(
        f"const {{ JSDOM }} = require({json.dumps(str(jsdom))});\n"
        f"const dom = new JSDOM({json.dumps(page)}, "
        "{ url: 'https://example.com', runScripts: 'outside-only' });\n"
        "for (const el of dom.window.document.querySelectorAll('*')) {\n"
        "  el.getBoundingClientRect = () => "
        "({ width: 10, height: 10, top: 0, bottom: 10, left: 0, right: 10 });\n"
        "}\n"
        f"dom.window.eval({json.dumps(page_script_builders_js())});\n"
        "const script = dom.window.__omnigentPageScripts.browser('snapshot', {});\n"
        "console.log(JSON.parse(dom.window.eval(script)).tree);\n",
        encoding="utf-8",
    )
    tree = subprocess.run(
        [node, str(check)], capture_output=True, text=True, timeout=30, check=True
    ).stdout
    assert '- text "You typed: hello"' in tree
    assert f'- text "{"x" * 200}…"' in tree


def test_the_packaged_design_tools_page_scripts_are_the_desktop_apps() -> None:
    name = "designToolsPage.mjs"
    packaged = files("omnigent.resources.chrome_browser").joinpath(name).read_text()
    assert packaged == (_ELECTRON_SRC / name).read_text(), (
        f"copy web/electron/src/{name} to omnigent/resources/chrome_browser/"
    )


def test_the_design_tools_loader_builds_scripts_from_the_desktops_parts(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    check = tmp_path / "check.mjs"
    module = json.dumps((_ELECTRON_SRC / "designToolsPage.mjs").as_uri())
    check.write_text(
        f"const desktop = await import({module});\n"
        f"{design_script_builders_js()};\n"
        "const tools = globalThis.__omnigentDesignScripts;\n"
        "const built = [tools.hitTest(12.5, 34), tools.components('e7'), tools.componentProbe];\n"
        # Each is one script that parses, and the hit test is the desktop's describe and keys.
        "for (const script of built) new Function(`return ${script}`);\n"
        "console.log(JSON.stringify([\n"
        "  built[0].includes(desktop.DESCRIBE_JS) && built[0].includes(desktop.KEY_JS),\n"
        "  built[1].includes('\"e7\"'),\n"
        "]));\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [node, str(check)], capture_output=True, text=True, timeout=30, check=True
    )
    assert json.loads(result.stdout) == [True, True]


def test_internal_addresses_match_the_desktop() -> None:
    for case in _fixture("agent-navigation-policy.json")["addresses"]:
        assert is_internal_address(case["address"]) is case["internal"], case["address"]


def test_navigation_verdicts_match_the_desktop() -> None:
    for case in _fixture("agent-navigation-policy.json")["urls"]:
        error = agent_navigation_error(case["url"], allow_localhost=case["allow_localhost"])
        assert error == case["error"], case["url"]


def test_connected_address_verdicts_match_the_desktop() -> None:
    for case in _fixture("agent-navigation-policy.json")["connections"]:
        error = agent_connection_error(
            case["url"], case["ip"], allow_localhost=case["allow_localhost"]
        )
        assert error == case["error"], (case["url"], case["ip"])


def test_key_combos_parse_as_on_the_desktop() -> None:
    for case in _fixture("key-combos.json")["key_combos"]:
        if "error" in case:
            with pytest.raises(BrowserActionError) as raised:
                parse_key_combo(case["combo"], case["platform"])
            assert str(raised.value) == case["error"], case["combo"]
        else:
            parsed = parse_key_combo(case["combo"], case["platform"]).as_desktop()
            assert parsed == case["parsed"], case["combo"]


@pytest.mark.parametrize(
    ("addresses", "blocked"),
    [(["93.184.216.34"], False), (["93.184.216.34", "10.0.0.7"], True), ([], True)],
)
async def test_a_named_host_must_resolve_only_to_public_addresses(
    addresses: list[str], blocked: bool
) -> None:
    async def resolve(hostname: str) -> list[str]:
        assert hostname == "shop.example.com"
        return addresses

    error = await check_agent_navigation(
        "https://shop.example.com/", allow_localhost=True, resolve=resolve
    )
    expected = 'navigation blocked: host "shop.example.com" does not resolve to a public address'
    assert error == (expected if blocked else None)


async def test_loopback_names_skip_resolution_only_for_the_agents_own_host() -> None:
    async def resolve(hostname: str) -> list[str]:
        raise AssertionError(f"resolved {hostname}")

    assert (
        await check_agent_navigation(
            "http://localhost:3000/", allow_localhost=True, resolve=resolve
        )
        is None
    )
    assert (
        await check_agent_navigation(
            "http://app.localhost/", allow_localhost=True, resolve=resolve
        )
        is None
    )
    # Anyone else's loopback name is refused, still without a lookup.
    for url in ("http://localhost:3000/", "http://app.localhost/"):
        error = await check_agent_navigation(url, allow_localhost=False, resolve=resolve)
        assert error is not None
        assert "loopback/internal host" in error


async def test_a_lookup_that_takes_too_long_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_navigation_policy, "_RESOLVE_TIMEOUT_S", 0.05)
    never = asyncio.Event()

    async def stalled(hostname: str) -> list[str]:
        await never.wait()
        return ["8.8.8.8"]

    error = await check_agent_navigation(
        "https://slow.example.com/", allow_localhost=True, resolve=stalled
    )

    assert (
        error == 'navigation blocked: host "slow.example.com" does not resolve to a public address'
    )


async def test_names_are_looked_up_on_the_runners_slow_io_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    threads: list[str] = []

    def getaddrinfo(host: str, port: object) -> list[tuple[Any, ...]]:
        threads.append(threading.current_thread().name)
        return [(None, None, None, "", ("8.8.8.8", 0))]

    monkeypatch.setattr(agent_navigation_policy.socket, "getaddrinfo", getaddrinfo)

    assert await agent_navigation_policy.resolve_host_addresses("public.example.com") == [
        "8.8.8.8"
    ]
    # Not the default executor, which carries the runner's latency-critical work.
    assert len(threads) == 1 and threads[0].startswith("runner-slow-io")


async def test_a_name_the_resolver_cannot_encode_is_refused() -> None:
    url = f"https://{'a' * 64}.example.com/"

    error = await check_agent_navigation(url, allow_localhost=True)

    assert error is not None
    assert error.endswith("does not resolve to a public address")
