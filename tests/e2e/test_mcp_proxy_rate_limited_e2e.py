"""E2E: a tool call the runner proxies through the server still runs after a short rate limit.

A host-launched runner sends each tool call to the server as a JSON-RPC ``tools/call`` on
``POST /v1/sessions/{id}/mcp``, which applies tool policies and runs the tool. A real host
daemon and its runners reach the e2e ``live_server`` through an in-test front door.

While armed, the door answers that session's ``tools/call`` POSTs with HTTP 429 and
``Retry-After`` for 10 s, counted from the first one it refuses. A 429 means the server did not
take the call, so the runner can wait it out: the tool runs once the limit lifts and the agent
gets its real result, not "MCP proxy call failed". Each re-send waits at least ``Retry-After``.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_mcp_proxy_rate_limited_e2e.py -v --timeout 600
"""

from __future__ import annotations

import itertools
import json
import uuid
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest

from tests._helpers.host import isolated_host
from tests._helpers.request_rate_limiter import DoorRequest, RequestRateLimiter
from tests.e2e.conftest import (
    configure_mock_llm,
    lookup_agent_id,
    poll_session_until_terminal,
    register_inline_agent,
    send_user_message_to_session,
)

# How long the tool call stays rate limited, counted from the first refused one.
_LIMIT_WINDOW_S = 10.0
_RETRY_AFTER_S = 2


def _is_tool_call_for(session_id: str) -> Callable[[DoorRequest], bool]:
    """Match the runner's proxied ``tools/call`` POST for *session_id*."""
    path = f"/v1/sessions/{session_id}/mcp"
    return lambda request: (
        request.method == "POST" and request.path == path and b'"tools/call"' in request.body
    )


def _runner_log_tail(host_home: Path) -> str:
    logs = sorted((host_home / ".omnigent" / "logs" / "runner").glob("runner-*.log"))
    return "\n".join(f"--- {log.name}\n{log.read_text(errors='replace')[-2000:]}" for log in logs)


@pytest.mark.timeout(420)
@pytest.mark.min_runner_version("0.26.0")
def test_rate_limited_proxy_tool_call_runs_after_the_limit(
    live_server: str, http_client: httpx.Client, tmp_path: Path, mock_llm_server_url: str
) -> None:
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    door = RequestRateLimiter(
        parsed.hostname, parsed.port, retry_after_s=_RETRY_AFTER_S, window_s=_LIMIT_WINDOW_S
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    trigger = f"PROXY_{uuid.uuid4().hex}"
    timer_id = f"timer_absent_{uuid.uuid4().hex[:8]}"
    try:
        with isolated_host(
            tmp_path / "host",
            f"http://127.0.0.1:{door.port}",
            env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
            ready=lambda host: host.wait_online(http_client, timeout=60),
        ) as host:
            agent_name = register_inline_agent(
                http_client,
                name=f"proxy-429-{uuid.uuid4().hex[:6]}",
                harness="openai-agents",
                model="gpt-5.4",
                profile="",
                prompt="Follow the user's instruction exactly.",
                mock_llm_base_url=f"{mock_llm_server_url}/v1",
            )
            created = http_client.post(
                "/v1/sessions",
                json={
                    "agent_id": lookup_agent_id(http_client, agent_name),
                    "host_id": host.host_id,
                    "workspace": str(workspace),
                    "title": "proxy-429",
                },
            )
            assert created.is_success, f"create failed: {created.status_code} {created.text}"
            session_id = created.json()["id"]
            # A tool that runs through the server's MCP proxy and has a fixed result: cancelling
            # a timer that doesn't exist reports it as not found.
            configure_mock_llm(
                mock_llm_server_url,
                [
                    {
                        "tool_calls": [
                            {
                                "call_id": f"call_{uuid.uuid4().hex[:12]}",
                                "name": "sys_timer_cancel",
                                "arguments": json.dumps({"timer_id": timer_id}),
                            }
                        ]
                    },
                    {"text": f"DONE_{trigger}"},
                ],
                match=trigger,
                required_tools=["sys_timer_cancel"],
            )
            door.arm(_is_tool_call_for(session_id))
            response_id = send_user_message_to_session(
                http_client, session_id=session_id, content=f"{trigger} cancel the timer."
            )
            body = poll_session_until_terminal(
                http_client, session_id=session_id, response_id=response_id, timeout=180
            )
            items = http_client.get(
                f"/v1/sessions/{session_id}/items", params={"limit": 200}
            ).json()["data"]
            runner_log = _runner_log_tail(host.home)
    finally:
        door.close()

    attempts = door.requests()
    outputs = [
        str(item.get("output"))
        for item in items
        if item.get("type") == "function_call_output" and item.get("output") is not None
    ]
    timeline = "\n".join(
        f"  +{a.at - attempts[0].at:6.2f}s {'429' if a.limited else 'forwarded'}" for a in attempts
    )
    diagnostics = (
        f"\nturn: {body.get('status')} {body.get('error')}\ntool outputs: {outputs}"
        f"\nthe tool call's POSTs:\n{timeline or '  (none)'}\n{runner_log}"
    )
    # Positive evidence: the tool call reached the server's proxy and hit the limit.
    assert any(attempt.limited for attempt in attempts), (
        "the proxied tool call never hit the rate limit" + diagnostics
    )

    failures = []
    if not any(timer_id in output and "not_found" in output for output in outputs):
        failures.append(
            "the tool never returned its real result (the timer reported as not found)"
        )
    if any("MCP proxy call failed" in output for output in outputs):
        failures.append("the agent got 'MCP proxy call failed' for a call the limit refused")
    if f"DONE_{trigger}" not in json.dumps(items):
        failures.append("the turn did not reach its final reply")
    gaps = [
        later.at - earlier.at for earlier, later in itertools.pairwise(attempts) if earlier.limited
    ]
    if gaps and min(gaps) < 0.9 * _RETRY_AFTER_S:
        failures.append(
            f"a re-send came {min(gaps):.2f}s after a 429; expected at least "
            f"{0.9 * _RETRY_AFTER_S:.2f}s (Retry-After: {_RETRY_AFTER_S})"
        )
    assert not failures, "\n".join(failures) + diagnostics
