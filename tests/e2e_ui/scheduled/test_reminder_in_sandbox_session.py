"""An agent's reminder in a managed sandbox session wakes that sandbox.

``sys_reminder_set`` runs on the sandbox's runner and saves the reminder on the
server. When the reminder runs, it goes to the session's own sandbox, wakes it
the way a message does, and arrives as a new turn in the same session.

A real server with the database scheduler, the real host CLI and runner in a
local sandbox, the web UI and a browser. Only cloud allocation (a local host
process) and model output are test-provided. The reminder is started with Run
now on its page: a reminder is at least 15 minutes away, and Run now starts the
same claimed run a due occurrence does.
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
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.live_server import find_free_ports
from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import configure_mock_llm, set_fallback_mock_llm
from tests.e2e_ui.start_session._managed_replica_server import terminate
from tests.e2e_ui.start_session.test_managed_first_message_routing import _persisted_messages

_REPO_ROOT = Path(__file__).resolve().parents[3]
_AGENT = "reminder_probe"
_APPROVAL_CARD = '[data-testid="approval-card"][data-state="pending"]'
_TURN_TIMEOUT_MS = 90_000
# Waking a stopped sandbox starts the host CLI and its runner again before the turn.
_WAKE_TIMEOUT_MS = 180_000
_RECORD_HOLD_MS = 2_500


@dataclass(frozen=True)
class _Rig:
    ui: str
    server: str
    root: Path


@pytest.fixture
def reminder_rig(tmp_path: Path, mock_llm_server_url: str) -> Iterator[_Rig]:
    """Start a server whose sandboxes are local host processes, and the web UI.

    The server runs the database scheduler with one-time automations, which
    reminders need. Sandbox provisioning is released at once.
    """
    ports = dict(zip(("server", "ui"), find_free_ports(2), strict=True))
    urls = {role: f"http://127.0.0.1:{port}" for role, port in ports.items()}
    config = tmp_path / "config"
    config.mkdir()
    agent = tmp_path / f"{_AGENT}.yaml"
    agent.write_text(
        f"name: {_AGENT}\nprompt: When asked for a reminder, set it with sys_reminder_set.\n"
        "executor:\n  model: gpt-4o-mini\n  harness: openai-agents\n"
    )
    features = os.environ.get("OMNIGENT_FEATURES", "")
    env = {
        **{
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("OMNIGENT_RUNNER_", "OMNIGENT_HOST_"))
        },
        "PYTHONPATH": str(_REPO_ROOT),
        "OMNIGENT_CONFIG_HOME": str(config),
        "OMNIGENT_CONFIG": "",
        "OMNIGENT_BUILTIN_AGENT_DIRS": str(agent),
        "OMNIGENT_DATA_DIR": str(tmp_path / "data"),
        "OMNIGENT_SKIP_ONBOARD": "1",
        "OMNIGENT_LOCAL_SINGLE_USER": "1",
        "OMNIGENT_INTERNAL_WS_ORIGIN": "",
        "OPENAI_BASE_URL": f"{mock_llm_server_url}/v1",
        "OPENAI_API_KEY": "mock-key",
        "ANTHROPIC_API_KEY": "",
        "OMNIGENT_FEATURES": ",".join(
            filter(None, (features, "automations_v2", "one_time_automations"))
        ),
    }
    set_fallback_mock_llm(mock_llm_server_url, "_policy_llm_", '{"action": "allow", "reason": ""}')
    processes: list[subprocess.Popen[bytes]] = []
    try:
        for role in ("server", "ui"):
            log_path = tmp_path / f"{role}.log"
            if role == "ui":
                argv = ["pnpm", "exec", "vite", "--host", "127.0.0.1"]
                argv += ["--port", str(ports["ui"]), "--strictPort"]
                cwd = _REPO_ROOT / "web"
                process_env = {
                    **env,
                    "OMNIGENT_URL": urls["server"],
                    "OMNIGENT_AUTH_TOKEN": "",
                    "VITE_DATABRICKS_WORKSPACE": "true",
                }
            else:
                # Its sandbox hosts connect back to this same server.
                argv = [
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
                ]
                cwd, process_env = _REPO_ROOT, env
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
            path = "/" if role == "ui" else "/health"
            with httpx.Client(timeout=1, trust_env=False) as client:
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    assert process.poll() is None, log_path.read_text()[-4000:]
                    try:
                        if client.get(urls[role] + path).status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    time.sleep(0.1)
                else:
                    pytest.fail(f"{role} did not start:\n{log_path.read_text()[-4000:]}")
        info = httpx.get(f"{urls['server']}/v1/info", timeout=10, trust_env=False).json()
        assert info["scheduled_task_one_time"] is True, info
        httpx.post(
            f"{urls['server']}/__test/provision/release", timeout=10, trust_env=False
        ).raise_for_status()
        yield _Rig(urls["ui"], urls["server"], tmp_path)
    finally:
        with contextlib.suppress(httpx.HTTPError):
            httpx.post(f"{urls['server']}/__test/host/stop", timeout=20, trust_env=False)
        for process in reversed(processes):
            terminate(process)


def _get(url: str, **params: str) -> Any:
    response = httpx.get(url, params=params, timeout=10, trust_env=False)
    response.raise_for_status()
    return response.json()


def _poll(url: str, ready: Callable[[Any], bool], *, timeout: float = 60) -> Any:
    """Return the body of *url* once *ready* accepts it; on timeout, report the last one."""
    last: list[Any] = [None]

    def check() -> bool:
        last[0] = _get(url)
        return ready(last[0])

    try:
        poll_until(check, timeout_s=timeout, interval_s=0.25)
    except AssertionError as exc:
        raise AssertionError(f"{exc} for {url}: {str(last[0])[-3000:]}") from exc
    return last[0]


def _hold(page: Page) -> None:
    """Keep the asserted state on screen while the journey is being recorded."""
    if os.environ.get("OMNIGENT_E2E_RECORD_DIR"):
        page.wait_for_timeout(_RECORD_HOLD_MS)


def _show_reminder_result(page: Page) -> None:
    """While recording, open the finished turn's reminder tool so its result is on screen."""
    if os.environ.get("OMNIGENT_E2E_RECORD_DIR"):
        page.get_by_text("Worked for", exact=False).last.click()
        page.get_by_text("Called 1 tool", exact=False).last.click()
        page.get_by_text("Set reminder:", exact=False).last.click()
        _hold(page)


def _sandboxes(rig: _Rig) -> list[Path]:
    """The sandboxes the local launcher started, one directory each."""
    root = rig.root / "sandboxes"
    return sorted(root.iterdir()) if root.exists() else []


def _reminder_output(rig: _Rig, session_id: str) -> str:
    """The output the session's ``sys_reminder_set`` call returned."""
    items = _get(f"{rig.server}/v1/sessions/{session_id}/items", limit="200")["data"]
    calls = {
        item.get("call_id") or (item.get("data") or {}).get("call_id")
        for item in items
        if item.get("type") == "function_call"
        and (item.get("name") or (item.get("data") or {}).get("name")) == "sys_reminder_set"
    }
    outputs = [
        str(item.get("output") or (item.get("data") or {}).get("output") or "")
        for item in items
        if item.get("type") == "function_call_output"
        and (item.get("call_id") or (item.get("data") or {}).get("call_id")) in calls
    ]
    assert len(outputs) == 1, items
    return outputs[0]


@pytest.mark.timeout(480)
def test_a_reminder_set_in_a_sandbox_session_wakes_that_sandbox(
    reminder_rig: _Rig, mock_llm_server_url: str, page: Page
) -> None:
    rig = reminder_rig
    ref = uuid.uuid4().hex[:8]
    ask = f"Remind me in 16 minutes to check the canary rollout. Ref {ref}."
    message = f"Check the canary rollout and post its error rate. Ref {ref}."
    set_reply = f"That is what setting the reminder returned. Ref {ref}."
    fired_reply = f"The reminder arrived, so I am checking the canary rollout now. Ref {ref}."
    call = {"message": message, "delay_seconds": 960}
    # The ask's turn calls the tool, then answers; the reminder's longer text routes its turn.
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": f"call_{ref}",
                        "name": "sys_reminder_set",
                        "arguments": json.dumps(call),
                    }
                ]
            },
            {"text": set_reply},
        ],
        match=f"Ref {ref}",
        required_tools=["sys_reminder_set"],
    )
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": fired_reply}],
        match=message,
        required_tools=["sys_reminder_set"],
    )
    agent_id = next(
        a["id"] for a in _get(f"{rig.server}/v1/agents")["data"] if a["name"] == _AGENT
    )

    page.goto(rig.ui)
    expect(page.get_by_test_id("new-chat-landing-input")).to_be_visible(timeout=30_000)
    page.get_by_test_id("new-chat-landing-agent-select").click()
    page.get_by_test_id(f"new-chat-landing-agent-{agent_id}").click()
    page.get_by_test_id("new-chat-landing-input").fill(ask)
    expect(page.get_by_test_id("new-chat-landing-submit")).to_be_enabled()
    page.get_by_test_id("new-chat-landing-submit").click()
    expect(page).to_have_url(re.compile(r"/c/[a-f0-9]+"), timeout=30_000)
    session_id = page.url.rsplit("/", 1)[-1]
    session_url = f"{rig.server}/v1/sessions/{session_id}"
    snapshot = _poll(session_url, lambda s: bool(s["host_id"] and s["runner_id"]), timeout=120)
    sandbox, first_runner = snapshot["host_id"], snapshot["runner_id"]
    # The session runs in a sandbox the server started.
    assert _get(f"{rig.server}/v1/hosts/{sandbox}")["sandbox_provider"] == "modal"
    assert len(_sandboxes(rig)) == 1

    # The tool parks on an approval that the user grants.
    card = page.locator(_APPROVAL_CARD).first
    expect(card).to_be_visible(timeout=_TURN_TIMEOUT_MS)
    _hold(page)
    card.get_by_role("button", name="Approve", exact=True).click()
    expect(page.get_by_text(set_reply, exact=True).first).to_be_visible(timeout=_TURN_TIMEOUT_MS)
    _show_reminder_result(page)

    # The sandbox's runner saved the reminder for this session's sandbox.
    output = _reminder_output(rig, session_id)
    result = json.loads(output)
    assert result.get("status") == "scheduled", output
    [reminder] = [
        task
        for task in _get(f"{rig.server}/v1/scheduled-tasks", kind="all")["scheduled_tasks"]
        if task["kind"] == "reminder" and task["session_id"] == session_id
    ]
    assert reminder["id"] == result["scheduled_task_id"]
    assert (reminder["execution_target"], reminder["host_id"]) == ("managed_sandbox", sandbox)

    # The sandbox stops, as an idle one does, before the reminder runs.
    httpx.post(f"{rig.server}/__test/host/stop", timeout=20, trust_env=False).raise_for_status()
    _poll(f"{rig.server}/v1/hosts/{sandbox}", lambda host: host["status"] == "offline")

    page.goto(f"{rig.ui}/tasks/{reminder['id']}")
    run_now = page.get_by_test_id("task-detail-run-now")
    expect(run_now).to_be_enabled(timeout=30_000)
    _hold(page)
    run_now.click()
    page.goto(f"{rig.ui}/c/{session_id}")
    # The reminder arrives as a muted marker row, not a user bubble; expanding
    # the row shows the reminder's message.
    reminder_row = page.get_by_test_id("system-message").filter(has_text="Reminder")
    expect(reminder_row).to_be_visible(timeout=_WAKE_TIMEOUT_MS)
    reminder_row.get_by_role("button").click()
    expect(page.get_by_test_id("system-message").get_by_text(message, exact=True)).to_be_visible(
        timeout=_WAKE_TIMEOUT_MS
    )
    assistant = page.locator('[data-testid="message-bubble"][data-role="assistant"]')
    expect(assistant.filter(has_text=fired_reply)).to_be_visible(timeout=_WAKE_TIMEOUT_MS)
    _hold(page)

    # The reminder woke the same sandbox and ran as a new turn in the same session.
    [run] = _get(f"{rig.server}/v1/scheduled-tasks/{reminder['id']}/runs")["runs"]
    assert (run["status"], run["conversation_id"]) == ("succeeded", session_id), run
    snapshot = _get(session_url)
    assert snapshot["host_id"] == sandbox
    # The stopped sandbox started again: its host is back, with a new runner.
    assert _get(f"{rig.server}/v1/hosts/{sandbox}")["status"] == "online"
    assert snapshot["runner_id"] not in (None, first_runner), snapshot["runner_id"]
    assert len(_persisted_messages(snapshot, "user", message)) == 1
    assert len(_persisted_messages(snapshot, "assistant", fired_reply)) == 1
    sessions = httpx.get(
        f"{rig.server}/v1/sessions", params={"visibility": "all"}, timeout=10, trust_env=False
    ).json()["data"]
    assert [session["id"] for session in sessions] == [session_id]
