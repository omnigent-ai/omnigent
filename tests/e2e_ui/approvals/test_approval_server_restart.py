"""E2E coverage for approving a policy-gated turn after a server restart."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from playwright.sync_api import Page, Response, expect

from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import (
    _create_bundled_session,
    _ensure_runner_online,
    _server_state,
    configure_mock_llm,
    set_fallback_mock_llm,
)

_APPROVAL_CARD = '[data-testid="approval-card"]'
_COMMAND = "printf approval-resumed"
_OUTPUT = "approval-resumed"
_FINAL_REPLY = "Approval resumed after restart."
_PROMPT = "Run the approval-gated command."
_INBOX_ITEM = '[data-testid="inbox-item"]'
_INBOX_EMPTY = re.compile(r"^Nothing waiting (on you|in the loaded items)$")
_BADGE = re.compile(r"inbox items? waiting")

_AGENT_YAML = """\
spec_version: 1
name: approval_restart_probe
prompt: |
  Run the requested command with sys_os_shell. After the tool returns, reply
  with one short sentence.

executor:
  model: {model}
  config:
    harness: openai-agents
  auth:
    type: api_key
    api_key: mock-key
    base_url: {mock_base_url}

os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: none

guardrails:
  ask_timeout: 300
  policies:
    require_os_approval:
      type: function
      function: omnigent.policies.builtins.safety.ask_on_os_tools
"""

_EXTERNAL_MCP_AGENT_YAML = """\
spec_version: 1
name: external_elicitation_restart_probe
prompt: |
  Call elicitation_probe__deploy when asked to deploy. After it returns, reply
  with one short sentence.

executor:
  model: {model}
  config:
    harness: openai-agents
  auth:
    type: api_key
    api_key: mock-key
    base_url: {mock_base_url}

tools:
  elicitation_probe:
    type: mcp
    command: {python}
    args:
      - {fixture}
    env:
      ELICITATION_INVOCATION_FILE: {invocation_file}
"""


def _pending_elicitations(base_url: str, session_id: str) -> list[dict]:
    response = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
    response.raise_for_status()
    return response.json().get("pending_elicitations") or []


def _runner_offline(base_url: str, session_id: str) -> bool:
    response = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
    response.raise_for_status()
    return response.json().get("runner_online") is False


def _listed_pending_count(base_url: str, session_id: str) -> object:
    response = httpx.get(
        f"{base_url}/v1/sessions", params={"limit": 100, "visibility": "all"}, timeout=10.0
    )
    response.raise_for_status()
    row = next((r for r in response.json()["data"] if r["id"] == session_id), {})
    return row.get("pending_elicitations_count")


def _shell_outputs(base_url: str, session_id: str) -> list[str]:
    response = httpx.get(
        f"{base_url}/v1/sessions/{session_id}/items",
        params={"limit": 200},
        timeout=10.0,
    )
    response.raise_for_status()
    items = response.json()["data"]
    call_ids = {
        item.get("call_id") or (item.get("data") or {}).get("call_id")
        for item in items
        if item.get("type") == "function_call"
        and (item.get("name") or (item.get("data") or {}).get("name")) == "sys_os_shell"
    }
    return [
        str(item.get("output") or (item.get("data") or {}).get("output") or "")
        for item in items
        if item.get("type") == "function_call_output"
        and (item.get("call_id") or (item.get("data") or {}).get("call_id")) in call_ids
    ]


def _wait_for_shell_output(base_url: str, session_id: str, timeout_s: float = 30.0) -> list[str]:
    deadline = time.monotonic() + timeout_s
    outputs: list[str] = []
    while time.monotonic() < deadline:
        outputs = _shell_outputs(base_url, session_id)
        if any(_OUTPUT in output for output in outputs):
            return outputs
        time.sleep(0.25)
    return outputs


def _tool_outputs(base_url: str, session_id: str, tool_name: str) -> list[str]:
    """Return persisted outputs for calls to *tool_name*."""
    response = httpx.get(
        f"{base_url}/v1/sessions/{session_id}/items",
        params={"limit": 200},
        timeout=10.0,
    )
    response.raise_for_status()
    items = response.json()["data"]
    call_ids = {
        item.get("call_id") or (item.get("data") or {}).get("call_id")
        for item in items
        if item.get("type") == "function_call"
        and (item.get("name") or (item.get("data") or {}).get("name")) == tool_name
    }
    return [
        str(item.get("output") or (item.get("data") or {}).get("output") or "")
        for item in items
        if item.get("type") == "function_call_output"
        and (item.get("call_id") or (item.get("data") or {}).get("call_id")) in call_ids
    ]


@pytest.mark.timeout(300)
def test_pending_approval_can_be_approved_after_server_restart(
    page: Page,
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """A server-only restart must not strand a runner's approval-gated turn."""
    respawned_runner = _ensure_runner_online(live_server, tmp_path_factory)
    restart = _server_state.get("restart_server")
    if not callable(restart):
        pytest.skip("requires the locally spawned restartable server")
    restart_server = cast("Callable[[], None]", restart)
    runner_pid = int(cast(int, _server_state["runner_pid"]))
    server_pid = int(cast(int, _server_state["pid"]))
    runner_id = str(_server_state["runner_id"])

    model = f"approval-restart-{uuid.uuid4().hex[:8]}"
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": "call_approval_restart",
                        "name": "sys_os_shell",
                        "arguments": json.dumps({"command": _COMMAND}),
                    }
                ]
            }
        ],
        key=model,
    )
    set_fallback_mock_llm(mock_llm_server_url, model, _FINAL_REPLY)

    session_id = _create_bundled_session(
        live_server,
        runner_id,
        _AGENT_YAML.format(
            model=model,
            mock_base_url=json.dumps(f"{mock_llm_server_url}/v1"),
        ),
    )
    try:
        page.goto(f"{live_server}/c/{session_id}")
        composer = page.get_by_placeholder("Send a message…")
        expect(composer).to_be_visible(timeout=30_000)
        composer.fill(_PROMPT)
        page.get_by_role("button", name="Send", exact=True).click()

        card = page.locator(f'{_APPROVAL_CARD}[data-state="pending"]').first
        expect(card).to_be_visible(timeout=120_000)
        assert _pending_elicitations(live_server, session_id)

        restart_server()
        assert int(cast(int, _server_state["pid"])) != server_pid
        assert int(cast(int, _server_state["runner_pid"])) == runner_pid
        os.kill(runner_pid, 0)

        page.reload()
        recovered_card = page.locator(f'{_APPROVAL_CARD}[data-state="pending"]').first
        try:
            expect(recovered_card).to_be_visible(timeout=30_000)
        except AssertionError as exc:
            raise AssertionError(
                "the server restarted while the runner stayed alive, but no "
                "answerable approval was recovered; "
                f"pending={_pending_elicitations(live_server, session_id)!r}, "
                f"tool_outputs={_shell_outputs(live_server, session_id)!r}"
            ) from exc
        assert not _shell_outputs(live_server, session_id), (
            "the command ran before the user approved the replayed request"
        )
        recovered_card.get_by_role("button", name="Approve", exact=True).click()

        expect(page.get_by_text(_FINAL_REPLY, exact=True)).to_be_visible(timeout=120_000)
        outputs = _wait_for_shell_output(live_server, session_id)
        assert any(_OUTPUT in output for output in outputs), (
            "the approval card was clickable, but the parked tool call did not resume: "
            f"outputs={outputs!r}"
        )
        assert not _pending_elicitations(live_server, session_id)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        if respawned_runner is not None:
            respawned_runner.terminate()
            try:
                respawned_runner.wait(timeout=5)
            except subprocess.TimeoutExpired:
                respawned_runner.kill()
                respawned_runner.wait(timeout=5)


@pytest.mark.timeout(300)
def test_external_mcp_elicitation_can_be_answered_after_server_restart(
    page: Page,
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    tmp_path: Path,
) -> None:
    """A server restart must preserve an in-flight external MCP question."""
    respawned_runner = _ensure_runner_online(live_server, tmp_path_factory)
    restart = _server_state.get("restart_server")
    if not callable(restart):
        pytest.skip("requires the locally spawned restartable server")
    restart_server = cast("Callable[[], None]", restart)
    runner_pid = int(cast(int, _server_state["runner_pid"]))
    server_pid = int(cast(int, _server_state["pid"]))
    runner_id = str(_server_state["runner_id"])
    invocation_file = tmp_path / "deploy-invocations.txt"

    model = f"external-elicit-restart-{uuid.uuid4().hex[:8]}"
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": "call_external_elicitation_restart",
                        "name": "elicitation_probe__deploy",
                        "arguments": "{}",
                    }
                ]
            }
        ],
        key=model,
    )
    final_reply = "External elicitation resumed after restart."
    set_fallback_mock_llm(mock_llm_server_url, model, final_reply)

    fixture = Path(__file__).parents[2] / "tools" / "fixtures" / "elicitation_enum_mcp_server.py"
    session_id = _create_bundled_session(
        live_server,
        runner_id,
        _EXTERNAL_MCP_AGENT_YAML.format(
            model=model,
            mock_base_url=json.dumps(f"{mock_llm_server_url}/v1"),
            python=json.dumps(sys.executable),
            fixture=json.dumps(str(fixture)),
            invocation_file=json.dumps(str(invocation_file)),
        ),
    )
    try:
        page.goto(f"{live_server}/c/{session_id}")
        composer = page.get_by_placeholder("Send a message…")
        expect(composer).to_be_visible(timeout=30_000)
        composer.fill("Deploy and use the environment I select.")
        page.get_by_role("button", name="Send", exact=True).click()

        card = page.locator(f'{_APPROVAL_CARD}[data-state="pending"]').first
        try:
            expect(card).to_be_visible(timeout=60_000)
        except AssertionError as exc:
            snapshot = httpx.get(f"{live_server}/v1/sessions/{session_id}", timeout=10.0).json()
            items = httpx.get(
                f"{live_server}/v1/sessions/{session_id}/items",
                params={"limit": 200},
                timeout=10.0,
            ).json()
            raise AssertionError(
                f"external MCP elicitation never appeared; snapshot={snapshot!r}, items={items!r}"
            ) from exc
        assert invocation_file.read_text(encoding="utf-8").splitlines() == ["deploy"]

        restart_server()
        assert int(cast(int, _server_state["pid"])) != server_pid
        assert int(cast(int, _server_state["runner_pid"])) == runner_pid
        os.kill(runner_pid, 0)

        page.reload()
        recovered_card = page.locator(f'{_APPROVAL_CARD}[data-state="pending"]').first
        expect(recovered_card).to_be_visible(timeout=30_000)
        assert invocation_file.read_text(encoding="utf-8").splitlines() == ["deploy"], (
            "recovering the prompt replayed an external tool that may already have side effects"
        )
        recovered_card.get_by_role("button", name="prod", exact=True).click()

        expect(page.get_by_text(final_reply, exact=True).last).to_be_visible(timeout=120_000)
        outputs = _tool_outputs(live_server, session_id, "elicitation_probe__deploy")
        assert any("elicit_answer:prod" in output for output in outputs), outputs
        assert invocation_file.read_text(encoding="utf-8").splitlines() == ["deploy"]
        assert not _pending_elicitations(live_server, session_id)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        if respawned_runner is not None:
            respawned_runner.terminate()
            try:
                respawned_runner.wait(timeout=5)
            except subprocess.TimeoutExpired:
                respawned_runner.kill()
                respawned_runner.wait(timeout=5)


@pytest.mark.timeout(480)
def test_inbox_badge_clears_when_runner_dies_before_server_restart(
    request: pytest.FixtureRequest,
    live_server: str,
    mock_llm_server_url: str,
    _recover_shared_runner: Callable[[], None],
) -> None:
    """The Inbox badge and Needs response tag must not count a prompt the Inbox cannot list."""
    _recover_shared_runner()
    restart_server = _server_state.get("restart_server")
    if not callable(restart_server):
        pytest.skip("requires the locally spawned restartable server")
    runner_id = str(_server_state["runner_id"])

    model = f"inbox-badge-{uuid.uuid4().hex[:8]}"
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": "call_inbox_badge",
                        "name": "sys_os_shell",
                        "arguments": json.dumps({"command": _COMMAND}),
                    }
                ]
            }
        ],
        key=model,
    )
    set_fallback_mock_llm(mock_llm_server_url, model, _FINAL_REPLY)
    agent_yaml = _AGENT_YAML.format(
        model=model, mock_base_url=json.dumps(f"{mock_llm_server_url}/v1")
    )
    session_id = _create_bundled_session(live_server, runner_id, agent_yaml)
    other_session_id = _create_bundled_session(live_server, runner_id, agent_yaml)
    page = cast("Page", request.getfixturevalue("page"))
    badge = page.get_by_test_id("inbox-button").get_by_label(_BADGE)
    needs_response_tag = (
        page.locator("li")
        .filter(has=page.locator(f'a[href="/c/{session_id}"]'))
        .locator('[data-testid="session-state-badge"][data-state="awaiting"]')
    )
    other_row = page.locator("li").filter(has=page.locator(f'a[href="/c/{other_session_id}"]'))
    inbox_items = page.locator(_INBOX_ITEM)
    empty_state = page.get_by_text(_INBOX_EMPTY)
    try:
        page.goto(f"{live_server}/c/{session_id}")
        composer = page.get_by_label("Message the agent")
        expect(composer).to_be_visible(timeout=30_000)
        composer.fill(_PROMPT)
        page.get_by_role("button", name="Send", exact=True).click()
        expect(page.locator(f'{_APPROVAL_CARD}[data-state="pending"]').first).to_be_visible(
            timeout=120_000
        )
        page.get_by_test_id("inbox-button").click()
        expect(inbox_items).to_have_count(1, timeout=30_000)
        expect(badge).to_have_accessible_name("1 inbox item waiting")
        expect(needs_response_tag).to_be_visible()

        os.kill(int(cast(int, _server_state["runner_pid"])), signal.SIGKILL)
        # Until the server records the disconnect, a restart treats the runner as reconnecting.
        poll_until(lambda: _runner_offline(live_server, session_id), timeout_s=120.0)
        restart_server(require_runner=False)
        page.reload()
        expect(inbox_items.first.or_(empty_state)).to_be_visible(timeout=60_000)

        timeline: list[tuple[float, bool, bool, int, bool]] = []
        list_reads: list[float] = []
        started = time.monotonic()

        def record_list_read(response: Response) -> None:
            url = urlparse(response.url)
            if (
                response.request.method == "GET"
                and url.path == "/v1/sessions"
                and "pinned" not in parse_qs(url.query)
                and response.ok
            ):
                list_reads.append(round(time.monotonic() - started, 1))

        page.on("response", record_list_read)
        mismatch_since: float | None = None
        rename_started_at: float | None = None
        renamed_at: float | None = None
        while time.monotonic() - started < 150.0:
            # The sidebar re-reads the list only on a stream frame a minute after its last read.
            if renamed_at is None and time.monotonic() - started >= 65.0:
                rename_started_at = round(time.monotonic() - started, 1)
                other_row.hover()
                other_row.get_by_test_id("conversation-actions").click()
                page.get_by_test_id("rename-conversation").click()
                title_input = page.get_by_test_id("rename-conversation-input")
                title_input.fill("Renamed while the Inbox is open")
                title_input.press("Enter")
                expect(other_row).to_contain_text("Renamed while the Inbox is open")
                renamed_at = round(time.monotonic() - started, 1)
            badge_shown = badge.is_visible()
            tag_shown = needs_response_tag.is_visible()
            listed = inbox_items.count()
            empty = empty_state.is_visible()
            if not timeline or timeline[-1][1:] != (badge_shown, tag_shown, listed, empty):
                elapsed = round(time.monotonic() - started, 1)
                timeline.append((elapsed, badge_shown, tag_shown, listed, empty))
            if (badge_shown or tag_shown) and empty and listed == 0:
                mismatch_since = mismatch_since or time.monotonic()
                if time.monotonic() - mismatch_since >= 10.0:
                    raise AssertionError(
                        "the Inbox stayed empty for 10s while the sidebar counted a pending "
                        f"prompt: list_count={_listed_pending_count(live_server, session_id)!r}, "
                        f"snapshot_pending={_pending_elicitations(live_server, session_id)!r}, "
                        f"other_session_renamed_at={renamed_at!r}, "
                        "timeline (s, badge, needs_response, items, empty)="
                        f"{timeline!r}"
                    )
            else:
                mismatch_since = None
            page.wait_for_timeout(500)
        assert rename_started_at is not None
        assert any(read > rename_started_at for read in list_reads), (
            f"the sidebar did not re-read the session list after the rename: {list_reads!r}"
        )
        expect(empty_state).to_be_visible()
        expect(inbox_items).to_have_count(0)
        expect(badge).to_be_hidden()
        expect(needs_response_tag).to_be_hidden()
    finally:
        # End any recording on the observed state rather than on cleanup.
        page.close()
        try:
            httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
            httpx.delete(f"{live_server}/v1/sessions/{other_session_id}", timeout=10.0)
        finally:
            _recover_shared_runner()
