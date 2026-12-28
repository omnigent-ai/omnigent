"""E2E: the Antigravity SDK brain must surface a run_command approval, not a fatal deny.

Polly asks for shell work through a real ``omnigent host``; Approve runs it, Reject does not."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import json
import os
import re
import shutil
import tempfile
import threading
import uuid
from collections.abc import Coroutine, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.async_api import async_playwright, expect

from omnigent.onboarding.antigravity_auth import antigravity_sdk_installed
from tests._helpers.compat import runner_executable
from tests._helpers.host import isolated_host
from tests._helpers.polling import poll_until

_POLLY_AGENT_NAME = "polly"
_PROMPT = "create a file and run ls, then delete it"
_REPLY_AFTER_TOOL = "The directory listing is above."
# The SDK refuses to start without a Gemini-shaped key; this one only ever reaches the mock.
_FAKE_GEMINI_KEY = "AIzaSyOmnigentE2eFakeKey00000000000000000"

_HOST_ONLINE_TIMEOUT_S = 180.0
_SESSION_URL_TIMEOUT_MS = 90_000
_TURN_OUTCOME_TIMEOUT_MS = 240_000
_TURN_SETTLED_TIMEOUT_S = 120.0
_VIEWPORT = {"width": 1280, "height": 720}

_APPROVAL_CARD = '[data-testid="approval-card"]'
_PENDING_CARD = f'{_APPROVAL_CARD}[data-state="pending"]'
_RESPONDED_CARD = f'{_APPROVAL_CARD}[data-state="responded"]'
_ERROR_PILL = '[data-testid="error-pill"]'
_ASSISTANT_BUBBLE = '[data-testid="message-bubble"][data-role="assistant"]'

pytestmark = pytest.mark.skipif(
    not antigravity_sdk_installed(),
    reason="google-antigravity is not installed (pip install 'omnigent[antigravity]')",
)


def _run_in_fresh_loop(coro: Coroutine[Any, Any, None]) -> None:
    """Run *coro* to completion in a dedicated thread with its own event loop."""
    captured: dict[str, BaseException] = {}

    def _worker() -> None:
        try:
            asyncio.run(coro)
        except BaseException as exc:  # relayed to the test thread, which re-raises it
            captured["error"] = exc

    thread = threading.Thread(target=_worker)
    thread.start()
    thread.join()
    if "error" in captured:
        raise captured["error"]


class _MockGemini:
    """Gemini ``streamGenerateContent`` mock whose first model turn calls ``run_command``.

    The proposed command creates ``marker`` in the workspace, so a run is visible on disk."""

    def __init__(self, workspace: str) -> None:
        self.requests: list[dict[str, Any]] = []
        self.marker = "omnigent-run-command-marker"
        self._workspace = workspace
        self._lock = threading.Lock()
        mock = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                with mock._lock:
                    mock.requests.append(body)
                    index = len(mock.requests)
                payload = mock._respond(self.path, body, index)
                self.send_response(200)
                content_type = (
                    "text/event-stream" if "alt=sse" in self.path else "application/json"
                )
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: Any) -> None:
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def _respond(self, path: str, body: dict[str, Any], index: int) -> bytes:
        if ":countTokens" in path:
            return json.dumps({"totalTokens": 16}).encode()
        contents = body.get("contents") or []
        last_parts = (contents[-1].get("parts") if contents else None) or []
        if any("functionResponse" in part for part in last_parts):
            parts: list[dict[str, Any]] = [{"text": _REPLY_AFTER_TOOL}]
        else:
            parts = [
                {
                    "functionCall": {
                        "name": "run_command",
                        "args": {
                            "CommandLine": f"touch {self.marker} && ls",
                            "Cwd": self._workspace,
                            "Blocking": True,
                            "SafeToAutoRun": False,
                        },
                    }
                }
            ]
        chunk = {
            "candidates": [
                {"content": {"role": "model", "parts": parts}, "finishReason": "STOP", "index": 0}
            ],
            "usageMetadata": {
                "promptTokenCount": 32,
                "candidatesTokenCount": 8,
                "totalTokenCount": 40,
            },
            "modelVersion": "gemini-2.5-flash",
            "responseId": f"e2e-{index}",
        }
        data = json.dumps(chunk).encode()
        if "alt=sse" in path:
            return b"data: " + data + b"\r\n\r\n"
        return data

    def run_command_outcomes(self, start: int = 0) -> list[str]:
        """The ``run_command`` function responses the SDK relayed back to the model."""
        outcomes: list[str] = []
        with self._lock:
            bodies = list(self.requests[start:])
        for body in bodies:
            for content in body.get("contents") or []:
                for part in content.get("parts") or []:
                    response = part.get("functionResponse")
                    if response and response.get("name") == "run_command":
                        outcomes.append(json.dumps(response.get("response")))
        return outcomes

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture(scope="module")
def antigravity_sdk_host(
    live_server: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[dict[str, Any]]:
    """A real ``omnigent host`` whose Antigravity SDK talks to the local mock Gemini."""
    # The SDK's harness rejects a workspace under a hidden (dotted) directory.
    workspace = Path(tempfile.mkdtemp(prefix="omnigent-agy-sdk-workspace-"))
    mock = _MockGemini(str(workspace))
    base_env = {
        "PATH": os.environ["PATH"],
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
    }
    try:
        with (
            httpx.Client(base_url=live_server, trust_env=False, timeout=30.0) as client,
            isolated_host(
                tmp_path_factory.mktemp("antigravity_sdk_host"),
                live_server,
                env={"GEMINI_API_KEY": _FAKE_GEMINI_KEY, "GOOGLE_GEMINI_BASE_URL": mock.url},
                base_env=base_env,
                name=f"agy-sdk-{uuid.uuid4().hex[:8]}",
                command=[
                    runner_executable(),
                    "-m",
                    "omnigent",
                    "host",
                    "--server",
                    live_server,
                    "--non-interactive",
                ],
            ) as host,
        ):
            host.wait_online(client, timeout=_HOST_ONLINE_TIMEOUT_S, poll_interval=1)
            yield {
                "host_id": host.host_id,
                "workspace": str(workspace),
                "mock": mock,
                "log_path": host.log_path,
            }
    finally:
        mock.close()
        shutil.rmtree(workspace, ignore_errors=True)


def _session_status(base_url: str, session_id: str) -> str | None:
    response = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
    response.raise_for_status()
    return response.json().get("status")


def _builtin_polly_id(base_url: str) -> str:
    """The id of the server-seeded Polly the picker lists under **Agents**."""
    agents = httpx.get(f"{base_url}/v1/agents", timeout=10.0).json().get("data", [])
    polly = next((a for a in agents if a.get("name") == _POLLY_AGENT_NAME), None)
    assert polly is not None, f"the server did not seed the built-in {_POLLY_AGENT_NAME} agent"
    return str(polly["id"])


async def _reveal_agent_row(page: Any, agent_id: str) -> Any:
    picker = page.get_by_test_id("new-chat-landing-agent-select")
    await expect(picker).to_be_enabled(timeout=30_000)
    await picker.click()
    await expect(page.get_by_role("menu").first).to_be_visible()
    row = page.get_by_test_id(f"new-chat-landing-agent-{agent_id}")
    if await row.count() == 0:
        custom = page.get_by_test_id("new-chat-landing-custom-agents")
        if await custom.count() > 0:
            await custom.hover()
    await row.wait_for(state="visible", timeout=10_000)
    return row


async def _dismiss_menus(page: Any) -> None:
    picker = page.get_by_test_id("new-chat-landing-agent-select")
    await page.keyboard.press("Escape")
    if await picker.get_attribute("aria-expanded") == "true":
        await page.keyboard.press("Escape")


async def _read_error_pill(page: Any) -> str:
    error_pill = page.locator(_ERROR_PILL)
    if await error_pill.count() == 0:
        return ""
    pill = error_pill.first
    headline = pill.get_by_test_id("error-headline")
    if await headline.count() > 0:
        with contextlib.suppress(Exception):
            await headline.click()
            await page.wait_for_timeout(500)
    return (await pill.inner_text()).strip()


async def _drive(
    base_url: str,
    host: dict[str, Any],
    agent_id: str,
    decision: str,
    marker: str,
    result: dict[str, Any],
) -> None:
    """Start a Polly-on-Antigravity session, send the prompt, answer the card with *decision*."""
    context_kwargs: dict[str, Any] = {"viewport": _VIEWPORT}
    if os.environ.get("OMNIGENT_E2E_RECORD_DIR"):
        context_kwargs["record_video_size"] = _VIEWPORT
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        context = await browser.new_context(**context_kwargs)
        page = await context.new_page()
        try:
            await page.add_init_script(
                "window.localStorage.setItem("
                '"omnigent:recent-workspaces", '
                f"JSON.stringify({json.dumps({host['host_id']: [host['workspace']]})}))"
            )
            await page.goto(f"{base_url}/")
            await page.get_by_test_id("new-chat-landing-input").wait_for(
                state="visible", timeout=30_000
            )

            row = await _reveal_agent_row(page, agent_id)
            await row.hover()
            await page.get_by_test_id(f"new-chat-landing-agent-config-{agent_id}").click()
            harness_select = page.get_by_test_id("new-chat-landing-config-harness")
            await expect(harness_select).to_be_visible()
            await harness_select.click()
            await page.get_by_test_id("new-chat-landing-harness-antigravity").click()
            await expect(harness_select).to_contain_text("Antigravity")
            await _dismiss_menus(page)

            await page.get_by_test_id("new-chat-landing-input").fill(_PROMPT)
            await page.get_by_test_id("new-chat-landing-submit").click()
            await page.wait_for_url(re.compile(r"/c/[0-9a-f]+"), timeout=_SESSION_URL_TIMEOUT_MS)
            match = re.search(r"/c/([0-9a-f]+)", page.url)
            result["session_id"] = match.group(1) if match else None

            pending = page.locator(_PENDING_CARD)
            error_pill = page.locator(_ERROR_PILL)
            assistant = page.locator(_ASSISTANT_BUBBLE)
            await (
                pending.or_(error_pill)
                .or_(assistant)
                .first.wait_for(state="visible", timeout=_TURN_OUTCOME_TIMEOUT_MS)
            )
            # Let a trailing error/approval land after the first visible outcome.
            await page.wait_for_timeout(3_000)
            result["approval_visible"] = (
                await pending.count() > 0 and await pending.first.is_visible()
            )
            if not result["approval_visible"]:
                result["error_pill"] = await _read_error_pill(page)
                return

            card = pending.first
            result["card_text"] = (await card.inner_text()).strip()
            result["marker_before_decision"] = (Path(host["workspace"]) / marker).exists()
            await card.get_by_role("button", name=decision.capitalize()).click()
            responded = page.locator(_RESPONDED_CARD).first
            await responded.wait_for(state="visible", timeout=30_000)
            result["responded_text"] = (await responded.inner_text()).strip()

            if decision == "approve":
                reply = assistant.filter(has_text=_REPLY_AFTER_TOOL)
                await reply.or_(error_pill).first.wait_for(
                    state="visible", timeout=_TURN_OUTCOME_TIMEOUT_MS
                )
                result["reply_visible"] = await reply.count() > 0
            # A (wrongly) executed command has hit the disk once the turn stops running.
            session_id = result["session_id"]
            await asyncio.to_thread(
                poll_until,
                lambda: _session_status(base_url, session_id) in {"idle", "failed"},
                timeout_s=_TURN_SETTLED_TIMEOUT_S,
            )
            result["settled_status"] = _session_status(base_url, session_id)
            result["error_pill"] = await _read_error_pill(page)
        finally:
            await page.close()
            await context.close()
            await browser.close()


def _run_journey(
    live_server: str, host: dict[str, Any], decision: str, marker: str
) -> dict[str, Any]:
    mock: _MockGemini = host["mock"]
    mock.marker = marker
    start = len(mock.requests)
    agent_id = _builtin_polly_id(live_server)
    result: dict[str, Any] = {}
    try:
        _run_in_fresh_loop(_drive(live_server, host, agent_id, decision, marker, result))
    finally:
        session_id = result.get("session_id")
        transcript_errors: list[str] = []
        if session_id is not None:
            with contextlib.suppress(Exception):
                items = httpx.get(
                    f"{live_server}/v1/sessions/{session_id}/items",
                    params={"limit": 100},
                    timeout=10.0,
                ).json()
                transcript_errors = [
                    str(item.get("message", ""))
                    for item in items.get("data", [])
                    if item.get("type") == "error"
                ]
        result["transcript_errors"] = transcript_errors
        result["run_command_outcomes"] = mock.run_command_outcomes(start)
        result["marker_exists"] = (Path(host["workspace"]) / marker).exists()
        result["mock_requests"] = len(mock.requests) - start

    sdk_version = importlib.metadata.version("google-antigravity")
    host_log_tail = Path(host["log_path"]).read_text()[-1500:]
    assert result["mock_requests"], (
        "the Antigravity SDK never reached the mock Gemini endpoint — the journey did not "
        f"exercise the model (google-antigravity {sdk_version}); host log:\n{host_log_tail}"
    )
    pill_text = result.get("error_pill") or ""
    denied = "confirm_run_command" in pill_text or any(
        "confirm_run_command" in err for err in result["transcript_errors"]
    )
    if denied:
        observed = "the turn died with the SDK's policy denial and no approval card"
    elif result["marker_exists"] and not result.get("approval_visible"):
        observed = "the SDK auto-approved the command and it ran with no approval card"
    else:
        observed = "no approval card was rendered"
    assert result.get("approval_visible"), (
        f"Antigravity's run_command must surface Omnigent's approval card; instead {observed}. "
        f"google-antigravity {sdk_version}; error pill: {pill_text!r}; transcript errors: "
        f"{result['transcript_errors']!r}; run_command results relayed to the model: "
        f"{result['run_command_outcomes']!r}"
    )
    # The card must show the full proposed command and its working directory before any decision.
    card_text = result["card_text"]
    assert "run_command" in card_text, card_text
    assert f"touch {marker} && ls" in card_text and host["workspace"] in card_text, card_text
    assert not result["marker_before_decision"], "run_command ran before the card was answered"
    return result


@pytest.mark.timeout(900)
def test_antigravity_sdk_run_command_approval_runs_the_command(
    live_server: str,
    antigravity_sdk_host: dict[str, Any],
) -> None:
    """Approving the card runs the command, the reply lands, and no error pill appears."""
    result = _run_journey(live_server, antigravity_sdk_host, "approve", "approved-marker")

    assert "Approved" in result["responded_text"], result["responded_text"]
    assert result["marker_exists"], (
        "the approved run_command never ran: "
        f"relayed results {result['run_command_outcomes']!r}; error pill "
        f"{result.get('error_pill')!r}; transcript errors {result['transcript_errors']!r}"
    )
    assert result["run_command_outcomes"], "the SDK relayed no run_command result to the model"
    assert result.get("reply_visible"), (
        f"the model's reply after the tool never rendered; error pill {result.get('error_pill')!r}"
    )
    assert not result.get("error_pill"), result["error_pill"]
    assert not result["transcript_errors"], result["transcript_errors"]


@pytest.mark.timeout(900)
def test_antigravity_sdk_run_command_rejection_leaves_command_unrun(
    live_server: str,
    antigravity_sdk_host: dict[str, Any],
) -> None:
    """Rejecting the card marks it rejected and the command never runs, without a turn error."""
    result = _run_journey(live_server, antigravity_sdk_host, "reject", "rejected-marker")

    assert "Rejected" in result["responded_text"], result["responded_text"]
    assert not result["marker_exists"], "the rejected run_command ran anyway"
    pill_text = result.get("error_pill") or ""
    assert "inner executor error" not in pill_text and "confirm_run_command" not in pill_text, (
        pill_text
    )
    assert not any("inner executor error" in err for err in result["transcript_errors"]), result[
        "transcript_errors"
    ]
