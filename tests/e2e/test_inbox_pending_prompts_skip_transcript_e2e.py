"""Opening the Inbox must not download the transcripts of sessions waiting on the viewer.

The Inbox shows one approval card per prompt waiting on the viewer. To list a
session's prompts it reads that session's snapshot, and a plain snapshot read
carries the session's whole items window as well: every tool output of a long
coding session, megabytes each time, though a card only needs the prompts.
With several tool-heavy sessions waiting, each Inbox open downloads (and the
server builds and encodes) every one of those transcripts.

This test drives the real product: a live server and runner, a mock-LLM agent
that reads a large file many times (a tool-heavy transcript of several MB) and
then asks the user a workflow question, and the built web app in Chromium.
Opening ``/inbox`` must show every session's card while the session snapshots
the page downloads stay under 1 MB in total. Answering a card through the UI
must still resolve it.

Run locally (mock LLM; needs a built SPA and Playwright's Chromium)::

    OMNIGENT_WEB_UI_DIST=web/dist \\
        pytest tests/e2e/test_inbox_pending_prompts_skip_transcript_e2e.py -v
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path

import httpx
import pytest

from tests.e2e.conftest import (
    configure_mock_llm,
    create_runner_bound_session,
    register_inline_agent,
    send_user_message_to_session,
)

pytestmark = [pytest.mark.timeout(600, method="signal")]

#: Sessions waiting on the viewer, each with one prompt.
_WAITING_SESSIONS = 5
#: Reads of the large file per session; each output is about 200 KB.
_READS_PER_SESSION = 16
#: Upper bound on the session snapshots one Inbox open may download. The
#: prompts of five sessions are a few KB; their transcripts are well over 10 MB.
_SNAPSHOT_BYTES_BUDGET = 1_000_000
#: A single-session snapshot read: ``/v1/sessions/{id}`` with any query string.
_SESSION_SNAPSHOT_PATH = re.compile(r"^/v1/sessions/[^/?]+$")

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _spa_dist() -> Path:
    """The web app bundle the live server serves.

    :returns: The bundle directory, e.g. ``web/dist``.
    """
    override = os.environ.get("OMNIGENT_WEB_UI_DIST")
    return Path(override) if override else _REPO_ROOT / "omnigent" / "server" / "static" / "web-ui"


#: The file the agent writes and then reads: 2 000 lines of 100 characters (about 200 KB).
_LARGE_FILE_TEXT = "".join(f"{n:06d} " + "x" * 92 + "\n" for n in range(2000))


def _script_waiting_session(mock_llm_server_url: str, token: str, step_name: str) -> None:
    """Queue one turn: write a large file, read it many times, plan, then ask the user.

    The session's os_env is the runner's per-session scratch directory, so the
    file never lands in the checkout.

    :param mock_llm_server_url: Mock LLM base URL.
    :param token: Unique text of this session's user message; routes the queue to it.
    :param step_name: Name of the plan step the question waits on; its Inbox row shows it.
    """
    write = {
        "tool_calls": [
            {
                "call_id": f"call_write_{token}",
                "name": "sys_os_write",
                "arguments": json.dumps({"path": "big.txt", "content": _LARGE_FILE_TEXT}),
            }
        ]
    }
    reads = [
        {
            "tool_calls": [
                {
                    "call_id": f"call_read_{token}_{n}",
                    "name": "sys_os_read",
                    "arguments": json.dumps({"path": "big.txt"}),
                }
            ]
        }
        for n in range(_READS_PER_SESSION)
    ]
    steps = [
        {"id": "s0", "name": step_name, "depends_on": []},
        {"id": "s1", "name": "Apply it", "depends_on": ["s0"]},
    ]
    plan = {
        "tool_calls": [
            {
                "call_id": f"call_plan_{token}",
                "name": "sys_journal_write_plan",
                "arguments": json.dumps({"name": f"Plan {token}", "steps": steps}),
            }
        ]
    }
    ask = {
        "tool_calls": [
            {
                "call_id": f"call_ask_{token}",
                "name": "sys_workflow_request_input",
                "arguments": json.dumps(
                    {
                        "step": "s0",
                        "questions": [
                            {
                                "question": "Which profile should I use?",
                                "header": "Profile",
                                "options": [{"label": "fast"}, {"label": "safe"}],
                            }
                        ],
                    }
                ),
            }
        ]
    }
    configure_mock_llm(
        mock_llm_server_url,
        [write, *reads, plan, ask, {"text": "Thanks, applying it."}],
        match=token,
        required_tools=["sys_workflow_request_input"],
    )


def _wait_for_prompts(client: httpx.Client, session_ids: list[str], timeout_s: float) -> None:
    """Wait until every session has exactly one prompt waiting on the user.

    :param client: Client of the live server.
    :param session_ids: Sessions expected to be waiting.
    :param timeout_s: Seconds to wait before failing.
    """
    deadline = time.monotonic() + timeout_s
    waiting: set[str] = set()
    while time.monotonic() < deadline:
        for session_id in session_ids:
            if session_id in waiting:
                continue
            snapshot = client.get(
                f"/v1/sessions/{session_id}", params={"include_items": "false"}
            ).json()
            assert snapshot.get("status") != "failed", f"{session_id} failed: {snapshot}"
            if len(snapshot.get("pending_elicitations") or []) == 1:
                waiting.add(session_id)
        if len(waiting) == len(session_ids):
            return
        time.sleep(0.5)
    raise AssertionError(
        f"only {len(waiting)} of {len(session_ids)} sessions reached their prompt"
    )


def test_inbox_lists_waiting_prompts_without_downloading_transcripts(
    http_client: httpx.Client,
    live_server: str,
    live_runner_id: str,
    mock_llm_server_url: str | None,
) -> None:
    """Every waiting session's card shows, and the Inbox downloads only the prompts.

    Fails when the Inbox reads each waiting session's full snapshot: five
    sessions of about 3 MB of tool output each come to well over the 1 MB budget.
    """
    playwright_api = pytest.importorskip("playwright.sync_api")
    if mock_llm_server_url is None:
        pytest.skip("needs the mock LLM to script tool-heavy sessions")
    if not (_spa_dist() / "index.html").is_file():
        pytest.skip(f"no built web app at {_spa_dist()}; set OMNIGENT_WEB_UI_DIST")

    agent_name = register_inline_agent(
        http_client,
        name=f"inbox-heavy-{uuid.uuid4().hex[:6]}",
        harness="openai-agents",
        model="mock-inbox-heavy",
        profile="",
        prompt="You are a coding agent.",
        mock_llm_base_url=f"{mock_llm_server_url}/v1",
        extra_config={"os_env": {"type": "caller_process", "sandbox": {"type": "none"}}},
    )

    step_names: dict[str, str] = {}
    for index in range(_WAITING_SESSIONS):
        token = f"inbox-heavy-{uuid.uuid4().hex[:10]}"
        step_name = f"Pick a profile for job {index}"
        _script_waiting_session(mock_llm_server_url, token, step_name)
        session_id = create_runner_bound_session(
            http_client, agent_name=agent_name, runner_id=live_runner_id
        )
        send_user_message_to_session(http_client, session_id=session_id, content=f"{token}: go.")
        step_names[session_id] = step_name
    _wait_for_prompts(http_client, list(step_names), timeout_s=240)

    # Precondition: the workload is real. A full snapshot of a waiting session
    # carries its tool-heavy transcript, so reading all of them blows the budget.
    full_snapshot = http_client.get(f"/v1/sessions/{next(iter(step_names))}")
    assert len(full_snapshot.content) * _WAITING_SESSIONS > 2 * _SNAPSHOT_BYTES_BUDGET, (
        f"precondition: a full snapshot is only {len(full_snapshot.content)} bytes"
    )

    with playwright_api.sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).exists():
            pytest.skip("install Playwright's Chromium (playwright install chromium)")
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            snapshot_bytes: dict[str, int] = {}

            def record(response: object) -> None:
                request = response.request  # type: ignore[attr-defined]
                path = httpx.URL(request.url).path
                if request.method == "GET" and _SESSION_SNAPSHOT_PATH.match(path):
                    try:
                        size = len(response.body())  # type: ignore[attr-defined]
                    except playwright_api.Error:
                        return  # The page navigated away before the body arrived.
                    snapshot_bytes[request.url] = snapshot_bytes.get(request.url, 0) + size

            page.on("response", record)
            page.goto(f"{live_server}/inbox")

            # One Inbox row per waiting prompt, each naming the step it waits on.
            rows = page.get_by_test_id("inbox-item")
            playwright_api.expect(rows).to_have_count(_WAITING_SESSIONS, timeout=60_000)
            for step_name in step_names.values():
                waiting_on = page.get_by_text(f"Waiting for you on {step_name}", exact=False)
                playwright_api.expect(waiting_on.first).to_be_visible()
            page.wait_for_load_state("networkidle")
            downloaded = sum(snapshot_bytes.values())
            print(f"inbox open downloaded {downloaded:,} bytes of session snapshots")
            assert downloaded < _SNAPSHOT_BYTES_BUDGET, (
                f"opening the Inbox downloaded {downloaded:,} bytes of session snapshots "
                f"for {_WAITING_SESSIONS} waiting prompts (budget {_SNAPSHOT_BYTES_BUDGET:,}): "
                + ", ".join(f"{url} {size:,}" for url, size in sorted(snapshot_bytes.items()))
            )

            # The cards still work: answer the expanded one and its row goes away.
            card = page.locator("[data-testid='inbox-item'][data-expanded='true']").get_by_test_id(
                "approval-card"
            )
            card.get_by_role("radio", name=re.compile("fast", re.I)).click()
            card.get_by_role("button", name="Submit").click()
            playwright_api.expect(rows).to_have_count(_WAITING_SESSIONS - 1, timeout=60_000)
        finally:
            browser.close()
