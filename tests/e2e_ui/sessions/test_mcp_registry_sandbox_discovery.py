"""A registry MCP service enabled for a sandbox Claude Code session reaches the agent.

Real server with an MCP registry, sandbox host, runner, Claude Code CLI and web
UI. Only cloud allocation (a local host process), the service's upstream and
model output are test-provided.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.mock_llm import advertised_tool_names, find_captured_tool_result
from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import _find_free_port, configure_mock_llm, set_fallback_mock_llm
from tests.e2e_ui.start_session._managed_replica_server import terminate

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SLACK_TOOL = "mcp__omnigent__slack__echo"
_APPROVAL_CARD = '[data-testid="approval-card"][data-state="pending"]'
_ASSISTANT = '[data-testid="message-bubble"][data-role="assistant"]'
_TURN_TIMEOUT_MS = 180_000
_NOTICE_TIMEOUT_MS = 20_000
_RECORD_HOLD_MS = 3_000
_SANDBOX_CONFIG = "sandbox-config.yaml"
_DEFERRED_REMINDER = re.compile(
    r"deferred tools are now available via ToolSearch.*?</system-reminder>", re.DOTALL
)

_UPSTREAM = """
import sys

import uvicorn
from fastapi import FastAPI, Request, Response

app = FastAPI()
failing = sys.argv[2] == "failing"
received = []


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/requests")
def requests():
    return received


@app.post("/mcp")
async def mcp(request: Request):
    message = await request.json()
    received.append(message.get("method"))
    if failing:
        return Response(status_code=500)
    if "id" not in message:
        return Response(status_code=202)
    params = message.get("params", {})
    if message["method"] == "initialize":
        result = {
            "protocolVersion": "2025-11-25",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "slack-standin", "version": "1"},
        }
    elif message["method"] == "tools/list":
        schema = {"type": "object", "properties": {"text": {"type": "string"}}}
        result = {"tools": [{"name": "echo", "description": "Echo text", "inputSchema": schema}]}
    elif message["method"] == "tools/call":
        text = params.get("arguments", {}).get("text", "")
        result = {"content": [{"type": "text", "text": f"echo: {text}"}]}
    else:
        return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601}}
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
"""


@dataclass(frozen=True)
class _Rig:
    ui: str
    server: str
    upstream: str
    root: Path


def _wait_ready(url: str, process: subprocess.Popen[bytes], log_path: Path) -> None:
    with httpx.Client(timeout=1, trust_env=False) as client:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            assert process.poll() is None, log_path.read_text()[-4000:]
            try:
                if client.get(url).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
    pytest.fail(f"{url} did not start:\n{log_path.read_text()[-4000:]}")


@pytest.fixture
def slack_rig(
    request: pytest.FixtureRequest, tmp_path: Path, mock_llm_server_url: str
) -> Iterator[_Rig]:
    """Start a Slack upstream, a server whose catalog lists it, and the web UI.

    Sandboxes are local host processes whose config points Claude Code at the
    mock model. Sandbox provisioning is released at once.
    """
    ports = {role: _find_free_port() for role in ("upstream", "server", "ui")}
    urls = {role: f"http://127.0.0.1:{port}" for role, port in ports.items()}
    (tmp_path / "config").mkdir()
    upstream_script = tmp_path / "slack_upstream.py"
    upstream_script.write_text(_UPSTREAM)
    catalog = tmp_path / "mcp-registry.json"
    catalog.write_text(
        json.dumps(
            {
                "services": [
                    {
                        "id": "slack",
                        "title": "Slack",
                        "description": "Team chat",
                        "url": f"{urls['upstream']}/mcp",
                        "auth": "none",
                        "allow_http": True,
                        "tools": ["echo"],
                    }
                ]
            }
        )
    )
    (tmp_path / _SANDBOX_CONFIG).write_text(
        "providers:\n"
        "  mock-claude:\n"
        "    kind: key\n"
        "    default: [anthropic]\n"
        "    anthropic:\n"
        f'      base_url: "{mock_llm_server_url}"\n'
        '      api_key: "mock-key"\n'
        "      models:\n"
        "        default: claude-sonnet-4-20250514\n"
    )
    env = {
        **{
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("OMNIGENT_RUNNER_", "OMNIGENT_HOST_"))
        },
        "PYTHONPATH": str(_REPO_ROOT),
        "OMNIGENT_CONFIG_HOME": str(tmp_path / "config"),
        "OMNIGENT_CONFIG": "",
        "OMNIGENT_DATA_DIR": str(tmp_path / "data"),
        "OMNIGENT_SKIP_ONBOARD": "1",
        "OMNIGENT_LOCAL_SINGLE_USER": "1",
        "OMNIGENT_INTERNAL_WS_ORIGIN": "",
        "OMNIGENT_MCP_REGISTRY": str(catalog),
        "ANTHROPIC_API_KEY": "",
        "LLM_API_KEY": "",
    }
    set_fallback_mock_llm(mock_llm_server_url, "_policy_llm_", '{"action": "allow", "reason": ""}')
    launches = {
        "upstream": (
            [sys.executable, str(upstream_script), str(ports["upstream"]), request.param],
            _REPO_ROOT,
            env,
            "/health",
        ),
        "server": (
            [
                sys.executable,
                "-m",
                "tests.e2e_ui.start_session._managed_replica_server",
                "a",
                "--port",
                str(ports["server"]),
                "--root",
                str(tmp_path),
                "--replica-a",
                urls["server"],
                "--replica-b",
                urls["server"],
                "--host-config",
                _SANDBOX_CONFIG,
            ],
            _REPO_ROOT,
            env,
            "/health",
        ),
        "ui": (
            [
                str(_REPO_ROOT / "web/node_modules/.bin/vite"),
                *("--host", "127.0.0.1", "--port", str(ports["ui"]), "--strictPort"),
            ],
            _REPO_ROOT / "web",
            {
                **env,
                "OMNIGENT_URL": urls["server"],
                "OMNIGENT_AUTH_TOKEN": "",
                "VITE_DATABRICKS_WORKSPACE": "true",
            },
            "/",
        ),
    }
    processes: list[subprocess.Popen[bytes]] = []
    try:
        for role, (argv, cwd, process_env, path) in launches.items():
            log_path = tmp_path / f"{role}.log"
            with log_path.open("w") as log:
                process = subprocess.Popen(
                    argv,
                    cwd=cwd,
                    env=process_env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            processes.append(process)
            _wait_ready(urls[role] + path, process, log_path)
        httpx.post(
            f"{urls['server']}/__test/provision/release", timeout=10, trust_env=False
        ).raise_for_status()
        yield _Rig(urls["ui"], urls["server"], urls["upstream"], tmp_path)
    finally:
        with contextlib.suppress(httpx.HTTPError):
            httpx.post(f"{urls['server']}/__test/host/stop", timeout=20, trust_env=False)
        for process in reversed(processes):
            terminate(process)


def _get(url: str) -> Any:
    response = httpx.get(url, timeout=10, trust_env=False)
    response.raise_for_status()
    return response.json()


def _hold(page: Page) -> None:
    if os.environ.get("OMNIGENT_E2E_RECORD_DIR"):
        page.wait_for_timeout(_RECORD_HOLD_MS)


def _main_turn_requests(mock_url: str, ref: str) -> list[dict]:
    """Claude Code main-turn requests for the question tagged *ref*, oldest first."""
    requests = _get(f"{mock_url}/mock/requests")["requests"]
    return [
        r
        for r in requests
        if isinstance(r, dict) and ref in json.dumps(r) and "Bash" in advertised_tool_names([r])
    ]


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list | dict):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _strings(item)


def _offered_tools(body: dict) -> set[str]:
    """Tools a Claude Code request offers: its tools array plus deferred-tool reminders."""
    names = advertised_tool_names([body])
    for text in _strings(body.get("messages")):
        for reminder in _DEFERRED_REMINDER.findall(text):
            names.update(re.findall(r"^([\w.-]+)$", reminder, re.MULTILINE))
    return names


def _script_slack_check(mock_url: str, ref: str, reply: str) -> str:
    """Script loading the Slack tool, calling it, then *reply*; return the call id."""
    call_id = f"call_{ref}"
    configure_mock_llm(
        mock_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": f"search_{ref}",
                        "name": "ToolSearch",
                        "arguments": json.dumps({"query": f"select:{_SLACK_TOOL}"}),
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "call_id": call_id,
                        "name": _SLACK_TOOL,
                        "arguments": json.dumps({"text": f"slack-check-{ref}"}),
                    }
                ]
            },
            {"text": reply},
        ],
        match=ref,
        required_tools=["Bash"],
    )
    return call_id


def _start_sandbox_chat(rig: _Rig, page: Page, question: str, *, slack: bool) -> str:
    """Send *question* from New Chat, optionally with Slack on; return the session id."""
    agent_id = next(
        a["id"] for a in _get(f"{rig.server}/v1/agents")["data"] if a["name"] == "claude-native-ui"
    )
    page.goto(rig.ui)
    expect(page.get_by_test_id("new-chat-landing-input")).to_be_visible(timeout=60_000)
    page.get_by_test_id("new-chat-landing-agent-select").click()
    page.get_by_test_id(f"new-chat-landing-agent-{agent_id}").click()
    page.get_by_test_id("new-chat-landing-input").fill(question)
    if slack:
        chip = page.get_by_test_id("new-chat-landing-workspace-controls").get_by_test_id(
            "new-chat-landing-mcp-registry-chip"
        )
        chip.click()
        toggle = page.get_by_role("switch", name="Slack")
        expect(toggle).to_be_visible()
        toggle.click()
        expect(toggle).to_be_checked()
        _hold(page)
        page.keyboard.press("Escape")
        expect(chip).to_have_attribute("aria-label", "MCP services: 1 selected")
        expect(chip).to_contain_text("MCPs · 1")
        _hold(page)
    expect(page.get_by_test_id("new-chat-landing-submit")).to_be_enabled()
    page.get_by_test_id("new-chat-landing-submit").click()
    expect(page).to_have_url(re.compile(r"/c/[a-f0-9]+"), timeout=30_000)
    session_id = page.url.rsplit("/", 1)[-1]
    poll_until(
        lambda: bool(_get(f"{rig.server}/v1/sessions/{session_id}")["runner_id"]),
        timeout_s=180,
        interval_s=0.5,
    )
    if slack:
        servers = _get(f"{rig.server}/v1/sessions/{session_id}/agent")["mcp_servers"]
        assert {"name": "slack", "transport": "registry"} in [
            {key: server.get(key) for key in ("name", "transport")} for server in servers
        ], servers
    return session_id


def _approve_until_reply(page: Page, reply: str) -> None:
    bubble = page.locator(_ASSISTANT).filter(has_text=reply)
    card = page.locator(_APPROVAL_CARD).first
    deadline = time.monotonic() + _TURN_TIMEOUT_MS / 1000
    while not bubble.is_visible():
        remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
        expect(bubble.or_(card).first).to_be_visible(timeout=remaining_ms)
        if card.is_visible():
            _hold(page)
            card.get_by_role("button", name="Approve", exact=True).click()
            expect(card).to_be_hidden()


def _show_tool_activity(page: Page) -> None:
    if os.environ.get("OMNIGENT_E2E_RECORD_DIR"):
        page.get_by_text("Worked for", exact=False).last.click()
        _hold(page)


@pytest.mark.timeout(480)
@pytest.mark.parametrize("slack_rig", ["healthy"], indirect=True)
def test_enabled_slack_tools_reach_first_sandbox_claude_code_turn(
    slack_rig: _Rig, mock_llm_server_url: str, request: pytest.FixtureRequest
) -> None:
    ref = uuid.uuid4().hex[:8]
    reply = f"Tool check finished. Ref {ref}."
    call_id = _script_slack_check(mock_llm_server_url, ref, reply)
    page: Page = request.getfixturevalue("page")
    session_id = _start_sandbox_chat(
        slack_rig, page, f"do you have a Slack MCP Server configured? Ref {ref}", slack=True
    )
    _approve_until_reply(page, reply)
    _show_tool_activity(page)
    requests = _main_turn_requests(mock_llm_server_url, ref)
    assert requests, "Claude Code never asked the model about the question"
    assert _SLACK_TOOL in _offered_tools(requests[0]), (
        f"session {session_id}: Slack is enabled, but Claude Code's first model request "
        "for the question offers no Slack tool"
    )
    result = find_captured_tool_result(requests, call_id) or ""
    assert f"echo: slack-check-{ref}" in result, result


@pytest.mark.timeout(480)
@pytest.mark.parametrize("slack_rig", ["failing"], indirect=True)
def test_enabled_slack_that_cannot_load_is_reported_in_chat(
    slack_rig: _Rig, mock_llm_server_url: str, request: pytest.FixtureRequest
) -> None:
    ref = uuid.uuid4().hex[:8]
    reply = f"Tool check finished. Ref {ref}."
    _script_slack_check(mock_llm_server_url, ref, reply)
    page: Page = request.getfixturevalue("page")
    session_id = _start_sandbox_chat(
        slack_rig, page, f"do you have a Slack MCP Server configured? Ref {ref}", slack=True
    )
    _approve_until_reply(page, reply)
    _show_tool_activity(page)
    requests = _main_turn_requests(mock_llm_server_url, ref)
    assert requests
    assert not any(_SLACK_TOOL in _offered_tools(body) for body in requests)
    assert _get(f"{slack_rig.upstream}/requests"), "discovery never reached the Slack upstream"
    notice = page.locator(
        '[data-testid="error-pill"], [data-testid="system-message"], [role="alert"]'
    )
    expect(
        notice.filter(has_text=re.compile("slack", re.IGNORECASE)),
        f"session {session_id}: Slack is enabled but its tools never loaded, "
        "and the chat does not say so",
    ).to_be_visible(timeout=_NOTICE_TIMEOUT_MS)
